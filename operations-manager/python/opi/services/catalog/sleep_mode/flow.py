"""Orchestration for wake/status: the one path that mutates sleep state via git.

Both the API route (waker pod, wake-token auth) and the web route (UI button, session
auth) call ``wake`` here, so the load -> transition -> commit -> reprocess sequence lives
in exactly one place. ``wake`` uses the mutation-path load (fresh, migrated data from
git, not the cache) so a stale cache cannot overwrite a concurrent change; ``status`` is
read-only and hot (polled every few seconds), so it reads the cached project data and
only hits kubectl.

Heavy imports (ProjectManager, connectors) are done inside the functions so importing
this module -- or the catalog -- stays light.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from opi.services.catalog.deployment_shutdown import state as shutdown_state
from opi.services.catalog.sleep_mode.api_models import DISABLED
from opi.services.project import Project
from opi.services.tasks import progress_steps

if TYPE_CHECKING:
    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager

logger = logging.getLogger(__name__)

#: How often ``finish_wake`` asks whether the app is back. Short, because the user is
#: watching the task and the waker sits in front of a live app until this finishes.
WAKE_POLL_SECONDS = 5


class DeploymentNotFoundError(Exception):
    """The project or deployment does not exist."""


class InvalidWakeTokenError(Exception):
    """A wake token was missing or did not match the deployment's stored token."""


class WakeTimeoutError(Exception):
    """The app did not come back before the waking deadline, so the wake really failed."""


class DeploymentShutDownError(Exception):
    """The deployment was switched off on purpose, so it may not be woken."""


@dataclass
class WakeResult:
    """Outcome of a wake attempt: whether a transition happened, and the new state."""

    changed: bool
    state: str
    #: A re-render was queued for a deployment that is already awake while its app is
    #: not: the wake that put it there never reached the cluster. No state changed, so
    #: ``changed`` stays False, but the caller did set work in motion.
    rerender_queued: bool = False


class _Steps:
    """Names the steps of a transition on a watching task, or does nothing.

    A step is only opened when the work behind it is about to run, and a step that
    is skipped is never completed: a no-op transition says so in its own words
    instead of showing a row of green checks for work that never happened.
    """

    def __init__(self, progress: PersistentTaskProgressManager | None) -> None:
        self._progress = progress
        self._current: str | None = None

    def begin(self, name: str) -> None:
        """Close the previous step as done and open a new one."""
        self.done()
        if self._progress is not None:
            self._current = self._progress.add_task(name)

    def done(self) -> None:
        """Complete the open step, if any."""
        if self._progress is not None and self._current is not None:
            self._progress.complete_task(self._current)
        self._current = None

    def failed(self, error: str) -> None:
        """Fail the open step, if any."""
        if self._progress is not None and self._current is not None:
            self._progress.fail_task(self._current, error)
        self._current = None

    def note(self, name: str) -> None:
        """Record a completed statement of fact (e.g. 'nothing to do')."""
        self.done()
        if self._progress is not None:
            self._progress.complete_task(self._progress.add_task(name))


async def _verify_token(project_data: dict, deployment_name: str, presented_token: str) -> None:
    from opi.services.catalog.sleep_mode import token as token_mod
    from opi.services.catalog.sleep_mode.state import read

    stored = read(project_data, deployment_name).wake_token
    if not stored:
        raise InvalidWakeTokenError(f"No wake token set for deployment '{deployment_name}'")
    plain = await token_mod.decrypt(stored, project_data)
    if not token_mod.compare(presented_token, plain):
        raise InvalidWakeTokenError("Wake token mismatch")


async def app_is_ready(project_data: dict, deployment: dict, config: Any) -> bool:  # noqa: ANN401  # a project-file value
    """Whether the app behind the waker has a ready pod, so a wake can be finished.

    Shared by ``finish_wake`` and the sweeper's CHECK_AWAKE, so both ask the same
    question. A deployment without a waker component has nothing serving a page, so
    its wake is done the moment it is asked.
    """
    from opi.connectors.kubectl import KubectlConnector
    from opi.core.cluster_config import get_prefixed_namespace
    from opi.services.catalog.sleep_mode import manifests
    from opi.services.project_file_handler import ProjectFileHandler
    from opi.utils.naming import generate_unique_name

    component = manifests.select_waker_component(project_data, deployment, config.waker_component, ProjectFileHandler())
    if component is None:
        return True
    unique_name = generate_unique_name(deployment.get("name", ""), component)
    namespace = get_prefixed_namespace(deployment.get("cluster", ""), deployment.get("namespace", ""))
    statuses = await KubectlConnector().get_deployment_status(namespace, unique_name)
    if not statuses:
        return False
    raw = statuses[0].get("ready", "0")
    ready = int(raw.split("/")[0]) if "/" in raw else int(raw)
    return ready > 0


