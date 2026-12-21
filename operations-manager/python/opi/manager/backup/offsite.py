"""Copy a project's Kopia backup repository to the platform's offsite bucket.

The backups themselves land on storage inside the cluster; this copies the finished
repository to a bucket outside it, so losing the cluster or its storage does not lose the
backups. One copy per project, because a project has one repository: the prefix is
``{cluster}/{namespace}`` and all its deployments share it.

A failing copy does not fail the backup run that triggered it. The local backup succeeded,
and the signals that the copy did not happen are the ERROR here and the gauge in
``opi/services/offsite_backup_report.py``.
"""

from __future__ import annotations

import logging
from typing import Any

from opi.connectors.kopia import (
    KopiaConnectionError,
    KopiaExecutionError,
    KopiaRepositoryConfig,
    create_kopia_connector,
)
from opi.connectors.kubectl import KubectlConnectionError, KubectlExecutionError
from opi.connectors.minio_mc import (
    MinioConnectionError,
    MinioExecutionError,
    MinioValidationError,
    create_minio_connector,
)
from opi.core.config import settings
from opi.manager.backup.base import BackupConfig, BackupLockBusyError, BaseBackupManager, utc_now
from opi.services.offsite_backup_report import record_offsite_sync
from opi.services.project_file_handler import create_project_file_handler

logger = logging.getLogger(__name__)

#: Shown on the task when the copy did not happen.
OFFSITE_SYNC_FAILED = "Offsite-kopie van de backups is niet gelukt"

#: The mc alias for the offsite destination.
OFFSITE_ALIAS = "offsite-backup"


def offsite_is_configured() -> bool:
    """Whether this cluster has an offsite destination at all."""
    return bool(settings.OFFSITE_S3_ENDPOINT and settings.OFFSITE_S3_BUCKET)


def offsite_enabled(project_data: dict[str, Any]) -> bool:
    """Whether this project's repository is copied offsite on this cluster."""
    if not offsite_is_configured():
        return False
    return bool(create_project_file_handler().extract_backup_config(project_data)["offsite"])


def offsite_destination(prefix: str) -> KopiaRepositoryConfig:
    """Where the copy of the repository on ``prefix`` goes.

    The password is the source repository's, which the copy carries along; it is set here
    only because a repository config holds one.
    """
    return KopiaRepositoryConfig(
        s3_endpoint=settings.OFFSITE_S3_ENDPOINT,
        s3_bucket=settings.OFFSITE_S3_BUCKET,
        s3_access_key=settings.OFFSITE_S3_ACCESS_KEY,
        s3_secret_key=settings.OFFSITE_S3_SECRET_KEY,
        s3_prefix=prefix,
        password="",
        use_tls=settings.OFFSITE_S3_USE_TLS,
    )


async def sync_project_offsite(project_name: str, cluster: str, namespace: str) -> bool:
    """Copy this project's backup repository offsite; False when the copy did not happen.

    Takes the backup lock, so no backup pod writes into the repository while it is read.
    """
    manager = BaseBackupManager(config=BackupConfig.from_settings())
    try:
        source = await manager.repository_config(project_name, cluster, namespace)
    except (KubectlConnectionError, KubectlExecutionError, ValueError) as e:
        logger.error("Offsite copy of %s skipped: could not derive the repository password: %s", project_name, e)
        return False

    try:
        async with manager.lock:
            copied = await create_kopia_connector().sync_to_s3(
                source,
                offsite_destination(source.s3_prefix),
                timeout=settings.BACKUP_TIMEOUT_SECONDS,
            )
    except BackupLockBusyError:
        logger.error("Offsite copy of %s skipped: the backup lock stayed held", project_name)
        return False
    except (KopiaConnectionError, KopiaExecutionError) as e:
        logger.error("Offsite copy of %s failed: %s", project_name, e)
        return False

    if not copied:
        logger.error("Offsite copy of %s skipped: no backup repository on %s", project_name, source.s3_prefix)
        return False

    record_offsite_sync(project_name, utc_now())
    return True


async def remove_offsite_prefix(prefix: str) -> bool:
    """Remove this project's prefix from the offsite bucket; False when that did not work.

    Over S3 and not per snapshot: the copy runs without ``--delete``, so a repository
    whose snapshots are deleted still leaves its blobs behind. True when this cluster has
    no offsite destination, because then there is nothing there to remove.
    """
    if not offsite_is_configured():
        return True

    connector = create_minio_connector()
    reachable = await connector.configure_alias(
        OFFSITE_ALIAS,
        settings.OFFSITE_S3_ENDPOINT,
        settings.OFFSITE_S3_ACCESS_KEY,
        settings.OFFSITE_S3_SECRET_KEY,
        secure=settings.OFFSITE_S3_USE_TLS,
    )
    if not reachable:
        logger.error("Could not reach the offsite destination to remove %s", prefix)
        return False

    try:
        result = await connector.remove_prefix(OFFSITE_ALIAS, settings.OFFSITE_S3_BUCKET, prefix)
    except (MinioConnectionError, MinioExecutionError, MinioValidationError) as e:
        logger.error("Could not remove %s from the offsite bucket: %s", prefix, e)
        return False

    return result["status"] in ("removed", "not_found")
