from unittest.mock import patch

import pytest
from opi.services.catalog.image_registries.naming import registry_destination
from opi.services.event_interpreter import (
    EventSeverity,
    condense_render_error,
    interpret_argocd_errors,
    interpret_events,
)


class TestCondenseRenderError:
    """condense_render_error extracts the meaningful tail from ArgoCD's verbose messages.

    Both shapes are taken from real sandbox ComparisonError conditions.
    """

    def test_extracts_stderr_after_exit_status(self):
        # ArgoCD echoes the whole /bin/bash -c "<script>" command; the real error is the tail.
        raw = (
            "Failed to load target state: failed to generate manifest for source 1 of 1: rpc error: "
            'code = Unknown desc = error generating manifests: `/bin/bash -c "set -e ... 2000 chars of '
            "script ...\"` failed exit status 1: ERROR: Namespace 'rig-insp1-nmy' does not exist"
        )
        assert condense_render_error(raw) == "ERROR: Namespace 'rig-insp1-nmy' does not exist"

    def test_extracts_last_error_line_past_debug_noise(self):
        # Real sandbox duplicate-identity failure: the stderr after "exit status 1:" leads with
        # the CMP script's DEBUG lines; the real error is the last "Error:" line.
        raw = (
            '... rpc error: ... `/bin/bash -c "..."` failed exit status 1: '
            "Extracting SOPS age key from secret 'sops-age-key'\n"
            "DEBUG: Checking folder: '.'\nDEBUG: Kustomization has no helmCharts, skipping dependency build\n"
            "Error: accumulating resources: accumulation err='merging resources from 'web-service.yaml': "
            "may not add resource with an already registered id: Service.v1.[noGrp]/productie-web.rig-alls1-3bm'"
        )
        condensed = condense_render_error(raw)
        assert condensed.startswith("Error: accumulating resources")
        assert "already registered id" in condensed
        assert "DEBUG:" not in condensed
        assert "SOPS age key" not in condensed

    def test_falls_back_to_cached_generation_marker(self):
        raw = (
            "Failed to load target state: failed to generate manifest for source 1 of 1: rpc error: "
            "code = Unknown desc = Manifest generation error (cached): ./sandboxed-local/alls7-fa2/productie: "
            "app path does not exist"
        )
        assert condense_render_error(raw) == "./sandboxed-local/alls7-fa2/productie: app path does not exist"

    def test_short_message_passthrough(self):
        assert condense_render_error("some short error") == "some short error"
        assert condense_render_error("") == ""

    def test_caps_very_long_message_without_markers(self):
        raw = "x" * 2000
        out = condense_render_error(raw)
        assert out.endswith("...(truncated)")
        assert len(out) < len(raw)


