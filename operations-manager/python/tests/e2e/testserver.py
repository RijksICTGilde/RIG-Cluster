"""
Test server for UI development and E2E testing.

Starts the real FastAPI app with mocked external services and seeded
project data from local YAML files. No database, Git, Keycloak, or
Kubernetes cluster required.

Usage:
    # Interactive development (with hot-reload):
    cd operations-manager/python
    uv run python -m tests.e2e.testserver

    # From pytest (via app_server fixture):
    Used automatically by tests/e2e/conftest.py
"""

import copy
import hashlib
import inspect
import logging
import os
import secrets
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import yaml
from opi.services.otp_herlogin_service import Herlogin
from opi.services.step_up import has_fresh_step_up
from opi.utils.age import encrypt_age_content_sync, generate_age_key_pair
from tests.inmemory_session_store import InMemorySessionStore
from tests.kubectl_probe import preinitialize_kubectl_without_probing

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

SECRET_KEY = "e2e-test-secret-key-padded-to-32-chars-minimum"

#: The PAT shape that writing a project file needs, from the environment when it is set.
#: Bare: standalone this server runs on production, where the startup guard refuses ``plain:``.
PROJECT_REPO_PASSWORD = os.environ.get("PROJECT_REPO_PASSWORD") or "repo-secret"


@cache
def test_age_keypair() -> tuple[str, str]:
    """A throwaway AGE keypair for this test run, as ``(private, public)``.

    Minted per run rather than pasted in, and ``cache`` keeps it stable for the whole process:
    the wizard encrypts a project's key with the public half and reads it back with the private
    one within the same server.

    In process, so the E2E suite needs no ``age-keygen`` for this.
    """
    return generate_age_key_pair()


TEST_USER_EMAIL = "test@example.com"

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "projects"


class InMemoryUserAdminService:
    """In-memory stub for UserAdminService used in E2E tests.

    Replaces the database-backed service so that user admin pages can be
    tested without a running PostgreSQL instance.
    """

    def __init__(self) -> None:
        import uuid
        from datetime import UTC, datetime

        self._users: dict[str, dict] = {}
        # Seed a couple of users so the list page isn't empty
        for email, name in [
            ("jan@example.nl", "Jan de Vries"),
            ("maria@example.nl", "Maria Jansen"),
        ]:
            uid = str(uuid.uuid4())
            now = datetime.now(UTC).isoformat()
            self._users[uid] = {
                "id": uid,
                "email": email,
                "full_name": name,
                "created_at": now,
                "updated_at": now,
            }

    async def list_users(self) -> list[dict]:
        return sorted(self._users.values(), key=lambda u: u["full_name"])

    async def get_user(self, user_id: str) -> dict | None:
        return self._users.get(user_id)

    async def get_user_by_email(self, email: str) -> dict | None:
        for u in self._users.values():
            if u["email"] == email:
                return u
        return None

    async def create_user(self, email: str, full_name: str) -> dict:
        import uuid
        from datetime import UTC, datetime

        # Check uniqueness (raise same error as asyncpg would)
        for u in self._users.values():
            if u["email"] == email:
                from asyncpg import UniqueViolationError

                raise UniqueViolationError
        uid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        user = {"id": uid, "email": email, "full_name": full_name, "created_at": now, "updated_at": now}
        self._users[uid] = user
        return user

    async def update_user(self, user_id: str, email: str, full_name: str) -> dict | None:
        from datetime import UTC, datetime

        if user_id not in self._users:
            return None
        # Check uniqueness against other users
        for uid, u in self._users.items():
            if u["email"] == email and uid != user_id:
                from asyncpg import UniqueViolationError

                raise UniqueViolationError
        self._users[user_id]["email"] = email
        self._users[user_id]["full_name"] = full_name
        self._users[user_id]["updated_at"] = datetime.now(UTC).isoformat()
        return self._users[user_id]

    async def delete_user(self, user_id: str) -> bool:
        return self._users.pop(user_id, None) is not None


