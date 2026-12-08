"""Ensure every workflow job that builds vendored pyrage has ``actions-rust-lang/setup-rust-toolchain``.

The step went missing twice by hand; this guards the invariant structurally."""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"

RUST_TOOLCHAIN = "actions-rust-lang/setup-rust-toolchain"


def _jobs() -> list[tuple[str, str, dict]]:
    paths = sorted(p for p in WORKFLOW_DIR.iterdir() if p.suffix in {".yml", ".yaml"})
    assert paths, "no workflows found under .github/workflows"
    return [(path.name, name, job) for path in paths for name, job in yaml.safe_load(path.read_text())["jobs"].items()]


def _runs_uv(job: dict) -> bool:
    return any("uv sync" in step.get("run", "") or "uv run" in step.get("run", "") for step in job.get("steps", []))


ALL_JOBS = _jobs()
UV_JOBS = [(workflow, name, job) for workflow, name, job in ALL_JOBS if _runs_uv(job)]
IDS = [f"{workflow}:{name}" for workflow, name, _ in UV_JOBS]


def test_some_jobs_run_uv() -> None:
    """Without this stop, the parametrize below is empty and the check measures nothing."""
    assert UV_JOBS, "no workflow job runs uv sync or uv run, so this is a dead check"


@pytest.mark.parametrize(("workflow", "name", "job"), UV_JOBS, ids=IDS)
def test_every_uv_job_sets_up_the_rust_toolchain_first(workflow: str, name: str, job: dict) -> None:
    steps = job.get("steps", [])
    rust_index = next((i for i, step in enumerate(steps) if RUST_TOOLCHAIN in str(step.get("uses", ""))), None)
    assert rust_index is not None, f"{workflow}:{name} runs uv sync/run but has no own {RUST_TOOLCHAIN} step"

    uv_index = next(
        i for i, step in enumerate(steps) if "uv sync" in step.get("run", "") or "uv run" in step.get("run", "")
    )
    assert rust_index < uv_index, (
        f"{workflow}:{name} sets up the rust toolchain only after its first uv step (step {rust_index} vs {uv_index})"
    )
