"""Real-Postgres tests for the ORM-backed AsyncTaskService (RC-5 persistence)."""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta

import pytest
from opi.core.audit_trail import begin_trail, trail
from opi.core.db import session_scope
from opi.services.persistence.async_tasks import AsyncTask
from opi.services.persistence.project_reconciliation import ProjectReconciliation
from opi.services.project_reconciliation_service import record_reconciliation
from opi.services.tasks.async_task_service import HANDOVER_MESSAGE, MAX_ERROR_MESSAGE_CHARS, AsyncTaskService
from opi.services.tasks.task_supersede import supersede_message, superseded_result
from sqlalchemy import func, select, text, update


def _svc(cluster: str = "c1") -> AsyncTaskService:
    return AsyncTaskService(cluster=cluster)


async def _create(svc, *, project="p1", deployment="d1", task_type="upsert_deployment", payload=None, cluster="c1"):
    return await svc.create_task(
        task_type=task_type,
        project_name=project,
        deployment_name=deployment,
        cluster=cluster,
        payload=payload if payload is not None else {"image": "nginx:1"},
    )


async def _backdate_heartbeat(task_id: str, seconds: int) -> None:
    async with session_scope() as session:
        await session.execute(
            update(AsyncTask)
            .where(AsyncTask.id == uuid.UUID(task_id))
            .values(heartbeat_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 0, float(seconds)))
        )


async def test_create_defaults_and_roundtrip(orm_db):
    svc = _svc()
    row = await _create(svc)
    assert row["status"] == "pending"
    assert row["task_id"] == row["id"]
    assert row["payload"] == {"image": "nginx:1"}
    assert row["max_attempts"] == 3
    assert row["attempt_count"] == 0
    assert row["created_at"]


async def test_create_task_legt_de_taak_vast_voor_de_audit(orm_db):
    """De hook leest dit na het antwoord, als deze functie al klaar is (RC-397)."""
    begin_trail()
    svc = _svc()
    row = await _create(svc)

    assert str(trail().task_id) == row["id"]


async def test_create_task_laat_de_eerst_vastgelegde_taak_staan(orm_db):
    """De kolom draagt er een, niet een lijst: de eerste taak van dit verzoek blijft."""
    begin_trail()
    svc = _svc()
    eerste = await _create(svc, project="p1")
    await _create(svc, project="p2")

    assert str(trail().task_id) == eerste["id"]


async def test_create_custom_max_attempts(orm_db):
    svc = _svc()
    row = await _create(svc, payload={"a": 1})
    assert row["max_attempts"] == 3
    row2 = await svc.create_task(
        task_type="backup", project_name="p2", deployment_name=None, cluster="c1", payload={}, max_attempts=5
    )
    assert row2["max_attempts"] == 5


async def test_create_dedup_identical_payload_returns_existing(orm_db):
    svc = _svc()
    first = await _create(svc, payload={"image": "nginx:1"})
    again = await _create(svc, payload={"image": "nginx:1"})
    assert again["task_id"] == first["task_id"]


async def test_create_different_payload_queues_new(orm_db):
    svc = _svc()
    first = await _create(svc, payload={"image": "nginx:1"})
    second = await _create(svc, payload={"image": "nginx:2"})
    assert second["task_id"] != first["task_id"]
    assert second["status"] == "pending"


async def test_claim_marks_claimed_and_sets_claimer(orm_db):
    svc = _svc()
    created = await _create(svc)
    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == created["task_id"]
    assert claimed["status"] == "claimed"
    assert claimed["claimed_by"]
    assert claimed["claimed_at"]


async def test_claim_empty_returns_none(orm_db):
    assert await _svc().claim_next_task(cluster="c1") is None


async def test_claim_skips_other_cluster(orm_db):
    svc = _svc()
    await _create(svc, cluster="c2")
    assert await svc.claim_next_task(cluster="c1") is None


async def test_claim_skips_inflight_same_deployment(orm_db):
    svc = _svc()
    await _create(svc, payload={"image": "nginx:1"})
    await _create(svc, payload={"image": "nginx:2"})  # queued behind, same project/deployment
    first = await svc.claim_next_task(cluster="c1")
    assert first is not None
    # Second task must not be claimed while the first is in-flight for the same deployment.
    assert await svc.claim_next_task(cluster="c1") is None


async def test_claim_respects_type_concurrency_limit(orm_db):
    svc = _svc()
    await _create(svc, project="pa", deployment="d", task_type="backup", payload={"n": 1})
    await _create(svc, project="pb", deployment="d", task_type="backup", payload={"n": 2})
    first = await svc.claim_next_task(cluster="c1", type_concurrency_limits={"backup": 1})
    assert first is not None
    # backup limit of 1 is reached by the claimed task -> the second is skipped.
    assert await svc.claim_next_task(cluster="c1", type_concurrency_limits={"backup": 1}) is None
    # Without the limit it can be claimed (different project, so no in-flight block).
    assert await svc.claim_next_task(cluster="c1") is not None