async def _queue_rerender(project_name: str, deployment_name: str) -> bool:
    """Queue the re-render of a deployment whose wake never reached the cluster.

    Returns whether a task was queued. A refresh of this deployment that is still open, or
    that completed less than ``SLEEP_MODE_RERENDER_MIN_INTERVAL_SECONDS`` ago, holds the
    next one off, so whoever holds the wake token cannot drive the queue.
    """
    from opi.core.config import settings
    from opi.services.catalog.sleep_mode import state as sleep_state
    from opi.services.tasks.async_task_service import AsyncTaskService, TaskType, queue_automated_refresh

    task_service = AsyncTaskService(cluster=settings.CLUSTER_MANAGER)
    refresh = TaskType.REFRESH_DEPLOYMENT.value
    if await task_service.has_open_task(refresh, project_name, deployment_name):
        return False
    last = await task_service.get_last_completed_task(refresh, project_name, deployment_name)
    completed_at = sleep_state.parse_expiry((last or {}).get("completed_at"))
    if completed_at is not None and datetime.now(UTC) - completed_at < timedelta(
        seconds=settings.SLEEP_MODE_RERENDER_MIN_INTERVAL_SECONDS
    ):
        return False
    await queue_automated_refresh(task_service, project_name, deployment_name)
    return True


async def wake(
    project_name: str,
    deployment_name: str,
    *,
    presented_token: str | None = None,
    now: datetime | None = None,
    progress: PersistentTaskProgressManager | None = None,
) -> WakeResult:
    """Move a matching, sleeping deployment to ``waking`` and reprocess it.

    Idempotent: only ``sleeping -> waking`` applies; anything else (already waking/awake,
    a non-matching deployment) is a no-op with ``changed=False`` and no commit. When
    ``presented_token`` is given (the waker pod), it is verified against the stored token;
    the web route passes ``None`` because it is session-authenticated.

    One no-op does set work in motion: a waker asking to wake an ``awake`` deployment
    whose app is not ready proves the render of that wake never landed, so a
    ``refresh_deployment`` is queued and ``rerender_queued`` says so.

    ``progress`` is the task progress manager when a user is watching this run; it names
    the steps as they happen. The waker pod passes nothing and nothing is reported.
    """
    from opi.core.config import settings
    from opi.manager.project_manager import ProjectManager
    from opi.services.catalog.sleep_mode import config as sleep_config
    from opi.services.catalog.sleep_mode import service
    from opi.services.catalog.sleep_mode import state as sleep_state
    from opi.services.project_store import get_project_store
    from opi.services.resource_tuning_service import trigger_reprocessing

    now = now or datetime.now(UTC)
    steps = _Steps(progress)
    project = get_project_store().get(project_name)
    if not project:
        raise DeploymentNotFoundError(f"Project '{project_name}' not found")
    filename = project.filename

    project_manager = ProjectManager(project_file_relative_path=f"projects/{filename}")
    try:
        steps.begin(progress_steps.PROJECT_DATA_FETCH)
        project_data = await project_manager.get_contents()
        deployment = Project(project_data).find("deployments", name=deployment_name)
        if deployment is None:
            steps.failed(progress_steps.deployment_not_in_project(deployment_name))
            raise DeploymentNotFoundError(f"Deployment '{deployment_name}' not found in project '{project_name}'")

        if presented_token is not None:
            await _verify_token(project_data, deployment_name, presented_token)

        # A deployment switched off on purpose has exactly one way back, and it is not
        # this one: a leaked wake token, the waker page or the project key must not undo
        # a security decision. Refused after the token check, so the answer says nothing
        # about whether the presented token was right.
        if shutdown_state.is_shut_down(project_data, deployment_name):
            steps.failed(progress_steps.WAKE_REFUSED_SWITCHED_OFF)
            raise DeploymentShutDownError(
                f"Deployment '{deployment_name}' staat uit en kan niet gewekt worden. Zet hem eerst aan in het portaal."
            )

        cluster = deployment.get("cluster", "")
        config = sleep_config.load(project_data, cluster)
        # Not scoped by ``match``: that selects what the sweeper puts to sleep on a
        # deadline, and waking is the manual half. A deployment slept by hand outside the
        # scope must be wakeable by hand too, or the button that put it there strands it.
        if config is None:
            steps.note(progress_steps.SLEEP_OUT_OF_SCOPE)
            # ``disabled``, not the stored state: sleep-mode does not apply here, and
            # ``/status`` already says exactly that for this same case. Reporting the
            # stored ``awake`` would make one word mean two things across the two
            # endpoints -- the thing this pair of fields exists to prevent.
            return WakeResult(changed=False, state=DISABLED)

        waking_timeout = timedelta(minutes=settings.SLEEP_MODE_WAKING_TIMEOUT_MINUTES)
        if not service.begin_wake(project_data, deployment_name, now, waking_timeout):
            new = sleep_state.read(project_data, deployment_name)
            steps.note(progress_steps.sleep_no_change(new.state))
            # A waker only exists while the deployment is rendered asleep, so one that
            # asks to wake an awake deployment whose app is down proves that render never
            # landed. Nothing to commit (the file already says awake), but the cluster
            # still runs the sleep-mode render, so re-render it.
            if (
                presented_token is not None
                and new.state == sleep_state.STATE_AWAKE
                and not await app_is_ready(project_data, deployment, config)
            ):
                queued = await _queue_rerender(project_name, deployment_name)
                if queued:
                    logger.info(
                        "sleep-mode: waker of %s/%s asked to wake an awake deployment whose app is not ready; "
                        "queued a re-render",
                        project_name,
                        deployment_name,
                    )
                return WakeResult(changed=False, state=new.state, rerender_queued=queued)
            return WakeResult(changed=False, state=new.state)

        steps.begin(progress_steps.WAKE_STATE_COMMIT)
        await project_manager.save_and_commit_project(
            project_data, f"sleep-mode: wake {deployment_name} in {project_name}"
        )
        steps.done()
        # Only this one deployment is regenerated; Application/AppProject are untouched.
        # The reprocessing names its own steps on the same task.
        # Don't wait for health: in waking the app can never become Healthy, because the
        # waker's readiness is inverted on purpose.
        await trigger_reprocessing(
            project_name,
            filename,
            deployment_name,
            argocd_resources_changed=False,
            task_progress_manager=progress,
            wait_for_healthy=False,
        )
        logger.info("sleep-mode: began waking %s/%s", project_name, deployment_name)
        return WakeResult(changed=True, state=sleep_state.STATE_WAKING)
    finally:
        await project_manager.close()


