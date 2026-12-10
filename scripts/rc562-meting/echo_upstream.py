"""Upstream that reports what the wall put in front of it. RC-562 measuring rod only."""

import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def claims_of(token: str) -> dict[str, object]:
    """The payload of a jwt, without checking the signature: this only names the token."""
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=="))
    except (IndexError, ValueError):
        return {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        seen = {name: value for name, value in self.headers.items() if name.lower().startswith(("x-", "authorization"))}
        report: dict[str, object] = {"path": self.path, "headers": sorted(seen)}
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer "):
            claims = claims_of(header[len("Bearer ") :])
            report["authorization"] = {k: claims.get(k) for k in ("typ", "iss", "aud", "azp", "email", "exp")}
        access = self.headers.get("X-Forwarded-Access-Token")
        if access:
            report["x_forwarded_access_token"] = {k: claims_of(access).get(k) for k in ("typ", "aud", "azp")}
        body = json.dumps(report, indent=1).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print("echo upstream op 0.0.0.0:8902")
    ThreadingHTTPServer(("0.0.0.0", 8902), Handler).serve_forever()
