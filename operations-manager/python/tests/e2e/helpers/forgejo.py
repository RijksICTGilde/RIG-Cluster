"""
Forgejo verification helper for sandbox E2E tests.

The Operations Manager commits every project definition to the `zad-projects`
git repo hosted in Forgejo. That committed file is the primary "did it actually
work?" signal for the sandbox flows: after a UI create the file must appear,
after an API component-add it must contain the new component, and after a UI
delete it must be gone.

This client talks to the Forgejo HTTP API with basic auth. It is intentionally small and
does not clone the repo. Reading is what most tests need; ``commit_project_yaml`` is the
one write, for a test that has to measure what OPI does with a file a tenant edited itself.
"""

from __future__ import annotations

import base64
import datetime
import io
import time
from typing import TYPE_CHECKING

import httpx
from ruamel.yaml import YAML

if TYPE_CHECKING:
    from collections.abc import Callable


#: How many commits per page, and how many pages ``project_file_history`` reads at most.
_HISTORY_PAGE_SIZE = 50
_MAX_HISTORY_PAGES = 20


def _commit_time(commit: dict) -> datetime.datetime | None:
    """The commit moment as a timezone-aware datetime, or None when Forgejo gave none."""
    moment = ((commit.get("commit") or {}).get("committer") or {}).get("date")
    if not moment:
        return None
    return datetime.datetime.fromisoformat(moment)


