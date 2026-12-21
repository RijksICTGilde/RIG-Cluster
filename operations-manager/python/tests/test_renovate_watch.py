"""Tests for scripts/renovate_watch.py.

The script opens or updates one issue when Renovate fails or its token is about to expire.
`gh` and the network are mocked, so these tests never reach GitHub.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import renovate_watch as watch  # noqa: E402

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def test_fourteen_days_left_is_fourteen() -> None:
    assert watch.days_until_expiry("2026-12-28 12:00:00 UTC", now=NOW) == 14


def test_one_day_more_is_fifteen() -> None:
    assert watch.days_until_expiry("2026-12-29 12:00:00 UTC", now=NOW) == 15


def test_a_past_date_is_negative() -> None:
    assert watch.days_until_expiry("2026-12-10 12:00:00 UTC", now=NOW) == -4


def test_a_missing_header_is_none() -> None:
    assert watch.days_until_expiry(None, now=NOW) is None
    assert watch.days_until_expiry("", now=NOW) is None


class _FakeResponse:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_: object) -> bool:
        return False


def test_token_expiration_reads_the_header_from_rate_limit() -> None:
    headers = {watch.EXPIRATION_HEADER: "2026-12-28 12:00:00 UTC"}
    with patch.object(watch, "urlopen", return_value=_FakeResponse(headers)) as urlopen:
        assert watch.token_expiration("placeholder") == "2026-12-28 12:00:00 UTC"

    request = urlopen.call_args.args[0]
    assert request.full_url == watch.RATE_LIMIT_URL
    assert request.get_header("Authorization") == "Bearer placeholder"


def test_token_expiration_without_the_header_is_none() -> None:
    with patch.object(watch, "urlopen", return_value=_FakeResponse({})):
        assert watch.token_expiration("placeholder") is None


def test_a_401_on_rate_limit_means_the_token_is_invalid() -> None:
    error = HTTPError(watch.RATE_LIMIT_URL, 401, "Unauthorized", hdrs=None, fp=None)
    with patch.object(watch, "urlopen", side_effect=error), pytest.raises(watch.TokenInvalidError):
        watch.token_expiration("placeholder")


def test_another_http_error_propagates() -> None:
    error = HTTPError(watch.RATE_LIMIT_URL, 500, "Server Error", hdrs=None, fp=None)
    with patch.object(watch, "urlopen", side_effect=error), pytest.raises(HTTPError):
        watch.token_expiration("placeholder")


def test_a_failing_gh_command_raises_with_its_stderr() -> None:
    completed = subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="boom")
    with patch.object(watch.subprocess, "run", return_value=completed), pytest.raises(RuntimeError, match="boom"):
        watch.find_open_issue()


def _fake_gh(
    existing_issue: int | None,
) -> tuple[list[list[str]], Callable[..., subprocess.CompletedProcess[str]]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        stdout = f"{existing_issue}\n" if existing_issue is not None and argv[1:3] == ["issue", "list"] else ""
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    return calls, run


def test_an_open_issue_gets_a_comment_and_no_second_issue() -> None:
    calls, run = _fake_gh(existing_issue=42)
    with patch.object(watch.subprocess, "run", side_effect=run):
        watch.open_or_update_issue("Renovate run failed: https://example.test/run/1")

    assert calls[0][:3] == ["gh", "issue", "list"]
    assert calls[1][:4] == ["gh", "issue", "comment", "42"]
    assert not any("create" in call for call in calls), "a second issue was opened"


def test_without_an_open_issue_one_is_created_with_the_fixed_title_and_label() -> None:
    calls, run = _fake_gh(existing_issue=None)
    body = "Renovate run failed: https://example.test/run/1"
    with patch.object(watch.subprocess, "run", side_effect=run):
        watch.open_or_update_issue(body)

    create = next(call for call in calls if call[1:3] == ["issue", "create"])
    assert watch.ISSUE_TITLE in create
    assert watch.ISSUE_LABEL in create
    assert body in create
    assert any(call[1:3] == ["label", "create"] for call in calls), "the missing label was not created"


def test_an_invalid_token_is_reported_and_fails(monkeypatch) -> None:
    monkeypatch.setenv("RENOVATE_TOKEN", "placeholder")
    with (
        patch.object(watch, "token_expiration", side_effect=watch.TokenInvalidError),
        patch.object(watch, "open_or_update_issue") as report,
    ):
        assert watch.main([]) == 1
    report.assert_called_once()


def test_a_soon_expiring_token_is_reported(monkeypatch) -> None:
    monkeypatch.setenv("RENOVATE_TOKEN", "placeholder")
    with (
        patch.object(watch, "token_expiration", return_value="2026-12-20 12:00:00 UTC"),
        patch.object(watch, "days_until_expiry", return_value=5),
        patch.object(watch, "open_or_update_issue") as report,
    ):
        assert watch.main([]) == 0
    report.assert_called_once()
    assert "2026-12-20" in report.call_args.args[0], "the issue body does not name the expiry date"


def test_a_token_far_from_expiry_is_silent(monkeypatch) -> None:
    monkeypatch.setenv("RENOVATE_TOKEN", "placeholder")
    with (
        patch.object(watch, "token_expiration", return_value="2030-01-01 00:00:00 UTC"),
        patch.object(watch, "open_or_update_issue") as report,
    ):
        assert watch.main([]) == 0
    report.assert_not_called()


def test_a_token_without_an_expiry_header_is_ignored(monkeypatch) -> None:
    monkeypatch.setenv("RENOVATE_TOKEN", "placeholder")
    with (
        patch.object(watch, "token_expiration", return_value=None),
        patch.object(watch, "open_or_update_issue") as report,
    ):
        assert watch.main([]) == 0
    report.assert_not_called()


def test_the_failure_flag_reports_the_run_url(monkeypatch) -> None:
    monkeypatch.delenv("RENOVATE_TOKEN", raising=False)
    with patch.object(watch, "open_or_update_issue") as report:
        assert watch.main(["--failure", "https://example.test/run/1"]) == 0
    assert "https://example.test/run/1" in report.call_args.args[0]


def test_a_missing_token_fails_without_calling_the_api(monkeypatch, capsys) -> None:
    monkeypatch.delenv("RENOVATE_TOKEN", raising=False)
    with (
        patch.object(watch, "token_expiration") as expiry,
        patch.object(watch, "open_or_update_issue") as report,
    ):
        assert watch.main([]) == 1
    expiry.assert_not_called()
    report.assert_not_called()
    assert "RENOVATE_TOKEN" in capsys.readouterr().err


def test_an_invalid_token_is_never_printed(monkeypatch, capsys) -> None:
    secret = "ghp_this-value-must-not-leak"
    monkeypatch.setenv("RENOVATE_TOKEN", secret)
    with (
        patch.object(watch, "token_expiration", side_effect=watch.TokenInvalidError),
        patch.object(watch, "open_or_update_issue") as report,
    ):
        assert watch.main([]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert secret not in report.call_args.args[0]
