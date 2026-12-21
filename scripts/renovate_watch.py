#!/usr/bin/env python3
"""Report a stalled Renovate or a token that is about to expire.

The workflow runs it before the Renovate action to check the token's expiry, and after it
with `--failure <run-url>` to report any failed run. It never prints the token value.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import UTC, datetime
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ISSUE_TITLE = "Renovate needs attention"
ISSUE_LABEL = "renovate-watch"
ISSUE_LABEL_COLOR = "B60205"
EXPIRY_WARNING_DAYS = 14
RATE_LIMIT_URL = "https://api.github.com/rate_limit"
EXPIRATION_HEADER = "github-authentication-token-expiration"
TIMEOUT_SECONDS = 30
EXPIRATION_FORMAT = "%Y-%m-%d %H:%M:%S"


class TokenInvalidError(Exception):
    """The GitHub API answered 401 for the token."""


def _run_gh(arguments: list[str]) -> str:
    """Run a `gh` command and return its stdout; raise with its stderr on failure."""
    completed = subprocess.run(  # noqa: S603
        ["gh", *arguments],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"gh {' '.join(arguments)} failed: {completed.stderr.strip()}")
    return completed.stdout


def find_open_issue() -> int | None:
    output = _run_gh(
        [
            "issue",
            "list",
            "--label",
            ISSUE_LABEL,
            "--state",
            "open",
            "--json",
            "number",
            "--jq",
            ".[0].number // empty",
        ]
    )
    number = output.strip()
    return int(number) if number else None


def ensure_label() -> None:
    _run_gh(
        [
            "label",
            "create",
            ISSUE_LABEL,
            "--color",
            ISSUE_LABEL_COLOR,
            "--description",
            "Renovate stopped running or its token is about to expire",
            "--force",
        ]
    )


def open_or_update_issue(body: str) -> None:
    """Comment on the open watch issue, or open it when there is none."""
    number = find_open_issue()
    if number is not None:
        _run_gh(["issue", "comment", str(number), "--body", body])
        return
    ensure_label()
    _run_gh(["issue", "create", "--title", ISSUE_TITLE, "--label", ISSUE_LABEL, "--body", body])


def token_expiration(token: str) -> str | None:
    """The token-expiration header from the rate_limit call, or None when it is absent.

    Raises:
        TokenInvalidError: When the API answers 401, so the caller can report an invalid token.
    """
    request = Request(
        RATE_LIMIT_URL,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310  # the URL is a constant
            return response.headers.get(EXPIRATION_HEADER)
    except HTTPError as error:
        if error.code == HTTPStatus.UNAUTHORIZED:
            raise TokenInvalidError from error
        raise


def parse_expiration(value: str) -> datetime:
    """Parse the header's `YYYY-MM-DD HH:MM:SS UTC` value into an aware datetime."""
    stamp = value.strip().removesuffix("UTC").strip()
    return datetime.strptime(stamp, EXPIRATION_FORMAT).replace(tzinfo=UTC)


def days_until_expiry(header: str | None, *, now: datetime | None = None) -> int | None:
    if not header:
        return None
    current = now or datetime.now(UTC)
    return (parse_expiration(header) - current).days


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report a stalled Renovate or an expiring token.")
    parser.add_argument("--failure", metavar="RUN_URL", help="report a failed run with this URL")
    arguments = parser.parse_args(argv)

    if arguments.failure:
        open_or_update_issue(f"Renovate run failed: {arguments.failure}")
        return 0

    token = os.environ.get("RENOVATE_TOKEN")
    if not token:
        print("RENOVATE_TOKEN is not set", file=sys.stderr)
        return 1

    try:
        expiration = token_expiration(token)
    except TokenInvalidError:
        open_or_update_issue("RENOVATE_TOKEN is invalid (401). Replace it and run the workflow again.")
        return 1

    days = days_until_expiry(expiration)
    if days is not None and days < EXPIRY_WARNING_DAYS:
        expires = parse_expiration(expiration)
        open_or_update_issue(
            f"RENOVATE_TOKEN expires on {expires:%Y-%m-%d}, in {days} days. Replace it in time."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
