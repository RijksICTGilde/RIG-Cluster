# The application behind the WAF in task test-web-application-firewall: answers every request
# with its path and the request headers it received, and sets the response headers the WAF
# must leave alone. A path under /deny answers 403, the way an application refuses itself.
import http.server
import json


class Echo(http.server.BaseHTTPRequestHandler):
    def version_string(self) -> str:
        return "smoke-echo"

    def _answer(self) -> None:
        remaining = int(self.headers.get("Content-Length") or 0)
        while remaining > 0:
            remaining -= len(self.rfile.read(min(remaining, 1 << 20)))
        received = {key.lower(): value for key, value in self.headers.items() if key.lower() != "connection"}
        body = json.dumps({"path": self.path, "headers": received}, sort_keys=True).encode()
        self.send_response(403 if self.path.startswith("/deny") else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Headers", "X-Token")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _answer

    def log_message(self, format: str, *args: object) -> None:
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", 9000), Echo).serve_forever()
