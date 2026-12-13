"""RC-576 and RC-577 on the sandbox: three projects racing over the same preview deployment.

The incident this measures: five ZAD projects dropped the same PR preview within seconds of
each other, the parent resolved HEAD from a cache that predated most of those commits, and
the force route swept resources of Applications whose cascade had never begun. Auto-sync put
them back and the finalizer then came off, so what was put back stayed as an orphan.

Three projects is the smallest shape that has the concurrency: the commits race in the argo
repo, which a single project can never do. The same shape measures the storm of CREATING
(RC-577): three ``pr-1`` deployments in one window, after which no refresh of
`user-applications` may have missed its own commit.

The storm at the bottom (RC-579) is about the GitOps repos themselves: several PROJECTS
deleted in one window, where every write goes to the same deployments and argo repo.
"""

from __future__ import annotations

import contextlib
import datetime
import logging
import os
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import httpx
import pytest
from tests.e2e.conftest import FORGEJO_PASSWORD, FORGEJO_URL, FORGEJO_USER, FORGEJO_VERIFY_SSL
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, create_project_with_services

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]

_USER_EMAIL = os.environ.get("E2E_SANDBOX_USER", "admin@sandbox.rijksapp.dev")
_API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

#: The preview deployment every one of the three projects gets and then drops.
PREVIEW = "pr-1"

#: The kinds a preview deployment leaves in its namespace, as kubectl type names. Not the
#: full discovery: this is an assertion over what the generator writes, and a kind the
#: cluster does not serve answers empty rather than failing the measurement.
PREVIEW_KINDS = ("deployments", "services", "secrets", "configmaps", "ingresses", "serviceaccounts")

#: The OPI counter for a round in which `user-applications` had not compared our commit yet.
#: It counts a cached HEAD as well as a refresh flag absorbed by a running reconcile, so it
#: is read as information here and never asserted on.
LOST_METRIC = "opi_argocd_umbrella_refresh_lost_total"

#: A refresh of the parent that is NOT hard: after a commit of our own that is the defect.
NORMAL_REFRESH_LINE = "Triggering normal refresh for application: user-applications"

#: What `_keep_umbrella_refreshed` logs when it gives up: the parent never compared our commit.
UMBRELLA_GAVE_UP_LINE = "refreshes nog op revisie"

#: What `_await_cascade_start` logs when the parent never picked the deletion up.
CASCADE_GAVE_UP_LINE = "still has no deletionTimestamp"

OPI_NAMESPACE = "rig-system"
OPI_DEPLOYMENT = "operations-manager"


def _opi_pod() -> str:
    pods = cluster.running_pod_names(OPI_NAMESPACE, OPI_DEPLOYMENT)
    assert pods, f"no running pod with prefix '{OPI_DEPLOYMENT}' in {OPI_NAMESPACE}"
    return pods[0]


def _opi_port() -> int:
    """The port OPI itself serves on, read from its deployment instead of pinned here."""
    deployment = cluster.get_json_strict("get", "deployment", OPI_DEPLOYMENT, "-n", OPI_NAMESPACE)
    for container in deployment["spec"]["template"]["spec"]["containers"]:
        if container["name"] in (OPI_DEPLOYMENT, "app"):
            return int(container["ports"][0]["containerPort"])
    raise AssertionError(f"no container port on deployment/{OPI_DEPLOYMENT}")


def _umbrella_refresh_lost() -> float:
    """The counter from OPI's own /metrics, over a port-forward past the ingress.

    /metrics demands the scrape token Prometheus also sends, and it is in the cluster.
    """
    token = cluster.secret_values(OPI_NAMESPACE, "prometheus-metrics-auth")["token"]
    with cluster.port_forward(OPI_NAMESPACE, _opi_pod(), _opi_port(), ready_timeout=60.0) as base_url:
        url = f"{base_url}/metrics"
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})  # noqa: S310
        with urllib.request.urlopen(request, timeout=30.0) as response:  # noqa: S310  (fixed localhost)
            body = response.read().decode()
    found = re.search(rf"^{LOST_METRIC}\s+([0-9.e+]+)$", body, re.MULTILINE)
    return float(found.group(1)) if found else 0.0


