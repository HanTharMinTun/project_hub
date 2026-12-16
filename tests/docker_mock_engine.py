"""Tiny Docker Engine HTTP stand-in for end-to-end smoke tests.

Implements just enough of the Engine API (``/_ping``, ``/images/create``,
``/containers/create``, ``/containers/{id}/start``, ``/containers/json``,
``/containers/{id}/json``, ``DELETE /containers/{id}``) for the real
:class:`app.infrastructure.docker_client.DockerProviderClient` to drive a full
provisioning job without a Docker daemon::

    python -m tests.docker_mock_engine --port 2375
"""

from __future__ import annotations

import argparse
import json
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CONTAINERS: dict[str, dict] = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:  # silence per-request logging
        return

    def _send(self, status: int, payload=None, *, text: str | None = None) -> None:
        body = text.encode() if text is not None else json.dumps(payload or {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain" if text else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _path(self) -> str:
        # strip the API version prefix (/v1.44/...)
        parts = urlparse(self.path)
        path = parts.path
        if path.startswith("/v1."):
            path = "/" + path.split("/", 2)[2]
        return path

    def do_GET(self) -> None:
        path = self._path()
        if path == "/_ping":
            return self._send(200, text="OK")
        if path == "/containers/json":
            filters = parse_qs(urlparse(self.path).query).get("filters", ["{}"])[0]
            wanted = json.loads(filters).get("name", [])
            items = [
                {"Id": cid, "Names": [f"/{c['Name']}"]}
                for cid, c in CONTAINERS.items()
                if not wanted or any(w in c["Name"] for w in wanted)
            ]
            return self._send(200, items)
        if path.startswith("/containers/") and path.endswith("/json"):
            cid = path.split("/")[2]
            if cid not in CONTAINERS:
                return self._send(404, {"message": "No such container"})
            return self._send(200, CONTAINERS[cid])
        return self._send(404, {"message": "not found"})

    def do_POST(self) -> None:
        path = self._path()
        if path == "/images/create":
            return self._send(200, {"status": "downloaded"})
        if path == "/containers/create":
            length = int(self.headers.get("Content-Length", 0))
            spec = json.loads(self.rfile.read(length) or b"{}")
            name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
            cid = uuid.uuid4().hex + uuid.uuid4().hex[:32]
            CONTAINERS[cid] = {
                "Id": cid,
                "Name": f"/{name}",
                "Config": {"Hostname": name},
                "State": {"Status": "created", "Running": False},
                "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}},
                "_spec": spec,
            }
            return self._send(201, {"Id": cid})
        if path.startswith("/containers/") and path.endswith("/start"):
            cid = path.split("/")[2]
            CONTAINERS[cid]["State"] = {"Status": "running", "Running": True}
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        return self._send(404, {"message": "not found"})

    def do_DELETE(self) -> None:
        path = self._path()
        if path.startswith("/containers/"):
            cid = path.split("/")[2]
            if CONTAINERS.pop(cid, None) is None:
                return self._send(404, {"message": "No such container"})
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        return self._send(404, {"message": "not found"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=2375)
    args = parser.parse_args(argv)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
