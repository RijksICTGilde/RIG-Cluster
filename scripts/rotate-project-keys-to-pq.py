"""Move existing projects to a post-quantum project key, in portions.

    uv run --project operations-manager/python python scripts/rotate-project-keys-to-pq.py \
        --projects <clone>/projects --limit 1 --dry-run
    read -rsp 'platform admin token: ' ZAD_TOKEN && export ZAD_TOKEN
    uv run --project operations-manager/python python scripts/rotate-project-keys-to-pq.py \
        --projects <clone>/projects --base-url https://zad.sandbox.rijksapp.dev --limit 1

It calls the existing ``:rotate-project-key`` route per project and waits for the task. The
clone is read only, to see which key a project still holds.

The logic lives in ``pq_rotation.py`` next to this file; see ``scripts/README.md``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pq_rotation import main_rotate_to_pq  # type: ignore[reportMissingImports]

if __name__ == "__main__":
    raise SystemExit(main_rotate_to_pq())
