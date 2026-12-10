"""Read-only Docker API proxy (docker-ro/image/docker-ro.py, docs/docker-ro.md)."""
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socket
import socketserver
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("docker_ro", ROOT / "docker-ro" / "image" / "docker-ro.py")
docker_ro = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(docker_ro)


class DecideTests(unittest.TestCase):
    def allowed(self, method, target, headers=None):
        return docker_ro.decide(method, target, headers)

    def denied(self, method, target, headers=None):
        with self.assertRaises(docker_ro.Denied, msg=f"{method} {target} {headers}"):
            docker_ro.decide(method, target, headers)

    def test_docker_cli_reads(self):
        for method, target in [
            ("HEAD", "/_ping"), ("GET", "/_ping"), ("GET", "/version"), ("GET", "/v1.57/info"),
            ("GET", "/v1.57/containers/json?all=1"),
            ("GET", "/v1.57/containers/ops-agent-agent-1/json"),
            ("GET", "/v1.57/containers/0123abcdef/logs?stdout=1&stderr=1&tail=50&timestamps=1"),
            ("GET", "/v1.57/containers/x/logs?follow=1&stdout=1&since=1700000000"),
            ("GET", "/v1.57/events?since=1700000000&filters=%7B%22type%22%3A%5B%22container%22%5D%7D"),
            ("GET", "/v1.57/images/json"),
            ("GET", "/v1.57/images/ghcr.io/owner/app:1.2@sha256:abc/json"),
        ]:
            target_out, _ = self.allowed(method, target)
            self.assertTrue(target_out.startswith(target.split("?")[0]), target_out)

    def test_redaction_kind(self):
        self.assertEqual(self.allowed("GET", "/containers/x/json")[1], "container")
        self.assertEqual(self.allowed("GET", "/images/alpine:3/json")[1], "image")
        self.assertIsNone(self.allowed("GET", "/containers/x/logs")[1])

    def test_query_is_reencoded(self):
        target, _ = self.allowed("GET", "/events?filters=%7B%7D&since=1")
        self.assertEqual(target, "/events?filters=%7B%7D&since=1")

    def test_writes_denied(self):
        for method, target in [
            ("POST", "/containers/create"), ("POST", "/v1.57/containers/create"),
            ("POST", "/containers/x/exec"), ("POST", "/exec/x/start"),
            ("POST", "/containers/x/stop"), ("POST", "/containers/x/start"),
            ("POST", "/containers/x/kill"), ("DELETE", "/containers/x"),
            ("POST", "/build"), ("POST", "/images/create?fromImage=alpine"),
            ("DELETE", "/images/alpine"), ("POST", "/volumes/create"),
            ("POST", "/containers/json"), ("PUT", "/containers/x/archive"),
            ("DELETE", "/containers/x/json"), ("POST", "/_ping"), ("CONNECT", "/_ping"),
        ]:
            self.denied(method, target)

    def test_dangerous_reads_denied(self):
        for target in [
            "/containers/x/archive?path=/", "/containers/x/export",
            "/containers/x/attach/ws?stdin=1&stream=1", "/containers/x/top",
            "/containers/x/changes", "/volumes", "/networks", "/secrets", "/configs",
            "/plugins", "/swarm", "/nodes", "/services", "/tasks", "/system/df",
            "/distribution/alpine/json", "/images/alpine/get", "/images/get",
            "/session", "/grpc", "/exec/x/json",
        ]:
            self.denied("GET", target)

    def test_tricks_denied(self):
        for target in [
            "/containers/x/../../build", "/containers/../json", "/containers/./json",
            "/containers/%2e%2e/json", "/containers%2fjson", "//containers/json",
            "/containers//json", "http://docker/containers/json", "containers/json",
            "/containers/json?all=1&x=1", "/containers/x/logs?follow=1&path=/etc",
            "/containers/json#x", "/containers/x\\..\\json", "/containers/a b/json",
            "/v1.57/v1.57/containers/create", "/vX/containers/json",
            "/images/../containers/x/archive/json",
        ]:
            self.denied("GET", target)

    def test_body_and_upgrade_denied(self):
        self.denied("GET", "/containers/json", {"content-length": "5"})
        self.denied("GET", "/containers/json", {"transfer-encoding": "chunked"})
        self.denied("GET", "/containers/x/json", {"upgrade": "tcp", "connection": "Upgrade"})
        self.denied("GET", "/containers/x/json", {"connection": "keep-alive, Upgrade"})
        self.allowed("GET", "/containers/json", {"content-length": "0", "connection": "close"})

    def test_redact(self):
        body = json.dumps({"Id": "x", "Config": {"Env": ["TOKEN=secret", "PATH=/usr/bin", "EMPTY"]},
                           "ContainerConfig": {"Env": ["A=b"]}}).encode()
        out = json.loads(docker_ro.redact("container", body))
        self.assertEqual(out["Config"]["Env"], ["TOKEN=<redacted by docker-ro>",
                                                "PATH=<redacted by docker-ro>",
                                                "EMPTY=<redacted by docker-ro>"])
        self.assertNotIn(b"secret", docker_ro.redact("container", body))
        image = json.loads(docker_ro.redact("image", body))
        self.assertEqual(image["ContainerConfig"]["Env"], ["A=<redacted by docker-ro>"])