def _opi_log_since(moment: str) -> str:
    """Everything OPI logged since ``moment`` (an RFC3339 timestamp)."""
    result = cluster._run(
        ["logs", f"deployment/{OPI_DEPLOYMENT}", "-n", OPI_NAMESPACE, f"--since-time={moment}", "--tail=-1"],
        timeout=120.0,
    )
    assert result.returncode == 0, f"reading the OPI log failed: {result.stderr}"
    return result.stdout


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(scope="module")
def create_storm() -> dict[str, object]:
    """What ``three_previews`` measured around the storm of creating, for the test below."""
    return {}


@pytest.fixture(scope="module")
def three_previews(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient, create_storm: dict[str, object]
) -> Generator[list[tuple[str, str]]]:
    """Three projects, each with a ``pr-1`` deployment cloned from its first one."""
    projects: list[tuple[str, str]] = []
    page = sandbox_context.new_page()
    try:
        for index in range(3):
            project = create_project_with_services(
                page,
                sandbox_url,
                forgejo,
                f"rc576-{index}",
                user_email=_USER_EMAIL,
                services=["publish-on-web"],
                create_timeout=600.0,
            )
            projects.append((project.name, project.api_key))
    finally:
        page.close()

    try:
        create_storm["lost_before"] = _umbrella_refresh_lost()
        create_storm["since"] = _now()
        # Started on all three before any of them is waited out, which is what makes the
        # previews land in one window the way a CI run does.
        tasks = [
            sandbox_api.start_task(
                sandbox_url,
                "POST",
                f"/api/v2/projects/{name}/:upsert-deployment",
                api_key,
                {
                    "deploymentName": PREVIEW,
                    "cloneFrom": "productie",
                    "components": [{"reference": "web", "image": RUNNABLE_IMAGE}],
                },
                verify_ssl=_API_VERIFY_SSL,
            )
            for name, api_key in projects
        ]
        for (name, api_key), task in zip(projects, tasks, strict=True):
            sandbox_api.wait_for_task(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=900)
            assert cluster.wait_for_project_apps_healthy(name, timeout=600.0), (
                f"the ArgoCD applications of '{name}' did not become Healthy, so a delete would "
                f"measure a half rollout instead of the race"
            )
        create_storm["lost_after"] = _umbrella_refresh_lost()
        create_storm["log"] = _opi_log_since(str(create_storm["since"]))
        yield projects
    finally:
        for name, api_key in projects:
            with contextlib.suppress(Exception):
                sandbox_api.delete_project_via_api(sandbox_url, name, api_key, verify_ssl=_API_VERIFY_SSL, timeout=600)


def test_three_simultaneous_preview_creates_see_their_own_commit(
    three_previews: list[tuple[str, str]], create_storm: dict[str, object]
) -> None:
    """The acceptance of RC-577: three ``pr-1`` deployments in one window, all three rolled out.

    That all three became Synced and Healthy the fixture already demanded. What is left is
    the cause: every refresh of `user-applications` in that window has to be hard, and the
    parent has to end up comparing our own commit instead of a cached HEAD.

    ``opi_argocd_umbrella_refresh_lost_total`` is read as information, not as an assertion: it
    counts BOTH a cached HEAD and a refresh flag that was absorbed by a reconcile already
    running, and the second one stays by design. What proves the fix is that no round was
    normal and that the loop converged.
    """
    log = str(create_storm["log"])
    logger.info(
        "%s during the create storm: %s -> %s",
        LOST_METRIC,
        create_storm["lost_before"],
        create_storm["lost_after"],
    )
    assert NORMAL_REFRESH_LINE not in log, "a refresh of user-applications after our own commit was not hard"
    assert UMBRELLA_GAVE_UP_LINE not in log, "user-applications never compared our own commit within its refresh budget"


def _delete_preview(sandbox_url: str, name: str, api_key: str) -> tuple[int, str]:
    """Fire the preview delete and answer (status, task id or body)."""
    with httpx.Client(verify=_API_VERIFY_SSL, timeout=60.0) as client:
        response = client.delete(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{name}/{PREVIEW}",
            headers={"X-API-Key": api_key},
        )
    if response.status_code != 202:
        return response.status_code, response.text
    location = response.headers.get("Location") or ""
    return 202, location.rsplit("/", 1)[-1] or response.json().get("task_id", "")


