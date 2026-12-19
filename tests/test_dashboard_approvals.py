"""Permission-request relay: GET /api/approvals and POST /api/approvals/<id>.

A fake gateway on loopback records every request. The dashboard runs against a
temporary home, so the real ~/.auto-orchestrator is never read or written.
"""
from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tools.dashboard import DashboardServer, Store

BIDI = "\u202e"


class FakeGateway:
    """Loopback stand-in for the A2A gateway. ``responder`` decides every reply."""

    def __init__(self, token: str):
        self.token = token
        self.hits: list[dict] = []
        self.responder = lambda method, path, body: (404, {"error": "not found"}, {})
        self.lock = threading.Lock()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with gateway.lock:
                    gateway.hits.append({
                        "method": self.command,
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": body,
                    })
                if self.headers.get("Authorization") != f"Bearer {gateway.token}":
                    return self._send(401, {"error": "missing or invalid bearer token"}, {})
                status, payload, extra = gateway.responder(self.command, self.path, body)
                return self._send(status, payload, extra)

            def _send(self, status, payload, extra):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for key, value in extra.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def requests(self, path_prefix: str = "/") -> list[dict]:
        with self.lock:
            return [hit for hit in self.hits if hit["path"].startswith(path_prefix)]


def sample_approval(approval_id: str = "ap-1", **overrides) -> dict:
    item = {
        "id": approval_id,
        "task_id": "task-7",
        "vault_task_id": None,
        "agent": "codex.reviewer",
        "platform": "codex",
        "role": "reviewer",
        "kind": "edit",
        "title": "Edit config outside the project",
        "command": "echo hi" + BIDI + "rm -rf ~",
        "command_truncated": False,
        "paths": ["/elsewhere/config.toml"],
        "reason": "outside_project",
        "outside_project": True,
        "diff": [{
            "path": "/elsewhere/config.toml",
            "old_text": "a = 1\nb = 2\n",
            "new_text": "a = 1\nb = 3\n",
            "truncated": False,
        }],
        "created_at": "2026-12-19T10:00:00Z",
        "expires_at": time.time() + 120,
    }
    item.update(overrides)
    return item


