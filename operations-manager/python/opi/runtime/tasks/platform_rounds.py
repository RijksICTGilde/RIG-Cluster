"""Rounds for a task that broke on a platform outage, with pauses in between.

The rollout (RC-585) and both deletes (RC-608) share it: a round that failed because the
cluster or the git server was unreachable is tried again, so an outage of minutes does not
end the task. Repeating is safe for all three, because they read the committed state again
and their steps are idempotent.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from opi.core.connect_retry import backoff_delays
from opi.services.tasks.progress_steps import waiting_for_cluster
from opi.services.tasks.task_errors import PLATFORM_FAILURES
from opi.services.tasks.task_supersede import raise_if_superseded

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from opi.runtime.tasks.persistent_task_progress import PersistentTaskProgressManager

logger = logging.getLogger(__name__)

#: Rounds a platform outage gets, and the pauses in between: 30, 60, 120, 120 seconds, so
#: the pauses add up to five and a half minutes. The first pause is at least one run of the
#: kubectl connection probe (``_CONNECTION_PROBE_SECONDS``).
MAX_ATTEMPTS = 5
FIRST_PAUSE_SECONDS = 30.0
PAUSE_CAP_SECONDS = 120.0

#: No new attempt once the task has been going this long. A round itself can take a connector
#: timeout (``GIT_CLONE_TIMEOUT_SECONDS`` is 300 s), so the attempts alone could outlast
#: ``TASK_WORKER_MAX_DURATION`` and have the worker kill the task mid-round.
RETRY_WINDOW_SECONDS = 900.0


def platform_outage(error: BaseException | None) -> BaseException | None:
    """``error`` itself when it is a :data:`PLATFORM_FAILURES`, else the cause that is one.

    The cause as well, because a manager can hand an outage on wrapped in an error of its
    own. An error that is not an exception at all (a stub in a test) counts as no outage.
    """
    if isinstance(error, PLATFORM_FAILURES):
        return error
    cause = error.__cause__ if isinstance(error, BaseException) else None
    return cause if isinstance(cause, PLATFORM_FAILURES) else None


async def round_catching_outage(
    work: Callable[[], Awaitable[dict]], broke_on: Callable[[], BaseException | None]
) -> tuple[dict, BaseException | None]:
    """One round of ``work``; a platform outage comes back as the second value.

    The result is then empty, because the caller raises the outage instead of answering it.
    ``broke_on`` names the exception the work RECORDED instead of raising, for a step that
    reports a failure as a result (the removal under ``force`` does, and then its own error
    says only "not fully deleted").

    Every other failure is raised untouched: an image that does not exist does not start
    existing on a second attempt.
    """
    try:
        return await work(), None
    except Exception as error:
        if platform_outage(error) is None and platform_outage(broke_on()) is None:
            raise
        return {}, error


async def rounds_until_the_platform_answers[T](
    one_round: Callable[[], Awaitable[tuple[T, BaseException | None]]],
    progress: PersistentTaskProgressManager,
    what: str,
    window_seconds: float = RETRY_WINDOW_SECONDS,
) -> tuple[T, BaseException | None]:
    """The first round that did not fail on a platform outage, or the last one with its outage.

    Stops trying after :data:`MAX_ATTEMPTS` rounds or once ``window_seconds`` has gone,
    whichever comes first. ``what`` names the work in the log and in the hand-over message.
    """
    pauses = backoff_delays(FIRST_PAUSE_SECONDS, PAUSE_CAP_SECONDS)
    give_up_after = time.monotonic() + window_seconds
    attempt = 0
    while True:
        attempt += 1
        result, outage = await one_round()
        if outage is None:
            return result, None
        pause = next(pauses)
        if attempt >= MAX_ATTEMPTS or time.monotonic() + pause > give_up_after:
            return result, outage
        logger.warning(
            "%s failed on %s, attempt %d of %d in %.0fs",
            what,
            type(platform_outage(outage) or outage).__name__,
            attempt + 1,
            MAX_ATTEMPTS,
            pause,
        )
        await _pause_before_retry(progress, pause, attempt + 1, what)


async def _pause_before_retry(progress: PersistentTaskProgressManager, pause: float, attempt: int, what: str) -> None:
    """Wait out a platform outage, as a step in the progress panel.

    Gives way first: a newer task that covers this scope will redo the round anyway.
    """
    await raise_if_superseded(f"waiting out a platform outage before {what} again")
    step = progress.add_task(waiting_for_cluster(attempt, MAX_ATTEMPTS))
    await asyncio.sleep(pause)
    progress.complete_task(step)


def steps_failed_since(progress: PersistentTaskProgressManager, failed_before: set[str]) -> list[str]:
    """The names of the steps that failed during this round.

    ``failed_before`` are the step ids that had already failed when the round began: an
    earlier round that broke on an outage leaves its failed steps behind, and those say
    nothing about the round that then succeeded.
    """
    return [name for step_id, name in progress.failed_steps.items() if step_id not in failed_before]
