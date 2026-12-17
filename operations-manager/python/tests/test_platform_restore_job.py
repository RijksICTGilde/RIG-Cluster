"""The restore of a platform database: a Job with the same guards as the nightly backup.

The Kopia password and the S3 keys reach the pod only through secretKeyRef, and the guards (a
known database, never over a running one) sit in the script, so they hold wherever it is
applied.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.shell_stubs import run_script

REPO_ROOT = Path(__file__).resolve().parents[3]

DATABASE = REPO_ROOT / "infrastructure/bootstrap/infrastructure/postgresql/database"
RESTORE_JOB = DATABASE / "restore/platform-restore-job.yaml"
CRONJOB = DATABASE / "base/platform-backup-cronjob.yaml"

#: The label the network policy towards the backup destination hangs on, shared with the
#: CronJob; the component tells the two apart.
NETPOL_LABEL = "rig-db-platform-backup"

#: Every platform database, and the suffix of the database a restore writes into.
PLATFORM_DATABASES = ("keycloak", "operations_manager", "mailrelay", "forgejo")
TARGET_SUFFIX = "_restore"

#: An env variable with such a name belongs in a secretKeyRef, never in `value`.
SECRET_NAME = re.compile(r"PASSWORD|SECRET|ACCESS_KEY")

#: What the restore cannot do without, in the order the script names them.
REQUIRED_CONFIGURATION = (
    "PGUSER",
    "PGPASSWORD",
    "KOPIA_PASSWORD",
    "S3_ENDPOINT",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


@pytest.fixture(scope="module")
def job() -> dict[str, Any]:
    return yaml.safe_load(RESTORE_JOB.read_text())


def _container(job: dict[str, Any]) -> dict[str, Any]:
    return job["spec"]["template"]["spec"]["containers"][0]


def _script(job: dict[str, Any]) -> str:
    return _container(job)["command"][2]


def _configuration(**overrides: str) -> dict[str, str]:
    """A complete environment for the script, with the named variables replaced."""
    environment = {name: f"value-of-{name}" for name in REQUIRED_CONFIGURATION}
    environment |= {"DB": "keycloak", "SNAPSHOT": "", "MODE": "restore", "S3_BUCKET": "b", "S3_DISABLE_TLS": "true"}
    return environment | overrides


def test_no_secret_as_a_value_in_the_podspec(job: dict[str, Any]) -> None:
    for env in _container(job)["env"]:
        if not SECRET_NAME.search(env["name"]):
            continue
        assert "value" not in env, f"{env['name']} is a value in the pod spec"
        assert env["valueFrom"]["secretKeyRef"], env["name"]


def test_no_secret_in_argv(job: dict[str, Any]) -> None:
    """Argv is in `ps` and in the pod's events; kopia and psql read from the environment."""
    script = _script(job)
    for flag in ("--password=", "--secret-access-key=", "--access-key=", "PGPASSWORD="):
        assert flag not in script, flag


def test_the_image_is_the_one_the_backup_runs(job: dict[str, Any]) -> None:
    """Same digest as the CronJob: the restore reads what that image wrote."""
    cronjob = yaml.safe_load(CRONJOB.read_text())
    backup_container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    assert _container(job)["image"] == backup_container["image"]


def test_the_pod_carries_the_label_the_network_policy_allows(job: dict[str, Any]) -> None:
    """Without this label the pod cannot reach the backup destination on ODCN."""
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/name"] == NETPOL_LABEL
    assert labels["app.kubernetes.io/component"] == "restore-job"


def test_argocd_does_not_roll_this_out() -> None:
    """In no kustomization: a Job that ArgoCD applies has no DB and would fail every sync."""
    kustomizations = list(DATABASE.rglob("kustomization.yaml"))
    assert kustomizations, "no kustomization found, so this test measures nothing"
    for kustomization in kustomizations:
        resources = yaml.safe_load(kustomization.read_text()).get("resources") or []
        assert not any(RESTORE_JOB.name in str(resource) for resource in resources), kustomization


@pytest.mark.parametrize("database", ["postgres", "", "keycloak_restore"])
def test_the_script_refuses_a_database_outside_the_platform(tmp_path: Path, job: dict[str, Any], database: str) -> None:
    code, output, calls = run_script(_script(job), _configuration(DB=database), tmp_path)

    assert code == 2, output
    assert f"DB={database} is not a platform database" in output
    assert calls == "", f"the script did work before refusing: {calls}"