async def finish_wake(
    project_name: str, deployment_name: str, *, progress: PersistentTaskProgressManager | None = None
) -> WakeResult:
    """Wait for the app to come back, then move ``waking -> awake`` and prune the waker.

    This is the second half of a wake: in ``waking`` the ArgoCD application cannot become
    Healthy (the waker's readiness is inverted on purpose), so without this nothing would
    notice the app is back until the sweeper's next round. Waiting ends at the ``waking``
    deadline the wake itself stamped; past that the deployment is left alone and the sweeper
    reverts it.

    Idempotent against both the sweeper and a second wake: the state is re-read from git
    and anything that is no longer ``waking`` is a no-op with no commit.
    """
    from opi.core.config import settings
    from opi.manager.project_manager import ProjectManager
    from opi.services.catalog.sleep_mode import config as sleep_config
    from opi.services.catalog.sleep_mode import service
    from opi.services.catalog.sleep_mode import state as sleep_state
    from opi.services.project_store import ConflictError, get_project_store
    from opi.services.resource_tuning_service import trigger_reprocessing

    steps = _Steps(progress)
    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise DeploymentNotFoundError(f"Project '{project_name}' not found")
    # The cached data for the wait: read-only, and the wake that got us here wrote
    # through the cache. The mutation below re-reads from git.
    project_data = project.data
    filename = project.filename
    deployment = Project(project_data).find("deployments", name=deployment_name)
    if deployment is None:
        raise DeploymentNotFoundError(f"Deployment '{deployment_name}' not found in project '{project_name}'")

    config = sleep_config.load(project_data, deployment.get("cluster", ""))
    if config is None:
        return WakeResult(changed=False, state=DISABLED)

    current = sleep_state.read(project_data, deployment_name)
    if current.state != sleep_state.STATE_WAKING:
        steps.note(progress_steps.sleep_no_change(current.state))
        return WakeResult(changed=False, state=current.state)

    # ``begin_wake`` always stamps this deadline; the fallback only keeps the loop
    # bounded if it is missing or unreadable.
    deadline = sleep_state.parse_expiry(current.expires_at) or (
        datetime.now(UTC) + timedelta(minutes=settings.SLEEP_MODE_WAKING_TIMEOUT_MINUTES)
    )

    steps.begin(progress_steps.WAIT_FOR_APP)
    while not await app_is_ready(project_data, deployment, config):
        if datetime.now(UTC) >= deadline:
            message = (
                f"De applicatie kwam niet binnen {settings.SLEEP_MODE_WAKING_TIMEOUT_MINUTES} minuten terug; "
                "de slaapstand-sweeper zet de deployment terug op wakker"
            )
            steps.failed(message)
            logger.warning(
                "sleep-mode: %s/%s did not come back before its waking deadline", project_name, deployment_name
            )
            raise WakeTimeoutError(message)
        await asyncio.sleep(WAKE_POLL_SECONDS)
    steps.done()

    project_manager = ProjectManager(project_file_relative_path=f"projects/{filename}")
    try:
        fresh = await project_manager.get_contents()
        state_now = sleep_state.read(fresh, deployment_name).state
        if state_now != sleep_state.STATE_WAKING or not service.to_awake(
            fresh, deployment_name, datetime.now(UTC), config.sleep_after_wake_delta
        ):
            # The sweeper or a second wake finished it first; nothing left to write.
            steps.note(progress_steps.sleep_no_change(state_now))
            return WakeResult(changed=False, state=state_now)

        steps.begin(progress_steps.WAKE_STATE_FINISH)
        try:
            await project_manager.save_and_commit_project(
                fresh, f"sleep-mode: finish wake {deployment_name} in {project_name}"
            )
        except ConflictError:
            # Not retried: the sweeper finishes this on its next round.
            logger.info(
                "sleep-mode: finishing the wake of %s/%s hit a write conflict, the sweeper takes it",
                project_name,
                deployment_name,
            )
            steps.failed(progress_steps.PROJECT_FILE_CHANGED_CONCURRENTLY)
            raise
        steps.done()
        # The waker is gone now, so this application can become Healthy; that wait is
        # the confirmation the app really is serving again.
        await trigger_reprocessing(
            project_name,
            filename,
            deployment_name,
            argocd_resources_changed=False,
            task_progress_manager=progress,
        )
        logger.info("sleep-mode: finished waking %s/%s, waker pruned", project_name, deployment_name)
        return WakeResult(changed=True, state=sleep_state.STATE_AWAKE)
    finally:
        await project_manager.close()


