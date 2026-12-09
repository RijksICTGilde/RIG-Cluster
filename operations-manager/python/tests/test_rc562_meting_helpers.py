"""Tests for the smaller pure helpers in scripts/rc562-meting/ (RC-562 measuring tools).

Not production code, see scripts/rc562-meting/README.md. These functions decide what a
measurement run reports, so a bug here would misreport the measurement itself.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

_METING_DIR = Path(__file__).resolve().parents[3] / "scripts" / "rc562-meting"
if str(_METING_DIR) not in sys.path:
    sys.path.insert(0, str(_METING_DIR))

import echo_upstream  # type: ignore[reportMissingImports]  # noqa: E402
import ui_probe  # type: ignore[reportMissingImports]  # noqa: E402
from joserfc import jwt as joserfc_jwt  # noqa: E402
from joserfc.jwk import RSAKey  # noqa: E402


def _encode_payload(payload: dict[str, object]) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def test_claims_of_reads_the_jwt_payload_without_checking_the_signature() -> None:
    token = _encode_payload({"iss": "https://keycloak", "aud": "wall", "exp": 123})

    assert echo_upstream.claims_of(token) == {"iss": "https://keycloak", "aud": "wall", "exp": 123}


def test_claims_of_returns_empty_dict_for_a_malformed_token() -> None:
    assert echo_upstream.claims_of("not-a-jwt") == {}
    assert echo_upstream.claims_of("") == {}


def test_token_entry_uses_the_snowman_separated_key_the_ui_auth_service_writes() -> None:
    name, value = ui_probe.token_entry("s.tok", "zad-p", 3600, ["default"])

    assert name == f"vault-oidc{ui_probe.TOKEN_SEPARATOR}1"
    data = json.loads(value)
    assert data["token"] == "s.tok"
    assert data["userRootNamespace"] == "zad-p"
    assert data["ttl"] == 3600
    assert data["policies"] == ["default"]
    assert data["backend"]["type"] == "oidc"


def test_mint_jwt_produces_a_token_the_matching_public_key_can_verify(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )

    claims = {"sub": "s", "iss": "i", "aud": "a", "iat": 0, "nbf": 0, "exp": 9_999_999_999, "email": "x@y.nl"}
    token = joserfc_jwt.encode({"alg": "RS256"}, claims, RSAKey.import_key(private_pem))

    verified = joserfc_jwt.decode(token, RSAKey.import_key(public_pem))
    assert verified.claims["sub"] == "s"
    assert verified.claims["email"] == "x@y.nl"


def test_mint_jwt_cli_includes_extra_claims_split_on_the_first_equals_sign(tmp_path: Path) -> None:
    """Runs the actual script, so a diverging --claim split in main() would be caught here."""
    import subprocess

    pubkey_out = tmp_path / "pub.pem"
    result = subprocess.run(
        [
            sys.executable,
            str(_METING_DIR / "mint_jwt.py"),
            "--sub",
            "s",
            "--iss",
            "i",
            "--aud",
            "a",
            "--claim",
            "email=a@b.nl",
            "--claim",
            "note=a=b",
            "--pubkey-out",
            str(pubkey_out),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    token = result.stdout.strip()
    claims = json.loads(result.stderr.strip())
    assert claims["email"] == "a@b.nl"
    assert claims["note"] == "a=b"

    verified = joserfc_jwt.decode(token, RSAKey.import_key(pubkey_out.read_bytes()))
    assert verified.claims["email"] == "a@b.nl"