class FakeDocker(http.server.BaseHTTPRequestHandler):
    """Minimal Docker daemon on a unix socket: records every request."""
    requests = []

    def log_message(self, *args):
        pass

    def _reply(self):
        FakeDocker.requests.append((self.command, self.path, dict(self.headers)))
        if self.path.endswith("/logs?follow=1&stdout=1"):
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.docker.multiplexed-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for line in (b"one\n", b"two\n"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
            self.wfile.write(b"0\r\n\r\n")
            return
        if self.path.endswith("/json") and "/containers/" in self.path and "/containers/json" not in self.path:
            body = json.dumps({"Id": "abc", "Config": {"Env": ["SECRET=hunter2"]}}).encode()
        else:
            body = b'"OK"'
        self.send_response(200)
        self.send_header("Api-Version", "1.57")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_DELETE = _reply


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        request, _ = super().get_request()
        return request, ("local", 0)


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        sock_path = os.path.join(cls.tmp.name, "docker.sock")
        cls.docker = UnixHTTPServer(sock_path, FakeDocker)
        threading.Thread(target=cls.docker.serve_forever, daemon=True).start()
        docker_ro.SOCKET_PATH = sock_path
        docker_ro.log = lambda message: None
        cls.proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), docker_ro.Handler)
        cls.proxy.daemon_threads = True
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()
        cls.port = cls.proxy.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.proxy.shutdown()
        cls.docker.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        FakeDocker.requests.clear()

    def request(self, method, target, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, target, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def test_ping_and_headers_pass(self):
        resp, data = self.request("GET", "/_ping")
        self.assertEqual((resp.status, data), (200, b'"OK"'))
        self.assertEqual(resp.getheader("Api-Version"), "1.57")
        resp, data = self.request("HEAD", "/_ping")
        self.assertEqual((resp.status, data), (200, b""))

    def test_inspect_is_redacted(self):
        resp, data = self.request("GET", "/v1.57/containers/abc/json")
        self.assertEqual(resp.status, 200)
        self.assertNotIn(b"hunter2", data)
        self.assertEqual(json.loads(data)["Config"]["Env"], ["SECRET=<redacted by docker-ro>"])

    def test_stream_passes(self):
        resp, data = self.request("GET", "/containers/abc/logs?follow=1&stdout=1")
        self.assertEqual((resp.status, data), (200, b"one\ntwo\n"))

    def test_client_headers_are_not_forwarded(self):
        self.request("GET", "/containers/json?all=1", headers={"X-Registry-Auth": "x", "Cookie": "c"})
        method, path, headers = FakeDocker.requests[-1]
        self.assertEqual((method, path), ("GET", "/containers/json?all=1"))
        self.assertNotIn("X-Registry-Auth", headers)
        self.assertNotIn("Cookie", headers)

    def test_leading_double_slash_is_collapsed_by_http_server(self):
        # http.server (3.12+) turns //x into /x before decide() sees it; the
        # upstream then gets the same normalized path, never //.
        resp, _ = self.request("GET", "//containers/json")
        self.assertEqual(resp.status, 200)
        self.assertEqual(FakeDocker.requests[-1][1], "/containers/json")
        resp, _ = self.request("POST", "//containers/create", body=b"{}")
        self.assertEqual(resp.status, 403)

    def test_denied_never_reaches_docker(self):
        for method, target, body in [
            ("POST", "/containers/create", b'{"Image":"alpine"}'),
            ("POST", "/containers/abc/exec", b"{}"),
            ("DELETE", "/containers/abc", None),
            ("GET", "/containers/abc/archive?path=/", None),
            ("GET", "/containers/json", b"x"),
        ]:
            resp, data = self.request(method, target, body=body)
            self.assertEqual(resp.status, 403, target)
            self.assertIn(b"docker-ro", data)
        self.assertEqual(FakeDocker.requests, [])


class ComposeTests(unittest.TestCase):
    def test_service_hardening(self):
        text = (ROOT / "docker-compose.yml").read_text()
        service = text.split("\n  docker-ro:\n", 1)[1].split("\n  # egress-proxy-*", 1)[0]
        for needle in ("read_only: true", "cap_drop: [ALL]", "no-new-privileges:true",
                       "target: /var/run/docker.sock", "create_host_path: false",
                       "infra-vps.fix: github-workflow", '"${DOCKER_GID:-983}"'):
            self.assertIn(needle, service)
        self.assertNotIn("ports:", service)
        self.assertNotIn("default", service)
        self.assertNotIn("edge", service)
        self.assertEqual(service.count("read_only: true"), 2)  # root fs + socket mount
        networks = text.split("\nnetworks:\n", 1)[1]
        self.assertIn("name: ${DOCKER_RO_NETWORK:-egress-ops-agent}", networks)

    def test_dockerfile_refresh(self):
        text = (ROOT / "docker-ro" / "image" / "Dockerfile").read_text()
        self.assertLess(text.index("ARG SECURITY_REFRESH"), text.index("apk upgrade"))
        self.assertIn("USER 65534", text)


if __name__ == "__main__":
    unittest.main()
