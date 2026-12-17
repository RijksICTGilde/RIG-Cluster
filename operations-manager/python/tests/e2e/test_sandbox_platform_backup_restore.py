"""Back up and restore the platform databases on a live cluster.

This measures the whole round on the sandbox: a backup run, a restore of its snapshot into
``<db>_restore`` with the row counts of both databases side by side, the guards that refuse a
second restore and a database outside the platform, a Keycloak that starts on the restored
data without joining the running cluster, and a run without credentials that fails in seconds
instead of hanging for an hour.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from tests.e2e.helpers import cluster

if TYPE_CHECKING:
    from collections.abc import Generator

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox, pytest.mark.serial, pytest.mark.slow, pytest.mark.timeout(2400)]

REPO_ROOT = Path(__file__).resolve().parents[4]
RESTORE_MANIFEST = (
    REPO_ROOT / "infrastructure/bootstrap/infrastructure/postgresql/database/restore/platform-restore-job.yaml"
)

NAMESPACE = cluster.OPI_NAMESPACE
BACKUP_CRONJOB = "rig-db-platform-backup"
RESTORE_JOB = "rig-db-platform-restore"
BACKUP_JOB = "platform-backup-acceptance"
#: The disposable Keycloak that reads the restored database. No Service, no Ingress.
KEYCLOAK_CHECK = "keycloak-restore-check"
KEYCLOAK_DEPLOYMENT = "keycloak"

#: The databases this measurement restores. forgejo and mailrelay share the same path.
RESTORED_DATABASES = ("operations_manager", "keycloak")

#: A run of the backup takes seconds; this is the room a busy cluster needs on top.
JOB_WAIT = 600.0
#: Without credentials the run has to be done in seconds, not after activeDeadlineSeconds.
UNCONFIGURED_WAIT = 120.0

#: The numeric UID the sandbox overlay also pins on the CronJob: the image sets a NAME as its
#: user and the kubelet then refuses the pod under runAsNonRoot.
SANDBOX_UID = {"runAsUser": 1001, "runAsGroup": 1001, "fsGroup": 1001}

#: The table Keycloak discovers its cluster members through (JDBC_PING2 in Keycloak 26).
DISCOVERY_TABLE = "jgroupsping"

#: Tables the running platform appends to while the measurement runs, so the restore may be a
#: few rows behind. Measured on the sandbox: one login event between dump and restore.
APPEND_ONLY_TABLES = frozenset({"public.event_entity", "public.admin_event_entity"})

#: A realm name, so the "pod ... deleted" line kubectl mixes into the psql output drops out.
REALM_NAME = re.compile(r"[A-Za-z0-9._-]+")

#: A row of the comparison the restore job prints: schema.table, running count, restored count.
ROW_LINE = re.compile(r"^(\S+\.\S+)\s+(\S+)\s+(\S+)$", re.MULTILINE)

#: The snapshot the restore job chose, from its own log.
RESTORED_SNAPSHOT = re.compile(r"^Restoring snapshot (\S+) of ", re.MULTILINE)

#: The snapshots a backup run created, from kopia's own line in that run's log.
CREATED_SNAPSHOT = re.compile(r"Created snapshot with root \S+ and ID (\S+)")

#: Infinispan's line for a changed cluster view: the running Keycloak may not log one while the
#: disposable pod reads the restored database.
CLUSTER_VIEW = re.compile(r"ISPN000094|Received new cluster view")


def _restore_manifest(database: str, *, mode: str = "restore", snapshot: str = "") -> str:
    """The restore Job as `task platform-backup:restore` applies it, for this cluster."""
    document = yaml.safe_load(RESTORE_MANIFEST.read_text())
    document["metadata"]["namespace"] = NAMESPACE
    pod = document["spec"]["template"]["spec"]
    pod["securityContext"].update(SANDBOX_UID)
    filled = {"DB": database, "SNAPSHOT": snapshot, "MODE": mode}
    for pair in pod["containers"][0]["env"]:
        if pair["name"] in filled:
            pair["value"] = filled[pair["name"]]
    return yaml.safe_dump(document)


def _job_outcome(name: str) -> str | None:
    """``complete``, ``failed``, or None while the job is still running."""
    conditions = cluster.get_json_strict("get", "job", name, "-n", NAMESPACE).get("status", {}).get("conditions", [])
    for condition in conditions:
        if condition["status"] == "True" and condition["type"] in {"Complete", "Failed"}:
            return condition["type"].lower()
    return None


def _wait_for_job(name: str, *, timeout: float = JOB_WAIT) -> tuple[str | None, str]:
    """Wait until the job ends. Returns its outcome and its log."""
    cluster.wait_for(lambda: _job_outcome(name) is not None, timeout=timeout, interval=5.0)
    outcome = _job_outcome(name)
    log = cluster.kubectl("logs", "-n", NAMESPACE, f"job/{name}", "--tail=-1")
    logger.info("job %s ended as %s", name, outcome)
    return outcome, log


def _run_restore_job(database: str, *, mode: str = "restore", timeout: float = JOB_WAIT) -> tuple[str | None, str]:
    cluster.delete_resource("job", RESTORE_JOB, "-n", NAMESPACE)
    cluster.wait_for(lambda: not cluster.resource_names("job", NAMESPACE).count(RESTORE_JOB), timeout=60.0)
    cluster.apply_manifest(_restore_manifest(database, mode=mode))
    return _wait_for_job(RESTORE_JOB, timeout=timeout)


def _row_comparison(log: str) -> dict[str, tuple[str, str]]:
    """The table the restore job printed, as {table: (running, restored)}."""
    return {match[1]: (match[2], match[3]) for match in ROW_LINE.finditer(log)}


@pytest.fixture(scope="module", autouse=True)
def platform_backup_round() -> Generator[None]:
    """Clean up every restored database, the jobs and the disposable Keycloak afterwards."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl not available; this measurement runs on the sandbox")
    try:
        yield
    finally:
        cluster.delete_resource("deployment", KEYCLOAK_CHECK, "-n", NAMESPACE)
        for database in RESTORED_DATABASES:
            _run_restore_job(database, mode="drop")
        cluster.delete_resource("job", RESTORE_JOB, "-n", NAMESPACE)
        cluster.delete_resource("job", BACKUP_JOB, "-n", NAMESPACE)