class InMemoryUserOtpService:
    """In-memory stub for UserOtpService used in E2E tests.

    Dezelfde reden als :class:`InMemoryUserAdminService`: geen Postgres in deze suite.
    De TOTP-verificatie komt WEL uit de echte module, want dat is precies het gedrag dat
    de pagina's moeten tonen. Alleen de AGE-versleuteling valt weg: in het geheugen is
    het versleutelde zaad het zaad zelf.
    """

    def __init__(self) -> None:
        self._rows: dict[str, dict] = {}
        self._pending: dict[str, tuple] = {}

    async def status(self, email: str):
        from opi.services.user_otp_service import OtpStatus

        row = self._rows.get(email)
        if not row or not row.get("confirmed_at"):
            return OtpStatus(registered=False)
        return OtpStatus(registered=True, confirmed_at=row["confirmed_at"], locked_until=row.get("locked_until"))

    async def start_registration(self, email: str):
        from opi.utils.totp import generate_totp_secret

        return self._registration(email, generate_totp_secret())

    async def resume_registration(self, email: str, encrypted_secret: str):
        return self._registration(email, encrypted_secret)

    # Lopende registraties: zoals de echte service (tabel otp_pending_registrations),
    # hier in het geheugen. Zie de uitleg in opi/services/persistence/otp_pending.py.

    async def note_pending_registration(self, email: str, fingerprint: str):
        from datetime import UTC, datetime, timedelta

        self._pending[email] = (fingerprint, datetime.now(UTC) + timedelta(minutes=10))

    async def consume_pending_registration(self, email: str, fingerprint: str) -> bool:
        from datetime import UTC, datetime

        row = self._pending.get(email)
        if row is None or row[1] <= datetime.now(UTC):
            return False
        return row[0] == fingerprint

    async def discard_pending_registration(self, email: str) -> None:
        self._pending.pop(email, None)

    async def purge_expired_pending_registrations(self) -> int:
        from datetime import UTC, datetime

        now = datetime.now(UTC)
        verlopen = [email for email, row in self._pending.items() if row[1] <= now]
        for email in verlopen:
            del self._pending[email]
        return len(verlopen)

    async def confirm_registration(self, email: str, code: str, encrypted_secret: str, full_name: str = "") -> bool:
        from datetime import UTC, datetime

        from opi.utils.totp import verify_totp

        step = verify_totp(encrypted_secret, code)
        if step is None:
            return False
        self._rows[email] = {
            "secret": encrypted_secret,
            "confirmed_at": datetime.now(UTC),
            "last_step": step,
            "failed": 0,
            "locked_until": None,
        }
        return True

    async def verify(self, email: str, code: str):
        from datetime import UTC, datetime

        from opi.services.user_otp_service import OTP_LOCK_DURATION, OTP_MAX_FAILED_ATTEMPTS, OtpVerification
        from opi.utils.totp import verify_totp

        row = self._rows.get(email)
        if not row or not row.get("confirmed_at"):
            return OtpVerification.NOT_REGISTERED
        now = datetime.now(UTC)
        if row.get("locked_until") and row["locked_until"] > now:
            return OtpVerification.LOCKED
        step = verify_totp(row["secret"], code, last_used_step=row["last_step"])
        if step is None:
            row["failed"] += 1
            if row["failed"] >= OTP_MAX_FAILED_ATTEMPTS:
                row["locked_until"] = now + OTP_LOCK_DURATION
            return OtpVerification.INVALID
        row["last_step"] = step
        row["failed"] = 0
        row["locked_until"] = None
        return OtpVerification.OK

    async def reset(self, email: str, by: str) -> bool:
        return self._rows.pop(email, None) is not None

    @staticmethod
    def _registration(email: str, secret: str):
        from opi.services.user_otp_service import OtpRegistration
        from opi.utils.totp import build_otpauth_uri, totp_base32

        return OtpRegistration(
            secret=secret,
            encrypted_secret=secret,
            otpauth_uri=build_otpauth_uri(secret, email, "ZAD test"),
            base32_secret=totp_base32(secret),
        )