class ForgejoClient:
    """Client for verifying, and editing, project files in the Forgejo zad-projects repo."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        repo: str,
        *,
        branch: str = "main",
        verify_ssl: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.repo = repo.strip("/")
        self.branch = branch
        self._auth = (username, password)
        self._verify = verify_ssl

    def _project_path(self, project_name: str) -> str:
        return f"projects/{project_name}.yaml"

    def _contents_url(self, project_name: str) -> str:
        return f"{self.base_url}/api/v1/repos/{self.repo}/raw/{self._project_path(project_name)}?ref={self.branch}"

    def _projects_dir_url(self) -> str:
        return f"{self.base_url}/api/v1/repos/{self.repo}/contents/projects?ref={self.branch}"

    def _get_with_retry(self, url: str, *, attempts: int = 3) -> httpx.Response:
        """GET ``url``, retrying a read timeout: Forgejo is slow under cluster load."""
        last_error: httpx.TimeoutException | None = None
        for attempt in range(attempts):
            try:
                with httpx.Client(verify=self._verify, timeout=30.0) as client:
                    return client.get(url, auth=self._auth)
            except httpx.TimeoutException as exc:
                last_error = exc
                time.sleep(2 * (attempt + 1))
        raise AssertionError(f"Forgejo kept timing out on {url} after {attempts} attempts") from last_error

    def list_project_names(self) -> set[str]:
        """Return the set of project names (file basenames without .yaml) in the repo."""
        # A listing of the whole directory is the slowest read here, and a loaded sandbox
        # Forgejo times it out; without a retry that fails the create of any sandbox test.
        response = self._get_with_retry(self._projects_dir_url())
        if response.status_code == 404:
            return set()
        response.raise_for_status()
        entries = response.json()
        return {
            entry["name"].removesuffix(".yaml")
            for entry in entries
            if isinstance(entry, dict) and entry.get("name", "").endswith(".yaml")
        }

    def project_commits(self, project_name: str) -> list[dict]:
        """Every commit on this project file, newest first; empty when there is no file.

        Forgejo returns commits newest first, so the last page carries the oldest.
        """
        commits: list[dict] = []
        for page in range(1, _MAX_HISTORY_PAGES + 1):
            url = (
                f"{self.base_url}/api/v1/repos/{self.repo}/commits"
                f"?path={self._project_path(project_name)}&sha={self.branch}"
                f"&stat=false&verification=false&files=false&limit={_HISTORY_PAGE_SIZE}&page={page}"
            )
            response = self._get_with_retry(url)
            if response.status_code in (404, 409):
                return []
            response.raise_for_status()
            batch = response.json()
            commits.extend(batch)
            if len(batch) < _HISTORY_PAGE_SIZE:
                break
        return commits

    def project_file_history(self, project_name: str) -> tuple[datetime.datetime | None, datetime.datetime | None]:
        """The first and the last commit moment of this project file, or ``(None, None)``.

        The first is when the project was created (what the sandbox sweep measures age on),
        the last when it was changed (what the sweep reads "still in use" from).
        """
        commits = self.project_commits(project_name)
        if not commits:
            return None, None
        return _commit_time(commits[-1]), _commit_time(commits[0])

    def get_project_file(self, project_name: str) -> str | None:
        """Return the raw YAML text of the project file, or None if it does not exist."""
        with httpx.Client(verify=self._verify, timeout=30.0) as client:
            response = client.get(self._contents_url(project_name), auth=self._auth)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.text

    def project_file_exists(self, project_name: str) -> bool:
        return self.get_project_file(project_name) is not None

    def get_project_yaml(self, project_name: str) -> dict | None:
        """Return the parsed project file as a dict, or None if it does not exist."""
        text = self.get_project_file(project_name)
        if text is None:
            return None
        yaml = YAML(typ="safe")
        return yaml.load(io.StringIO(text))

    def commit_project_yaml(self, project_name: str, mutate: Callable[[dict], None], message: str) -> None:
        """Read the project file, let *mutate* change it, and commit it back on the branch."""
        contents = f"{self.base_url}/api/v1/repos/{self.repo}/contents/{self._project_path(project_name)}"
        yaml = YAML(typ="safe")
        with httpx.Client(verify=self._verify, timeout=60.0) as client:
            meta = client.get(f"{contents}?ref={self.branch}", auth=self._auth)
            meta.raise_for_status()
            blob = meta.json()
            data = yaml.load(io.StringIO(base64.b64decode(blob["content"]).decode()))
            mutate(data)
            written = io.StringIO()
            yaml.dump(data, written)
            put = client.put(
                contents,
                json={
                    "content": base64.b64encode(written.getvalue().encode()).decode(),
                    "sha": blob["sha"],
                    "message": message,
                    "branch": self.branch,
                },
                auth=self._auth,
            )
            put.raise_for_status()

    def get_first_deployment_name(self, project_name: str) -> str:
        """Return the name of the first deployment in the project file."""
        data = self.get_project_yaml(project_name)
        if not data:
            raise AssertionError(f"Project file for '{project_name}' not found in Forgejo")
        deployments = data.get("deployments") or []
        if not deployments:
            raise AssertionError(f"Project '{project_name}' has no deployments in its file")
        return deployments[0]["name"]

    def component_names(self, project_name: str) -> list[str]:
        """Return the top-level component names declared in the project file."""
        data = self.get_project_yaml(project_name)
        if not data:
            return []
        return [c.get("name") for c in (data.get("components") or []) if c.get("name")]

    def wait_for_project_file(self, project_name: str, *, timeout: float = 120.0, interval: float = 3.0) -> bool:
        """Poll until the project file exists, returning True, or False on timeout.

        Project creation is an async task, so the commit lands a few seconds after
        the wizard submit returns.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.project_file_exists(project_name):
                return True
            time.sleep(interval)
        return self.project_file_exists(project_name)

    def wait_for_project_gone(self, project_name: str, *, timeout: float = 120.0, interval: float = 3.0) -> bool:
        """Poll until the project file no longer exists, returning True, or False on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.project_file_exists(project_name):
                return True
            time.sleep(interval)
        return not self.project_file_exists(project_name)

    def wait_for_condition(
        self,
        project_name: str,
        predicate,
        *,
        timeout: float = 120.0,
        interval: float = 3.0,
    ) -> dict | None:
        """Poll the parsed project YAML until predicate(data) is truthy.

        Returns the YAML data that satisfied the predicate, or None on timeout.
        The predicate receives the parsed dict (never None). Commits land
        asynchronously after UI/API mutations, hence the polling.
        """
        deadline = time.monotonic() + timeout
        while True:
            data = self.get_project_yaml(project_name)
            if data is not None and predicate(data):
                return data
            if time.monotonic() >= deadline:
                return None
            time.sleep(interval)

    def wait_for_component(
        self, project_name: str, component_name: str, *, timeout: float = 120.0, interval: float = 3.0
    ) -> bool:
        """Poll until the named component appears in the project file, returning True, or False on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if component_name in self.component_names(project_name):
                return True
            time.sleep(interval)
        return component_name in self.component_names(project_name)
