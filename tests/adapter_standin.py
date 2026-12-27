"""A small HTTP emulator for the adapter SDK tests: ``python adapter_standin.py [--port] PORT``.

``GET /health``; ``GET /items`` lists the items, ``POST /items`` ({"name": ...}) adds one (400 without a name, 409
for "boom"), ``POST /reset`` drops them all; ``GET /env`` shows the argv and the ``ITEMS_*`` / ``FAKE_DOCKER_*``
environment it was started with.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler

from agentfixture.testkit.fake_docker import serve

ITEMS = []
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self.send_json(200, {"status": "ok"})
        elif path == "/items":
            with LOCK:
                self.send_json(200, list(ITEMS))
        elif path == "/env":
            env = {k: v for k, v in os.environ.items() if k.startswith(("ITEMS_", "FAKE_DOCKER_"))}
            self.send_json(200, {"argv": sys.argv[1:], "env": env})
        elif path == "/text":
            raw = b"plain text"
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        else:
            self.send_json(404, {"error": {"code": "not_found", "message": f"No route {path}"}})

    def do_POST(self):
        path = self.path.split("?")[0]
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if path == "/reset":
            with LOCK:
                ITEMS.clear()
            return self.send_json(200, {"reset": True})
        if path != "/items":
            return self.send_json(404, {"error": {"code": "not_found", "message": "No route"}})
        if not body.get("name"):
            return self.send_json(400, {"error": {"code": "invalid", "message": "name is required"}})
        if body["name"] == "boom":
            return self.send_json(409, {"error": {"code": "conflict", "message": "boom is taken"}})
        with LOCK:
            ITEMS.append({"name": body["name"]})
        self.send_json(201, {"name": body["name"]})

    def send_json(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    serve(Handler, int(sys.argv[-1]))