@pytest.fixture(scope="module")
def backup_run_log() -> str:
    """One run from the CronJob: the snapshots the restores in this module read back."""
    cluster.delete_resource("job", BACKUP_JOB, "-n", NAMESPACE)
    cluster.kubectl("create", "job", BACKUP_JOB, f"--from=cronjob/{BACKUP_CRONJOB}", "-n", NAMESPACE)
    outcome, log = _wait_for_job(BACKUP_JOB)
    assert outcome == "complete", log[-2000:]
    return log


def test_a_backup_run_succeeds(backup_run_log: str) -> None:
    """A run from the CronJob dumps every platform database of this cluster."""
    assert "Back-up van de platformdatabase gereed" in backup_run_log, backup_run_log[-2000:]


@pytest.mark.parametrize("database", RESTORED_DATABASES)
def test_a_restore_matches_the_running_database(database: str, backup_run_log: str) -> None:
    """The restored database carries the same tables with the same row counts.

    The running database keeps being written to while this runs, so a table that only grows
    may be one row short in the restore. Everything else has to match exactly, and a table
    that is on one side only shows as "absent" there.
    """
    outcome, log = _run_restore_job(database)

    assert outcome == "complete", log[-2000:]
    _assert_the_snapshot_is_from_the_backup_run(log, backup_run_log)
    rows = _row_comparison(log)
    assert rows, f"the job printed no row comparison: {log[-2000:]}"
    differing = {table: counts for table, counts in rows.items() if counts[0] != counts[1]}
    logger.info("restored %s_restore: %d tables, %d differing: %s", database, len(rows), len(differing), differing)
    unexpected = {
        table: counts for table, counts in differing.items() if not _is_a_row_written_after_the_dump(table, counts)
    }
    assert not unexpected, f"row counts differ beyond rows written after the dump: {unexpected}"


def _assert_the_snapshot_is_from_the_backup_run(restore_log: str, backup_run_log: str) -> None:
    """Without SNAPSHOT the job takes the latest, which has to be the one of this round."""
    chosen = RESTORED_SNAPSHOT.search(restore_log)
    assert chosen, f"the job did not name the snapshot it restored: {restore_log[-2000:]}"
    created = CREATED_SNAPSHOT.findall(backup_run_log)
    assert created, f"the backup run named no snapshot: {backup_run_log[-2000:]}"
    assert chosen[1] in created, f"restored snapshot {chosen[1]} is not from this round: {created}"