def _marked_resources(project_name: str, app_name: str) -> list[str]:
    """Every resource in the project's namespaces still marked as owned by ``app_name``.

    Both marks ArgoCD can set: the instance label on a label cluster, and the tracking-id
    annotation on an annotation cluster. A sandbox runs the label method, but reading only
    that one would find nothing on a cluster configured the other way.
    """
    found: list[str] = []
    for namespace in cluster._project_namespaces(project_name):
        for kind in PREVIEW_KINDS:
            found.extend(
                f"{namespace}/{kind}/{name}"
                for name in cluster.resource_names_by_label(kind, namespace, f"app.kubernetes.io/instance={app_name}")
            )
            for item in cluster.get_json(kind, namespace).get("items", []):
                annotations = (item.get("metadata") or {}).get("annotations") or {}
                tracking = annotations.get("argocd.argoproj.io/tracking-id", "")
                if tracking.split(":", 1)[0].rsplit("/", 1)[-1] == app_name:
                    found.append(f"{namespace}/{kind}/{item['metadata']['name']}")
    return sorted(set(found))


def test_three_simultaneous_preview_deletes_leave_no_orphans(
    sandbox_url: str, three_previews: list[tuple[str, str]]
) -> None:
    """The acceptance of RC-576: after three concurrent deletes nothing of ``pr-1`` stands.

    A delete that was NOT confirmed is a legitimate outcome of the fix (the parent had not
    picked the commit up yet, so the deployment stays in the project file and the DELETE can
    be asked again). Its Application then still stands with its resources, which is not an
    orphan. What may never happen is a resource whose Application is gone, or a delete that
    reports success while its Application stands.
    """
    since = _now()
    with ThreadPoolExecutor(max_workers=len(three_previews)) as pool:
        answers = list(pool.map(lambda entry: _delete_preview(sandbox_url, entry[0], entry[1]), three_previews))

    accepted = [
        (name, api_key, task)
        for (name, api_key), (status, task) in zip(three_previews, answers, strict=True)
        if status == 202
    ]
    assert len(accepted) == len(three_previews), f"not every delete was accepted: {answers}"

    outcomes = {
        name: sandbox_api.task_outcome(sandbox_url, task, api_key, verify_ssl=_API_VERIFY_SSL, timeout=1200)
        for name, api_key, task in accepted
    }
    logger.info("Preview delete outcomes: %s", outcomes)

    live_apps = set(cluster.resource_names("applications", "rig-system"))
    orphans = {
        name: _marked_resources(name, f"{name}-{PREVIEW}")
        for name, _ in three_previews
        if f"{name}-{PREVIEW}" not in live_apps
    }
    assert not any(orphans.values()), (
        f"resources of a deleted preview are still standing, which is the RC-576 damage: {orphans}"
    )

    # The parent has to pick the deletion up within the hard refreshes of
    # _await_cascade_start; beyond that the force route runs on an Application whose cascade
    # never began, which is the RC-576 damage.
    assert CASCADE_GAVE_UP_LINE not in _opi_log_since(since), (
        "the parent did not pick a deletion up within the hard refreshes of user-applications"
    )

    for name, (status, reason) in outcomes.items():
        assert status in ("completed", "superseded", "failed"), f"{name}: the delete task never ended ({reason})"
        if status == "completed":
            assert f"{name}-{PREVIEW}" not in live_apps, (
                f"{name}: the delete reported success but its Application stands"
            )
        if status == "failed":
            logger.info("Delete of %s/%s ended red without leaving orphans: %s", name, PREVIEW, reason)


# ---------------------------------------------------------------------------
# RC-579: a storm of project deletes on one GitOps repo
# ---------------------------------------------------------------------------

#: How many projects the storm below creates and then deletes at once. Thirteen replays the
#: incident of 13-11-2026, where seven of thirteen deletes ended on "Kon na 5 pogingen";
#: three is the smallest shape that still has the race, and keeps a normal run affordable.
STORM_PROJECTS = int(os.environ.get("E2E_STORM_PROJECTS", "3"))

