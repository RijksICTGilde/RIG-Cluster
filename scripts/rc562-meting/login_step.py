"""Prototype of the login step behind the wall, for RC-562. Not production code.

Reads the id token oauth2-proxy puts in the Authorization header, exchanges it with
OpenBao for a vault token, and hands back one page that writes that token into the place
the UI of OpenBao 2.7.2 reads it from, then goes to the project's namespace. Everything
else is proxied to OpenBao, so the browser sees one origin, as the ingress does.

Usage: login_step.py --upstream http://127.0.0.1:8200 --mount oidc-wall --role zad-mens
                     [--port 8900]
Open: /zad/vault/<project>
"""

import argparse
import base64
import html
import json
import os
import re
import secrets
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PROJECT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
NAMESPACE_PREFIX = "zad-"
TOKEN_SEPARATOR = "☃"  # noqa: S105  the snowman the UI puts between backend and cluster id
STORAGE_KEY = f"vault-oidc{TOKEN_SEPARATOR}1"

PAGE = """<!doctype html>
<html lang="nl"><head><meta charset="utf-8"><title>Vault openen</title></head>
<body><p>Bezig met openen van de vault...</p>
<script nonce="{nonce}">
localStorage.setItem({key}, {data});
location.replace({target});
</script></body></html>
"""


def vault_login(upstream: str, mount: str, role: str, id_token: str) -> dict[str, object]:
    """Exchange the id token for a vault token. Server side, so no token in a URL."""
    body = json.dumps({"role": role, "jwt": id_token}).encode()
    request = urllib.request.Request(  # noqa: S310  the scheme comes from --upstream, never from a request
        f"{upstream}/v1/auth/{mount}/login", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310  the scheme comes from --upstream, never from a request
        return json.load(response)["auth"]


def token_data(auth: dict[str, object], namespace: str) -> dict[str, object]:
    """The shape the UI's auth service stores: see ui/app/services/auth.js persistAuthData."""
    ttl = int(auth.get("lease_duration") or 0)
    return {
        "userRootNamespace": namespace,
        "displayName": "ZAD",
        "backend": {
            "type": "oidc",
            "typeDisplay": "OIDC",
            "description": "Authenticate using JWT or OIDC provider.",
            "tokenPath": "client_token",
            "displayNamePath": "display_name",
            "formAttributes": ["role", "jwt"],
        },
        "token": auth["client_token"],
        "policies": auth.get("policies") or [],
        "renewable": bool(auth.get("renewable")),
        "entity_id": auth.get("entity_id") or "",
        "ttl": ttl,
        "tokenExpirationEpoch": int(time.time() * 1000) + ttl * 1000,
    }


class Handler(BaseHTTPRequestHandler):
    upstream = ""
    mount = ""
    role = ""

    def log_message(self, fmt: str, *args: object) -> None:
        """Only method and path: a log line must never be able to carry a token."""
        print(f"login-step {self.command} {self.path.split('?')[0]}")

    def do_GET(self) -> None:
        if self.path.startswith("/zad/vault/"):
            self.serve_login_step(self.path.rsplit("/", 1)[-1].split("?")[0])
        elif self.path.startswith("/ui/vault/auth"):
            self.serve_login_step(self.project_from_namespace_param())
        else:
            self.proxy()

    def project_from_namespace_param(self) -> str:
        """The project the UI asks to come back to, taken apart rather than trusted.

        The UI sends ?namespace=zad-<project> when a member clicks Reauthenticate, and that
        query string is whatever the browser was handed, so only the project name survives.
        """
        query = parse_qs(urlsplit(self.path).query)
        namespace = (query.get("namespace") or [""])[0]
        return namespace[len(NAMESPACE_PREFIX) :] if namespace.startswith(NAMESPACE_PREFIX) else ""

    def do_POST(self) -> None:
        self.proxy()

    def serve_login_step(self, project: str) -> None:
        if not PROJECT_PATTERN.match(project):
            self.fail(400, "onbekend project")
            return
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Bearer "):
            self.fail(401, "geen id-token van de wall")
            return
        try:
            auth = vault_login(self.upstream, self.mount, self.role, header[len("Bearer ") :])
        except urllib.error.HTTPError as error:
            self.fail(403, f"OpenBao weigerde de inlog ({error.code})")
            return

        namespace = f"{NAMESPACE_PREFIX}{project}"
        nonce = base64.b64encode(secrets.token_bytes(16)).decode()
        target = f"/ui/vault/secrets/kv/list?namespace={namespace}"
        page = PAGE.format(
            nonce=html.escape(nonce),
            key=json.dumps(STORAGE_KEY),
            data=json.dumps(json.dumps(token_data(auth, namespace))),
            target=json.dumps(target),
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{nonce}'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(page)

    def proxy(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        request = urllib.request.Request(f"{self.upstream}{self.path}", data=body, method=self.command)  # noqa: S310  the scheme comes from --upstream, never from a request
        for name in ("X-Vault-Token", "X-Vault-Namespace", "Content-Type"):
            if self.headers.get(name):
                request.add_header(name, self.headers[name])
        try:
            with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310  the scheme comes from --upstream, never from a request
                payload, status, ctype = response.read(), response.status, response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            payload, status, ctype = error.read(), error.code, error.headers.get("Content-Type", "")
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def fail(self, status: int, message: str) -> None:
        payload = message.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--mount", default="oidc-wall")
    parser.add_argument("--role", default="zad-mens")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8900")))
    args = parser.parse_args()
    Handler.upstream = args.upstream.rstrip("/")
    Handler.mount = args.mount
    Handler.role = args.role
    print(f"login-step op http://127.0.0.1:{args.port}/zad/vault/<project>")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
