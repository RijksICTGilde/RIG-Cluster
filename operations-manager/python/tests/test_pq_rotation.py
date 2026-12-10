"""Tests for scripts/pq_rotation.py: the batch script behind ``rotate-project-keys-to-pq.py``.

The actual key rotation is the existing ``:rotate-project-key`` route; this module is the LOOP
around it, so what matters here is the loop's own logic: which projects still count as classic,
how a portion is carved out of the work, and that an HTTP failure or a task that never finishes
stops the run loudly instead of being read as "done" or silently skipped.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import pq_rotation as tool  # noqa: E402

PQ_KEY = "age1pq1" + "z" * 50
CLASSIC_KEY = "age1" + "y" * 50


def _project_file(directory: Path, name: str, public_key: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    body = f"name: {name}\n"
    if public_key is not None:
        body += f"config:\n  age-public-key: {public_key}\n"
    path = directory / f"{name}.yaml"
    path.write_text(body)
    return path


class TestClassicProjects:
    def test_a_classic_project_is_selected(self, tmp_path: Path) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        assert [project.name for project in tool.classic_projects(tmp_path)] == ["een"]

    def test_a_post_quantum_project_is_not_work(self, tmp_path: Path) -> None:
        _project_file(tmp_path, "een", PQ_KEY)
        assert tool.classic_projects(tmp_path) == []

    def test_a_project_without_a_key_yet_counts_as_classic(self, tmp_path: Path) -> None:
        """An empty key is not the PQ prefix either, so it is still work, not an error."""
        _project_file(tmp_path, "een")
        assert [project.name for project in tool.classic_projects(tmp_path)] == ["een"]

    def test_a_named_selection_keeps_only_those_projects(self, tmp_path: Path) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        _project_file(tmp_path, "twee", CLASSIC_KEY)
        assert [project.name for project in tool.classic_projects(tmp_path, ["twee"])] == ["twee"]

    def test_an_unknown_name_in_the_selection_is_a_hard_error(self, tmp_path: Path) -> None:
        """A typo in --project must not read as "nothing to do": it names a different project."""
        _project_file(tmp_path, "een", CLASSIC_KEY)
        with pytest.raises(SystemExit, match="no project file for: typo"):
            tool.classic_projects(tmp_path, ["typo"])

    def test_a_file_without_a_name_field_is_not_a_project(self, tmp_path: Path) -> None:
        (tmp_path / "not-a-project.yaml").write_text("just: a mapping\n")
        assert tool.classic_projects(tmp_path) == []

    def test_an_unreadable_file_is_skipped_with_a_warning(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        (tmp_path / "broken.yaml").write_text("not: [valid: yaml")
        assert tool.classic_projects(tmp_path) == []
        assert "WARN could not read" in capsys.readouterr().err


class TestStartRotation:
    def test_returns_the_task_id_on_success(self) -> None:
        with patch.object(tool, "_request", return_value=(202, {"task_id": "task-1"})):
            assert tool.start_rotation("https://zad.example", "tok", "een") == "task-1"

    def test_a_refusal_status_is_a_hard_stop(self) -> None:
        with (
            patch.object(tool, "_request", return_value=(403, {"detail": "not allowed"})),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.start_rotation("https://zad.example", "tok", "een")
        assert "refused with HTTP 403: not allowed" in str(excinfo.value)

    def test_a_success_status_without_a_task_id_is_a_hard_stop(self) -> None:
        with patch.object(tool, "_request", return_value=(200, {})), pytest.raises(SystemExit) as excinfo:
            tool.start_rotation("https://zad.example", "tok", "een")
        assert "no task_id in the answer" in str(excinfo.value)


class TestWaitForRotation:
    def test_returns_the_result_once_the_task_completes(self) -> None:
        with patch.object(tool, "_request", return_value=(200, {"status": "completed", "result": {"ok": True}})):
            assert tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1") == {"ok": True}

    def test_a_202_does_not_end_the_loop(self) -> None:
        """202 is "still running" and 200 is "terminal" (``opi/api/task_router.py``). Reading a
        202 as the end made every real rotation stop right after its start.
        """
        answers = [
            (202, {"status": "pending"}),
            (202, {"status": "running"}),
            (200, {"status": "completed", "result": {"ok": True}}),
        ]
        with (
            patch.object(tool, "_request", side_effect=answers) as request,
            patch.object(tool, "POLL_SECONDS", 0.01),
        ):
            assert tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1") == {"ok": True}
        assert request.call_count == 3

    def test_a_completed_envelope_over_a_failed_operation_is_a_hard_stop(self) -> None:
        body = {"status": "completed", "result": {"status": "failed"}, "error_message": "kek weg"}
        with (
            patch.object(tool, "_request", return_value=(200, body)),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1")
        assert "reports a failed operation: kek weg" in str(excinfo.value)

    def test_a_failed_subtask_is_a_hard_stop(self) -> None:
        body = {
            "status": "completed",
            "subtasks": [{"name": "process-project", "status": "failed", "error": "git dicht"}],
        }
        with (
            patch.object(tool, "_request", return_value=(200, body)),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1")
        assert "subtask 'process-project' failed: git dicht" in str(excinfo.value)

    def test_a_failed_task_is_a_hard_stop(self) -> None:
        with (
            patch.object(tool, "_request", return_value=(200, {"status": "failed", "error": "boom"})),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1")
        assert "task task-1 ended as failed: boom" in str(excinfo.value)

    def test_an_unreadable_task_is_a_hard_stop(self) -> None:
        with (
            patch.object(tool, "_request", return_value=(500, {"detail": "oops"})),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1")
        assert "task-1 unreadable, HTTP 500: oops" in str(excinfo.value)

    def test_a_task_that_never_finishes_times_out(self) -> None:
        with (
            patch.object(tool, "_request", return_value=(202, {"status": "running"})),
            patch.object(tool, "TASK_TIMEOUT_SECONDS", 0.05),
            patch.object(tool, "POLL_SECONDS", 0.01),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.wait_for_rotation("https://zad.example", "tok", "een", "task-1")
        assert "still not done after" in str(excinfo.value)


class TestReport:
    def test_a_post_quantum_key_is_accepted_and_summarised(self, capsys: pytest.CaptureFixture) -> None:
        project = tool.Project(name="een", path=Path("een.yaml"), public_key=CLASSIC_KEY)
        result = {"public_key": PQ_KEY, "rotated_fields": ["a", "b"], "skipped_fields": ["c"]}

        tool.report(project, result)

        printed = capsys.readouterr().out
        assert "(post-quantum" in printed
        assert "rotated 2 field(s): a, b" in printed
        assert "skipped 1 field(s) (platform key): c" in printed

    def test_a_classic_new_key_is_a_hard_stop(self) -> None:
        """The whole point of the script: a rotation that did not come out PQ must not be
        reported as success, even though the underlying route itself succeeded.
        """
        project = tool.Project(name="een", path=Path("een.yaml"), public_key=CLASSIC_KEY)
        result = {"public_key": CLASSIC_KEY}

        with pytest.raises(SystemExit) as excinfo:
            tool.report(project, result)
        assert "the new key is not post-quantum" in str(excinfo.value)


class TestMainRotateToPq:
    def test_a_dry_run_lists_the_portion_and_calls_nothing(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        _project_file(tmp_path, "twee", CLASSIC_KEY)

        with patch.object(tool, "start_rotation") as starter:
            code = tool.main_rotate_to_pq(["--projects", str(tmp_path), "--limit", "1", "--dry-run"])

        assert code == 0
        starter.assert_not_called()
        printed = capsys.readouterr().out
        assert "this portion does 1:" in printed
        assert "(1 left for a next portion.)" in printed

    def test_nothing_to_do_when_every_selected_project_is_already_post_quantum(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        _project_file(tmp_path, "een", PQ_KEY)

        code = tool.main_rotate_to_pq(["--projects", str(tmp_path), "--limit", "5"])

        assert code == 0
        assert "Nothing to do" in capsys.readouterr().out

    def test_a_limit_below_one_is_refused(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        code = tool.main_rotate_to_pq(["--projects", str(tmp_path), "--limit", "0"])

        assert code == 2
        assert "--limit must be 1 or more" in capsys.readouterr().err

    def test_a_missing_projects_directory_is_refused(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        code = tool.main_rotate_to_pq(["--projects", str(tmp_path / "typo"), "--limit", "1"])

        assert code == 2
        assert "FAIL not a directory" in capsys.readouterr().err

    def test_without_a_base_url_the_real_run_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        monkeypatch.delenv("ZAD_BASE_URL", raising=False)

        code = tool.main_rotate_to_pq(["--projects", str(tmp_path), "--limit", "1"])

        assert code == 2
        assert "no --base-url and no ZAD_BASE_URL" in capsys.readouterr().err

    def test_without_a_token_the_real_run_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        monkeypatch.delenv("ZAD_TOKEN", raising=False)

        code = tool.main_rotate_to_pq(
            ["--projects", str(tmp_path), "--limit", "1", "--base-url", "https://zad.example"]
        )

        assert code == 2
        assert "no ZAD_TOKEN" in capsys.readouterr().err

    def test_the_happy_path_converts_the_whole_portion_and_reports_each_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        _project_file(tmp_path, "twee", CLASSIC_KEY)
        monkeypatch.setenv("ZAD_TOKEN", "tok")

        with (
            patch.object(tool, "start_rotation", side_effect=["task-1", "task-2"]) as starter,
            patch.object(
                tool,
                "wait_for_rotation",
                return_value={"public_key": PQ_KEY, "rotated_fields": ["x"], "skipped_fields": []},
            ),
        ):
            code = tool.main_rotate_to_pq(
                ["--projects", str(tmp_path), "--limit", "2", "--base-url", "https://zad.example"]
            )

        assert code == 0
        assert starter.call_count == 2
        assert "Done: 2 project(s) converted." in capsys.readouterr().out

    def test_a_limit_smaller_than_the_work_only_touches_its_own_portion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _project_file(tmp_path, "een", CLASSIC_KEY)
        _project_file(tmp_path, "twee", CLASSIC_KEY)
        monkeypatch.setenv("ZAD_TOKEN", "tok")

        with (
            patch.object(tool, "start_rotation", return_value="task-1") as starter,
            patch.object(
                tool,
                "wait_for_rotation",
                return_value={"public_key": PQ_KEY, "rotated_fields": [], "skipped_fields": []},
            ),
        ):
            code = tool.main_rotate_to_pq(
                ["--projects", str(tmp_path), "--limit", "1", "--base-url", "https://zad.example"]
            )

        assert code == 0
        assert starter.call_count == 1
        assert starter.call_args.args[2] == "een", "projects are converted in a stable order"

    def test_a_failure_partway_through_the_portion_stops_the_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """The second project's failure must not be swallowed so the first looks like the
        whole portion succeeded.
        """
        _project_file(tmp_path, "een", CLASSIC_KEY)
        _project_file(tmp_path, "twee", CLASSIC_KEY)
        monkeypatch.setenv("ZAD_TOKEN", "tok")

        with (
            patch.object(tool, "start_rotation", side_effect=["task-1", "task-2"]),
            patch.object(
                tool,
                "wait_for_rotation",
                side_effect=[
                    {"public_key": PQ_KEY, "rotated_fields": [], "skipped_fields": []},
                    SystemExit("FAIL twee: task task-2 ended as failed: boom"),
                ],
            ),
            pytest.raises(SystemExit) as excinfo,
        ):
            tool.main_rotate_to_pq(["--projects", str(tmp_path), "--limit", "2", "--base-url", "https://zad.example"])

        assert "task-2 ended as failed" in str(excinfo.value)
        assert "Done: 2 project(s) converted." not in capsys.readouterr().out