def _is_a_row_written_after_the_dump(table: str, counts: tuple[str, str]) -> bool:
    """Only an append-only table may be behind; a table missing on either side never is."""
    running, restored = counts
    if table not in APPEND_ONLY_TABLES or not (running.isdigit() and restored.isdigit()):
        return False
    return int(restored) < int(running)


def test_a_second_restore_of_the_same_database_is_refused() -> None:
    """Never over an existing database: the first restore stays as it is."""
    outcome, log = _run_restore_job(RESTORED_DATABASES[0])

    assert outcome == "failed", log[-2000:]
    assert f"Database {RESTORED_DATABASES[0]}_restore already exists" in log, log[-2000:]


def test_a_database_outside_the_platform_is_refused() -> None:
    outcome, log = _run_restore_job("postgres")

    assert outcome == "failed", log[-2000:]
    assert "DB=postgres is not a platform database" in log, log[-2000:]


def test_keycloak_starts_on_the_restored_data() -> None:
    """A disposable Keycloak on keycloak_restore answers for every realm in that database.

    Keeps `--optimized` and empties the discovery table instead of setting KC_CACHE: cache is
    a build option, and without `--optimized` the pod rebuilds its image at every start, which
    does not finish within this timeout on the sandbox.
    """
    _empty_the_discovery_table()
    started = cluster.now_rfc3339()
    cluster.apply_manifest(_keycloak_check_manifest())
    try:
        assert cluster.wait_for(_keycloak_check_ready, timeout=JOB_WAIT, interval=10.0), (
            f"{KEYCLOAK_CHECK} did not become ready: {_keycloak_check_log()[-2000:]}"
        )
        pod = cluster.running_pod_names(NAMESPACE, KEYCLOAK_CHECK)[0]
        status, body = cluster.http_get_via_port_forward(NAMESPACE, pod, 8080, "/realms/master")
        assert status == 200, body[:500]

        for realm in _realms_in_restored_keycloak():
            status, body = cluster.http_get_via_port_forward(
                NAMESPACE, pod, 8080, f"/realms/{realm}/.well-known/openid-configuration"
            )
            assert status == 200, f"realm {realm}: {body[:300]}"

        live_log = cluster.kubectl(
            "logs", f"deployment/{KEYCLOAK_DEPLOYMENT}", "-n", NAMESPACE, f"--since-time={started}", "--tail=-1"
        )
        joined = [line for line in live_log.splitlines() if CLUSTER_VIEW.search(line)]
        assert not joined, f"the running Keycloak took the disposable pod into its cluster: {joined}"
    finally:
        cluster.delete_resource("deployment", KEYCLOAK_CHECK, "-n", NAMESPACE)


def _keycloak_check_manifest() -> str:
    """The running Keycloak, pointed at keycloak_restore, without Service or Ingress.

    Same args as the running pod, `--optimized` included: a differing build option would make
    the pod rebuild its image instead of starting.
    """
    live = cluster.get_json_strict("get", "deployment", KEYCLOAK_DEPLOYMENT, "-n", NAMESPACE)
    pod = live["spec"]["template"]["spec"]
    container = pod["containers"][0]
    for pair in container["env"]:
        if pair["name"] == "KC_DB_URL":
            pair["value"] = pair["value"].replace("/keycloak?", "/keycloak_restore?")
    labels = {"app": KEYCLOAK_CHECK}
    return yaml.safe_dump(
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": KEYCLOAK_CHECK, "namespace": NAMESPACE, "labels": labels},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": labels},
                "template": {"metadata": {"labels": labels}, "spec": pod},
            },
        }
    )


def _keycloak_check_ready() -> bool:
    status = cluster.get_json_strict("get", "deployment", KEYCLOAK_CHECK, "-n", NAMESPACE).get("status", {})
    return status.get("readyReplicas") == 1


def _keycloak_check_log() -> str:
    pods = cluster.running_pod_names(NAMESPACE, KEYCLOAK_CHECK)
    return cluster.kubectl("logs", "-n", NAMESPACE, pods[0], "--tail=60") if pods else "no pod yet"


def _restored_keycloak_psql(statement: str) -> tuple[int, str]:
    credentials = cluster.secret_values(NAMESPACE, "postgres-admin-credentials")
    return cluster.run_psql(
        statement,
        host="rig-db-rw",
        user=credentials["username"],
        database="keycloak_restore",
        password=credentials["password"],
    )


