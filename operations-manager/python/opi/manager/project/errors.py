"""What a change to a project file refuses, as exceptions the entrances translate.

``error_type`` is the string the API answer and the task result have always carried, so an
entrance maps a refusal onto its own answer without a table of its own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from opi.services.step_up import StepUpDemand

#: What a caller is told when someone else's write landed first and the two could not be
#: merged. The project file is unchanged, so retrying on the fresh state is the way out.
CONFLICT_MESSAGE = (
    "Dit project is ondertussen door iemand anders gewijzigd en de wijzigingen konden niet "
    "automatisch worden samengevoegd. Probeer het opnieuw."
)

#: What an error is when the caller did nothing wrong and we know no more than that.
INTERNAL_ERROR = "internal_error"


class ProjectChangeError(Exception):
    """A change to a project that cannot be made as asked.

    ``details`` carries what an answer needs beside the message, today the places that still
    use a component the caller asked to remove.
    """

    def __init__(self, message: str, error_type: str = INTERNAL_ERROR, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.details = details or {}


class StepUpRequiredError(ProjectChangeError):
    """The change touches production and the caller has no fresh second factor.

    ``demand`` says which action asks for the factor and on what; ``handeling`` is its
    "te"-infinitive for the step-up dialog. The message is the refusal text, already
    recorded in the audit.
    """

    def __init__(self, demand: StepUpDemand, refusal_text: str) -> None:
        super().__init__(refusal_text, "step_up_required")
        self.demand = demand

    @property
    def handeling(self) -> str:
        return self.demand.phrase


def error_from_result(result: dict[str, Any], fallback: str) -> ProjectChangeError:
    """The exception for a failed mutation-group result."""
    return ProjectChangeError(
        str(result.get("error") or fallback),
        str(result.get("error_type") or INTERNAL_ERROR),
        {key: value for key, value in result.items() if key not in ("success", "error", "error_type")},
    )


def result_from_error(error: ProjectChangeError) -> dict[str, Any]:
    """The mutation-group result for a refusal, for a caller that still reports in dicts."""
    return {"success": False, "error": str(error), "error_type": error.error_type, **error.details}
