#!/usr/bin/env python3
"""Read-only Docker API proxy (docs/docker-ro.md).

    docker-ro.py serve     listen on DOCKER_RO_PORT (2375), forward allowed
                           requests to DOCKER_RO_SOCKET (/var/run/docker.sock)
    docker-ro.py health    exit 0 if the port listens and the socket connects

Only these requests pass, everything else gets 403 (default deny):

    GET|HEAD /_ping            GET /version, /info
    GET /containers/json       GET /containers/<name>/json   (Env redacted)
    GET /containers/<name>/logs
    GET /events
    GET /images/json           GET /images/<ref>/json        (Env redacted)

each optionally prefixed with an API version (/v1.47/...). Query keys are
allow-listed per endpoint and the query is re-encoded; the path must be plain
(no '%', '..', '//'); a request body or an Upgrade header is refused, and the
upstream request is built from scratch (no client header is forwarded).

Why not GET on whole sections (tecnativa/docker-socket-proxy CONTAINERS=1):
GET /containers/<id>/archive and /export read any file of any container,
GET /containers/<id>/attach/ws writes to its stdin, and inspect shows the
decrypted secrets other services get through their environment. The agent
that uses this reads logs written by strangers (prompt injection), so it gets
the listed endpoints only and never sees environment values.

Stdlib only.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse

SOCKET_PATH = os.environ.get("DOCKER_RO_SOCKET", "/var/run/docker.sock")
PORT = int(os.environ.get("DOCKER_RO_PORT", "2375"))
MAX_CLIENTS = int(os.environ.get("DOCKER_RO_MAX_CLIENTS", "32"))
REDACTED = "<redacted by docker-ro>"

NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"           # container id or name
IMAGE = r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,254}"       # repo[:tag][@sha256:...] or id
VERSION_PREFIX = re.compile(r"^/v[0-9]{1,2}\.[0-9]{1,3}(?=/)")

LOGS_KEYS = {"follow", "stdout", "stderr", "since", "until", "timestamps", "tail", "details"}
# (methods, path regex without the version prefix, allowed query keys, redaction)
ROUTES = [
    ({"GET", "HEAD"}, r"/_ping", set(), None),
    ({"GET"}, r"/version", set(), None),
    ({"GET"}, r"/info", set(), None),
    ({"GET"}, r"/containers/json", {"all", "limit", "size", "filters", "before", "since"}, None),
    ({"GET"}, rf"/containers/{NAME}/json", {"size"}, "container"),
    ({"GET"}, rf"/containers/{NAME}/logs", LOGS_KEYS, None),
    ({"GET"}, r"/events", {"since", "until", "filters", "type"}, None),
    ({"GET"}, r"/images/json", {"all", "filters", "digests", "shared-size", "manifests"}, None),
    ({"GET"}, rf"/images/{IMAGE}/json", {"manifests", "platform"}, "image"),
]
ROUTES = [(m, re.compile(p), k, r) for m, p, k, r in ROUTES]

HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "upgrade",
              "proxy-authenticate", "proxy-authorization", "te", "trailer"}


class Denied(Exception):
    pass


def decide(method: str, target: str, headers: dict[str, str] | None = None):
    """-> (upstream target, redaction) or raise Denied(reason).

    headers: lower-case names of the client request."""
    headers = headers or {}
    if not target.startswith("/") or target.startswith("//"):
        raise Denied("request target must be a plain path")
    if any(ord(c) < 0x21 or ord(c) > 0x7e for c in target):
        raise Denied("non-printable character in the request target")
    path, _, query = target.partition("?")
    if "#" in target:
        raise Denied("fragment in the request target")
    if "%" in path or "\\" in path:
        raise Denied("encoded characters in the path")
    if "//" in path or any(seg in (".", "..") for seg in path.split("/")):
        raise Denied("path is not normalized")

    version = VERSION_PREFIX.match(path)
    bare = path[version.end():] if version else path
    for methods, pattern, keys, redact in ROUTES:
        if not pattern.fullmatch(bare):
            continue
        if method not in methods:
            raise Denied(f"method {method} (read-only proxy)")
        if headers.get("upgrade") or "upgrade" in headers.get("connection", "").lower():
            raise Denied("connection upgrade (attach/hijack)")
        if headers.get("transfer-encoding") or headers.get("content-length", "0").strip() not in ("", "0"):
            raise Denied("request body")
        try:
            pairs = urllib.parse.parse_qsl(query, keep_blank_values=True,
                                           strict_parsing=bool(query), max_num_fields=32)
        except ValueError:
            raise Denied("malformed query") from None
        bad = sorted({k for k, _ in pairs if k not in keys})
        if bad:
            raise Denied(f"query parameter(s) {', '.join(bad)} not allowed here")
        clean = urllib.parse.urlencode(pairs)
        return (path + ("?" + clean if clean else "")), redact
    raise Denied(f"{method} {bare} is not an allowed endpoint")


def _redact_env(config) -> None:
    if isinstance(config, dict) and isinstance(config.get("Env"), list):
        config["Env"] = [f"{str(e).split('=', 1)[0]}={REDACTED}" for e in config["Env"]]


def redact(kind: str, body: bytes) -> bytes:
    """Container/image inspect without environment values (keys stay)."""
    data = json.loads(body)
    if isinstance(data, dict):
        _redact_env(data.get("Config"))
        if kind == "image":
            _redact_env(data.get("ContainerConfig"))
    return json.dumps(data).encode()


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float | None = None):
        super().__init__("docker", timeout=timeout)
        self.unix_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.unix_path)
        self.sock = sock


def log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}", flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "docker-ro"
    sys_version = ""
    slots = threading.BoundedSemaphore(MAX_CLIENTS)

    def log_message(self, fmt, *args):  # default access log off; see log()
        pass

    def _send_json(self, status: int, message: str) -> None:
        body = json.dumps({"message": message}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _handle(self) -> None:
        method = self.command
        client = self.client_address[0]
        headers = {k.lower(): v for k, v in self.headers.items()}
        try:
            upstream_target, redaction = decide(method, self.path, headers)
        except Denied as exc:
            log(f"deny  {client} {method} {self.path[:200]!r}: {exc}")
            self._send_json(403, f"docker-ro: {exc} (read-only Docker API, infra-vps docs/docker-ro.md)")
            return
        if not self.slots.acquire(blocking=False):
            log(f"busy  {client} {method} {self.path[:200]!r}")
            self._send_json(503, "docker-ro: too many open requests")
            return
        try:
            self._forward(method, upstream_target, redaction, client)
        finally:
            self.slots.release()

    def _forward(self, method, target, redaction, client) -> None:
        conn = UnixHTTPConnection(SOCKET_PATH)  # no timeout: logs -f / events stream
        try:
            conn.request(method, target, headers={"Host": "docker", "User-Agent": "docker-ro"})
            resp = conn.getresponse()
        except OSError as exc:
            conn.close()
            log(f"error {client} {method} {target!r}: docker socket: {exc}")
            self._send_json(502, f"docker-ro: cannot reach the Docker socket: {exc}")
            return
        log(f"allow {client} {method} {target!r} -> {resp.status}")
        try:
            passthrough = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP]
            if redaction and resp.status == 200 and method == "GET":
                body = redact(redaction, resp.read())
                self.send_response(resp.status)
                for k, v in passthrough:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            else:
                # Streams (logs -f, events) and everything else: close-delimited.
                self.send_response(resp.status)
                for k, v in passthrough:
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                if method != "HEAD":
                    while True:
                        chunk = resp.read1(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as exc:  # inspect answer is not JSON: never pass it unredacted
            log(f"error {client} {method} {target!r}: cannot redact: {exc}")
        finally:
            conn.close()
            self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _handle
    do_CONNECT = do_TRACE = _handle


def health() -> int:
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=3):
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(3)
        sock.connect(SOCKET_PATH)
        sock.close()
    except OSError as exc:
        print(f"docker-ro unhealthy: {exc}", file=sys.stderr)
        return 1
    return 0


def serve() -> int:
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log(f"docker-ro listening on :{PORT}, upstream {SOCKET_PATH}, read-only allowlist")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "health":
        sys.exit(health())
    if command == "serve":
        sys.exit(serve())
    print("usage: docker-ro.py [serve|health]", file=sys.stderr)
    sys.exit(2)
