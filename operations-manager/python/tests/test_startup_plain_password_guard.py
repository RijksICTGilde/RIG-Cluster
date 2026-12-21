"""Outside local and the sandbox, OPI refuses to start with a ``plain:`` password setting.

The prefix marks a value as deliberately unencrypted and is a sandbox convention: on staging
and production the secret stands bare in the SOPS-encrypted env secret. A ``plain:`` there is
a leftover from a sandbox config, so the pod refuses to start rather than run on with it.
"""

from __future__ import annotations

import logging

import anyio
import opi.core.probe_server
import opi.runtime.startup.startup
import pytest
from opi.core.config import settings
from opi.runtime.startup.startup import PLAIN_GUARDED_SETTINGS, refuse_plain_passwords_outside_development
from opi.server import lifespan
from opi.utils.age import AGE_BLOCK_BEGIN, AGE_BLOCK_END, PLAIN_PREFIX

SECRET = "very-secret-password"
PLAIN_VALUE = f"{PLAIN_PREFIX}{SECRET}"
AGE_BLOCK = f"{AGE_BLOCK_BEGIN}\nY2lwaGVydGV4dA==\n{AGE_BLOCK_END}"


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> None:
    """A settings object that is neither local nor the sandbox, with all five settings empty."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    for name in PLAIN_GUARDED_SETTINGS:
        monkeypatch.setattr(settings, name, "")


@pytest.mark.parametrize("name", PLAIN_GUARDED_SETTINGS)
def test_each_guarded_setting_refuses_a_plain_value(
    name: str, production: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, name, PLAIN_VALUE)

    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError, match=name) as raised:
        refuse_plain_passwords_outside_development()

    assert SECRET not in str(raised.value)
    assert SECRET not in caplog.text


def test_every_carrying_setting_is_named(production: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PROJECT_REPO_PASSWORD", PLAIN_VALUE)
    monkeypatch.setattr(settings, "REGISTRY_PASSWORD", PLAIN_VALUE)

    with pytest.raises(RuntimeError) as raised:
        refuse_plain_passwords_outside_development()

    assert "PROJECT_REPO_PASSWORD" in str(raised.value)
    assert "REGISTRY_PASSWORD" in str(raised.value)


def test_a_leading_space_does_not_slip_past(production: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PROJECT_REPO_PASSWORD", f" {PLAIN_VALUE}")

    with pytest.raises(RuntimeError, match="PROJECT_REPO_PASSWORD"):
        refuse_plain_passwords_outside_development()


@pytest.mark.parametrize(
    "value",
    ["base64+age:Y2lwaGVydGV4dA==", AGE_BLOCK, SECRET, "", None],
    ids=["base64+age", "age-block", "bare", "empty", "unset"],
)
def test_every_other_form_passes(value: str | None, production: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PLAIN_GUARDED_SETTINGS:
        monkeypatch.setattr(settings, name, value)

    refuse_plain_passwords_outside_development()


@pytest.mark.parametrize("environment", ["local", "sandboxed-local"])
def test_development_environments_allow_plain(
    environment: str, production: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    for name in PLAIN_GUARDED_SETTINGS:
        monkeypatch.setattr(settings, name, PLAIN_VALUE)

    refuse_plain_passwords_outside_development()


def test_the_lifespan_runs_the_guard_before_the_probe_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pod must not become Ready when the guard refuses."""

    def refuse() -> None:
        raise RuntimeError("guard refused")

    def probe_started() -> None:
        raise AssertionError("the probe server started before the guard ran")

    monkeypatch.setattr(opi.runtime.startup.startup, "refuse_plain_passwords_outside_development", refuse)
    monkeypatch.setattr(opi.core.probe_server, "start_probe_server", probe_started)

    with pytest.raises(RuntimeError, match="guard refused"):
        anyio.run(_enter_lifespan, lifespan)


async def _enter_lifespan(lifespan_factory: object) -> None:
    async with lifespan_factory(None):  # type: ignore[operator]
        pass
