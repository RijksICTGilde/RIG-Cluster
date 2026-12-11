"""
Backup module for RIG Cluster Operations Manager.

This module provides backup functionality for various resource types:
- PVC (Persistent Volume Claim) backups via Kopia
- Database backups (PostgreSQL) via pg_dump + Kopia
- Bucket backups (MinIO) via mc mirror + Kopia or mc mirror (unencrypted)

Backward compatibility:
All classes previously in backup_manager.py are re-exported here,
so existing imports continue to work.
"""

from opi.core.backup_constants import ResourceType
from opi.manager.backup.base import (
    BackupConfig,
    BackupLock,
    BackupLockBusyError,
    BackupResult,
    BackupStatus,
    BaseBackupManager,
    RestoreResult,
    SnapshotInfo,
    get_backup_bucket_name,
    utc_now,
)
from opi.manager.backup.bucket_backup import (
    BucketBackupManager,
    BucketBackupResult,
    BucketRestoreResult,
    create_bucket_backup_manager,
)
from opi.manager.backup.database_backup import (
    DatabaseBackupManager,
    DatabaseBackupResult,
    DatabaseRestoreResult,
    create_database_backup_manager,
)
from opi.manager.backup.pvc_backup import (
    BackupManager,
    PVCBackupManager,
    create_backup_manager,
)
from opi.manager.backup.runs import (
    backup_run_items,
    backup_run_items_for_restore,
    backup_run_source_deployments,
    clone_backup_items,
    group_snapshots_into_runs,
)
from opi.utils.naming import normalize_bucket_name

__all__ = [
    "BackupConfig",
    "BackupLock",
    "BackupLockBusyError",
    "BackupManager",
    "BackupResult",
    "BackupStatus",
    "BaseBackupManager",
    "BucketBackupManager",
    "BucketBackupResult",
    "BucketRestoreResult",
    "DatabaseBackupManager",
    "DatabaseBackupResult",
    "DatabaseRestoreResult",
    "PVCBackupManager",
    "ResourceType",
    "RestoreResult",
    "SnapshotInfo",
    "backup_run_items",
    "backup_run_items_for_restore",
    "backup_run_source_deployments",
    "clone_backup_items",
    "create_backup_manager",
    "create_bucket_backup_manager",
    "create_database_backup_manager",
    "get_backup_bucket_name",
    "group_snapshots_into_runs",
    "normalize_bucket_name",
    "utc_now",
]
