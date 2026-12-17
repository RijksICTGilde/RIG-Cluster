"""Every task type a client can poll says what its result looks like.

``rollout_project`` is the task every entrance that writes inside the request answers with
(RC-530), and until RC-607 its shape was in no model at all: a client had to guess that the
result carries ``processing.component_failures``. The baseline below holds the remaining
gaps so no new one can appear beside them.
"""

from __future__ import annotations

from opi.api.task_models import TASK_RESULT_MODELS, RolloutProjectResult
from opi.services.tasks.async_task_service import TaskType

#: Task types that still answer with an untyped result. Shrink-only: add a result model
#: instead of a name here.
WITHOUT_A_RESULT_MODEL: frozenset[TaskType] = frozenset(
    {
        TaskType.DELETE_PROJECT,
        # The model exists (``DeleteComponentResult``) but is not registered here.
        TaskType.DELETE_COMPONENT,
        TaskType.DELETE_ATTACHMENT,
        TaskType.CONFIGURE_ATTACHMENT,
        TaskType.SLEEP_DEPLOYMENT,
        TaskType.WAKE_DEPLOYMENT,
        TaskType.BACKUP,
        TaskType.RESTORE,
    }
)


def test_no_new_task_type_answers_with_an_untyped_result() -> None:
    missing = {task_type for task_type in TaskType if task_type not in TASK_RESULT_MODELS}
    assert missing == WITHOUT_A_RESULT_MODEL, (
        "a task type without a result model is one a client has to guess the shape of; "
        f"unexpectedly missing: {sorted(t.value for t in missing - WITHOUT_A_RESULT_MODEL)}, "
        f"fixed and to be removed from the baseline: {sorted(t.value for t in WITHOUT_A_RESULT_MODEL - missing)}"
    )


def test_the_rollout_task_reports_the_per_component_failures() -> None:
    """The one field a client polls a write for: what did not come up healthily."""
    assert TASK_RESULT_MODELS[TaskType.ROLLOUT_PROJECT] is RolloutProjectResult

    result = RolloutProjectResult.model_validate(
        {
            "status": "success",
            "project_name": "demo",
            "processing": {
                "status": "completed",
                "component_failures": [
                    {"component": "web", "deployment": "prod", "failure_type": "image_pull", "message": "not found"}
                ],
            },
        }
    )
    assert result.processing is not None
    assert result.processing.component_failures is not None
    assert result.processing.component_failures[0].failure_type == "image_pull"
