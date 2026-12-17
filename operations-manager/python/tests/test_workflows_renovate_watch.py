"""renovate.yml reports when Renovate stops or its token is about to expire.

The pre-step checks the token's expiry and the last step opens an issue on any failed run, so
a silent stop becomes visible on the repository instead of only in a log.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "renovate.yml"


def _job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["renovate"]


def _step_running_script(*, failure: bool) -> dict:
    for step in _job()["steps"]:
        run = str(step.get("run", ""))
        if "renovate_watch.py" in run and ("--failure" in run) == failure:
            return step
    raise AssertionError(f"no {'failure' if failure else 'expiry'} step runs renovate_watch.py")


def test_the_job_may_write_issues() -> None:
    permissions = _job().get("permissions") or {}
    assert permissions.get("issues") == "write", "the renovate job cannot open or comment on an issue"


def test_the_last_step_opens_an_issue_on_failure() -> None:
    last = _job()["steps"][-1]
    assert "failure()" in str(last.get("if", "")), "the last step does not run on if: failure()"
    assert "renovate_watch.py" in str(last.get("run", "")), "the failure step does not run the watch script"


def test_the_expiry_check_runs_before_renovate() -> None:
    steps = _job()["steps"]
    runs = [str(step.get("run", "")) for step in steps]
    renovate = next(i for i, step in enumerate(steps) if "renovatebot/github-action" in str(step.get("uses", "")))
    check = next(i for i, run in enumerate(runs) if "renovate_watch.py" in run and "--failure" not in run)
    assert check < renovate, "the expiry check does not run before the Renovate action"


def test_the_expiry_check_reads_the_pat_and_can_open_an_issue() -> None:
    env = _step_running_script(failure=False).get("env") or {}
    assert env.get("RENOVATE_TOKEN") == "${{ secrets.RENOVATE_TOKEN }}", (
        "the expiry check does not receive the Renovate PAT"
    )
    assert env.get("GH_TOKEN") == "${{ github.token }}", "the expiry check cannot open an issue without a gh token"


def test_the_failure_step_can_open_an_issue() -> None:
    env = _step_running_script(failure=True).get("env") or {}
    assert env.get("GH_TOKEN") == "${{ github.token }}", "the failure step cannot open an issue without a gh token"