def test_the_script_refuses_an_existing_target(tmp_path: Path, job: dict[str, Any]) -> None:
    """The running database is never touched, and neither is an earlier restore of it."""
    code, output, calls = run_script(_script(job), _configuration(), tmp_path, output="1")

    assert code == 2, output
    assert f"Database keycloak{TARGET_SUFFIX} already exists" in output
    assert "kopia" not in calls, f"the script reached the repository anyway: {calls}"


def test_the_script_restores_into_a_database_of_its_own(tmp_path: Path, job: dict[str, Any]) -> None:
    """The whole path, with a Kopia and a PostgreSQL that only record their call."""
    code, output, calls = run_script(_script(job), _configuration(SNAPSHOT="k9"), tmp_path)

    assert code == 0, output
    assert "kopia snapshot restore k9 /dump/keycloak.dump" in calls
    assert f"createdb -O keycloak keycloak{TARGET_SUFFIX}" in calls
    assert f"pg_restore --no-owner --role=keycloak -d keycloak{TARGET_SUFFIX} /dump/keycloak.dump" in calls


def test_the_script_drops_only_the_restored_database(tmp_path: Path, job: dict[str, Any]) -> None:
    code, output, calls = run_script(_script(job), _configuration(MODE="drop"), tmp_path, output="1")

    assert code == 0, output
    assert f"dropdb keycloak{TARGET_SUFFIX}" in calls
    assert "pg_restore" not in calls, calls
    assert "kopia" not in calls, calls


def test_the_script_knows_every_platform_database(job: dict[str, Any]) -> None:
    """Dropping one here would leave it unrestorable while its snapshot keeps being made."""
    assert f'PLATFORM_DATABASES="{" ".join(PLATFORM_DATABASES)}"' in _script(job)


@pytest.mark.parametrize(
    "table",
    [
        """public."a');CREATE/**/ROLE/**/evil/**/SUPERUSER;--\"""",
        """public."a');CREATE ROLE evil SUPERUSER;--\"""",
        'public."a\nt;CREATE ROLE evil SUPERUSER;--\nb"',
    ],
)
def test_a_table_name_never_reaches_a_query_the_shell_builds(tmp_path: Path, job: dict[str, Any], table: str) -> None:
    """A table name comes from the restored database, so it may never be part of SQL text.

    Counting happens inside postgres with `format('%I.%I')`; the shell joins the two lists
    on a hex key and only prints the name, so a name on more than one line cannot come back
    as SQL that runs as the superuser on the shared rig-db.
    """
    code, output, calls = run_script(_script(job), _configuration(SNAPSHOT="k9"), tmp_path, output=table)

    assert code == 0, output
    queries = [line for line in calls.splitlines() if line.startswith("psql ")]
    for query in queries:
        for fragment in (line for line in table.splitlines() if len(line) >= 8):
            assert fragment not in query, f"a name from the database reached a query: {query}"
    assert any("query_to_xml" in query for query in queries), f"no count ran at all: {calls}"


def test_a_table_name_stays_on_one_line_in_the_comparison(tmp_path: Path, job: dict[str, Any]) -> None:
    """A backslash in a table name may not become a line of its own in the comparison.

    The count query replaces control characters with a space, but `echo` in sh expands a
    backslash sequence again, so a name could forge an extra row in the table an operator
    reads to decide whether the restore is good.
    """
    counts = '7a 5 public."z\\npublic.users 999 999"'
    code, output, _ = run_script(_script(job), _configuration(SNAPSHOT="k9"), tmp_path, output=counts)

    assert code == 0, output
    forged = [line for line in output.splitlines() if line.startswith("public.users")]
    assert not forged, f"a name forged its own row: {forged}"


def test_the_restored_database_is_closed_off_for_public(tmp_path: Path, job: dict[str, Any]) -> None:
    """A full copy of a platform database is open to every login role until OPI restarts."""
    code, output, calls = run_script(_script(job), _configuration(SNAPSHOT="k9"), tmp_path)

    assert code == 0, output
    assert f'REVOKE CONNECT, TEMPORARY ON DATABASE "keycloak{TARGET_SUFFIX}" FROM PUBLIC' in calls