# Singleton so the test server and tests share the same instance
_in_memory_user_service: InMemoryUserAdminService | None = None
_in_memory_otp_service: InMemoryUserOtpService | None = None
_in_memory_session_store: InMemorySessionStore | None = None


def get_in_memory_session_store() -> InMemorySessionStore:
    """De server-side sessies van deze suite, in het geheugen (RC-390).

    Zonder Postgres in deze harnas kan de sessiemiddleware niet naar de echte store. De
    app krijgt deze via de patch hieronder; de fixtures schrijven er sessies in met
    ``seed`` en tekenen alleen het id als cookie.
    """
    global _in_memory_session_store
    if _in_memory_session_store is None:
        _in_memory_session_store = InMemorySessionStore()
    return _in_memory_session_store


def get_in_memory_user_service() -> InMemoryUserAdminService:
    """Get (or create) the shared in-memory user admin service."""
    global _in_memory_user_service
    if _in_memory_user_service is None:
        _in_memory_user_service = InMemoryUserAdminService()
    return _in_memory_user_service


def _mock_get_service() -> InMemoryUserAdminService:
    """Drop-in replacement for router_user_admin._get_service."""
    return get_in_memory_user_service()


def get_in_memory_otp_service() -> InMemoryUserOtpService:
    """Get (or create) the shared in-memory OTP service."""
    global _in_memory_otp_service
    if _in_memory_otp_service is None:
        _in_memory_otp_service = InMemoryUserOtpService()
    return _in_memory_otp_service


class InMemoryHerloginService:
    """In-memory stub voor OtpHerloginService: er is in deze suite geen Keycloak om bij in te loggen.

    Een test zet een gebruiker in ``vers`` om te doen alsof hij zojuist opnieuw inlogde. De
    poort zelf (de route, de sjablonen) is echt; alleen de herlogin bij Keycloak ontbreekt.
    """

    def __init__(self) -> None:
        self.vers: set[str] = set()
        self._lopend: dict[str, tuple[str, float, Herlogin]] = {}

    async def begin(self, email: str, login_at: float) -> Herlogin:
        herlogin = Herlogin(
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(24),
            code_verifier=secrets.token_urlsafe(48),
        )
        self._lopend[herlogin.state] = (email, login_at, herlogin)
        return herlogin

    async def take(self, state: str, email: str, login_at: float) -> Herlogin | None:
        lopend = self._lopend.get(state)
        if lopend is None or lopend[:2] != (email, login_at):
            return None
        return lopend[2]

    async def mark_verified(self, state: str) -> None:
        lopend = self._lopend.pop(state, None)
        if lopend is not None:
            self.vers.add(lopend[0])

    async def is_fresh(self, email: str, login_at: float | None) -> bool:
        return email in self.vers


_in_memory_herlogin_service: InMemoryHerloginService | None = None


def get_in_memory_herlogin_service() -> InMemoryHerloginService:
    """Get (or create) the shared in-memory herlogin service."""
    global _in_memory_herlogin_service
    if _in_memory_herlogin_service is None:
        _in_memory_herlogin_service = InMemoryHerloginService()
    return _in_memory_herlogin_service


def _mock_get_otp_service() -> InMemoryUserOtpService:
    """Drop-in replacement for router_otp._get_otp_service."""
    return get_in_memory_otp_service()


#: A test of what an admin may do starts with the rights, like ``elevated_by_default`` in
#: tests/conftest.py. ``test_elevated_rights.py`` switches this off to test the way there.
ELEVATED_BY_DEFAULT = {"on": True}


def _middleware_step_up(request: Any) -> bool:
    return ELEVATED_BY_DEFAULT["on"] or has_fresh_step_up(request)


