"""The syncOptions on a generated Application must all be options ArgoCD knows (RC-226).

Two of them were not. ``Timeout=300`` does not exist as a sync option, so it reads as an
upper bound on the waiting that is not there, which is worse than no line at all. And
``Delete`` only takes ``false`` or ``confirm`` at application level, so ``Delete=true``
was silently ignored. ArgoCD accepts both without complaint: nothing but a test keeps
them out once they are gone.

This guard is about the *generated* Application, the one ``ArgoManager`` renders from
``manifests/argocd-application.yaml.jinja``. The handwritten platform Applications in
``bootstrap/`` have their own guard next to this one,
``test_argocd_handwritten_application_syncoptions.py`` (RC-228). They ask the same
question of two different sources, so one cannot stand in for the other.
"""

from unittest.mock import MagicMock

import yaml
from opi.generation.manifests import ManifestGenerator
from opi.manager.argo_manager import ArgoManager
from opi.services.argocd_resync import OPI_SOURCE_PLUGIN_NAME
from tests.argocd_sync_options import KNOWN_SYNC_OPTIONS


def _rendered_application() -> dict:
    project_manager = MagicMock()
    project_manager._manifest_generator = ManifestGenerator()
    manifest = ArgoManager(project_manager).generate_application_manifest(
        name="mpfm-w3h-pr-310",
        namespace="argocd",
        argo_project="mpfm-w3h",
        repo_url="https://forgejo.example/zad-deployments.git",
        target_revision="main",
        repo_path="odcn-production/mpfm-w3h/pr-310",
        destination_namespace="rig-prd-mpfm-w3h",
        project_label="mpfm-w3h",
    )
    return yaml.safe_load(manifest)


def _sync_options() -> list[str]:
    return _rendered_application()["spec"]["syncPolicy"]["syncOptions"]


def test_every_sync_option_is_one_argocd_knows() -> None:
    unknown = [option for option in _sync_options() if option.split("=", 1)[0] not in KNOWN_SYNC_OPTIONS]
    assert unknown == []


def test_timeout_is_gone() -> None:
    """It was never a sync option, so it never bounded anything."""
    assert not [option for option in _sync_options() if option.startswith("Timeout")]


def test_delete_true_is_gone() -> None:
    """``Delete`` takes false or confirm; true was ignored."""
    assert "Delete=true" not in _sync_options()


def test_the_options_that_do_work_are_untouched() -> None:
    """PruneLast stays, and RC-250 measured the reason RC-226 could not find. Without it, a
    PVC generation swap prunes the previous generation while the new pod is still starting:
    measured on the sandbox, that generation was ``Terminating`` fourteen seconds after the
    push and within forty seconds the PVC, its PV and the data on it were gone, while the new
    pod never left ``ErrImagePull`` and the Application read ``Synced``. ``strategy: Recreate``
    does not save that, it is what releases the last mount. See
    ``features/vastgelopen-sync-breekt-af.md``."""
    assert _sync_options() == [
        "CreateNamespace=false",
        "PrunePropagationPolicy=foreground",
        "PruneLast=true",
        "SkipDryRunOnMissingResource=true",
    ]


def test_the_cascade_finalizer_is_still_there() -> None:
    """The finalizer is what performs the cascade; without it a delete leaves the
    resources behind, which is exactly the damage RC-226 is about."""
    assert _rendered_application()["metadata"]["finalizers"] == ["resources-finalizer.argocd.argoproj.io"]


def test_the_marks_the_failed_sync_reconciler_recognises_are_there() -> None:
    """The reconciler only re-syncs Applications OPI renders, and it tells them apart by the
    project label and the source plugin. Renaming either here would make it skip everything."""
    application = _rendered_application()
    assert application["metadata"]["labels"]["project"] == "mpfm-w3h"
    assert application["spec"]["source"]["plugin"]["name"] == OPI_SOURCE_PLUGIN_NAME