async def sleep(
    project_name: str, deployment_name: str, *, progress: PersistentTaskProgressManager | None = None
) -> WakeResult:
    """Manually move a matching, awake deployment to ``sleeping`` and reprocess it.

    The counterpart of ``wake``: the same load -> transition -> commit -> reprocess
    sequence, but ``awake -> sleeping`` (with a wake token when a waker will exist,
    exactly like the sweeper's automatic SLEEP). Idempotent: only ``awake`` applies;
    already sleeping/waking, or a non-matching deployment, is a no-op with no commit.
    This is session-authenticated (admin/owner), so there is no wake token to verify.

    ``progress`` is the task progress manager when a user is watching this run; it names
    the steps as they happen. The sweeper passes nothing and nothing is reported.
    """
    from opi.manager.project_manager import ProjectManager
    from opi.services.catalog.sleep_mode import config as sleep_config
    from opi.services.catalog.sleep_mode import manifests, service
    from opi.services.catalog.sleep_mode import state as sleep_state
    from opi.services.catalog.sleep_mode import token as token_mod
    from opi.services.project_file_handler import ProjectFileHandler
    from opi.services.project_store import get_project_store
    from opi.services.resource_tuning_service import trigger_reprocessing

    steps = _Steps(progress)
    project = get_project_store().get(project_name)
    if not project:
        raise DeploymentNotFoundError(f"Project '{project_name}' not found")
    filename = project.filename

    project_manager = ProjectManager(project_file_relative_path=f"projects/{filename}")
    try:
        steps.begin(progress_steps.PROJECT_DATA_FETCH)
        project_data = await project_manager.get_contents()
        deployment = Project(project_data).find("deployments", name=deployment_name)
        if deployment is None:
            steps.failed(progress_steps.deployment_not_in_project(deployment_name))
            raise DeploymentNotFoundError(f"Deployment '{deployment_name}' not found in project '{project_name}'")

        cluster = deployment.get("cluster", "")
        config = sleep_config.load(project_data, cluster)
        # Same as in ``wake``: enabled is the gate, ``match`` is the sweeper's scope.
        if config is None:
            steps.note(progress_steps.SLEEP_OUT_OF_SCOPE)
            # Sleep-mode does not apply at all here, so the state is ``disabled``.
            return WakeResult(changed=False, state=DISABLED)

        # Only set a wake token when a waker will actually be generated, mirroring the
        # sweeper's SLEEP branch, so the deployment can be woken from its own page later.
        encrypted_token = None
        if config.waker:
            component = manifests.select_waker_component(
                project_data, deployment, config.waker_component, ProjectFileHandler()
            )
            if component is not None:
                encrypted_token = token_mod.reuse_or_mint(project_data, deployment_name)

        if not service.to_sleeping(project_data, deployment_name, encrypted_token):
            new = sleep_state.read(project_data, deployment_name)
            steps.note(progress_steps.sleep_no_change(new.state))
            return WakeResult(changed=False, state=new.state)

        steps.begin(progress_steps.SLEEP_STATE_COMMIT)
        await project_manager.save_and_commit_project(
            project_data, f"sleep-mode: sleep {deployment_name} in {project_name}"
        )
        steps.done()
        # Only this one deployment is regenerated; Application/AppProject are untouched.
        # The reprocessing names its own steps on the same task.
        await trigger_reprocessing(
            project_name,
            filename,
            deployment_name,
            argocd_resources_changed=False,
            task_progress_manager=progress,
        )
        logger.info("sleep-mode: manually put %s/%s to sleep", project_name, deployment_name)
        return WakeResult(changed=True, state=sleep_state.STATE_SLEEPING)
    finally:
        await project_manager.close()