#: The two repos every project write lands in, and the cluster directory it writes under.
DEPLOYMENTS_REPO = os.environ.get("FORGEJO_DEPLOYMENTS_REPO", "rig-admin/zad-deployments")
ARGO_REPO = os.environ.get("FORGEJO_ARGO_REPO", "rig-admin/zad-argo-user-applications")
STORM_CLUSTER = os.environ.get("E2E_CLUSTER", "sandboxed-local")

#: What GitRepo logs when a write was refused, and when it gave up after MAX_WRITE_ATTEMPTS.
PUSH_REJECTED_LINE = "afgewezen ("
WRITE_GAVE_UP_LINE = "pogingen niet naar"


def _repo_entries(repo: str, path: str) -> list[str]:
    """The names directly under ``path`` in a Forgejo repo; empty when the path is not there."""
    url = f"{FORGEJO_URL}/api/v1/repos/{repo}/contents/{path}?ref=main"
    with httpx.Client(verify=FORGEJO_VERIFY_SSL, timeout=30.0) as client:
        response = client.get(url, auth=(FORGEJO_USER, FORGEJO_PASSWORD))
    if response.status_code == 404:
        return []
    assert response.status_code == 200, f"reading '{path}' in {repo} failed: HTTP {response.status_code}"
    return [str(entry["name"]) for entry in response.json()]


def test_a_storm_of_project_deletes_loses_no_push(
    sandbox_context: BrowserContext, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """``STORM_PROJECTS`` projects deleted in one window: every write lands, nothing is left.

    The RC-579 acceptance. The deletes of different projects write to the same two GitOps
    repos, and before the write lock they overtook each other until the attempts ran out.
    """
    secret_key = os.environ.get("E2E_SECRET_KEY") or os.environ.get("ZAD_SECRET_KEY", "")
    admin = {"sub": "sandbox-e2e-user", "email": _USER_EMAIL, "name": "Sandbox E2E User"}
    names: list[str] = []
    page = sandbox_context.new_page()
    try:
        for index in range(STORM_PROJECTS):
            project = create_project_with_services(
                page,
                sandbox_url,
                forgejo,
                f"rc579-{index}",
                user_email=_USER_EMAIL,
                services=["publish-on-web"],
                create_timeout=600.0,
            )
            names.append(project.name)
    finally:
        page.close()

    since = _now()
    try:
        # Started on all of them before any is waited out: that is the storm.
        polls = [
            sandbox_api.start_verwijdering(
                sandbox_url, name, secret_key=secret_key, gebruiker=admin, verify_ssl=_API_VERIFY_SSL
            )
            for name in names
        ]
        outcomes = {
            name: sandbox_api.wacht_tot_de_taak_klaar_is(
                sandbox_url, poll, secret_key=secret_key, gebruiker=admin, verify_ssl=_API_VERIFY_SSL, timeout=1800
            )
            for name, poll in zip(names, polls, strict=True)
        }
        logger.info("Delete outcomes of the storm: %s", outcomes)

        log = _opi_log_since(since)
        assert WRITE_GAVE_UP_LINE not in log, "a write gave up after MAX_WRITE_ATTEMPTS during the storm"
        assert PUSH_REJECTED_LINE not in log, "a push was refused during the storm, so writes overtook each other"

        for name in names:
            assert forgejo.wait_for_project_gone(name, timeout=300.0), f"'{name}' is still in zad-projects"
        left_behind = {
            repo: sorted(
                entry for entry in _repo_entries(repo, STORM_CLUSTER) if entry.split("-infrastructure")[0] in names
            )
            for repo in (DEPLOYMENTS_REPO, ARGO_REPO)
        }
        assert not any(left_behind.values()), f"a deleted project still has a directory in git: {left_behind}"
    finally:
        for name in names:
            with contextlib.suppress(Exception):
                sandbox_api.delete_project_via_api(sandbox_url, name, "", verify_ssl=_API_VERIFY_SSL, timeout=600)
