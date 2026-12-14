"""The WAL of a dedicated CNPG cluster stays well inside its volume."""

from __future__ import annotations

import pytest
import yaml
from opi.generation.manifests import render_template
from opi.services.catalog.shared.postgres import max_wal_size_for_storage


@pytest.mark.parametrize(
    ("storage", "expected"),
    [("50Mi", "128MB"), ("1Gi", "256MB"), ("2Gi", "512MB"), ("20Gi", "1024MB")],
)
def test_max_wal_size_is_a_quarter_of_the_volume_within_bounds(storage: str, expected: str) -> None:
    assert max_wal_size_for_storage(storage) == expected


def test_the_cluster_manifest_carries_the_wal_limits() -> None:
    manifest = render_template(
        "postgresql-cluster.yaml.jinja",
        {
            "project_name": "demo",
            "infrastructure_namespace": "rig-demo-infrastructure",
            "imagePullSecretsMap": {},
            "database_config": {
                "instances": 1,
                "image": "ghcr.io/cloudnative-pg/postgresql:17",
                "storage": "1Gi",
                "resources": {
                    "requests": {"memory": "256Mi", "cpu": "100m"},
                    "limits": {"memory": "512Mi", "cpu": "500m"},
                },
            },
            "storage_class": "standard",
            "max_wal_size": max_wal_size_for_storage("1Gi"),
        },
    )
    parameters = yaml.safe_load(manifest)["spec"]["postgresql"]["parameters"]
    assert parameters == {"wal_keep_size": "64MB", "max_wal_size": "256MB"}
