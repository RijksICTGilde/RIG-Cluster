"""Move existing projects to a post-quantum project key, one portion at a time.

The rotation itself is not here: this is a loop around the existing route
``POST /api/v2/projects/{project}/:rotate-project-key``, which already makes a new key pair,
re-encrypts every field, moves the Kopia password and processes the project. See
``features/projectsleutel-vervangen.md``.

A project is work when ``config.age-public-key`` does not start with ``age1pq1``. New keys are
post-quantum from the moment OPI carries ``pyrage.pq``, so this is only for what already
existed.

``rotate-project-keys-to-pq.py`` next to this file is the entry point; see ``scripts/README.md``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from key_rotation import project_files  # type: ignore[reportMissingImports]

#: A project key that starts with this is already post-quantum.
PQ_PUBLIC_KEY_PREFIX = "age1pq1"

#: How long to wait for one rotation. A rotation re-encrypts every field and then processes the
#: project, which is the slow half.
TASK_TIMEOUT_SECONDS = 900

#: Between two polls of ``/api/tasks/{id}``.
POLL_SECONDS = 5


@dataclass(frozen=True)
class Project:
    """A project file and the key it currently carries."""

    name: str
    path: Path
    public_key: str

    @property
    def is_post_quantum(self) -> bool:
        return self.public_key.startswith(PQ_PUBLIC_KEY_PREFIX)


def read_project(path: Path) -> Project | None:
    """The project in this file, or None when it is not a project file."""
    try:
        document = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as error:
        print(f"WARN could not read {path}: {error}", file=sys.stderr)
        return None
    if not isinstance(document, dict) or "name" not in document:
        return None
    config = document.get("config") or {}
    return Project(
        name=str(document["name"]),
        path=path,
        public_key=str(config.get("age-public-key") or ""),
    )


def classic_projects(directory: Path, wanted: list[str] | None = None) -> list[Project]:
    """The projects still on a classic key, in a stable order.

    ``wanted`` keeps only those names, and a name that is not there is an error rather than an
    empty round: a typo in ``--project`` would otherwise read as "already done".
    """
    found = [project for path in project_files(directory) if (project := read_project(path))]
    if wanted is not None:
        by_name = {project.name: project for project in found}
        missing = [name for name in wanted if name not in by_name]
        if missing:
            raise SystemExit(f"FAIL no project file for: {', '.join(missing)}")
        found = [by_name[name] for name in wanted]
    return [project for project in found if not project.is_post_quantum]


def _request(base_url: str, path: str, token: str, *, method: str = "GET") -> tuple[int, dict]:
    request = urllib.request.Request(  # noqa: S310  # the base url is given by the operator
        f"{base_url.rstrip('/')}{path}",
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        body = error.read().decode(errors="replace")
        try:
            return error.code, json.loads(body)
        except json.JSONDecodeError:
            return error.code, {"detail": body}


def start_rotation(base_url: str, token: str, project: str) -> str:
    """Ask for the rotation and return the task id."""
    status, body = _request(base_url, f"/api/v2/projects/{project}/:rotate-project-key", token, method="POST")
    if status not in (200, 202):
        raise SystemExit(f"FAIL {project}: rotation refused with HTTP {status}: {body.get('detail') or body}")
    task_id = body.get("task_id") or (body.get("task") or {}).get("id")
    if not task_id:
        raise SystemExit(f"FAIL {project}: no task_id in the answer: {body}")
    return str(task_id)


def wait_for_rotation(base_url: str, token: str, project: str, task_id: str) -> dict:
    """Poll until the task ends, and return its result. Raises on failure or timeout.

    ``GET /api/tasks/{id}`` answers 202 while the task is pending, claimed or running and only
    200 once it is terminal. And a terminal envelope with status ``completed`` can still cover a
    failed operation: the real outcome sits in ``result.status`` and in the subtasks. Same
    contract as ``tests/e2e/helpers/sandbox_api.py``.
    """
    deadline = time.monotonic() + TASK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        status, body = _request(base_url, f"/api/tasks/{task_id}", token)
        if status == 200:
            return _terminal_result(project, task_id, body)
        if status != 202:
            raise SystemExit(f"FAIL {project}: task {task_id} unreadable, HTTP {status}: {body.get('detail') or body}")
        time.sleep(POLL_SECONDS)
    raise SystemExit(f"FAIL {project}: task {task_id} still not done after {TASK_TIMEOUT_SECONDS}s")


def _terminal_result(project: str, task_id: str, body: dict) -> dict:
    """The result of a finished task, or a hard stop with the real error."""
    state = str(body.get("status") or body.get("state") or "").lower()
    if state not in ("completed", "success", "succeeded"):
        raise SystemExit(
            f"FAIL {project}: task {task_id} ended as {state}: {body.get('error_message') or body.get('error') or body}"
        )
    result = body.get("result") or {}
    if result.get("status") == "failed":
        error = body.get("error_message") or result.get("error") or "unknown error"
        raise SystemExit(f"FAIL {project}: task {task_id} reports a failed operation: {error}")
    for subtask in body.get("subtasks") or []:
        if subtask.get("status") == "failed":
            error = subtask.get("error") or "unknown error"
            raise SystemExit(f"FAIL {project}: task {task_id} subtask '{subtask.get('name')}' failed: {error}")
    return result


def report(project: Project, result: dict) -> None:
    """What the rotation did, in field paths and never in values."""
    public_key = str(result.get("public_key") or "")
    rotated = result.get("rotated_fields") or []
    skipped = result.get("skipped_fields") or []
    kind = "post-quantum" if public_key.startswith(PQ_PUBLIC_KEY_PREFIX) else "NOT post-quantum"
    print(f"  new key: {public_key[: len(PQ_PUBLIC_KEY_PREFIX)]}... ({kind}, {len(public_key)} chars)")
    print(f"  rotated {len(rotated)} field(s): {', '.join(map(str, rotated)) or '-'}")
    print(f"  skipped {len(skipped)} field(s) (platform key): {', '.join(map(str, skipped)) or '-'}")
    if not public_key.startswith(PQ_PUBLIC_KEY_PREFIX):
        raise SystemExit(f"FAIL {project.name}: the new key is not post-quantum, stopping")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Move projects that still hold a classic AGE key to a post-quantum one, in portions.",
    )
    parser.add_argument(
        "--projects",
        required=True,
        type=Path,
        help="the projects directory of a LOCAL CLONE of the projects repo, read only to see which key a project holds",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ZAD_BASE_URL", ""),
        help="the OPI base url, or ZAD_BASE_URL",
    )
    parser.add_argument(
        "--limit",
        required=True,
        type=int,
        help=(
            "how many projects to convert in this portion. Deliberately required: every rotation processes "
            "the project again. The whole portion has to fit inside one step-up window (five minutes, and it "
            "does not slide), so 1 is the practical value: a second project runs into a 403 "
            "urn:zad:step-up-required"
        ),
    )
    parser.add_argument(
        "--project",
        action="append",
        default=None,
        metavar="NAME",
        help="only this project; repeatable",
    )
    parser.add_argument("--dry-run", action="store_true", help="say what it would convert and stop")
    return parser


def main_rotate_to_pq(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if arguments.limit < 1:
        print("FAIL --limit must be 1 or more", file=sys.stderr)
        return 2
    if not arguments.projects.is_dir():
        print(f"FAIL not a directory: {arguments.projects}", file=sys.stderr)
        return 2

    work = classic_projects(arguments.projects, arguments.project)
    if not work:
        print("Nothing to do: every project selected already holds a post-quantum key.")
        return 0

    portion = work[: arguments.limit]
    print(f"{len(work)} project(s) still on a classic key; this portion does {len(portion)}:")
    for project in portion:
        print(f"  - {project.name}")
    if len(work) > len(portion):
        print(f"({len(work) - len(portion)} left for a next portion.)")

    if arguments.dry_run:
        print("\nDry run, nothing called.")
        return 0

    if not arguments.base_url:
        print("FAIL no --base-url and no ZAD_BASE_URL", file=sys.stderr)
        return 2
    token = os.environ.get("ZAD_TOKEN", "")
    if not token:
        print("FAIL no ZAD_TOKEN: the route wants a platform admin token and a fresh step-up", file=sys.stderr)
        return 2

    for number, project in enumerate(portion, start=1):
        print(f"\n[{number}/{len(portion)}] {project.name}")
        task_id = start_rotation(arguments.base_url, token, project.name)
        print(f"  task {task_id}, waiting")
        report(project, wait_for_rotation(arguments.base_url, token, project.name, task_id))

    print(f"\nDone: {len(portion)} project(s) converted.")
    return 0
