"""Fixed test values for the images the platform deploys.

Here and not in conftest, so a test that asserts one of these values can import it without
importing conftest.
"""

from __future__ import annotations

#: Raising a version in an images.yaml must touch no golden file and no assert, so the
#: tests render these instead. The SHAPE is kept (a digest stays a digest, `latest` stays
#: `latest`): behaviour hangs on it, such as the waker's imagePullPolicy.
TEST_IMAGES = {
    "oauth2-proxy": "quay.io/oauth2-proxy/oauth2-proxy:v0.0.0-test",
    "web-application-firewall": f"ghcr.io/minbzk/base-images/web-application-firewall:0.0.0-test@sha256:{'0' * 64}",
    "openbao": "openbao/openbao:0.0.0-test",
    "zad-waker": f"ghcr.io/minbzk/base-images/zad-waker@sha256:{'2' * 64}",
    "kopia": "ghcr.io/minbzk/base-images/kopia:latest",
    "rig-backup": f"ghcr.io/minbzk/base-images/rig-backup@sha256:{'1' * 64}",
    "pgweb": "sosedoff/pgweb:0.0.0-test",
    "dbgate": "dbgate/dbgate:0.0.0-test",
    "postgres-17": "ghcr.io/cloudnative-pg/postgresql:17.0",
    "postgres-18": "ghcr.io/cloudnative-pg/postgresql:18.0",
}

#: Which setting takes its default from which images.yaml entry (see opi/core/config.py).
#: Those defaults are already resolved when config is imported, so the fixture re-sets them.
IMAGE_SETTINGS = {
    "OPENBAO_IMAGE": "openbao",
    "BACKUP_IMAGE": "rig-backup",
    "SLEEP_MODE_WAKER_IMAGE": "zad-waker",
    "DB_CONSOLE_PGWEB_IMAGE": "pgweb",
    "DB_CONSOLE_DBGATE_IMAGE": "dbgate",
}