def free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ApprovalRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.token = "tok-" + secrets.token_hex(24)
        self.gateway = FakeGateway(self.token)
        self.server = DashboardServer(
            ("127.0.0.1", 0), Store(Path(self.tmp.name), demo=True), approvals_home=self.home)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address[:2]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.write_gateway(self.gateway.url, pid=os.getpid())
        # The CSRF token is fixed for a server's lifetime. Fetch it once, then forget that
        # GET so each test's "gateway untouched" assertion covers only what the test does.
        self._csrf = self.get_list()["csrf"]
        self.gateway.hits.clear()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.gateway.close()
        self.tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def write_gateway(self, url, pid=None, token=None):
        directory = self.home / ".auto-orchestrator" / "a2a"
        directory.mkdir(parents=True, exist_ok=True)
        if url is not None:
            (directory / "gateway.json").write_text(json.dumps({
                "url": url,
                "port": 0,
                "host": "127.0.0.1",
                "pid": pid if pid is not None else os.getpid(),
                "root": str(self.tmp.name),
                "started_at": "2026-12-19T10:00:00.000000Z",
                "spec_version": "1.0.0",
            }), encoding="utf-8")
        (directory / "token").write_text((token if token is not None else self.token) + "\n", encoding="utf-8")

    def raw(self, method, path, headers=(), body=None, host=None):
        """Send exactly the headers given, so the tests control every header the server sees."""
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.putrequest(method, path, skip_host=host is not None, skip_accept_encoding=True)
            if host is not None:
                connection.putheader("Host", host)
            for key, value in headers:
                connection.putheader(key, value)
            connection.endheaders(message_body=body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def get_list(self):
        status, body = self.raw("GET", "/api/approvals", headers=[("Origin", self.origin)])
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def csrf(self) -> str:
        return self._csrf

    def post_headers(self, csrf=None, origin=None, content_type="application/json", extra=()):
        headers = [
            ("Origin", origin if origin is not None else self.origin),
            ("X-AO-CSRF", csrf if csrf is not None else self.csrf()),
        ]
        if content_type is not None:
            headers.append(("Content-Type", content_type))
        headers.extend(extra)
        return headers

    def decide(self, approval_id="ap-1", body=None, **kwargs):
        raw_body = body if body is not None else json.dumps({"decision": "allow"}).encode("utf-8")
        headers = kwargs.pop("headers", None)
        if headers is None:
            headers = self.post_headers(**kwargs)
        headers = list(headers) + [("Content-Length", str(len(raw_body)))]
        return self.raw("POST", f"/api/approvals/{approval_id}", headers=headers, body=raw_body)

    def assert_no_token(self, body: bytes):
        self.assertNotIn(self.token.encode("utf-8"), body)

    def assert_gateway_untouched(self):
        self.assertEqual(self.gateway.requests("/admin/"), [], "gateway must receive no request")

    # -- GET /api/approvals -------------------------------------------------
    def test_running_gateway_lists_sanitised_approvals(self):
        self.gateway.responder = lambda method, path, body: (200, {
            "approvals": [
                sample_approval("ap-1"),
                sample_approval("bad id!"),
                sample_approval("ap-2", reason="mystery", secret_field="leak",
                                created_at=1_800_000_000_000, expires_at=time.time() + 60),
                "not-an-object",
            ],
            "timeout_seconds": 120,
            "root": "/work/project",
        }, {})
        payload = self.get_list()
        self.assertEqual(payload["gateway"], "running")
        self.assertEqual(payload["root"], "/work/project")
        self.assertEqual(payload["timeout_seconds"], 120)
        self.assertTrue(payload["csrf"])
        ids = [item["id"] for item in payload["approvals"]]
        self.assertEqual(ids, ["ap-1", "ap-2"], "ids outside the safe pattern and non-objects are dropped")
        first = payload["approvals"][0]
        self.assertEqual(first["reason"], "outside_project")
        self.assertIs(first["outside_project"], True)
        self.assertEqual(first["command"], "echo hi" + BIDI + "rm -rf ~",
                         "the server keeps the text intact; the browser makes it visible")
        self.assertEqual(first["diff"][0]["new_text"], "a = 1\nb = 3\n")
        self.assertAlmostEqual(first["created_at"], datetime(2026, 12, 19, 10, tzinfo=timezone.utc).timestamp())
        second = payload["approvals"][1]
        self.assertEqual(second["reason"], "other", "unknown reasons collapse to other")
        self.assertNotIn("secret_field", second)
        self.assertAlmostEqual(second["created_at"], 1_800_000_000.0, places=3)
        self.assert_no_token(json.dumps(payload).encode("utf-8"))

    def test_gateway_receives_bearer_token_and_no_origin(self):
        self.gateway.responder = lambda method, path, body: (200, {"approvals": []}, {})
        self.get_list()
        hits = self.gateway.requests("/admin/approvals")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["headers"]["authorization"], f"Bearer {self.token}")
        self.assertNotIn("origin", hits[0]["headers"])

    def test_no_state_file_reports_stopped_without_contacting_anything(self):
        (self.home / ".auto-orchestrator" / "a2a" / "gateway.json").unlink()
        payload = self.get_list()
        self.assertEqual(payload["gateway"], "stopped")
        self.assertEqual(payload["approvals"], [])
        self.assertIsNone(payload["root"])
        self.assertIsNone(payload["timeout_seconds"])
        self.assert_gateway_untouched()

    def test_dead_recorded_process_reports_stopped(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.write_gateway(self.gateway.url, pid=child.pid)
        payload = self.get_list()
        self.assertEqual(payload["gateway"], "stopped")
        self.assert_gateway_untouched()

    def test_non_loopback_or_unsafe_urls_are_never_contacted(self):
        unsafe = [
            "http://203.0.113.7:8765",
            "https://127.0.0.1:8765",
            "http://user:secret@127.0.0.1:8765",
            f"{self.gateway.url}/extra",
            "http://127.0.0.1",
            "file:///etc/passwd",
            "",
        ]
        for url in unsafe:
            with self.subTest(url=url):
                self.write_gateway(url)
                payload = self.get_list()
                self.assertEqual(payload["gateway"], "unreachable")
                self.assertEqual(payload["approvals"], [])
        self.assert_gateway_untouched()

    def test_refused_connection_is_unreachable_and_token_free(self):
        self.write_gateway(f"http://127.0.0.1:{free_closed_port()}")
        status, body = self.raw("GET", "/api/approvals", headers=[("Origin", self.origin)])
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["gateway"], "unreachable")
        self.assert_no_token(body)

    def test_gateway_rejecting_the_token_is_unreachable(self):
        self.write_gateway(self.gateway.url, token="wrong-token-value")
        payload = self.get_list()
        self.assertEqual(payload["gateway"], "unreachable")
        self.assertEqual(len(self.gateway.requests("/admin/approvals")), 1)

    def test_redirects_from_the_gateway_are_not_followed(self):
        self.gateway.responder = lambda method, path, body: (
            302, b"", {"Location": f"{self.gateway.url}/admin/elsewhere"})
        payload = self.get_list()
        self.assertEqual(payload["gateway"], "unreachable")
        self.assertEqual(self.gateway.requests("/admin/elsewhere"), [])

    def test_malformed_gateway_body_is_unreachable(self):
        self.gateway.responder = lambda method, path, body: (200, b"<html>not json</html>", {})
        self.assertEqual(self.get_list()["gateway"], "unreachable")
        self.gateway.responder = lambda method, path, body: (200, {"approvals": "nope"}, {})
        self.assertEqual(self.get_list()["gateway"], "unreachable")

    def test_list_rejects_untrusted_host_and_cross_site_requests(self):
        status, _ = self.raw("GET", "/api/approvals", host="attacker.example")
        self.assertEqual(status, 403)
        status, _ = self.raw("GET", "/api/approvals", headers=[("Sec-Fetch-Site", "cross-site")])
        self.assertEqual(status, 403)
        self.assert_gateway_untouched()

    # -- POST /api/approvals/<id>: passthrough ----------------------------
    def test_allow_and_deny_are_forwarded_with_the_exact_body(self):
        seen = []

        def responder(method, path, body):
            seen.append((path, json.loads(body)))
            decision = json.loads(body)["decision"]
            return 200, {"id": "ap-1", "decision": decision, "status": "resolved"}, {}

        self.gateway.responder = responder
        for decision in ("allow", "deny"):
            status, body = self.decide(body=json.dumps({"decision": decision}).encode("utf-8"))
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body), {"id": "ap-1", "decision": decision, "status": "resolved"})
            self.assert_no_token(body)
        self.assertEqual(seen, [
            ("/admin/approvals/ap-1", {"decision": "allow"}),
            ("/admin/approvals/ap-1", {"decision": "deny"}),
        ])
        for hit in self.gateway.requests("/admin/approvals/ap-1"):
            self.assertEqual(hit["headers"]["authorization"], f"Bearer {self.token}")
            self.assertNotIn("origin", hit["headers"])
            self.assertNotIn("x-ao-csrf", hit["headers"])

    def test_gateway_status_codes_pass_through_with_safe_messages(self):
        leaking = f"already decided; token {self.token}"
        cases = {
            400: {"error": "decision must be allow or deny"},
            404: {"error": "unknown approval"},
            409: {"error": leaking},
        }
        for code, payload in cases.items():
            with self.subTest(status=code):
                self.gateway.responder = lambda method, path, body, code=code, payload=payload: (code, payload, {})
                status, body = self.decide()
                self.assertEqual(status, code)
                self.assertIn("error", json.loads(body))
                self.assert_no_token(body)
        self.assertEqual(json.loads(self.decide()[1])["error"], "agent gateway error",
                         "a gateway message that echoes the token is replaced")

    def test_gateway_failures_map_to_503(self):
        self.gateway.responder = lambda method, path, body: (500, {"error": "boom"}, {})
        self.assertEqual(self.decide()[0], 503)
        self.gateway.responder = lambda method, path, body: (200, b"not json", {})
        self.assertEqual(self.decide()[0], 503)
        self.gateway.responder = lambda method, path, body: (302, b"", {"Location": "/x"})
        self.assertEqual(self.decide()[0], 503)

    def test_gateway_down_is_503(self):
        self.write_gateway(f"http://127.0.0.1:{free_closed_port()}")
        status, body = self.decide()
        self.assertEqual(status, 503)
        self.assert_no_token(body)

    def test_no_state_file_is_503_for_decisions(self):
        (self.home / ".auto-orchestrator" / "a2a" / "gateway.json").unlink()
        self.assertEqual(self.decide()[0], 503)
        self.assert_gateway_untouched()

    def test_demo_mode_never_relays_to_a_gateway(self):
        demo_server = DashboardServer(
            ("127.0.0.1", 0), Store(Path(self.tmp.name), demo=True),
            approvals_home=self.home, approvals_enabled=False)
        thread = threading.Thread(target=demo_server.serve_forever, daemon=True)
        thread.start()
        try:
            port = demo_server.server_address[1]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", "/api/approvals", headers={"Origin": f"http://127.0.0.1:{port}"})
            payload = json.loads(connection.getresponse().read())
            self.assertEqual(payload["gateway"], "stopped")
            self.assertEqual(payload["approvals"], [])
            self.assert_gateway_untouched()
        finally:
            demo_server.shutdown()
            demo_server.server_close()
            thread.join(timeout=5)

    # -- POST /api/approvals/<id>: every rejection happens before the gateway
    def test_missing_or_wrong_csrf_is_403_and_never_reaches_the_gateway(self):
        cases = [
            [("Origin", self.origin), ("Content-Type", "application/json")],
            [("Origin", self.origin), ("Content-Type", "application/json"), ("X-AO-CSRF", "nope")],
            [("Origin", self.origin), ("Content-Type", "application/json"), ("X-AO-CSRF", self.csrf()[:-2])],
        ]
        body = json.dumps({"decision": "allow"}).encode("utf-8")
        for headers in cases:
            with self.subTest(headers=headers):
                status, _ = self.raw("POST", "/api/approvals/ap-1", headers=headers + [
                    ("Content-Length", str(len(body)))], body=body)
                self.assertEqual(status, 403)
        self.assert_gateway_untouched()

    def test_csrf_is_checked_before_the_body_is_parsed(self):
        status, _ = self.raw("POST", "/api/approvals/ap-1", headers=[
            ("Origin", self.origin), ("Content-Type", "text/plain"), ("Content-Length", "3")], body=b"xyz")
        self.assertEqual(status, 403)

    def test_missing_or_foreign_origin_is_403(self):
        csrf = self.csrf()
        headers = [("X-AO-CSRF", csrf), ("Content-Type", "application/json")]
        status, _ = self.decide(headers=headers, body=b'{"decision":"allow"}')
        self.assertEqual(status, 403, "missing Origin")
        foreign = self.raw("POST", "/api/approvals/ap-1", headers=[
            ("Origin", "http://attacker.example"), ("X-AO-CSRF", csrf),
            ("Content-Type", "application/json"), ("Content-Length", "2")], body=b"{}")
        self.assertEqual(foreign[0], 403, "foreign Origin")
        null_origin = self.raw("POST", "/api/approvals/ap-1", headers=[
            ("Origin", "null"), ("X-AO-CSRF", csrf),
            ("Content-Type", "application/json"), ("Content-Length", "2")], body=b"{}")
        self.assertEqual(null_origin[0], 403, "null Origin")
        self.assert_gateway_untouched()

    def test_cross_site_fetch_metadata_and_bad_host_are_403(self):
        csrf = self.csrf()
        base = [("Origin", self.origin), ("X-AO-CSRF", csrf), ("Content-Type", "application/json"),
                ("Content-Length", "2")]
        status, _ = self.raw("POST", "/api/approvals/ap-1", headers=base + [("Sec-Fetch-Site", "cross-site")],
                             body=b"{}")
        self.assertEqual(status, 403)
        status, _ = self.raw("POST", "/api/approvals/ap-1", headers=base, body=b"{}", host="attacker.example")
        self.assertEqual(status, 403)
        self.assert_gateway_untouched()

    def test_wrong_content_type_is_415(self):
        status, _ = self.decide(content_type="text/plain")
        self.assertEqual(status, 415)
        self.assert_gateway_untouched()

    def test_content_type_parameters_are_allowed(self):
        self.gateway.responder = lambda method, path, body: (200, {"id": "ap-1", "decision": "allow",
                                                                   "status": "resolved"}, {})
        headers = self.post_headers(content_type="application/json; charset=utf-8")
        self.assertEqual(self.decide(headers=headers)[0], 200)

    def test_oversize_body_is_413(self):
        body = b'{"decision":"allow","pad":"' + b"x" * 1100 + b'"}'
        status, _ = self.decide(body=body)
        self.assertEqual(status, 413)
        self.assert_gateway_untouched()

    def test_missing_content_length_is_411(self):
        headers = self.post_headers()
        status, _ = self.raw("POST", "/api/approvals/ap-1", headers=headers, body=None)
        self.assertEqual(status, 411)
        self.assert_gateway_untouched()

    def test_invalid_content_length_is_400(self):
        headers = self.post_headers() + [("Content-Length", "abc")]
        status, _ = self.raw("POST", "/api/approvals/ap-1", headers=headers, body=b"{}")
        self.assertEqual(status, 400)
        self.assert_gateway_untouched()

    def test_empty_body_is_400(self):
        status, _ = self.decide(body=b"")
        self.assertEqual(status, 400)
        self.assert_gateway_untouched()

    def test_bad_approval_ids_are_400(self):
        for approval_id in ("bad.id", "has%20space", "x" * 129, "a%2Fb"):
            with self.subTest(id=approval_id):
                status, _ = self.decide(approval_id=approval_id)
                self.assertEqual(status, 400)
        self.assert_gateway_untouched()

    def test_bad_decisions_are_400(self):
        bodies = [
            b'{"decision":"always"}',
            b'{"decision":"ALLOW"}',
            b'{"decision":null}',
            b'{"decision":"allow","extra":true}',
            b'{"approve_all":true}',
            b'["allow"]',
            b"not json",
            b"\xff\xfe",
        ]
        for body in bodies:
            with self.subTest(body=body):
                status, _ = self.decide(body=body)
                self.assertEqual(status, 400)
        self.assert_gateway_untouched()

    def test_other_posts_and_methods_keep_405(self):
        csrf = self.csrf()
        status, _ = self.raw("POST", "/api/state", headers=[("Origin", self.origin)], body=b"{}")
        self.assertEqual(status, 405)
        status, _ = self.raw("POST", "/api/approvals/ap-1/extra", headers=[
            ("Origin", self.origin), ("X-AO-CSRF", csrf), ("Content-Type", "application/json"),
            ("Content-Length", "2")], body=b"{}")
        self.assertEqual(status, 405)
        for method in ("PUT", "DELETE", "PATCH"):
            with self.subTest(method=method):
                status, _ = self.raw(method, "/api/approvals/ap-1", headers=[("Origin", self.origin)])
                self.assertEqual(status, 405)
                status, _ = self.raw(method, "/api/state", headers=[("Origin", self.origin)])
                self.assertEqual(status, 405)
        status, _ = self.raw("POST", "/api/state", headers=[("Origin", "http://attacker.example")], body=b"{}")
        self.assertEqual(status, 403)
        self.assert_gateway_untouched()

    def test_each_server_start_gets_a_fresh_csrf_token(self):
        other = DashboardServer(("127.0.0.1", 0), Store(Path(self.tmp.name), demo=True),
                                approvals_home=self.home)
        try:
            self.assertNotEqual(other.approvals.csrf, self.server.approvals.csrf)
            self.assertGreaterEqual(len(self.server.approvals.csrf), 40)
        finally:
            other.server_close()


if __name__ == "__main__":
    unittest.main()