@contextmanager
def _otp_stubs() -> Iterator[None]:
    """De 2-factor en de herlogin zonder Postgres en Keycloak.

    Op /account, /account/otp en de resetknop in het gebruikersbeheer. Eén context in plaats
    van vier, want een ``with`` kent maximaal twintig geneste contexten en dit blok zit
    ertegenaan.
    """
    with (
        patch("opi.web.router_user_admin._get_otp_service", _mock_get_otp_service),
        patch("opi.web.router_otp._get_otp_service", _mock_get_otp_service),
        patch("opi.web.router_otp._get_herlogin_service", get_in_memory_herlogin_service),
        patch("opi.web.router.UserOtpService", _mock_get_otp_service),
        patch("opi.middleware.authorization.has_fresh_step_up", _middleware_step_up),
        patch("opi.web.router_step_up.UserOtpService", _mock_get_otp_service),
    ):
        yield


#: Vaste metriekreeksen voor /admin/diensten, gesleuteld op de naam die de meetlaag
#: aan zijn queries geeft. De getallen zijn die van de meting tegen productie van
#: 18 augustus 2026, inclusief de PVC van 92,7% die niemand zag; zo toont de pagina in
#: de browsertest hetzelfde beeld als de aanleiding voor deze pagina.
_DIENSTEN_METRIEKEN: dict[str, list[dict]] = {
    "vulling": [
        {
            "metric": {"namespace": "rig-prd-ubbw-0i1", "persistentvolumeclaim": "production-typesense-data-pvc"},
            "value": [1787000000.0, "92.7"],
        },
        {
            "metric": {
                "namespace": "rig-prd-mb-docs-helmfile-infrastructure",
                "persistentvolumeclaim": "mb-docs-helmfile-db-1",
            },
            "value": [1787000000.0, "62.8"],
        },
        {
            "metric": {"namespace": "rig-prd-algor-odc-infrastructure", "persistentvolumeclaim": "algor-odc-db-1"},
            "value": [1787000000.0, "60.8"],
        },
        {
            "metric": {"namespace": "rig-prd-operations", "persistentvolumeclaim": "minio-storage-versioned"},
            "value": [1787000000.0, "40.5"],
        },
    ],
    "gebruikt": [
        {
            "metric": {"namespace": "rig-prd-ubbw-0i1", "persistentvolumeclaim": "production-typesense-data-pvc"},
            "value": [1787000000.0, "9955571302"],
        },
        {
            "metric": {
                "namespace": "rig-prd-mb-docs-helmfile-infrastructure",
                "persistentvolumeclaim": "mb-docs-helmfile-db-1",
            },
            "value": [1787000000.0, "674309865"],
        },
        {
            "metric": {"namespace": "rig-prd-algor-odc-infrastructure", "persistentvolumeclaim": "algor-odc-db-1"},
            "value": [1787000000.0, "652835225"],
        },
        {
            "metric": {"namespace": "rig-prd-operations", "persistentvolumeclaim": "minio-storage-versioned"},
            "value": [1787000000.0, "43486543872"],
        },
    ],
    "capaciteit": [
        {
            "metric": {"namespace": "rig-prd-ubbw-0i1", "persistentvolumeclaim": "production-typesense-data-pvc"},
            "value": [1787000000.0, "10737418240"],
        },
        {
            "metric": {
                "namespace": "rig-prd-mb-docs-helmfile-infrastructure",
                "persistentvolumeclaim": "mb-docs-helmfile-db-1",
            },
            "value": [1787000000.0, "1073741824"],
        },
        {
            "metric": {"namespace": "rig-prd-algor-odc-infrastructure", "persistentvolumeclaim": "algor-odc-db-1"},
            "value": [1787000000.0, "1073741824"],
        },
        {
            "metric": {"namespace": "rig-prd-operations", "persistentvolumeclaim": "minio-storage-versioned"},
            "value": [1787000000.0, "107374182400"],
        },
    ],
    "inodes": [
        {
            "metric": {"namespace": "rig-prd-ubbw-0i1", "persistentvolumeclaim": "production-typesense-data-pvc"},
            "value": [1787000000.0, "3.1"],
        },
    ],
    "grootte": [
        {
            "metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "forgejo"},
            "value": [1787000000.0, "24049331"],
        },
        {
            "metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "keycloak"},
            "value": [1787000000.0, "19166899"],
        },
    ],
    "verbindingen": [
        {"metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "forgejo"}, "value": [1787000000.0, "2"]},
        {"metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "keycloak"}, "value": [1787000000.0, "3"]},
    ],
    "langste_transactie": [
        {"metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "forgejo"}, "value": [1787000000.0, "0"]},
        {"metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "keycloak"}, "value": [1787000000.0, "0"]},
    ],
    "xid_leeftijd": [
        {
            "metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "forgejo"},
            "value": [1787000000.0, "71449"],
        },
        {
            "metric": {"namespace": "rig-system", "pod": "rig-db-1", "datname": "keycloak"},
            "value": [1787000000.0, "71449"],
        },
    ],
    "wachtend": [
        {"metric": {"namespace": "rig-system", "pod": "rig-db-1"}, "value": [1787000000.0, "0"]},
    ],
    # Het Keycloak-blok. Dit blok praat met opzet RECHTSTREEKS met PrometheusConnector
    # (de metrieken zitten niet in Mimir), dus het komt niet langs de metriekconnector
    # hierboven en heeft een eigen stand-in nodig - zie _fake_prometheus_connector.
    "realms": [
        {"metric": {}, "value": [1787000000.0, "7"]},
    ],
    "gebruikers": [
        {"metric": {"realm": "master"}, "value": [1787000000.0, "3"]},
        {"metric": {"realm": "algor-odc-odcn-production"}, "value": [1787000000.0, "12"]},
    ],
    "gebruikers_per_idp": [
        {"metric": {"realm": "algor-odc-odcn-production", "idp_type": "rijksportaal"}, "value": [1787000000.0, "9"]},
        {"metric": {"realm": "algor-odc-odcn-production", "idp_type": "lokaal"}, "value": [1787000000.0, "3"]},
    ],
    "logins": [
        {"metric": {"realm": "algor-odc-odcn-production"}, "value": [1787000000.0, "24"]},
    ],
    "mislukte_logins": [
        {"metric": {"realm": "algor-odc-odcn-production"}, "value": [1787000000.0, "1"]},
    ],
}


def _fake_metrics_connector():
    """Een metriekconnector met vaste antwoorden, voor /admin/diensten.

    Zonder deze zou elke browsertest van die pagina alleen "kon niet meten" te zien
    krijgen - waar en heel, maar dan zie je de tabellen nooit. De opzoeking gaat via de
    QUERYTEKST: verandert een query zonder dat hier een antwoord bij komt, dan valt dat
    blok leeg en zegt de test dat.
    """
    from unittest.mock import AsyncMock

    from opi.services.shared_services import _DATABASE_QUERIES, _KEYCLOAK_QUERIES, _STORAGE_QUERIES

    op_query = {query: naam for naam, query in {**_STORAGE_QUERIES, **_DATABASE_QUERIES, **_KEYCLOAK_QUERIES}.items()}

    async def answer(query: str) -> list[dict]:
        return _DIENSTEN_METRIEKEN.get(op_query.get(query, ""), [])

    connector = MagicMock()
    connector.query = AsyncMock(side_effect=answer)
    return connector


def _fake_prometheus_connector():
    """Een stand-in voor PrometheusConnector zelf, voor het Keycloak-blok.

    Het Keycloak-blok van /admin/diensten gaat met opzet NIET langs
    ``get_metrics_connector()`` -- die metrieken staan alleen in onze eigen Prometheus -
    en bouwt zijn eigen ``PrometheusConnector()``. Dat is een echte HTTP-client, dus in
    deze harnas ging het blok het netwerk op en wachtte het de volledige DNS- en
    retryketen af op een naam die hier niet bestaat.

    Dat kostte niet alleen dat blok. Zolang die keten liep bleven ook de twee andere,
    wel gestubde blokken op "wordt opgehaald..." staan; zeven browsertests stonden
    daarop rood. De blokkade zelf is in de connector gerepareerd (asyncio.to_thread), en
    hier wordt de netwerkaanroep vervangen - een standalone suite hoort geen naam op te
    zoeken.
    """
    return _fake_metrics_connector()


async def _fake_store_save(
    self,
    name: str,
    data: dict,
    *,
    message: str,
    actor: str,
    enforce_validation: bool = True,
    filename: str | None = None,
    refresh_cache: bool = True,
    base: dict | None = None,
    approval_decision: bool = False,
):
    """In-memory stand-in for GitProjectStore.save.

    Every project-file write goes through the store, which clones the real
    zad-projects repo - unavailable here. This keeps the store's write-through
    cache update (so save-then-read round trips behave like production) and
    skips only the git commit/push.

    ``approval_decision`` wordt alleen geaccepteerd: het stuurt in de echte store de
    structuurvalidatie, en die slaat dit stand-in over.
    """
    from opi.services.project_store import MutationResult

    resolved = os.path.basename(filename or f"{name}.yaml")
    if refresh_cache:
        self._refresh_cache(name, data, resolved)
    return MutationResult(before=None, after=data, ref="e2e-testserver")


async def _fake_store_mutate(
    self,
    name: str,
    change,
    *,
    message,
    actor,
    enforce_validation: bool = True,
    filename: str | None = None,
):
    """In-memory stand-in for GitProjectStore.mutate, next to :func:`_fake_store_save`.

    The read-modify-write primitive every values and service write goes through. Same
    contract: the change function sees the current state and may return None for an
    idempotent no-op, which commits nothing.
    """
    from opi.services.project_store import MutationResult, ProjectNotFoundError

    project = self.get(name)
    current = (project.data if project else None) or None
    if current is None:
        raise ProjectNotFoundError(f"Project '{name}' does not exist")

    changed = change(copy.deepcopy(current))
    mutated = await changed if inspect.isawaitable(changed) else changed
    if mutated is None:
        return MutationResult(before=current, after=current, ref="e2e-testserver", committed=False)

    self._refresh_cache(name, mutated, os.path.basename(filename or f"{name}.yaml"))
    return MutationResult(before=current, after=mutated, ref="e2e-testserver")


def _munt_projectsleutelpaar(data: dict) -> None:
    """Geef dit fixtureproject een AGE-sleutelpaar dat bij DEZE run past.

    Sinds ``1c7b7a19`` munt :func:`test_age_keypair` de platformsleutel per run, dus een
    vooraf versleuteld blok in de fixture opent niet meer: ``/projects/<naam>/details``
    strandde op "No matching keys found" en gaf een 500. Het paar wordt daarom hier gemunt
    en de private helft met de sleutel van deze run versleuteld, zoals OPI het bij het
    aanmaken van een project doet.
    """
    config = data.get("config")
    if not isinstance(config, dict) or not config.get("age-private-key"):
        return
    project_private, project_public = generate_age_key_pair()
    config["age-public-key"] = project_public
    config["age-private-key"] = encrypt_age_content_sync(project_private, test_age_keypair()[1])


def _load_fixture_projects() -> list[dict]:
    """Load all YAML project files from the fixtures directory."""
    projects = []
    if not FIXTURE_DIR.exists():
        logger.warning("Fixture directory does not exist: %s", FIXTURE_DIR)
        return projects

    for yaml_file in sorted(FIXTURE_DIR.glob("*.yaml")):
        with open(yaml_file) as f:
            data = yaml.safe_load(f)
        if data and isinstance(data, dict) and "name" in data:
            _munt_projectsleutelpaar(data)
            projects.append(data)
            logger.info("Loaded fixture project: %s from %s", data["name"], yaml_file.name)
    return projects


# Version token per project, so a save can read its base back by token.
_edit_versions: dict[str, str] = {}


async def _fake_store_read_for_edit(self, name: str) -> tuple[dict, str]:
    """In-memory stand-in for GitProjectStore.read_for_edit: the cached project and a token for it."""
    version = hashlib.sha256(name.encode()).hexdigest()[:40]
    _edit_versions[version] = name
    project = self.get(name)
    return copy.deepcopy(project.data if project and project.data else {}), version


async def _fake_store_read_version(self, version: str) -> dict | None:
    """In-memory stand-in for GitProjectStore.read_version: the cached project behind the token."""
    project = self.get(_edit_versions[version]) if version in _edit_versions else None
    return copy.deepcopy(project.data) if project and project.data else None


def _seed_projects(projects: list[dict]) -> None:
    """Register fixture projects into ProjectService and UserService."""
    from opi.services.project_service import get_project_service, initialize_project_service
    from opi.services.user_service import get_user_service

    initialize_project_service()
    project_service = get_project_service()
    user_service = get_user_service()

    # Add test user to allowlist and grant platform-admin access
    user_service.add_platform_admins([TEST_USER_EMAIL])

    for project_data in projects:
        project_name = project_data["name"]
        config = project_data.get("config", {})
        api_key = config.get("api-key", f"test-key-{project_name}")
        filename = f"{project_name}.yaml"
        users = project_data.get("users", [])

        project_service.register(project_name, str(api_key), filename, users, project_data)

        # Add project user emails to allowlist
        project_emails = [u.get("email") for u in users if u.get("email")]
        if project_emails:
            user_service.add_allowed_emails(project_emails)

    logger.info("Seeded %d fixture projects", len(projects))


def create_test_app():
    """Create the FastAPI app with mocked externals and seeded test data.

    Returns a tuple of (app, patches_context) where patches_context is a
    contextmanager that must remain active while the app is running.
    """
    import contextlib

    @contextlib.contextmanager
    def patched_app():
        with (
            # Patch where het GEBRUIKT wordt (opi.server) en niet waar het gedefinieerd
            # is. ``opi/server.py`` doet ``from opi.runtime.startup.startup import run_startup_tasks``
            # en roept die eigen naam aan; het definitiepad patchen raakt die binding
            # alleen als opi.server hieronder voor het EERST geimporteerd wordt.
            #
            # Dat maakte de suite afhankelijk van wat er verder verzameld werd: bij
            # ``pytest tests/e2e`` was opi.server nog niet geladen en pakte de import de
            # mock op; bij ``pytest -m e2e`` (de hele boom) had een unittest opi.server al
            # geimporteerd, bleef de ECHTE functie staan, en ging de app bij het opstarten
            # een database zoeken die er niet is. De retry duurt langer dan de 10s die de
            # ``app_server``-fixture wacht, dus faalde elke E2E-test in setup: 397 errors
            # op een suite die per bestand groen was.
            patch("opi.server.run_startup_tasks", new_callable=AsyncMock),
            # Om dezelfde reden: de vier CLI-connectors proberen hun binary met een
            # timeout van 10 s, en die is er hier niet of praat met geen cluster.
            patch("opi.server.warm_connector_singletons", new_callable=AsyncMock),
            patch("opi.core.config.settings.SECRET_KEY", SECRET_KEY),
            patch(
                "opi.services.persistence.subdomain_registry.SubdomainConnector.get_by_subdomain",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("opi.core.config.settings.SOPS_AGE_PRIVATE_KEY", test_age_keypair()[0]),
            # The wizard-create generators encrypt the project's AGE private key and
            # API key with SOPS_AGE_PUBLIC_KEY; without it, creating a project raises
            # "Missing public age key for encryption". The matching public key is
            # already defined above but was never wired to settings.
            patch("opi.core.config.settings.SOPS_AGE_PUBLIC_KEY", test_age_keypair()[1]),
            # HTTP 500 without it; wizards hang on domains. Only the shape matters.
            patch("opi.core.config.settings.PROJECT_REPO_PASSWORD", PROJECT_REPO_PASSWORD),
            # The metrics-scraper card only shows when this OPI has a scrape token.
            patch("opi.core.config.settings.PROMETHEUS_METRICS_AUTH_TOKEN", "e2e-scrape-token"),
            patch(
                "opi.connectors.prometheus.get_metrics_connector",
                return_value=SimpleNamespace(is_connected=False),
            ),
            patch(
                "opi.connectors.argo.create_argo_connector",
                return_value=MagicMock(ensure_authenticated=AsyncMock(return_value=False)),
            ),
            patch("opi.services.project_store.GitProjectStore.save", _fake_store_save),
            patch("opi.services.project_store.GitProjectStore.mutate", _fake_store_mutate),
            patch("opi.services.project_store.GitProjectStore.read_for_edit", _fake_store_read_for_edit),
            patch("opi.services.project_store.GitProjectStore.read_version", _fake_store_read_version),
            patch("opi.web.router_user_admin._get_service", _mock_get_service),
            _otp_stubs(),
            # De server-side sessies (RC-390): de middleware vraagt per request om de
            # store, en krijgt hier de in-memory variant.
            patch(
                "opi.middleware.server_side_session.get_session_store",
                get_in_memory_session_store,
            ),
            # /admin/diensten leest via de metriekconnector; hier is geen Prometheus.
            patch(
                "opi.services.shared_services.get_metrics_connector",
                new_callable=AsyncMock,
                return_value=_fake_metrics_connector(),
            ),
            # ... behalve het Keycloak-blok, dat rechtstreeks een PrometheusConnector
            # bouwt. Zie _fake_prometheus_connector.
            patch(
                "opi.connectors.prometheus.PrometheusConnector",
                return_value=_fake_prometheus_connector(),
            ),
            patch(
                "opi.manager.backup.BackupManager",
                return_value=MagicMock(
                    list_snapshots=AsyncMock(return_value=[]),
                ),
            ),
        ):
            preinitialize_kubectl_without_probing()

            # Mark all readiness services as ready
            import opi.core.readiness as readiness_module

            readiness_module._state = None
            state = readiness_module.get_readiness_state()
            state.database.mark_ready()
            state.keycloak.mark_ready()
            state.oauth.mark_ready()
            state.projects.mark_ready()

            from opi.server import create_app

            app = create_app()

            # Seed fixture projects
            projects = _load_fixture_projects()
            _seed_projects(projects)

            yield app

    return patched_app


#: Vast sessie-id voor de standalone server (aanvalsproef-CI): twee processen delen geen
#: geheugen, dus de scan kan geen vers geseede sessie ophalen en gebruikt deze vaste id,
#: die de server bij het starten zelf in zijn in-memory store legt (:func:`run_standalone`).
TEST_SESSION_ID = "e2e-testserver-sessie"


def aanvalsproef_cookie() -> str:
    """De sessiecookie van de standalone server: het ondertekende vaste sessie-id.

    Aangeroepen vanuit een tweede proces (de aanvalsproef-workflow); het ondertekenen kan
    daar, want het geheim is een constante van deze harnas en de rij is al gelegd.
    """
    from itsdangerous import TimestampSigner

    return TimestampSigner(SECRET_KEY).sign(TEST_SESSION_ID.encode()).decode()


def run_standalone() -> None:
    """Run the test server standalone for interactive UI development."""
    import uvicorn

    port = int(os.environ.get("TEST_SERVER_PORT", "8111"))

    # Disable OIDC for standalone mode - no login needed
    os.environ.setdefault("OIDC_DISABLED", "true")

    print(f"""
========================================
  UI Test Server
========================================
  URL:     http://127.0.0.1:{port}
  Wizard:  http://127.0.0.1:{port}/forms/wizard/start
  Reload:  watching opi/ directory
  Auth:    disabled (OIDC_DISABLED=true)
========================================
""")

    ctx = create_test_app()
    with ctx() as app:
        # De sessie achter TEST_SESSION_ID, zodat een tweede proces (de aanvalsproef) er
        # mee kan ondertekenen. login_at vers, anders weigert de guard de sessie direct.
        import time

        get_in_memory_session_store().seed(
            TEST_SESSION_ID,
            {"user": {"sub": "e2e-user", "email": TEST_USER_EMAIL, "name": "E2E Test User", "login_at": time.time()}},
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="info",
            reload=False,  # reload doesn't work well with patched app
        )
        server = uvicorn.Server(config)
        server.run()


if __name__ == "__main__":
    run_standalone()