class TestInterpretEvents:
    def test_translates_image_pull_error(self):
        events = [
            {
                "reason": "ErrImagePull",
                "message": "rpc error: image not found",
                "object": "myapp-abc123-xyz",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Container image kan niet worden opgehaald"
        assert result[0].severity == EventSeverity.ACTIONABLE
        assert result[0].suggestion != ""

    def test_registry_outage_is_not_presented_as_a_broken_image(self):
        # A mirror 5xx says nothing about the image, so telling the user to check the
        # name and tag sends them hunting for a problem that is not theirs. It is
        # informational: the pull retries by itself and there is nothing to fix.
        events = [
            {
                "reason": "ErrImagePull",
                "message": (
                    'Failed to pull image "rcr.rijksapps.nl/ghcr-rig/minbzk/app:pr-186-5d4e19a": reading manifest '
                    "pr-186-5d4e19a in rcr.rijksapps.nl/ghcr-rig/minbzk/app: "
                    "received unexpected HTTP status: 500 Internal Server Error"
                ),
                "object": "pr-186-magazijna-abc123-xyz",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Registry kon de container image niet leveren"
        assert result[0].severity == EventSeverity.INFORMATIONAL
        assert "registry zelf geen antwoord gaf" in result[0].suggestion
        assert "naam en tag kloppen" not in result[0].suggestion

    @pytest.mark.parametrize(
        "reden",
        ["manifest unknown", "received unexpected HTTP status: 500 Internal Server Error"],
        ids=["image-afwezig", "registry-gaf-geen-antwoord"],
    )
    def test_the_message_names_the_private_registry_the_consumer_typed(self, reden):
        """Het gemelde pad is het RCR-pad van de eigen proxy-organisatie. De eigen
        organisaties van een project staan alleen in de regellijst als het PROJECTBESTAND
        erbij zit, dus zonder dat bestand leest hij hier de kale URL terug, in precies
        de melding die over zijn image gaat. Beide takken van de melding, want elk
        geeft het projectbestand apart door."""
        project_data = {
            "name": "demo",
            "services": [
                {
                    "name": "image-registries",
                    "config": {
                        "registries": [
                            {
                                "name": "code-overheid",
                                "upstream": "code.overheid.nl/robbert.uittenbroek",
                                "username": "robbert.uittenbroek",
                                "password": "een-token",
                            }
                        ]
                    },
                }
            ],
        }
        destination = registry_destination("code.overheid.nl/robbert.uittenbroek", "rcr.rijksapps.nl", "rig", "demo")
        rcr = f"{destination}/zad-deployment-demo:0a611d9d"
        errors = [
            {
                "resource": "Event/demo-web-abc-xyz",
                "message": f'[ErrImagePull] Failed to pull image "{rcr}": {reden}',
            }
        ]
        with patch("opi.core.config.settings.CLUSTER_MANAGER", "odcn-production"):
            met = interpret_argocd_errors(errors, project_data=project_data)
            zonder = interpret_argocd_errors(errors)

        assert "code.overheid.nl/robbert.uittenbroek/zad-deployment-demo:0a611d9d" in met[0]["suggestion"]
        assert rcr not in met[0]["suggestion"]
        assert rcr in zonder[0]["suggestion"]

    def test_missing_image_keeps_the_actionable_suggestion(self):
        events = [
            {
                "reason": "ErrImagePull",
                "message": 'Failed to pull image "ghcr.io/minbzk/app:pr-9": manifest unknown',
                "object": "pr-9-app-abc123-xyz",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert result[0].title == "Container image kan niet worden opgehaald"
        assert result[0].severity == EventSeverity.ACTIONABLE
        assert "naam en tag kloppen" in result[0].suggestion

    def test_translates_replica_failure_with_no_recognizable_cause_in_the_message(self):
        """When the message carries no pattern the patterns recognize, the generic
        missing-replica translation applies: there is still something to tell the user."""
        events = [
            {
                "reason": "ReplicaFailure",
                "message": "admission webhook 'policy.example' denied the request",
                "object": "deploy-prod-api",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Een instantie ontbreekt"
        assert result[0].severity == EventSeverity.ACTIONABLE

    def test_exceeded_quota_names_the_tenant_quota(self):
        """RC-587: a missing replica (the synthetic ``ReplicaFailure`` reason, see
        ``UNPLACEABLE_REPLICA_REASON``) whose message carries a full tenant quota gets a
        suggestion naming the quota, not the generic missing-replica text."""
        events = [
            {
                "reason": "ReplicaFailure",
                "message": "FailedCreate: exceeded quota: rig-myproject, requested: requests.memory=512Mi",
                "object": "deploy-prod-api",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Quotum van de tenant is vol"
        assert "quotum" in result[0].suggestion.lower()

    def test_exceeded_quota_as_a_plain_failedcreate_event_keeps_its_own_translation(self):
        """A real ReplicaSet Event has reason FailedCreate, not the synthetic
        ReplicaFailure, and that reason table entry is unrelated to high availability:
        this locks that the new quota pattern does not reach it."""
        events = [
            {
                "reason": "FailedCreate",
                "message": "exceeded quota: rig-myproject, requested: requests.memory=512Mi",
                "object": "replicaset-prod-api-6c444",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Container kon niet worden aangemaakt"

    def test_translates_crash_loop_backoff(self):
        events = [
            {"reason": "BackOff", "message": "back-off 5m0s restarting failed container", "object": "pod-1", "time": ""}
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert "crasht" in result[0].title

    def test_translates_oom_killed(self):
        events = [{"reason": "OOMKilled", "message": "container killed", "object": "pod-1", "time": ""}]
        result = interpret_events(events)
        assert len(result) == 1
        assert "geheugen" in result[0].title.lower()

    def test_filters_noise_events(self):
        events = [
            {"reason": "Pulling", "message": "Pulling image foo", "object": "pod-1", "time": ""},
            {"reason": "Pulled", "message": "Successfully pulled", "object": "pod-1", "time": ""},
            {"reason": "Created", "message": "Created container", "object": "pod-1", "time": ""},
            {"reason": "Started", "message": "Started container", "object": "pod-1", "time": ""},
            {"reason": "Scheduled", "message": "Successfully assigned", "object": "pod-1", "time": ""},
        ]
        result = interpret_events(events)
        assert len(result) == 0

    def test_deduplicates_same_reason_same_base_pod(self):
        events = [
            {
                "reason": "BackOff",
                "message": "back-off restarting failed container",
                "object": "myapp-54887cbf98-m65r2",
                "time": "",
            },
            {
                "reason": "BackOff",
                "message": "back-off restarting failed container",
                "object": "myapp-54887cbf98-x9k1a",
                "time": "",
            },
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].count == 2

    def test_does_not_dedupe_different_reasons(self):
        events = [
            {"reason": "BackOff", "message": "back-off restarting", "object": "myapp-abc-xyz", "time": ""},
            {"reason": "ErrImagePull", "message": "image not found", "object": "myapp-abc-xyz", "time": ""},
        ]
        result = interpret_events(events)
        assert len(result) == 2

    def test_does_not_dedupe_different_base_names(self):
        events = [
            {"reason": "BackOff", "message": "back-off restarting", "object": "app-a-abc12345-xyz12", "time": ""},
            {"reason": "BackOff", "message": "back-off restarting", "object": "app-b-abc12345-xyz12", "time": ""},
        ]
        result = interpret_events(events)
        assert len(result) == 2

    def test_failed_scheduling_unbound_pvc_is_storage_wait_not_resource_shortage(self):
        events = [
            {
                "reason": "FailedScheduling",
                "message": (
                    "0/12 nodes are available: pod has unbound immediate PersistentVolumeClaims. "
                    "preemption: 0/12 nodes are available: 12 Preemption is not helpful for scheduling."
                ),
                "object": "pr-483-frontend-74d86df447-jgs9n",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Wacht op opslagvolume"
        assert result[0].severity == EventSeverity.INFORMATIONAL
        assert "onvoldoende" not in result[0].suggestion.lower()

    def test_failed_scheduling_without_pvc_keeps_generic_translation(self):
        events = [
            {
                "reason": "FailedScheduling",
                "message": "0/12 nodes are available: 12 Insufficient cpu.",
                "object": "myapp-abc123-xyz12",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Pod kan niet worden ingepland"

    def test_falls_back_to_message_pattern(self):
        events = [
            {
                "reason": "UnknownReason",
                "message": "container has runAsNonRoot and image will run as root",
                "object": "pod-1",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert "root" in result[0].title.lower()

    def test_unrecognized_event_is_shown_with_its_own_text(self):
        events = [{"reason": "SomeRandomReason", "message": "something random happened", "object": "pod-1", "time": ""}]
        result = interpret_events(events)
        assert len(result) == 1
        assert result[0].title == "Melding van Kubernetes: SomeRandomReason"
        assert result[0].description == "something random happened"
        assert result[0].severity == EventSeverity.INFORMATIONAL

    def test_unrecognized_event_without_a_message_is_still_dropped(self):
        """An unknown reason is shown with its own text, but there has to be text:
        nothing to show is nothing to add to the card."""
        events = [{"reason": "SomeRandomReason", "message": "", "object": "pod-1", "time": ""}]
        result = interpret_events(events)
        assert len(result) == 0

    def test_progress_deadline_exceeded(self):
        events = [
            {
                "reason": "ProgressDeadlineExceeded",
                "message": 'Deployment "x" exceeded its progress deadline',
                "object": "x",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert "te lang" in result[0].title

    def test_unhealthy_probe(self):
        events = [
            {
                "reason": "Unhealthy",
                "message": "Liveness probe failed: HTTP probe failed",
                "object": "pod-1",
                "time": "",
            }
        ]
        result = interpret_events(events)
        assert len(result) == 1
        assert "health-check" in result[0].title.lower()


class TestInterpretArgocdErrors:
    def test_passes_through_non_event_errors(self):
        errors = [{"resource": "Deployment/myapp", "message": "Some ArgoCD error"}]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert result[0]["resource"] == "Deployment/myapp"
        assert result[0]["message"] == "Some ArgoCD error"

    def test_translates_event_errors(self):
        errors = [
            {"resource": "Event/myapp-pod", "message": "[ErrImagePull] failed to pull image foo:latest"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert result[0]["resource"] == "myapp-pod"
        assert "image" in result[0]["message"].lower()
        assert "suggestion" in result[0]

    def test_filters_noise_events_from_mixed_list(self):
        errors = [
            {"resource": "Deployment/myapp", "message": "Deployment not healthy"},
            {"resource": "Event/pod-1", "message": "[Pulling] Pulling image foo"},
            {"resource": "Event/pod-1", "message": "[BackOff] back-off restarting failed container"},
        ]
        result = interpret_argocd_errors(errors)
        # Should keep ArgoCD error + interpreted BackOff, drop Pulling
        assert len(result) == 2
        assert result[0]["resource"] == "Deployment/myapp"
        assert "crasht" in result[1]["message"]

    def test_deduplicates_events_in_mixed_list(self):
        errors = [
            {"resource": "Event/myapp-abc12345-12345", "message": "[BackOff] back-off restarting"},
            {"resource": "Event/myapp-abc12345-67890", "message": "[BackOff] back-off restarting"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert result[0].get("count") == "2"

    def test_enriches_argocd_error_with_pattern(self):
        errors = [
            {"resource": "Pod/myapp-xyz", "message": "container has runAsNonRoot and image will run as root"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "root" in result[0]["message"].lower()
        assert result[0].get("suggestion")
        assert result[0].get("original_message")

    def test_argocd_error_unbound_pvc_wins_from_no_nodes_pattern(self):
        errors = [
            {
                "resource": "Pod/prod-frontend-74d86df447-jgs9n",
                "message": "0/12 nodes are available: pod has unbound immediate PersistentVolumeClaims.",
            }
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert result[0]["message"] == "Wacht op opslagvolume"
        assert result[0]["severity"] == "informational"

    def test_preserves_timestamps(self):
        errors = [
            {"resource": "Event/pod-1", "message": "[OOMKilled] container killed", "timestamp": "2025-01-01T12:00:00Z"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert result[0]["timestamp"] == "2025-01-01T12:00:00Z"

    def test_comparison_error_gets_readable_heading(self):
        raw = (
            "Failed to load target state: failed to generate manifests in 'x': exit status 1: "
            "may not add resource with an already registered id: PersistentVolumeClaim.v1.[noGrp]/web-data.ns"
        )
        errors = [{"resource": "ComparisonError", "message": raw}]
        result = interpret_argocd_errors(errors, deployment_name="prod", component_names=["web"])
        assert len(result) == 1
        # Friendly, slash-free heading (the deployment-name simplifier splits on "/").
        assert result[0]["resource"] == "Configuratiefout (kustomize CMP)"
        # The message is condensed to the meaningful tail (after "exit status 1:"); the full
        # message is kept under original_message.
        assert result[0]["message"] == (
            "may not add resource with an already registered id: PersistentVolumeClaim.v1.[noGrp]/web-data.ns"
        )
        assert result[0].get("original_message") == raw
        assert result[0].get("suggestion")
        assert result[0]["severity"] == "actionable"
        assert result[0].get("orphaned") is None

    def test_empty_list(self):
        assert interpret_argocd_errors([]) == []

    def test_event_without_reason_bracket_format(self):
        errors = [
            {"resource": "Event/pod-1", "message": "some message without brackets"},
        ]
        result = interpret_argocd_errors(errors)
        # No reason match, no pattern match -> passed through with its own text
        assert len(result) == 1
        assert result[0]["message"] == "Melding van Kubernetes"
        assert result[0]["original_message"] == "some message without brackets"

    def test_preserves_age_on_non_event_errors(self):
        errors = [
            {"resource": "Deployment/myapp", "message": "Something wrong", "age": "5 min geleden"},
        ]
        result = interpret_argocd_errors(errors)
        assert result[0].get("age") == "5 min geleden"


class TestSymptomSuppression:
    def test_suppresses_progress_deadline_when_crashloop_exists(self):
        """The exact scenario from the user report: Deployment deadline + Pod crashloop."""
        errors = [
            # ArgoCD health message on the Deployment
            {
                "resource": "Deployment/productie-typesense",
                "message": "Deployment duurt te lang",
                "suggestion": "some suggestion",
                "severity": "actionable",
            },
            # Interpreted K8s event on the Pod
            {
                "resource": "productie-typesense-54887cbf98-m65r2",
                "message": "Applicatie crasht herhaaldelijk",
                "suggestion": "Bekijk de logs",
                "severity": "actionable",
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "crasht" in result[0]["message"]

    def test_suppresses_progress_deadline_via_full_pipeline(self):
        """End-to-end: ArgoCD enriched error + K8s event both about same component."""
        errors = [
            # ArgoCD resource health says "exceeded its progress deadline"
            {
                "resource": "Deployment/productie-typesense",
                "message": 'Deployment "productie-typesense" exceeded its progress deadline',
            },
            # K8s event: back-off restarting
            {
                "resource": "Event/productie-typesense-54887cbf98-m65r2",
                "message": "[BackOff] back-off 5m0s restarting failed container=app pod=productie-typesense-54887cbf98-m65r2",
            },
        ]
        result = interpret_argocd_errors(errors)
        # Only the crash loop root cause should remain
        assert len(result) == 1
        assert "crasht" in result[0]["message"]

    def test_keeps_progress_deadline_when_no_root_cause(self):
        """Progress deadline without any root cause should still be shown."""
        errors = [
            {"resource": "Deployment/myapp", "message": "Deployment duurt te lang", "severity": "actionable"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1

    def test_keeps_errors_for_different_components(self):
        """Root cause on component A should not suppress symptoms on component B."""
        errors = [
            {"resource": "Deployment/app-b", "message": "Deployment duurt te lang", "severity": "actionable"},
            {
                "resource": "app-a-abc12345-xyz12",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 2

    def test_suppresses_health_check_when_crashloop_exists(self):
        errors = [
            {"resource": "myapp-54887cbf98-m65r2", "message": "Health-check gefaald", "severity": "actionable"},
            {
                "resource": "myapp-54887cbf98-x9k1a",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "crasht" in result[0]["message"]

    def test_suppresses_image_pull_derived_progress_deadline(self):
        errors = [
            {"resource": "Deployment/myapp", "message": "Deployment duurt te lang", "severity": "actionable"},
            {
                "resource": "myapp-54887cbf98-m65r2",
                "message": "Container image kan niet worden opgehaald",
                "severity": "actionable",
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "image" in result[0]["message"].lower()

    def test_argocd_raw_image_pull_enriched_and_suppresses_deadline(self):
        """Real scenario: ArgoCD resource tree reports raw ErrImagePull on Pod,
        plus progress deadline on Deployment. Should show only the image error."""
        errors = [
            {
                "resource": "Deployment/productie-typesense",
                "message": 'Deployment "productie-typesense" exceeded its progress deadline',
            },
            {
                "resource": "Pod/productie-typesense-5c75cf5664-wkrkf",
                "message": 'Back-off pulling image "typesense/typesense:26.066675": ErrImagePull: rpc error: not found',
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "image" in result[0]["message"].lower()
        assert result[0].get("suggestion")

    def test_dedupes_same_error_from_argocd_and_k8s_events(self):
        """Same pod reported by ArgoCD resource tree (Pod/x) and K8s event (x)."""
        errors = [
            # From ArgoCD resource tree
            {
                "resource": "Pod/productie-typesense-5c75cf5664-wkrkf",
                "message": 'Back-off pulling image "typesense/typesense:26.066675": ErrImagePull: not found',
            },
            # From K8s events (same pod, same issue)
            {
                "resource": "Event/productie-typesense-5c75cf5664-wkrkf",
                "message": "[ImagePullBackOff] Back-off pulling image",
                "timestamp": "2025-01-01T12:00:00Z",
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "image" in result[0]["message"].lower()


class TestFriendlyResourceNames:
    def test_strips_deployment_prefix_and_pod_hashes(self):
        errors = [
            {
                "resource": "Pod/productie-typesense-5c75cf5664-wkrkf",
                "message": 'Back-off pulling image "typesense/typesense:26.066675": ErrImagePull: not found',
            },
        ]
        result = interpret_argocd_errors(errors, deployment_name="productie")
        assert result[0]["resource"] == "typesense"

    def test_strips_deployment_prefix_from_deployment_resource(self):
        errors = [
            {"resource": "Deployment/productie-typesense", "message": "Some error"},
        ]
        result = interpret_argocd_errors(errors, deployment_name="productie")
        assert result[0]["resource"] == "typesense"

    def test_strips_deployment_prefix_from_k8s_events(self):
        errors = [
            {
                "resource": "Event/productie-echo-54887cbf98-m65r2",
                "message": "[BackOff] back-off restarting failed container",
            },
        ]
        result = interpret_argocd_errors(errors, deployment_name="productie")
        assert result[0]["resource"] == "echo"

    def test_no_deployment_name_preserves_full_resource(self):
        errors = [
            {"resource": "Deployment/productie-typesense", "message": "Some error"},
        ]
        result = interpret_argocd_errors(errors)
        assert result[0]["resource"] == "Deployment/productie-typesense"

    def test_full_scenario_shows_component_name(self):
        """Full realistic scenario: image pull error should show just 'typesense'."""
        errors = [
            {
                "resource": "Deployment/productie-typesense",
                "message": 'Deployment "productie-typesense" exceeded its progress deadline',
            },
            {
                "resource": "Pod/productie-typesense-5c75cf5664-wkrkf",
                "message": 'Back-off pulling image "typesense/typesense:26.066675": ErrImagePull: not found',
            },
        ]
        result = interpret_argocd_errors(errors, deployment_name="productie")
        assert len(result) == 1
        assert result[0]["resource"] == "typesense"
        assert "image" in result[0]["message"].lower()


class TestOrphanedComponentFlagging:
    """Errors for components no longer in the deployment are flagged, not hidden."""

    _CRASH = "[BackOff] back-off restarting failed container"

    def test_flags_resource_for_removed_component(self):
        errors = [{"resource": "Pod/productie-magazijna-5c75cf5664-wkrkf", "message": self._CRASH}]
        result = interpret_argocd_errors(errors, deployment_name="productie", component_names=["profiel"])
        assert len(result) == 1
        assert result[0].get("orphaned") == "true"
        assert result[0]["resource"] == "magazijna"

    def test_does_not_flag_current_component(self):
        errors = [{"resource": "Pod/productie-profiel-5c75cf5664-wkrkf", "message": self._CRASH}]
        result = interpret_argocd_errors(errors, deployment_name="productie", component_names=["profiel"])
        assert "orphaned" not in result[0]

    def test_app_level_resource_never_flagged(self):
        errors = [{"resource": "SyncOperation", "message": "one or more sync tasks failed"}]
        result = interpret_argocd_errors(errors, deployment_name="productie", component_names=["profiel"])
        assert "orphaned" not in result[0]

    def test_prefix_does_not_confuse_similar_names(self):
        # 'magazijn' is current; 'magazijna' was removed and must not match 'magazijn'.
        errors = [{"resource": "Pod/productie-magazijna-5c75cf5664-wkrkf", "message": self._CRASH}]
        result = interpret_argocd_errors(errors, deployment_name="productie", component_names=["magazijn"])
        assert result[0].get("orphaned") == "true"

    def test_no_component_names_does_not_flag(self):
        errors = [{"resource": "Pod/productie-magazijna-5c75cf5664-wkrkf", "message": self._CRASH}]
        result = interpret_argocd_errors(errors, deployment_name="productie")
        assert "orphaned" not in result[0]

    def test_empty_component_names_does_not_flag(self):
        errors = [{"resource": "Pod/productie-magazijna-5c75cf5664-wkrkf", "message": self._CRASH}]
        result = interpret_argocd_errors(errors, deployment_name="productie", component_names=[])
        assert "orphaned" not in result[0]


class TestProbeKillVersusCrash:
    """Een container die op een falende probe wordt gekild is geen crash (RC-105).

    Alle berichten hieronder zijn LETTERLIJK overgenomen van twee pods die naast elkaar
    op de sandbox hebben gedraaid: ``probefail`` (draait prima, liveness-probe op een
    dichte poort) en ``echtcrash`` (stopt met exit 1). Ze zijn niet verzonnen, want de
    hele bevinding hangt aan het feit dat de twee gevallen elkaars berichten delen:

      probefail  Running, ready=true, restartCount 4 -> uiteindelijk CrashLoopBackOff
                 [Unhealthy] Liveness probe failed: dial tcp 10.244.0.89:9999: connect: connection refused
                 [Killing]   Container app failed liveness probe, will be restarted
                 [BackOff]   Back-off restarting failed container app in pod probefail-...
      echtcrash  CrashLoopBackOff, restartCount 3
                 [BackOff]   Back-off restarting failed container app in pod echtcrash-...

    Het BackOff-bericht is dus IDENTIEK; lastState.terminated.reason is voor allebei
    "Error". Alleen het Unhealthy-event scheidt de twee.
    """

    _BACKOFF = "Back-off restarting failed container app in pod {pod}_rig-ma-axk(d2d52071)"
    _LIVENESS = "Liveness probe failed: dial tcp 10.244.0.89:9999: connect: connection refused"

    def _event(self, reason: str, message: str, pod: str) -> dict[str, str]:
        return {"reason": reason, "message": message, "object": pod, "time": ""}

    def test_liveness_probe_failure_is_not_reported_as_a_crash(self):
        result = interpret_events([self._event("Unhealthy", self._LIVENESS, "webapp-54887cbf98-m65r2")])
        assert len(result) == 1
        assert "crasht" not in result[0].title.lower()
        assert "health-check" in result[0].title.lower()

    def test_message_names_the_probe_port(self):
        result = interpret_events([self._event("Unhealthy", self._LIVENESS, "webapp-54887cbf98-m65r2")])
        assert "9999" in result[0].suggestion

    def test_message_names_the_probe_port_for_an_http_probe(self):
        message = 'Liveness probe failed: Get "http://10.244.0.89:8081/healthz": context deadline exceeded'
        result = interpret_events([self._event("Unhealthy", message, "webapp-54887cbf98-m65r2")])
        assert "8081" in result[0].suggestion

    def test_probe_failure_without_a_port_still_reports_the_probe(self):
        message = "Liveness probe failed: command timed out"
        result = interpret_events([self._event("Unhealthy", message, "webapp-54887cbf98-m65r2")])
        assert len(result) == 1
        assert "crasht" not in result[0].title.lower()

    def test_probe_kill_replaces_the_crash_message_for_the_same_pod(self):
        # De gemeten situatie: de kubelet meldt BackOff EN de probe-fout op dezelfde pod.
        pod = "webapp-54887cbf98-m65r2"
        errors = [
            {"resource": f"Event/{pod}", "message": f"[BackOff] {self._BACKOFF.format(pod=pod)}"},
            {"resource": f"Event/{pod}", "message": f"[Unhealthy] {self._LIVENESS}"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "crasht" not in result[0]["message"].lower()
        assert "9999" in result[0]["suggestion"]

    def test_probe_kill_replaces_the_argocd_tree_crash_message(self):
        # De crashmelding komt ook uit de ArgoCD-resourceboom, niet alleen uit de events.
        pod = "webapp-54887cbf98-m65r2"
        errors = [
            {"resource": f"Pod/{pod}", "message": self._BACKOFF.format(pod=pod)},
            {"resource": f"Event/{pod}", "message": f"[Unhealthy] {self._LIVENESS}"},
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "crasht" not in result[0]["message"].lower()

    def test_a_real_crash_is_still_reported_as_a_crash(self):
        # Het onderscheid moet beide kanten op werken: echtcrash heeft geen probe-event.
        pod = "echtcrash-559b765bc5-wc7xr"
        errors = [{"resource": f"Event/{pod}", "message": f"[BackOff] {self._BACKOFF.format(pod=pod)}"}]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "crasht" in result[0]["message"].lower()

    def test_a_failing_readiness_probe_does_not_excuse_a_crash(self):
        # Een readiness-probe kilt de container niet: bij een crashende app is hij het
        # GEVOLG, en dan blijft de crashmelding staan (en verdwijnt het symptoom).
        pod = "echtcrash-559b765bc5-wc7xr"
        errors = [
            {"resource": f"Event/{pod}", "message": f"[BackOff] {self._BACKOFF.format(pod=pod)}"},
            {
                "resource": f"Event/{pod}",
                "message": "[Unhealthy] Readiness probe failed: dial tcp 10.244.0.90:8080: connect: connection refused",
            },
        ]
        result = interpret_argocd_errors(errors)
        assert len(result) == 1
        assert "crasht" in result[0]["message"].lower()

    def test_probe_kill_on_one_component_leaves_another_components_crash_alone(self):
        errors = [
            {"resource": "Event/webapp-54887cbf98-m65r2", "message": f"[Unhealthy] {self._LIVENESS}"},
            {
                "resource": "Event/worker-6d9f7b4c88-2xqzt",
                "message": f"[BackOff] {self._BACKOFF.format(pod='worker-6d9f7b4c88-2xqzt')}",
            },
        ]
        result = interpret_argocd_errors(errors, deployment_name="productie", component_names=["webapp", "worker"])
        assert len(result) == 2
        crash = [e for e in result if "crasht" in e["message"].lower()]
        assert len(crash) == 1
        assert crash[0]["resource"] == "worker"


class TestCrashMessageWhenPreviousVersionKeepsServing:
    """De crashmelding bij een mislukte uitrol naast een applicatie die het gewoon doet.

    Dit is het geval van psd-law/pr-114 (productie, 21 augustus 2026): de pod uit
    ReplicaSet 849d475c4 bediende sinds 18 augustus verkeer, de pod uit 58cb9567c5 kwam
    negentien uur lang niet omhoog, en de kaart zei "Applicatie crasht herhaaldelijk" met
    "Bekijk de logs voor de oorzaak". Niet onwaar, wel misleidend: de gebruiker las dat
    zijn applicatie eruit lag terwijl hij bereikbaar was.
    """

    def test_crash_message_is_restated_when_a_pod_is_still_serving(self):
        errors = [
            {
                "resource": "Pod/pr-114-profielservice-58cb9567c5-9t87d",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            }
        ]

        result = interpret_argocd_errors(
            errors,
            deployment_name="pr-114",
            component_names=["profielservice"],
            serving_components={"profielservice"},
        )

        assert len(result) == 1
        assert result[0]["message"] == "Nieuwe versie start niet op"
        assert "vorige versie draait door" in result[0]["suggestion"]
        assert "bereikbaar" in result[0]["suggestion"]

    def test_crash_message_is_unchanged_without_a_serving_pod(self):
        """Draait er niets, dan LIGT de applicatie eruit en blijft de oude tekst staan."""
        errors = [
            {
                "resource": "Pod/pr-114-profielservice-58cb9567c5-9t87d",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            }
        ]

        result = interpret_argocd_errors(
            errors,
            deployment_name="pr-114",
            component_names=["profielservice"],
            serving_components=set(),
        )

        assert result[0]["message"] == "Applicatie crasht herhaaldelijk"

    def test_a_serving_pod_on_another_component_does_not_restate_this_one(self):
        errors = [
            {
                "resource": "Pod/pr-114-profielservice-58cb9567c5-9t87d",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            }
        ]

        result = interpret_argocd_errors(
            errors,
            deployment_name="pr-114",
            component_names=["profielservice", "frontend"],
            serving_components={"frontend"},
        )

        assert result[0]["message"] == "Applicatie crasht herhaaldelijk"

    def test_restating_does_not_break_the_symptom_suppression(self):
        """De crash blijft een OORZAAK, ook nadat hij anders is geformuleerd.

        De bijstelling gebeurt daarom pas nadat de onderdrukking haar besluiten heeft
        genomen: zou ze ervoor gebeuren, dan zag die stap geen crashtitel meer en bleef
        "Deployment duurt te lang" er als tweede melding naast staan.
        """
        errors = [
            {"resource": "Deployment/pr-114-profielservice", "message": "Deployment duurt te lang"},
            {
                "resource": "Pod/pr-114-profielservice-58cb9567c5-9t87d",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            },
        ]

        result = interpret_argocd_errors(
            errors,
            deployment_name="pr-114",
            component_names=["profielservice"],
            serving_components={"profielservice"},
        )

        assert len(result) == 1
        assert result[0]["message"] == "Nieuwe versie start niet op"

    def test_a_probe_kill_still_wins_over_the_restated_crash(self):
        """Een probe-kill weet WAAROM de container omging; die verdringt de crashmelding.

        Ook als er nog een pod bedient: dan is er niets meer om bij te stellen, want de
        crashmelding is er dan helemaal niet meer.
        """
        errors = [
            {
                "resource": "Pod/pr-114-profielservice-58cb9567c5-9t87d",
                "message": "Applicatie crasht herhaaldelijk",
                "severity": "actionable",
            },
            {
                "resource": "Pod/pr-114-profielservice-58cb9567c5-9t87d",
                "message": "Health-check faalt, de container wordt herstart",
                "severity": "actionable",
            },
        ]

        result = interpret_argocd_errors(
            errors,
            deployment_name="pr-114",
            component_names=["profielservice"],
            serving_components={"profielservice"},
        )

        assert [e["message"] for e in result] == ["Health-check faalt, de container wordt herstart"]


class TestTheContainerBehindTheMessage:
    """Which container of the pod a message is about, and whose container it is.

    The measure is ``etvs-jds/productie-mono`` on 15 December 2026: the WAF sidecar hung on
    its image while the application was fine, and later the application's own health check
    failed while the WAF was fine. Both times the card named neither container, and the
    advice sent the reader to an image they do not own.
    """

    POD = "productie-mono-849d475c4-4qp6p"
    #: A second replica of the same component, so a message can land on another pod.
    OTHER_POD = "productie-mono-849d475c4-9t87d"

    def _interpret(self, raw_events: list[dict[str, str]]) -> list[dict[str, str]]:
        errors = [
            {
                "resource": f"Event/{e['object']}",
                "message": f"[{e['reason']}] {e['message']}",
                **({"container": e["container"]} if e.get("container") else {}),
            }
            for e in raw_events
        ]
        return interpret_argocd_errors(errors, deployment_name="productie", component_names=["mono"])

    def test_two_containers_of_one_pod_are_two_messages(self):
        """Same reason, same pod, another container: one row each, not one row with (2x)."""
        result = self._interpret(
            [
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "app",
                    "message": "Startup probe failed: dial tcp 10.42.0.9:8000: connect: connection refused",
                },
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "web-application-firewall",
                    "message": "Readiness probe failed: dial tcp 10.42.0.9:8081: connect: connection refused",
                },
            ]
        )

        assert len(result) == 2
        assert {e["container"] for e in result} == {"app", "web-application-firewall"}
        joined = " ".join(e["suggestion"] for e in result)
        assert "container 'app' op poort 8000" in joined
        assert "sidecar 'web-application-firewall' op poort 8081" in joined

    def test_a_readiness_failure_on_a_sidecar_says_it_is_the_platforms(self):
        result = self._interpret(
            [
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "web-application-firewall",
                    "message": "Readiness probe failed: dial tcp 10.42.0.9:8081: connect: connection refused",
                }
            ]
        )

        assert len(result) == 1
        suggestion = result[0]["suggestion"]
        assert "sidecar 'web-application-firewall'" in suggestion
        assert "komt van het platform" in suggestion
        assert "Controleer of de applicatie" not in suggestion
        assert result[0]["severity"] == EventSeverity.INFORMATIONAL.value

    def test_a_readiness_failure_on_the_application_names_container_and_port(self):
        result = self._interpret(
            [
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "app",
                    "message": 'Readiness probe failed: Get "http://10.42.0.9:8000/ready": context deadline exceeded',
                }
            ]
        )

        assert "container 'app' op poort 8000" in result[0]["suggestion"]
        assert "komt van het platform" not in result[0]["suggestion"]

    def test_a_pull_failure_on_a_sidecar_does_not_send_the_user_to_their_own_image(self):
        result = self._interpret(
            [
                {
                    "reason": "Failed",
                    "object": self.POD,
                    "container": "web-application-firewall",
                    "message": (
                        "Failed to pull image "
                        '"ghcr.io/minbzk/base-images/web-application-firewall:2026.12.01": '
                        "manifest unknown: manifest unknown"
                    ),
                }
            ]
        )

        assert len(result) == 1
        suggestion = result[0]["suggestion"]
        assert "sidecar 'web-application-firewall'" in suggestion
        assert "komt van het platform" in suggestion
        assert "docker pull" not in suggestion
        assert result[0]["severity"] == EventSeverity.INFORMATIONAL.value

    def test_a_cause_on_the_application_does_not_silence_a_sidecar(self):
        """The suppression is per container: a startup probe on ``app`` is not about the WAF."""
        result = self._interpret(
            [
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "app",
                    "message": "Startup probe failed: dial tcp 10.42.0.9:8000: connect: connection refused",
                },
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "web-application-firewall",
                    "message": "Readiness probe failed: dial tcp 10.42.0.9:8081: connect: connection refused",
                },
            ]
        )

        assert "web-application-firewall" in {e["container"] for e in result}

    def test_a_cause_on_the_application_still_silences_its_own_symptom(self):
        """And the rule it had: one container's cause displaces that container's symptom."""
        result = self._interpret(
            [
                {
                    "reason": "Unhealthy",
                    "object": self.POD,
                    "container": "app",
                    "message": "Liveness probe failed: dial tcp 10.42.0.9:8000: connect: connection refused",
                },
                {
                    "reason": "Unhealthy",
                    "object": self.OTHER_POD,
                    "container": "app",
                    "message": "Readiness probe failed: dial tcp 10.42.0.9:8000: connect: connection refused",
                },
            ]
        )

        assert [e["message"] for e in result] == ["Health-check faalt, de container wordt herstart"]

    def test_the_two_sources_of_one_start_failure_stay_one_message(self):
        """ArgoCD names the pod, the kubelet names the container: one row, with the container."""
        result = interpret_argocd_errors(
            [
                {
                    "resource": f"Pod/{self.POD}",
                    "message": "runc create failed: unable to start container process",
                },
                {
                    "resource": f"Event/{self.POD}",
                    "message": "[Failed] Error: runc create failed: unable to start container process",
                    "container": "app",
                },
            ],
            deployment_name="productie",
            component_names=["mono"],
        )

        assert [e["message"] for e in result] == ["Container kan niet starten"]
        assert result[0]["container"] == "app"

    def test_two_pull_failures_in_one_pod_are_two_messages(self):
        """Two containers of one pod, each with its own absent image: two rows, not one."""
        result = interpret_argocd_errors(
            [
                {
                    "resource": f"Event/{self.POD}",
                    "message": (
                        "[Failed] Failed to pull image "
                        '"ghcr.io/rijksictgilde/algoritmeregister/backend:bad": '
                        "manifest unknown: manifest unknown"
                    ),
                    "container": "app",
                },
                {
                    "resource": f"Event/{self.POD}",
                    "message": (
                        "[Failed] Failed to pull image "
                        '"ghcr.io/minbzk/base-images/web-application-firewall:bad": '
                        "manifest unknown: manifest unknown"
                    ),
                    "container": "web-application-firewall",
                },
            ],
            deployment_name="productie",
            component_names=["mono"],
        )

        assert len(result) == 2
        assert {e["container"] for e in result} == {"app", "web-application-firewall"}
        by_container = {e["container"]: e for e in result}
        assert "docker pull" in by_container["app"]["suggestion"]
        assert "komt van het platform" in by_container["web-application-firewall"]["suggestion"]
        assert "docker pull" not in by_container["web-application-firewall"]["suggestion"]

    def test_the_kubelet_container_survives_the_argocd_pull_message(self):
        """The incident pair: ArgoCD's back-off line must not displace the sidecar's own row."""
        result = interpret_argocd_errors(
            [
                {
                    "resource": f"Pod/{self.POD}",
                    "message": (
                        "Back-off pulling image "
                        '"rcr.rijksapps.nl/zad/web-application-firewall:2026.12.01": '
                        "manifest unknown: manifest unknown"
                    ),
                },
                {
                    "resource": f"Event/{self.POD}",
                    "message": (
                        "[Failed] Failed to pull image "
                        '"ghcr.io/minbzk/base-images/web-application-firewall:2026.12.01": '
                        "manifest unknown: manifest unknown"
                    ),
                    "container": "web-application-firewall",
                },
            ],
            deployment_name="productie",
            component_names=["mono"],
        )

        assert len(result) == 1
        assert result[0]["container"] == "web-application-firewall"
        assert "sidecar 'web-application-firewall'" in result[0]["suggestion"]
        assert "docker pull" not in result[0]["suggestion"]
        assert result[0]["severity"] == EventSeverity.INFORMATIONAL.value
