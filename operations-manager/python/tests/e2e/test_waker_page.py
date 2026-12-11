"""Playwright tests for the script on the sleep-mode waker page (``images/zad-waker``).

The page polls ``/__zad/status`` every two seconds and swaps panels on what it reads. That
logic only exists in the browser, so a text search in the HTML proves nothing about it:
these tests run the real waker binary, open its real page, and script the status answers
with ``page.route`` so every transition is deterministic.

What they cover is the fallback added in RC-555: when the waker releases an expired wake
its state goes back to ``idle``, and a tab that was already open has to offer the start
again instead of spinning forever. The ``idle`` that only means "the click has not arrived
yet" must leave the page alone, which is the second test here.

They skip when no usable Go toolchain is present, since the page comes from the binary. A
checkout carries no ``web/assets`` (the Dockerfile's Node stage fills it), so ``nldd-button``
does not upgrade here and the start is pressed with ``element.click()``. That the real
button is reachable and operable is measured on the sandbox, in
``test_sandbox_sleep_mode.py``.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Page, Route

pytestmark = [pytest.mark.e2e]

_WAKER_DIR = Path(__file__).resolve().parents[4] / "images" / "zad-waker"
_APP_TITLE = "Demo"


class _FakeOpi(BaseHTTPRequestHandler):
    """Stands in for OPI so the waker's own wake call and poll do not hang or retry."""

    def do_POST(self) -> None:
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        body = b'{"state": "starting", "sleep_state": "waking"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class _ScriptedStatus:
    """The status the page reads, plus what it asked for and what the button sent."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.state = "idle"
        self.answered: list[str] = []
        self.wakes = 0

    def handle_status(self, route: Route) -> None:
        state = self.state
        self.answered.append(state)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"state": state, "title": _APP_TITLE, "description": "", "mode": self.mode, "elapsed": 1}),
        )

    def handle_wake(self, route: Route) -> None:
        self.wakes += 1
        route.fulfill(status=202, body="")

    def answered_count(self, state: str) -> int:
        return self.answered.count(state)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for(page: Page, condition: Callable[[], bool], what: str, timeout_s: float = 20) -> None:
    """Poll a local condition while letting Playwright run its route handlers."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return
        page.wait_for_timeout(200)
    raise AssertionError(f"timed out after {timeout_s}s waiting for {what}")


@pytest.fixture(scope="module")
def waker_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    go = shutil.which("go")
    if go is None or subprocess.run([go, "version"], capture_output=True).returncode != 0:
        pytest.skip("no usable Go toolchain, so the waker binary cannot be built")
    binary = tmp_path_factory.mktemp("zad-waker") / "zad-waker"
    build = subprocess.run([go, "build", "-o", str(binary), "."], cwd=_WAKER_DIR, capture_output=True, text=True)
    assert build.returncode == 0, build.stderr
    return binary


@contextmanager
def _running_waker(binary: Path, mode: str) -> Iterator[str]:
    opi = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpi)
    Thread(target=opi.serve_forever, daemon=True).start()
    port = _free_port()
    env = {
        "ZAD_PORT": str(port),
        "ZAD_WAKE_MODE": mode,
        "ZAD_PROJECT": "demo",
        "ZAD_DEPLOYMENT": "web",
        "ZAD_APP_TITLE": _APP_TITLE,
        "ZAD_API_URL": f"http://127.0.0.1:{opi.server_address[1]}",
    }
    proc = subprocess.Popen([str(binary)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            raise AssertionError("the waker never started listening")
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(10)
        opi.shutdown()
        opi.server_close()


def _press_start(page: Page) -> None:
    page.evaluate("document.getElementById('wake-btn').click()")


def _open_page(page: Page, url: str, mode: str) -> _ScriptedStatus:
    status = _ScriptedStatus(mode)
    page.route("**/__zad/status", status.handle_status)
    page.route("**/__zad/wake", status.handle_wake)
    page.goto(url, wait_until="domcontentloaded")
    return status


def test_confirm_offers_the_button_again_after_an_expired_wake(waker_binary: Path, page: Page) -> None:
    """The tab stayed on the spinner until the visitor reloaded; now the button comes back."""
    with _running_waker(waker_binary, "confirm") as url:
        status = _open_page(page, url, "confirm")
        _press_start(page)
        assert page.locator("#loading").is_visible(), "the click should open the loading panel"
        _wait_for(page, lambda: status.wakes == 1, "the click's wake call")

        status.state = "waking"
        _wait_for(page, lambda: status.answered_count("waking") >= 1, "a poll that reads waking")
        status.state = "idle"

        _wait_for(page, lambda: page.locator("#confirm").is_visible(), "the confirm panel to come back")
        assert not page.locator("#loading").is_visible(), "the loading panel should be closed again"
        # The swap happens inside the live region, so a screen reader hears it; the title
        # follows data-titel and the focus does not jump.
        live_region = page.locator("#toestand[role=status]")
        assert "staat in slaapstand" in (live_region.inner_text() or ""), live_region.inner_text()
        assert page.title() == f"{_APP_TITLE} staat in slaapstand", page.title()
        assert page.evaluate("document.activeElement === document.body"), "the fallback moved the focus"

        _press_start(page)
        _wait_for(page, lambda: status.wakes == 2, "a second wake call from the button that came back")


def test_confirm_keeps_waiting_while_the_click_is_still_on_its_way(waker_binary: Path, page: Page) -> None:
    """An idle that only means the POST has not arrived yet must not undo the spinner."""
    with _running_waker(waker_binary, "confirm") as url:
        status = _open_page(page, url, "confirm")
        _press_start(page)

        _wait_for(page, lambda: status.answered_count("idle") >= 2, "two polls that read idle")
        assert page.locator("#loading").is_visible(), "the page should still be waiting for the app"
        assert not page.locator("#confirm").is_visible(), "an idle before the first waking is no fallback"


def test_auto_reloads_after_an_expired_wake(waker_binary: Path, page: Page) -> None:
    """In auto mode the GET starts the next wake, so the fallback is a reload."""
    with _running_waker(waker_binary, "auto") as url:
        status = _open_page(page, url, "auto")
        assert page.locator("#loading").is_visible(), "auto mode opens on the loading panel"
        page.evaluate("window.__beforeFallback = true")

        status.state = "waking"
        _wait_for(page, lambda: status.answered_count("waking") >= 1, "a poll that reads waking")
        status.state = "idle"

        _wait_for(page, lambda: not page.evaluate("!!window.__beforeFallback"), "the page to reload")
