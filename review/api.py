"""Small private pilot server. Never store request bodies or serve the working tree."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import LIMIT, ROOT, audit, verify

PAGE = ROOT / "docs/Strategy_Review.html"


class Handler(BaseHTTPRequestHandler):
    server_version = "StrategyReview/1"

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        pass

    def send(self, data, code=200):
        html = isinstance(data, bytes)
        payload = data if html else json.dumps(data, allow_nan=False).encode()
        self.send_response(code)
        self.send_header(
            "Content-Type", "text/html; charset=utf-8" if html else "application/json"
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/":
            return self.send(self.server.html)
        if self.path == "/healthz":
            return self.send({"status": "ok", "schema": "review.v1"})
        if self.path == "/v1/reference":
            return self.send(self.server.reference)
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/v1/review":
            return self.send({"error": "not found"}, 404)
        if self.headers.get("Origin") or self.headers.get("Transfer-Encoding"):
            return self.send({"error": "use a direct CSV request"}, 403)
        if self.headers.get_content_type() != "text/csv":
            return self.send({"error": "expected text/csv"}, 415)
        if len(self.headers.get_all("Content-Length", [])) != 1:
            return self.send({"error": "missing or duplicate content length"}, 400)
        try:
            n = int(self.headers["Content-Length"])
            if not 0 < n <= LIMIT:
                return self.send({"error": "invalid file size"}, 413)
            data = self.rfile.read(n)
            if len(data) != n:
                raise ValueError("truncated file")
            self.send(audit(data))
        except ValueError:
            self.send(
                {"error": "invalid review.v1 input, see CLI for row diagnostics"}, 422
            )


def create_server(host, port):
    data = verify()
    html = PAGE.read_bytes()
    server = ThreadingHTTPServer((host, port), Handler)
    server.reference = data
    server.html = html
    return server


def serve(port, container):
    with create_server("0.0.0.0" if container else "127.0.0.1", port) as server:
        print(f"Strategy Review http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