async def status(project_name: str, deployment_name: str, *, presented_token: str | None = None) -> dict:
    """Read-only status: what the waker polls, and the deployment's real sleep state.

    Two fields, because one word cannot mean two things. ``state`` is the waker's poll
    contract and nothing else: ``starting`` until the app behind the waker has a ready pod,
    then ``ready``, which tells the waker to step out of the EndpointSlice. That field is
    frozen -- the waker image is pulled from a registry and may be older than this code.

    ``sleep_state`` is the answer to the question a client actually asks: is this deployment
    awake, sleeping, waking, or is sleep-mode not configured for it at all (``disabled``).
    No pod is queried for that last case: there is nothing to be ready.

    Reads the cached project data (this is hot, polled every few seconds) and only hits
    kubectl when there is a waker component to ask about.
    """
    from opi.services.catalog.sleep_mode import config as sleep_config
    from opi.services.catalog.sleep_mode import manifests
    from opi.services.catalog.sleep_mode import state as sleep_state
    from opi.services.catalog.sleep_mode.api_models import DISABLED
    from opi.services.project_file_handler import ProjectFileHandler
    from opi.services.project_store import get_project_store

    project = get_project_store().get(project_name)
    if not project or not project.data:
        raise DeploymentNotFoundError(f"Project '{project_name}' not found")
    project_data = project.data
    deployment = Project(project_data).find("deployments", name=deployment_name)
    if deployment is None:
        raise DeploymentNotFoundError(f"Deployment '{deployment_name}' not found in project '{project_name}'")

    if presented_token is not None:
        await _verify_token(project_data, deployment_name, presented_token)

    cluster = deployment.get("cluster", "")
    config = sleep_config.load(project_data, cluster)
    # ``match`` must NOT gate this. The waker page of a deployment slept by hand outside
    # the scope polls exactly here; answering ``disabled`` would leave it waiting forever
    # in front of a deployment that really is asleep.
    if config is None:
        # Sleep-mode does not apply here, so there is no sleep state and no pod worth
        # asking about. The waker field stays 'starting': its contract is untouched, and
        # no waker is polling this anyway.
        return {"state": "starting", "sleep_state": DISABLED}

    current = sleep_state.read(project_data, deployment_name).state
    component = manifests.select_waker_component(project_data, deployment, config.waker_component, ProjectFileHandler())
    if component is None:
        # Sleep-mode applies but no waker component is known; report starting so a waker
        # that is polling keeps its page.
        return {"state": "starting", "sleep_state": current}

    ready = await app_is_ready(project_data, deployment, config)
    return {"state": "ready" if ready else "starting", "sleep_state": current}