def _empty_the_discovery_table() -> None:
    """Forget the running pod as a cluster member, so the disposable one starts on its own.

    Keycloak finds its peers through a table in the database, and the restore brought the
    running pod's row along with it.
    """
    code, output = _restored_keycloak_psql(f"SELECT to_regclass('public.{DISCOVERY_TABLE}') IS NOT NULL")
    assert code == 0, output
    if "t" not in output.split():
        logger.info("keycloak_restore has no %s table; nothing to forget", DISCOVERY_TABLE)
        return
    code, output = _restored_keycloak_psql(f"DELETE FROM {DISCOVERY_TABLE}")
    assert code == 0, output


def _realms_in_restored_keycloak() -> list[str]:
    code, output = _restored_keycloak_psql("SELECT name FROM realm ORDER BY name")
    assert code == 0, output
    realms = [line.strip() for line in output.splitlines() if REALM_NAME.fullmatch(line.strip())]
    assert realms, f"keycloak_restore has no realms: {output}"
    return realms


def test_a_run_without_credentials_fails_at_once(detached_backup_cronjob: dict[str, Any]) -> None:
    """A cluster without the backup secret shows up red in seconds, naming what is missing."""
    job = f"{BACKUP_JOB}-unconfigured"
    cluster.delete_resource("job", job, "-n", NAMESPACE)
    cluster.kubectl("create", "job", job, f"--from=cronjob/{BACKUP_CRONJOB}", "-n", NAMESPACE)
    try:
        outcome, log = _wait_for_job(job, timeout=UNCONFIGURED_WAIT)

        assert outcome == "failed", log[-2000:]
        assert "Platform backup not configured, missing: PGUSER PGPASSWORD KOPIA_PASSWORD" in log, log[-2000:]
        # Counted, not compared per value: pytest prints both operands of a failing `in`,
        # so the value itself would land in the test output of exactly the run that leaks it.
        leaked = sum(1 for value in detached_backup_cronjob["secret_values"] if value in log)
        assert leaked == 0, "a secret value ended up in the log"
    finally:
        cluster.delete_resource("job", job, "-n", NAMESPACE)


@pytest.fixture
def detached_backup_cronjob() -> Generator[dict[str, Any]]:
    """The CronJob pointed at a secret that does not exist, with ArgoCD auto-sync disabled."""
    application = _infrastructure_application()
    previous = _automated(application)
    secret_values = list(cluster.secret_values(NAMESPACE, "platform-backup-credentials").values())
    try:
        _set_automated(application, None)
        _patch_secret_name("platform-backup-credentials-does-not-exist")
        yield {"secret_values": secret_values}
    finally:
        _patch_secret_name("platform-backup-credentials")
        _set_automated(application, previous)


def _patch_secret_name(name: str) -> None:
    """Point every secretKeyRef of the backup credentials at this secret name."""
    cronjob = cluster.get_json_strict("get", "cronjob", BACKUP_CRONJOB, "-n", NAMESPACE)
    variables = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
    patch = [
        {
            "op": "replace",
            "path": f"/spec/jobTemplate/spec/template/spec/containers/0/env/{index}/valueFrom/secretKeyRef/name",
            "value": name,
        }
        for index, pair in enumerate(variables)
        if pair.get("valueFrom", {}).get("secretKeyRef", {}).get("name", "").startswith("platform-backup-credentials")
    ]
    assert patch, "the cronjob no longer reads platform-backup-credentials"
    cluster.kubectl("patch", "cronjob", BACKUP_CRONJOB, "-n", NAMESPACE, "--type", "json", "-p", json.dumps(patch))


def _infrastructure_application() -> str:
    cronjob = cluster.get_json_strict("get", "cronjob", BACKUP_CRONJOB, "-n", NAMESPACE)
    name = (cronjob["metadata"].get("labels") or {}).get("app.kubernetes.io/instance")
    assert name, "the CronJob has no ArgoCD instance label, so its owner is unknown"
    return name


def _automated(application: str) -> dict[str, Any] | None:
    live = cluster.get_json_strict("get", "application", application, "-n", NAMESPACE)
    return (live["spec"].get("syncPolicy") or {}).get("automated")


def _set_automated(application: str, automated: dict[str, Any] | None) -> None:
    patch = json.dumps({"spec": {"syncPolicy": {"automated": automated}}})
    cluster.kubectl("patch", "application", application, "-n", NAMESPACE, "--type", "merge", "-p", patch)