async def test_start_sets_running(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.claim_next_task(cluster="c1")
    await svc.start_task(created["task_id"])
    assert (await svc.get_task(created["task_id"]))["status"] == "running"


async def test_update_progress_partial(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.update_progress(created["task_id"], current_step="Building", progress_percent=42, logs=["a", "b"])
    task = await svc.get_task(created["task_id"])
    assert task["current_step"] == "Building"
    assert task["progress_percent"] == 42
    assert task["logs"] == ["a", "b"]
    assert task["heartbeat_at"]


async def test_update_progress_truncates_step(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.update_progress(created["task_id"], current_step="x" * 300)
    assert len((await svc.get_task(created["task_id"]))["current_step"]) == 255


async def test_complete_sets_result_and_done(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.complete_task(created["task_id"], result={"url": "https://x/"})
    task = await svc.get_task(created["task_id"])
    assert task["status"] == "completed"
    assert task["result"] == {"url": "https://x/"}
    assert task["progress_percent"] == 100
    assert task["current_step"] == "Done"
    assert task["completed_at"]


async def test_complete_without_a_result_keeps_the_one_already_stored(orm_db):
    """A task reaches ``completed`` twice: the progress manager stamps it done with no
    result, then the worker adds the handler's answer. The second write used to pass
    ``result=None`` unconditionally, so whichever write landed last decided whether the
    answer survived (RC-475: a finished backup read back as a failure on the sandbox)."""
    svc = _svc()
    created = await _create(svc)
    await svc.complete_task(created["task_id"], result={"backup_run_id": "1"})
    await svc.complete_task(created["task_id"])
    task = await svc.get_task(created["task_id"])
    assert task["status"] == "completed"
    assert task["result"] == {"backup_run_id": "1"}


async def test_fail_retry_requeues(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.fail_task(created["task_id"], error_message="boom", attempt_count=1, max_attempts=3)
    task = await svc.get_task(created["task_id"])
    assert task["status"] == "pending"
    assert task["attempt_count"] == 1  # incremented from 0
    assert task["claimed_by"] is None
    assert task["error_message"] == "boom"


async def test_fail_permanent(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.fail_task(created["task_id"], error_message="fatal", attempt_count=3, max_attempts=3)
    task = await svc.get_task(created["task_id"])
    assert task["status"] == "failed"
    assert task["completed_at"]


async def test_fail_task_maskeert_een_geheim_in_de_foutmelding(orm_db):
    """De fouttekst van een exceptie gaat naar de database en naar de client, dus moet
    hetzelfde filter passeren als de logstroom (RC-282)."""
    svc = _svc()
    created = await _create(svc)
    await svc.fail_task(
        created["task_id"],
        error_message="Kan niet verbinden: postgresql://u@h/db?password=geheimwachtwoord",
        attempt_count=3,
        max_attempts=3,
    )
    task = await svc.get_task(created["task_id"])
    assert "geheimwachtwoord" not in task["error_message"]
    assert "***REDACTED***" in task["error_message"]


async def test_fail_task_maskeert_een_geheim_in_het_resultaat(orm_db):
    """``result`` draagt dezelfde fouttekst als ``error_message`` (de worker haalt die
    juist uit ``result["error"]``) en staat ernaast in het antwoord van GET /tasks/{id},
    dus zonder redactie loopt het geheim langs het veld ernaast weg."""
    svc = _svc()
    created = await _create(svc)
    fout = "kubectl apply mislukt: password=geheimwachtwoord"
    await svc.fail_task(
        created["task_id"],
        error_message=fout,
        attempt_count=3,
        max_attempts=3,
        result={"status": "failed", "error": fout, "error_type": "kubectl_failed", "stappen": [fout]},
    )
    task = await svc.get_task(created["task_id"])
    assert "geheimwachtwoord" not in str(task["result"])
    assert "***REDACTED***" in task["result"]["error"]
    assert "***REDACTED***" in task["result"]["stappen"][0]
    assert task["result"]["error_type"] == "kubectl_failed"


async def test_een_definitieve_fout_geeft_precies_een_regel(orm_db, caplog):
    """Een mislukte taak kwam twee keer langs ``fail_task``: eerst via ``fail_project``
    (persistent_task_progress, max_attempts=1), dan via de worker (max_attempts=0). Dat gaf
    twee regels, "after 1 attempts" en "after 0 attempts", want de regel toonde
    ``max_attempts`` in plaats van de poging. Beide schrijfacties blijven, en het
    ``result`` van de worker moet landen."""
    svc = _svc()
    created = await _create(svc)

    with caplog.at_level(logging.INFO, logger="opi.services.tasks.async_task_service"):
        await svc.fail_task(created["task_id"], error_message="stuk", attempt_count=1, max_attempts=1)
        await svc.fail_task(
            created["task_id"],
            error_message="stuk",
            attempt_count=1,
            max_attempts=0,
            result={"error_type": "internal_error"},
        )

    regels = [r for r in caplog.messages if "permanently failed" in r]
    assert len(regels) == 1, regels
    assert "after 1 attempt(s)" in regels[0]

    task = await svc.get_task(created["task_id"])
    assert task["status"] == "failed"
    assert task["result"] == {"error_type": "internal_error"}


async def _wacht_tot_geblokkeerd(aantal: int) -> None:
    """Wacht tot ``aantal`` backends in deze database op een lock staan te wachten."""
    for _ in range(200):
        async with session_scope() as session:
            wachtend = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                )
            ).scalar_one()
        if wachtend >= aantal:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"geen {aantal} wachtende schrijvers; de samenloop is niet afgedwongen")


async def test_twee_gelijktijdige_definitieve_fouten_geven_precies_een_regel(orm_db, caplog):
    """De twee aanroepers lopen echt tegelijk: ``fail_project`` zet ``_fail_in_db``
    fire-and-forget op de loop en ``close()`` wacht die niet af, waarna de worker zelf
    aanroept. Een rijvergrendeling dwingt die samenloop hier af; zonder de voorwaardelijke
    UPDATE zagen beide schrijvers onder READ COMMITTED een niet-mislukte taak en stond de
    regel er twee keer."""
    svc = _svc()
    created = await _create(svc)

    with caplog.at_level(logging.INFO, logger="opi.services.tasks.async_task_service"):
        async with session_scope() as blokkade:
            await blokkade.execute(
                select(AsyncTask).where(AsyncTask.id == uuid.UUID(created["task_id"])).with_for_update()
            )
            schrijvers = asyncio.gather(
                svc.fail_task(created["task_id"], error_message="stuk", attempt_count=1, max_attempts=1),
                svc.fail_task(
                    created["task_id"],
                    error_message="stuk",
                    attempt_count=1,
                    max_attempts=0,
                    result={"error_type": "internal_error"},
                ),
            )
            await _wacht_tot_geblokkeerd(2)
        await schrijvers

    regels = [r for r in caplog.messages if "permanently failed" in r]
    assert len(regels) == 1, regels

    task = await svc.get_task(created["task_id"])
    assert task["status"] == "failed"
    assert task["result"] == {"error_type": "internal_error"}


async def test_een_gewone_foutzin_blijft_heel(orm_db):
    """Een foutmelding van 300 tekens werd afgeknipt op 255, midden in een woord, terwijl
    de subtaak dezelfde zin voluit droeg. De kolom is TEXT, dus die 255 hoorde nergens bij
    (zad-cli, punt 26)."""
    svc = _svc()
    created = await _create(svc)
    lange_zin = "e" * 300
    await svc.fail_task(created["task_id"], error_message=lange_zin, attempt_count=3, max_attempts=3)
    assert (await svc.get_task(created["task_id"]))["error_message"] == lange_zin


async def test_een_dump_wordt_alsnog_begrensd(orm_db):
    """Het vangnet blijft bestaan voor een exceptie die een dump meesleept."""
    svc = _svc()
    created = await _create(svc)
    await svc.fail_task(
        created["task_id"], error_message="e" * (MAX_ERROR_MESSAGE_CHARS + 100), attempt_count=3, max_attempts=3
    )
    msg = (await svc.get_task(created["task_id"]))["error_message"]
    assert len(msg) == MAX_ERROR_MESSAGE_CHARS
    assert msg.endswith("...")


async def test_get_task_not_found(orm_db):
    assert await _svc().get_task(str(uuid.uuid4())) is None


async def test_list_tasks_filters_and_total(orm_db):
    svc = _svc()
    await _create(svc, project="p1", payload={"n": 1})
    await _create(svc, project="p2", deployment="d2", payload={"n": 2})
    all_res = await svc.list_tasks()
    assert all_res["total"] == 2
    only_p1 = await svc.list_tasks(project_name="p1")
    assert only_p1["total"] == 1
    assert only_p1["tasks"][0]["project_name"] == "p1"


async def test_recover_stale_requeues_and_fails(orm_db):
    svc = _svc()
    # A stale task with retries left -> requeued.
    a = await _create(svc, project="pa", deployment="da", payload={"n": 1})
    await svc.claim_next_task(cluster="c1")
    await _backdate_heartbeat(a["task_id"], 600)
    # A stale task with no retries left -> failed.
    b = await _create(svc, project="pb", deployment="db", payload={"n": 2})
    await svc.claim_next_task(cluster="c1")
    async with session_scope() as session:
        await session.execute(
            update(AsyncTask).where(AsyncTask.id == uuid.UUID(b["task_id"])).values(attempt_count=3, max_attempts=3)
        )
    await _backdate_heartbeat(b["task_id"], 600)

    requeued = await svc.recover_stale_tasks(stale_threshold_seconds=300)
    assert requeued == 1
    assert (await svc.get_task(a["task_id"]))["status"] == "pending"
    assert (await svc.get_task(b["task_id"]))["status"] == "failed"


async def test_find_conflicting_task(orm_db):
    svc = _svc()
    a = await _create(svc, project="p1", task_type="backup", payload={"n": 1})
    await svc.claim_next_task(cluster="c1")  # claim a -> in-flight
    conflict = await svc.find_conflicting_task(
        task_id=str(uuid.uuid4()), task_type="backup", project_name="p1", deployment_name="d1"
    )
    assert conflict is not None
    assert conflict["task_id"] == a["task_id"]


async def test_find_conflicting_task_none(orm_db):
    svc = _svc()
    assert await svc.find_conflicting_task(task_id=str(uuid.uuid4()), task_type="backup", project_name="nope") is None


async def test_find_newer_active_tasks(orm_db):
    svc = _svc()
    first = await _create(svc, payload={"n": 1})
    second = await _create(svc, payload={"n": 2})
    newer = await svc.find_newer_active_tasks(task_id=first["task_id"], project_name="p1")
    assert [t["task_id"] for t in newer] == [second["task_id"]]


async def test_has_open_task(orm_db):
    """The sleep-mode re-render asks this instead of queueing a duplicate (RC-586)."""
    svc = _svc()
    created = await _create(svc, task_type="refresh_deployment")

    assert await svc.has_open_task("refresh_deployment", "p1", "d1") is True
    assert await svc.has_open_task("refresh_deployment", "p1", "other") is False
    assert await svc.has_open_task("upsert_deployment", "p1", "d1") is False

    await svc.complete_task(created["task_id"])
    assert await svc.has_open_task("refresh_deployment", "p1", "d1") is False


async def test_get_last_completed_task(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.complete_task(created["task_id"])
    got = await svc.get_last_completed_task(task_type="upsert_deployment", project_name="p1", deployment_name="d1")
    assert got["task_id"] == created["task_id"]


async def test_get_last_completed_task_excludes_manual_when_scheduled(orm_db):
    svc = _svc()
    created = await _create(svc, payload={"trigger": "manual"})
    await svc.complete_task(created["task_id"])
    assert (
        await svc.get_last_completed_task(
            task_type="upsert_deployment", project_name="p1", deployment_name="d1", only_scheduled=True
        )
        is None
    )
    # Without the scheduled filter it is returned.
    assert (await svc.get_last_completed_task(task_type="upsert_deployment", project_name="p1", deployment_name="d1"))[
        "task_id"
    ] == created["task_id"]


async def test_cleanup_old_tasks(orm_db):
    svc = _svc()
    created = await _create(svc)
    await svc.complete_task(created["task_id"])
    async with session_scope() as session:
        await session.execute(
            update(AsyncTask)
            .where(AsyncTask.id == uuid.UUID(created["task_id"]))
            .values(completed_at=func.now() - func.make_interval(0, 0, 0, 0, 200))
        )
    deleted = await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7)
    assert deleted == 1
    assert await svc.get_task(created["task_id"]) is None


# ---------------------------------------------------------------------------
# Deferred rollouts (RC-46): the drift the UI shows must be measured, not guessed.
# What clears it is what a processing run recorded as reconciled (RC-188).
# ---------------------------------------------------------------------------


async def _completed(svc, *, project, task_type, payload, deployment=None):
    row = await _create(svc, project=project, deployment=deployment, task_type=task_type, payload=payload)
    await svc.complete_task(row["task_id"])
    return row


async def _deferred_image(svc, deployment: str, project: str = "p1"):
    return await _completed(
        svc, project=project, deployment=deployment, task_type="update_image", payload={"rollout": False}
    )


async def test_no_deferred_rollouts_when_nothing_was_deferred(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web"})

    pending = await svc.get_deferred_rollouts("p1")
    assert pending == {"count": 0, "failed": 0, "since": None, "task_types": [], "rollout_in_progress": False}


async def test_deferred_rollouts_are_counted_and_dated(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _completed(svc, project="p1", task_type="configure_service", payload={"svc": "keycloak", "rollout": False})

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 2
    assert pending["since"] is not None
    assert pending["task_types"] == ["add_component", "configure_service"]


async def test_deferred_rollouts_are_scoped_to_one_project(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})

    assert (await svc.get_deferred_rollouts("p2"))["count"] == 0


async def _failed_rollout(svc, *, project="p1", deployment_names=None):
    row = await _create(
        svc,
        project=project,
        deployment=None,
        task_type="rollout_project",
        payload={"deployment_names": deployment_names},
    )
    await svc.fail_task(
        row["task_id"], error_message="kubectl connection is not available", attempt_count=1, max_attempts=0
    )
    return row


# ---------------------------------------------------------------------------
# A rollout that failed left the same drift behind as a deferred one (RC-585): the
# change is in the project file and the cluster never got it.
# ---------------------------------------------------------------------------


async def test_a_failed_rollout_counts_as_not_rolled_out(orm_db):
    svc = _svc()
    await _failed_rollout(svc, deployment_names=["d1"])

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 1
    assert pending["failed"] == 1
    assert pending["task_types"] == ["rollout_project"]
    assert pending["since"] is not None


async def test_a_project_wide_failed_rollout_counts_too(orm_db):
    svc = _svc()
    await _failed_rollout(svc, deployment_names=None)

    assert (await svc.get_deferred_rollouts("p1"))["failed"] == 1


async def test_a_failed_rollout_stops_counting_once_its_deployment_was_processed(orm_db):
    svc = _svc()
    await _failed_rollout(svc, deployment_names=["d1"])
    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_a_failed_rollout_with_an_empty_scope_does_not_count(orm_db):
    """A write the cluster had nothing to do for cannot be running behind."""
    svc = _svc()
    await _failed_rollout(svc, deployment_names=[])

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_a_rollout_that_succeeded_does_not_count(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="rollout_project", payload={"deployment_names": ["d1"]})

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_a_failed_rollout_still_counts_after_its_payload_was_emptied(orm_db):
    """The retention on production is an hour, so the predicate may not need the payload."""
    svc = _svc()
    row = await _failed_rollout(svc, deployment_names=["d1"])
    async with session_scope() as session:
        await session.execute(
            update(AsyncTask)
            .where(AsyncTask.id == uuid.UUID(row["task_id"]))
            .values(payload={}, details_purged_at=func.now())
        )

    assert (await svc.get_deferred_rollouts("p1"))["failed"] == 1


async def test_a_deferred_and_a_failed_change_are_counted_together(orm_db):
    svc = _svc()
    await _deferred_image(svc, "d1")
    await _failed_rollout(svc, deployment_names=["d2"])

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 2
    assert pending["failed"] == 1


async def test_a_project_wide_reconciliation_clears_everything_before_it(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _deferred_image(svc, "d1")
    await record_reconciliation("p1", [], project_wide=True, read_seconds_ago=0)

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_it_does_not_matter_which_task_type_processed(orm_db):
    """The mpfm-w3h case: eight full runs by tasks that were not refresh_project cleared nothing."""
    svc = _svc()
    await _deferred_image(svc, "d1")
    await _completed(svc, project="p1", task_type="refresh_project", payload={"force_clone": False})

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1

    await record_reconciliation("p1", ["d1"], project_wide=True, read_seconds_ago=0)

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_a_change_deferred_after_the_reconciliation_still_counts(orm_db):
    svc = _svc()
    await record_reconciliation("p1", [], project_wide=True, read_seconds_ago=0)
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 1
    assert pending["task_types"] == ["add_component"]


async def test_a_scoped_reconciliation_clears_only_its_own_deployment(orm_db):
    svc = _svc()
    await _deferred_image(svc, "d1")
    other = await _deferred_image(svc, "d2")
    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 1
    assert pending["since"] == (await svc.get_task(other["task_id"]))["completed_at"]


async def test_a_scoped_reconciliation_does_not_clear_a_project_wide_change(orm_db):
    """Only the project-wide row covers a project-wide scope, as in covers()."""
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await record_reconciliation("p1", ["d1", "d2"], project_wide=False, read_seconds_ago=0)

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1


async def test_a_change_to_two_deployments_waits_until_both_are_reconciled(orm_db):
    svc = _svc()
    await _completed(
        svc,
        project="p1",
        task_type="add_component",
        payload={"name": "web", "deployment_names": ["d1", "d2"], "rollout": False},
    )
    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1

    await record_reconciliation("p1", ["d2"], project_wide=False, read_seconds_ago=0)
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


@pytest.mark.parametrize(
    ("deployment_name", "offset_us", "waiting"),
    [
        (None, 0, 0),
        (None, -1, 1),
        ("d1", 0, 0),
        ("d1", -1, 1),
    ],
    ids=[
        "project-wide-at-completion",
        "project-wide-just-before",
        "deployment-at-completion",
        "deployment-just-before",
    ],
)
async def test_a_run_that_read_the_file_at_the_moment_the_change_completed_saw_it(
    orm_db, deployment_name, offset_us, waiting
):
    """The read rule's boundary: waiting means reconciled strictly BEFORE completion."""
    svc = _svc()
    row = await _deferred_image(svc, "d1")
    completed_at = datetime.fromisoformat((await svc.get_task(row["task_id"]))["completed_at"])
    async with session_scope() as session:
        session.add(
            ProjectReconciliation(
                project_name="p1",
                deployment_name=deployment_name,
                reconciled_at=completed_at + timedelta(microseconds=offset_us),
            )
        )

    assert (await svc.get_deferred_rollouts("p1"))["count"] == waiting


async def test_a_reconciliation_of_another_project_clears_nothing(orm_db):
    svc = _svc()
    await _deferred_image(svc, "d1")
    await record_reconciliation("p2", ["d1"], project_wide=True, read_seconds_ago=0)

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1


async def test_a_running_rollout_is_reported_while_the_count_still_stands(orm_db):
    """De teller loopt pas terug als de uitrol klaar is, dus de melding moet het weten."""
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    refresh = await _create(svc, project="p1", deployment=None, task_type="refresh_project", payload={"f": False})
    await svc.start_task(refresh["task_id"])

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 1
    assert pending["rollout_in_progress"] is True


async def test_a_queued_rollout_already_counts_as_in_progress(orm_db):
    """Nog niet opgepakt is voor de lezer net zo goed onderweg."""
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _create(svc, project="p1", deployment=None, task_type="refresh_project", payload={"f": False})

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is True


async def test_any_processing_task_that_covers_the_drift_is_a_rollout_in_progress(orm_db):
    """Not only a refresh: update_component processes the whole project too."""
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _create(svc, project="p1", deployment=None, task_type="update_component", payload={"name": "web"})

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is True


async def test_a_restore_is_a_rollout_in_progress_on_its_deployment(orm_db):
    """A restore processes its target deployment again, so it clears drift there."""
    svc = _svc()
    await _deferred_image(svc, "d1")
    await _create(svc, project="p1", deployment="d1", task_type="restore", payload={"target_deployment": "d1"})

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is True


async def test_a_scoped_processing_task_does_not_cover_project_wide_drift(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _create(svc, project="p1", deployment="d1", task_type="refresh_deployment", payload={"f": 1})

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is False


async def test_a_scoped_processing_task_covers_drift_on_its_own_deployment(orm_db):
    svc = _svc()
    await _deferred_image(svc, "d1")
    await _create(svc, project="p1", deployment="d1", task_type="refresh_deployment", payload={"f": 1})

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is True


@pytest.mark.parametrize(
    ("waiting_scopes", "open_scope", "in_progress"),
    [
        ([["d1"], ["d2"]], ["d2"], False),
        ([["d1"], ["d2"]], ["d1", "d2"], True),
        ([None, ["d1"]], ["d1"], False),
        ([["d1"], None], ["d1"], False),
        ([None, ["d1"]], None, True),
    ],
    ids=[
        "covers-only-the-newest-change",
        "covers-the-union",
        "project-wide-change-then-scoped",
        "scoped-change-then-project-wide",
        "project-wide-covers-all",
    ],
)
async def test_an_open_task_is_in_progress_only_when_it_covers_every_waiting_change(
    orm_db, waiting_scopes, open_scope, in_progress
):
    """The open scope must cover the union of all waiting scopes, whatever their order."""

    def payload(scope: list[str] | None, **extra: object) -> dict:
        return {"name": "web", **({"deployment_names": scope} if scope else {}), **extra}

    svc = _svc()
    for scope in waiting_scopes:
        await _completed(svc, project="p1", task_type="add_component", payload=payload(scope, rollout=False))
    await _create(svc, project="p1", deployment=None, task_type="add_component", payload=payload(open_scope))

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == len(waiting_scopes)
    assert pending["rollout_in_progress"] is in_progress


async def test_an_open_task_that_defers_its_own_rollout_is_not_in_progress(orm_db):
    svc = _svc()
    await _deferred_image(svc, "d1")
    await _create(svc, project="p1", deployment=None, task_type="update_component", payload={"rollout": False})

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is False


async def test_no_rollout_in_progress_once_it_finished(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _completed(svc, project="p1", task_type="refresh_project", payload={"force_clone": False})
    await record_reconciliation("p1", [], project_wide=True, read_seconds_ago=0)

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 0
    assert pending["rollout_in_progress"] is False


async def test_a_running_task_that_rolls_nothing_out_is_not_reported(orm_db):
    """Anders zou een slaapstand of een kloon een uitrol aankondigen die niet gebeurt."""
    svc = _svc()
    # Drift op dezelfde deployment: dan dekt de scope hem, en zegt alleen het taaktype nee.
    await _deferred_image(svc, "d1")
    other = await _create(svc, project="p1", deployment="d1", task_type="sleep_deployment", payload={"a": 1})
    await svc.start_task(other["task_id"])

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is False


async def test_a_running_rollout_in_another_project_is_not_reported(orm_db):
    svc = _svc()
    await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    refresh = await _create(svc, project="p2", deployment=None, task_type="refresh_project", payload={"f": False})
    await svc.start_task(refresh["task_id"])

    assert (await svc.get_deferred_rollouts("p1"))["rollout_in_progress"] is False


async def _age(task_id: str, hours: int) -> None:
    async with session_scope() as session:
        await session.execute(
            update(AsyncTask)
            .where(AsyncTask.id == uuid.UUID(task_id))
            .values(completed_at=func.now() - func.make_interval(0, 0, 0, 0, hours))
        )


async def test_cleanup_keeps_a_deferred_rollout_that_was_never_rolled_out(orm_db):
    """Drift that disappears after a week is exactly the silent drift this must surface."""
    svc = _svc()
    row = await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _age(row["task_id"], 200)

    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 0
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1


async def test_cleanup_removes_a_deferred_rollout_once_it_was_reconciled(orm_db):
    svc = _svc()
    deferred = await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _age(deferred["task_id"], 200)
    await record_reconciliation("p1", [], project_wide=True, read_seconds_ago=0)

    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 1


async def test_cleanup_keeps_a_deferred_rollout_whose_deployment_was_not_reconciled(orm_db):
    svc = _svc()
    kept = await _deferred_image(svc, "d2")
    cleared = await _deferred_image(svc, "d1")
    await _age(kept["task_id"], 200)
    await _age(cleared["task_id"], 200)
    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)

    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 1
    assert await svc.get_task(kept["task_id"]) is not None


async def test_cleanup_keeps_a_failed_rollout_that_was_never_rolled_out(orm_db):
    """Its row is the only record that the project file runs ahead of the cluster (RC-585)."""
    svc = _svc()
    row = await _failed_rollout(svc, deployment_names=["d1"])
    await _age(row["task_id"], 200)

    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 0
    assert (await svc.get_deferred_rollouts("p1"))["failed"] == 1
    assert (await svc.get_task(row["task_id"]))["payload"] == {"deployment_names": ["d1"]}


async def test_cleanup_removes_a_failed_rollout_once_it_was_reconciled(orm_db):
    svc = _svc()
    row = await _failed_rollout(svc, deployment_names=["d1"])
    await _age(row["task_id"], 200)
    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)

    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 1


# ---------------------------------------------------------------------------
# Twee vensters (RC-282): de kop van een afgeronde taak blijft, zijn werkgegevens niet.
# ---------------------------------------------------------------------------


async def test_cleanup_empties_the_work_data_and_keeps_the_header(orm_db):
    """Wie de wijziging startte moet na het korte venster nog te lezen zijn."""
    svc = _svc()
    created = await svc.create_task(
        task_type="update_image",
        project_name="p1",
        deployment_name="d1",
        cluster="c1",
        payload={"image": "nginx:1"},
        created_by="iemand@rijksoverheid.nl",
    )
    await svc.update_progress(
        created["task_id"], subtasks=[{"id": "a", "name": "stap"}], logs=["regel"], events=[{"e": 1}]
    )
    await svc.complete_task(created["task_id"], result={"status": "succeeded"})
    await _age(created["task_id"], 2)

    assert await svc.cleanup_old_tasks(retention_hours=1, header_retention_days=90) == 0

    task = await svc.get_task(created["task_id"])
    assert task is not None
    assert task["task_type"] == "update_image"
    assert task["project_name"] == "p1"
    assert task["deployment_name"] == "d1"
    assert task["cluster"] == "c1"
    assert task["created_by"] == "iemand@rijksoverheid.nl"
    assert task["status"] == "completed"
    assert task["completed_at"]
    assert task["payload"] == {}
    assert task["logs"] is None
    assert task["subtasks"] == []
    assert task["events"] is None
    assert task["result"] is None
    assert task["current_step"] is None
    assert task["details_purged_at"]

    # Tweede ronde: de markering houdt dezelfde rij buiten de pas, dus hij wordt niet
    # elk uur opnieuw herschreven.
    purged_at = task["details_purged_at"]
    assert await svc.cleanup_old_tasks(retention_hours=1, header_retention_days=90) == 0
    assert (await svc.get_task(created["task_id"]))["details_purged_at"] == purged_at


async def test_cleanup_empties_the_error_message_of_a_failed_task(orm_db):
    """De fouttekst is de exceptie van de handler en kan dus zijn invoer dragen.

    Wat de kop over de uitkomst zegt is ``status``, en die blijft.
    """
    svc = _svc()
    created = await _create(svc)
    await svc.fail_task(
        created["task_id"],
        error_message="restore naar postgres://u:geheim@db.extern/zad mislukt",
        attempt_count=3,
        max_attempts=3,
    )
    await _age(created["task_id"], 2)

    assert await svc.cleanup_old_tasks(retention_hours=1, header_retention_days=90) == 0

    task = await svc.get_task(created["task_id"])
    assert task["status"] == "failed"
    assert task["error_message"] is None
    assert task["payload"] == {}
    # fail_project zet dezelfde tekst ook in current_step, dus die hoort mee leeg.
    assert task["current_step"] is None


async def test_cleanup_deletes_the_header_after_the_long_window(orm_db):
    svc = _svc()
    created = await _completed(svc, project="p1", task_type="upsert_deployment", payload={"image": "nginx:1"})
    await _age(created["task_id"], 91 * 24)

    assert await svc.cleanup_old_tasks(retention_hours=1, header_retention_days=90) == 1
    assert await svc.get_task(created["task_id"]) is None


async def test_cleanup_keeps_the_work_data_of_a_deferred_rollout(orm_db):
    """Wat een taak uitgesteld maakt staat in zijn payload, dus die blijft ook heel."""
    svc = _svc()
    row = await _completed(svc, project="p1", task_type="add_component", payload={"name": "web", "rollout": False})
    await _age(row["task_id"], 91 * 24)

    assert await svc.cleanup_old_tasks(retention_hours=1, header_retention_days=90) == 0

    task = await svc.get_task(row["task_id"])
    assert task["payload"] == {"name": "web", "rollout": False}
    assert task["details_purged_at"] is None
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1


async def test_get_task_with_an_id_that_is_no_uuid_is_none(orm_db):
    """Faalconditie: uuid.UUID gooit ValueError, en de voortgangsroute geeft dan een 500 (aanvalsproef 24-10)."""
    svc = _svc()
    assert await svc.get_task("geen-uuid") is None
    assert await svc.get_task("1' OR 1=1") is None


async def _failed_delete(svc, *, project: str, deployment: str | None, task_type: str = "delete_deployment"):
    row = await _create(svc, project=project, deployment=deployment, task_type=task_type, payload={"x": 1})
    await svc.fail_task(row["task_id"], error_message="git weg", attempt_count=3, max_attempts=3)
    return row


async def test_find_failed_deletes_gives_the_newest_per_scope(orm_db):
    """A delete that failed twice is one piece of work that did not get done (RC-608)."""
    svc = _svc()
    await _failed_delete(svc, project="p1", deployment="pr-1")
    newest = await _failed_delete(svc, project="p1", deployment="pr-1")
    await _failed_delete(svc, project="p1", deployment=None, task_type="delete_project")

    found = await svc.find_failed_deletes(within_days=7)

    assert [(task["task_type"], task["deployment_name"]) for task in found] == [
        ("delete_deployment", "pr-1"),
        ("delete_project", None),
    ]
    assert found[0]["task_id"] == newest["task_id"]


async def test_find_failed_deletes_leaves_out_what_is_too_old_or_not_a_delete(orm_db):
    svc = _svc()
    old = await _failed_delete(svc, project="p1", deployment="pr-1")
    await _age(old["task_id"], 8 * 24)
    recent = await _failed_delete(svc, project="p2", deployment="pr-2")
    other_type = await _create(svc, project="p3", deployment="pr-3", task_type="update_image")
    await svc.fail_task(other_type["task_id"], error_message="weg", attempt_count=3, max_attempts=3)
    other_cluster = await _create(svc, project="p4", deployment="pr-4", task_type="delete_deployment", cluster="c2")
    await svc.fail_task(other_cluster["task_id"], error_message="weg", attempt_count=3, max_attempts=3)
    completed = await _completed(svc, project="p5", deployment="pr-5", task_type="delete_deployment", payload={})

    found = await svc.find_failed_deletes(within_days=7)

    assert [task["task_id"] for task in found] == [recent["task_id"]]
    assert completed["task_id"] not in [task["task_id"] for task in found]


async def test_find_tasks_since_sees_a_recreate_that_already_finished(orm_db):
    """An open task alone does not answer "has anything happened since" (RC-608)."""
    svc = _svc()
    failed = await _failed_delete(svc, project="p1", deployment="pr-1")
    recreate = await _completed(svc, project="p1", deployment="pr-1", task_type="upsert_deployment", payload={})

    since = await svc.find_tasks_since("p1", datetime.fromisoformat(failed["created_at"]))

    assert [task["task_id"] for task in since] == [recreate["task_id"]]


# ---------------------------------------------------------------------------
# A waiting rollout gives way to a newer one that covers it, before it ever started
# (RC-645): generating manifests and committing for work a newer round redoes is a
# whole round for nothing.
# ---------------------------------------------------------------------------


async def _rollout(svc, *, project="p1", deployment_names=None, rollout=True, cluster="c1"):
    return await _create(
        svc,
        project=project,
        deployment=None,
        task_type="rollout_project",
        payload={"project_name": project, "deployment_names": deployment_names, "rollout": rollout},
        cluster=cluster,
    )


async def test_claim_strikes_waiting_rollout_covered_by_newer_one(orm_db):
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1"])
    newer = await _rollout(svc, deployment_names=["d1", "d2"])

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == newer["task_id"]

    struck = await svc.get_task(older["task_id"])
    assert struck["status"] == "completed"
    assert struck["result"] == superseded_result(
        supersede_message("queued", task_id=newer["task_id"], task_type="rollout_project", project_name="p1"),
        task_id=newer["task_id"],
        task_type="rollout_project",
        project_name="p1",
    )
    assert struck["claimed_by"] is None
    assert struck["claimed_at"] is None
    assert struck["started_at"] is None


async def test_claim_strikes_a_chain_and_claims_the_newest(orm_db):
    svc = _svc()
    first = await _rollout(svc, deployment_names=["d1"])
    second = await _rollout(svc, deployment_names=["d1", "d2"])
    third = await _rollout(svc, deployment_names=["d1", "d2", "d3"])

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == third["task_id"]

    for struck_id in (first["task_id"], second["task_id"]):
        struck = await svc.get_task(struck_id)
        assert struck["status"] == "completed"
        assert struck["result"]["superseded_by"]["task_id"] == third["task_id"]


async def test_claim_strikes_a_waiting_rollout_for_a_project_wide_newer_one(orm_db):
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1"])
    newer = await _rollout(svc, deployment_names=None)

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == newer["task_id"]
    assert (await svc.get_task(older["task_id"]))["status"] == "completed"


async def test_claim_keeps_waiting_rollout_when_newer_is_narrower(orm_db):
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1", "d2"])
    await _rollout(svc, deployment_names=["d1"])

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == older["task_id"]
    assert claimed["result"] is None


async def test_claim_keeps_a_deferred_waiting_rollout(orm_db):
    """A deferred round is cheap: it writes nothing to the cluster to begin with."""
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1"], rollout=False)
    await _rollout(svc, deployment_names=["d1", "d2"])

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == older["task_id"]


async def test_claim_does_not_strike_for_a_deferred_newer_rollout(orm_db):
    """A newer round that deliberately does not deploy rolls nothing out, so it covers nothing."""
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1"])
    await _rollout(svc, deployment_names=["d1", "d2"], rollout=False)

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == older["task_id"]


async def test_claim_does_not_strike_for_a_newer_task_of_another_type(orm_db):
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1"])
    await _create(svc, project="p1", deployment=None, task_type="refresh_project", payload={})

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == older["task_id"]


async def test_claim_does_not_strike_a_candidate_of_another_type(orm_db):
    svc = _svc()
    older = await _create(
        svc, project="p1", deployment=None, task_type="add_component", payload={"deployment_names": ["d1"]}
    )
    await _rollout(svc, deployment_names=None)

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == older["task_id"]


async def test_claim_does_not_strike_across_projects(orm_db):
    svc = _svc()
    older = await _rollout(svc, project="p1", deployment_names=["d1"])
    await _rollout(svc, project="p2", deployment_names=None)

    claimed = await svc.claim_next_task(cluster="c1")
    assert claimed["task_id"] == older["task_id"]


async def test_concurrent_claims_strike_once_and_claim_once(orm_db):
    svc = _svc()
    older = await _rollout(svc, deployment_names=["d1"])
    newer = await _rollout(svc, deployment_names=["d1", "d2"])

    first, second = await asyncio.gather(svc.claim_next_task(cluster="c1"), svc.claim_next_task(cluster="c1"))

    claimed_ids = {task["task_id"] for task in (first, second) if task is not None}
    assert claimed_ids == {newer["task_id"]}
    struck = await svc.get_task(older["task_id"])
    assert struck["status"] == "completed"
    assert struck["result"]["superseded_by"]["task_id"] == newer["task_id"]


async def test_a_struck_off_rollout_does_not_count_as_waiting_to_be_rolled_out(orm_db):
    """The newer round covers its deployments by definition, so there is no drift to report."""
    svc = _svc()
    await _rollout(svc, deployment_names=["d1"])
    await _rollout(svc, deployment_names=["d1", "d2"])
    await svc.claim_next_task(cluster="c1")

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_create_task_does_not_hand_out_a_running_rollout(orm_db):
    """A running rollout may already have read the project file, so a change needs its own task."""
    svc = _svc()
    running = await _rollout(svc, deployment_names=["d1"])
    await svc.claim_next_task(cluster="c1")
    await svc.start_task(running["task_id"])

    again = await _rollout(svc, deployment_names=["d1"])
    assert again["task_id"] != running["task_id"]
    assert again["status"] == "pending"


async def test_create_task_dedups_a_rollout_that_is_still_waiting(orm_db):
    """A waiting rollout has read nothing yet, so the same change joins it."""
    svc = _svc()
    first = await _rollout(svc, deployment_names=["d1"])
    again = await _rollout(svc, deployment_names=["d1"])

    assert again["task_id"] == first["task_id"]


async def test_release_task_only_touches_own_active_row(orm_db):
    """The hand-over on shutdown writes one row: this instance's, still in flight.

    The attempt count stays as it is, because a restart is not a failed attempt. A row
    another instance already recovered, a pending row and a finished row stay untouched.
    """
    svc = _svc()
    mine = await _create(svc, deployment="d-mine")
    await svc.claim_next_task(cluster="c1")
    await svc.start_task(mine["task_id"])

    assert await svc.release_task(mine["task_id"]) is True
    released = await svc.get_task(mine["task_id"])
    assert released["status"] == "pending"
    assert released["claimed_by"] is None
    assert released["claimed_at"] is None
    assert released["attempt_count"] == 0
    assert released["error_message"] == HANDOVER_MESSAGE

    # Claimed by another pod: the stale recovery there already recovered the row.
    other = await _create(svc, deployment="d-other")
    async with session_scope() as session:
        await session.execute(
            update(AsyncTask)
            .where(AsyncTask.id == uuid.UUID(other["task_id"]))
            .values(status="running", claimed_by="another-pod")
        )
    assert await svc.release_task(other["task_id"]) is False
    assert (await svc.get_task(other["task_id"]))["status"] == "running"

    queued = await _create(svc, deployment="d-queued")
    assert await svc.release_task(queued["task_id"]) is False
    assert (await svc.get_task(queued["task_id"]))["status"] == "pending"

    done = await _create(svc, deployment="d-done")
    await svc.complete_task(done["task_id"], {"status": "success"})
    assert await svc.release_task(done["task_id"]) is False
    assert (await svc.get_task(done["task_id"]))["status"] == "completed"


async def test_released_task_is_claimable_again(orm_db):
    """After the hand-over the next worker picks the same task up."""
    svc = _svc()
    created = await _create(svc)
    await svc.claim_next_task(cluster="c1")
    await svc.start_task(created["task_id"])
    await svc.release_task(created["task_id"])

    again = await svc.claim_next_task(cluster="c1")
    assert again is not None
    assert again["task_id"] == created["task_id"]
    assert again["attempt_count"] == 0


# ---------------------------------------------------------------------------
# A cancelled rollout leaves the same drift behind as a failed one, and it takes
# the rollouts it struck off with it.
# ---------------------------------------------------------------------------


async def _cancelled_rollout(svc, *, project="p1", deployment_names=None):
    row = await _rollout(svc, project=project, deployment_names=deployment_names)
    assert await svc.cancel_pending_task(row["task_id"]) is True
    return row


async def test_a_cancelled_rollout_counts_as_not_rolled_out(orm_db):
    svc = _svc()
    await _cancelled_rollout(svc, deployment_names=["d1"])

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 1
    assert pending["task_types"] == ["rollout_project"]
    assert pending["since"] is not None
    # "failed" stays what went wrong; a cancelled round was asked to stop.
    assert pending["failed"] == 0


async def test_a_cancelled_rollout_with_empty_scope_does_not_count(orm_db):
    """A write the cluster had nothing to do for cannot be running behind."""
    svc = _svc()
    await _cancelled_rollout(svc, deployment_names=[])

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_a_cancelled_rollout_stops_counting_once_its_deployment_was_processed(orm_db):
    svc = _svc()
    await _cancelled_rollout(svc, deployment_names=["d1"])
    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)

    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_a_rollout_struck_off_for_a_cancelled_one_stays_reported(orm_db):
    """The taker-over covered the struck-off scope, so cancelling it reports both."""
    svc = _svc()
    blocking = await _rollout(svc, deployment_names=["d2"])
    await svc.claim_next_task(cluster="c1")
    await svc.start_task(blocking["task_id"])

    struck = await _rollout(svc, deployment_names=["d1"])
    taker = await _rollout(svc, deployment_names=None)

    # The claim strikes the narrow one off; the project-wide one stays blocked by d2.
    assert await svc.claim_next_task(cluster="c1") is None
    assert (await svc.get_task(struck["task_id"]))["result"]["superseded_by"]["task_id"] == taker["task_id"]

    assert await svc.cancel_pending_task(taker["task_id"]) is True

    pending = await svc.get_deferred_rollouts("p1")
    assert pending["count"] == 1
    assert pending["rollout_in_progress"] is False

    # The taker is project-wide, so d1 is in its scope and a run over the project clears it.
    await record_reconciliation("p1", [], project_wide=True, read_seconds_ago=0)
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0


async def test_cleanup_keeps_a_cancelled_rollout_until_reconciled(orm_db):
    svc = _svc()
    row = await _cancelled_rollout(svc, deployment_names=["d1"])
    await _age(row["task_id"], 200)

    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 0
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 1

    await record_reconciliation("p1", ["d1"], project_wide=False, read_seconds_ago=0)
    assert await svc.cleanup_old_tasks(retention_hours=168, header_retention_days=7) == 1


async def test_cancel_pending_task_leaves_a_claimed_task_alone(orm_db):
    """The status sits in the UPDATE, so a cancel never overwrites a task already on its way."""
    svc = _svc()
    row = await _rollout(svc, deployment_names=["d1"])
    await svc.claim_next_task(cluster="c1")

    assert await svc.cancel_pending_task(row["task_id"]) is False
    assert (await svc.get_task(row["task_id"]))["status"] == "claimed"
    assert (await svc.get_deferred_rollouts("p1"))["count"] == 0
