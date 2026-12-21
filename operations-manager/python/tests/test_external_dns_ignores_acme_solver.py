"""External-dns must skip the http01 solver ingresses of cert-manager.

Measured on production: a solver ingress carries no external-dns target, the app ingress
for the same host does, and external-dns with ``--policy=sync`` then cannot determine one
value and drops the record. Without DNS the challenge never completes, so the solver
ingress stays and the record stays gone.

The flag is the only thing that prevents this, and it fails silently when it is misspelled:
external-dns v0.21.0 throws the parse error of the selector away (``source/store.go:130``),
so a typo starts normally and filters nothing. Hence the exact string, in what kustomize
renders, not in the base file.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]

CONTROLLER = REPO_ROOT / "infrastructure/bootstrap/infrastructure/external-dns/controller"
OVERLAYS = sorted(p for p in (CONTROLLER / "overlays").iterdir() if (p / "kustomization.yaml").is_file())

DEPLOYMENT = "external-dns"

#: The label cert-manager puts on the solver ingress and the solver pod
#: (``SolverIdentificationLabelKey``). ``!=`` also admits objects without the label, so
#: every app ingress keeps being read.
SOLVER_LABEL = "acme.cert-manager.io/http01-solver"
LABEL_FILTER = f"--label-filter={SOLVER_LABEL}!=true"


def _args(path: Path) -> list[str]:
    """The container args as kustomize renders them, not as the base file writes them."""
    proc = subprocess.run(["kustomize", "build", str(path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    deployment = next(
        d
        for d in yaml.safe_load_all(proc.stdout)
        if d and d["kind"] == "Deployment" and d["metadata"]["name"] == DEPLOYMENT
    )
    containers = deployment["spec"]["template"]["spec"]["containers"]
    return next(c["args"] for c in containers if c["name"] == DEPLOYMENT)


def test_every_overlay_is_measured() -> None:
    """A new overlay joins the guard by itself, so this only guards the glob."""
    assert len(OVERLAYS) >= 2, f"geen overlays gevonden onder {CONTROLLER / 'overlays'}"


@pytest.mark.parametrize("overlay", OVERLAYS, ids=lambda p: p.name)
def test_overlay_renders_the_solver_label_filter(overlay: Path) -> None:
    if shutil.which("kustomize") is None:
        pytest.skip("kustomize ontbreekt")
    assert _args(overlay).count(LABEL_FILTER) == 1


def test_the_filter_excludes_the_solver_and_nothing_else() -> None:
    """An ``=`` instead of ``!=``, or another key, would filter away every app ingress."""
    key, _, value = LABEL_FILTER.removeprefix("--label-filter=").partition("!=")
    assert key == SOLVER_LABEL
    assert value == "true"
