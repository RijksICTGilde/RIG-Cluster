"""The `test` job combines coverage from the four shards and carries the name branch
protection requires. GitHub counts a skipped or cancelled `needs` job as passed for that
check, so without `if: always()` plus a guard step of its own, a cancelled or skipped
`test-shard` would come through as green here.
"""

import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

_EXPRESSION = "${{ needs.test-shard.result }}"


def _test_job() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["test"]


def _gate_step() -> dict:
    steps = _test_job()["steps"]
    hits = [step for step in steps if step.get("name") == "Check all shards passed"]
    assert hits, "no 'Check all shards passed' step left in the test job"
    return hits[0]


def test_the_test_job_still_runs_when_a_shard_is_skipped_or_cancelled() -> None:
    assert _test_job().get("if") == "always()", (
        "without if: always(), a skipped or cancelled test-shard counts as passed"
    )


def test_the_guard_step_runs_before_every_coverage_step() -> None:
    steps = _test_job()["steps"]
    names = [step.get("name") or step.get("uses") for step in steps]
    gate_index = names.index("Check all shards passed")
    coverage_steps = [i for i, name in enumerate(names) if name and "coverage" in name.lower()]
    assert coverage_steps, "no coverage step left in the test job"
    assert gate_index < min(coverage_steps), (
        "the guard step runs after a coverage step, so it would combine coverage from a failed shard"
    )


def test_guard_step_fails_for_every_result_other_than_success() -> None:
    script = _gate_step()["run"]
    assert _EXPRESSION in script, "the step no longer reads the result via needs.test-shard.result"

    for result, expected_exit_code in (
        ("success", 0),
        ("failure", 1),
        ("cancelled", 1),
        ("skipped", 1),
    ):
        rendered = script.replace(_EXPRESSION, result)
        assert "${{" not in rendered, "a GitHub expression was not substituted"
        process = subprocess.run(["bash", "-c", rendered], capture_output=True, text=True)
        assert process.returncode == expected_exit_code, (
            f"test-shard.result={result!r} gave exit code {process.returncode}, expected {expected_exit_code}"
        )
