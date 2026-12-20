"""Model choices: GET /api/models, GET /api/models/<platform> and POST /api/models.

Every test runs against a temporary home and a temporary project. A fake CLI runner
answers the catalog calls, so no real CLI runs and the real ~/.auto-orchestrator is
never read or written.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import socket
import threading
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace

from tools import model_registry as registry
from tools.dashboard import Catalog, DashboardServer, MODEL_BODY_LIMIT, Store

CODEX_JSON = json.dumps({"models": [
    {
        "slug": "gpt-6-sol",
        "display_name": "GPT-6-Sol",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")],
    },
    {
        "slug": "gpt-6-luna",
        "display_name": "GPT-6-Luna",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high", "xhigh", "max")],
    },
]})
OPENCODE_OUT = "opencode-go/deepseek-v4.1-flash\nopencode-go/deepseek-v4-pro\n"


class FakeCLI:
    """Answers `codex debug models`, `opencode models` and each `--version` probe."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.codex_rc = 0
        self.lock = threading.Lock()
        self.delay = 0.0

    def __call__(self, argv, timeout):
        name = re.split(r"[\\/]", argv[0])[-1]
        with self.lock:
            self.calls.append([name, *argv[1:]])
        if argv[1:] == ["--version"]:
            return SimpleNamespace(returncode=0, stdout=f"{name} 1.2.3\n", stderr="")
        if name == "codex" and argv[1:] == ["debug", "models"]:
            return SimpleNamespace(returncode=self.codex_rc, stdout=CODEX_JSON if self.codex_rc == 0 else "",
                                   stderr="" if self.codex_rc == 0 else "boom")
        if name == "opencode" and argv[1:] == ["models"]:
            return SimpleNamespace(returncode=0, stdout=OPENCODE_OUT, stderr="")
        return SimpleNamespace(returncode=127, stdout="", stderr="unexpected call")

    def list_calls(self, name: str, sub: list[str]) -> int:
        with self.lock:
            return sum(1 for call in self.calls if call[0] == name and call[1:] == sub)


def which_for(names):
    return lambda binary: f"/fake/bin/{binary}" if binary in names else None


class ModelsServerTests(unittest.TestCase):
    platforms_with_cli = ("codex", "opencode")

    def setUp(self):
        self.tmp = __import__("tempfile").TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.home.mkdir()
        self.project = base / "project"
        self.project.mkdir()
        self.cli = FakeCLI()
        self.catalog = Catalog.load(base / "projects.json", root=self.project, no_register=False)
        self.project_id = self.catalog.default_id
        self.server = DashboardServer(
            ("127.0.0.1", 0), catalog=self.catalog, approvals_home=self.home, models_home=self.home,
            models_runner=self.cli, models_which=which_for(self.platforms_with_cli))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address[:2]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.csrf = self.server.csrf

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def raw(self, method, path, headers=(), body=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            has_host = any(key.lower() == "host" for key, _ in headers)
            connection.putrequest(method, path, skip_host=has_host, skip_accept_encoding=True)
            for key, value in headers:
                connection.putheader(key, value)
            connection.endheaders(message_body=body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def get(self, path):
        status, body = self.raw("GET", path, headers=[("Origin", self.origin)])
        return status, json.loads(body) if body else None

    def post_headers(self, csrf=None, origin=None, content_type="application/json", extra=()):
        headers = [
            ("Origin", origin if origin is not None else self.origin),
            ("X-AO-CSRF", csrf if csrf is not None else self.csrf),
        ]
        if content_type is not None:
            headers.append(("Content-Type", content_type))
        headers.extend(extra)
        return headers

    def post(self, payload=None, *, raw_body=None, **kwargs):
        body = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
        headers = kwargs.pop("headers", None)
        if headers is None:
            headers = self.post_headers(**kwargs)
        headers = list(headers) + [("Content-Length", str(len(body)))]
        status, data = self.raw("POST", "/api/models", headers=headers, body=body)
        return status, json.loads(data) if data else None

    def choice(self, **overrides):
        body = {"scope": "global", "platform": "codex", "role": "subagent", "model": "gpt-6-luna", "effort": "max"}
        body.update(overrides)
        if body.get("scope") != "project":
            body.pop("project", None)
        else:
            body.setdefault("project", self.project_id)
        return body

    def global_file(self) -> Path:
        return self.home / ".auto-orchestrator" / "models.toml"

    def project_file(self) -> Path:
        return self.project / ".auto-orchestrator" / "models.toml"

    def read_toml(self, path: Path) -> dict:
        return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def row(self, payload, scope, platform, role):
        rows = payload["scopes"][scope]
        return next(item for item in rows if item["platform"] == platform and item["role"] == role)


class OverviewTests(ModelsServerTests):
    def test_overview_lists_every_platform_and_role_for_both_scopes(self):
        status, payload = self.get(f"/api/models?project={self.project_id}")
        self.assertEqual(status, 200)
        self.assertEqual(payload["csrf"], self.csrf)
        self.assertIs(payload["editable"], True)
        self.assertIs(payload["demo"], False)
        self.assertEqual(payload["project"]["project_id"], self.project_id)
        self.assertEqual(payload["roles"], ["orchestrator", "subagent"])
        self.assertEqual(len(payload["scopes"]["global"]), 10)
        self.assertEqual(len(payload["scopes"]["project"]), 10)
        first = payload["scopes"]["global"][0]
        self.assertEqual(set(first), {"platform", "role", "model", "effort", "status", "reason",
                                      "scope", "checked_at", "override"})
        self.assertEqual(first["status"], "unset")
        self.assertIsNone(first["model"])

    def test_overview_without_project_has_global_rows_only(self):
        status, payload = self.get("/api/models")
        self.assertEqual(status, 200)
        self.assertIsNone(payload["project"])
        self.assertIsNone(payload["scopes"]["project"])
        self.assertEqual(len(payload["scopes"]["global"]), 10)

    def test_csrf_is_the_same_token_the_approvals_use(self):
        status, payload = self.get("/api/models")
        self.assertEqual(status, 200)
        self.assertEqual(payload["csrf"], self.server.approvals.csrf)
        self.assertGreaterEqual(len(payload["csrf"]), 40)

    def test_overview_never_runs_a_cli(self):
        self.get(f"/api/models?project={self.project_id}")
        self.assertEqual(self.cli.calls, [])

    def test_unknown_or_repeated_project_is_refused(self):
        for query in ("project=p_0000000000000000", "project=", f"project={self.project_id}&project={self.project_id}"):
            with self.subTest(query=query):
                status, _ = self.get(f"/api/models?{query}")
                self.assertIn(status, (400, 404))
        status, _ = self.get("/api/models?project=../../etc")
        self.assertEqual(status, 404)

    def test_unreadable_project_root_is_409(self):
        self.catalog.projects[self.project_id].error = "Project root is unavailable"
        status, payload = self.get(f"/api/models?project={self.project_id}")
        self.assertEqual(status, 409)
        self.assertIn("unavailable", payload["error"])

    def test_invalid_configuration_file_is_409_not_a_crash(self):
        self.global_file().parent.mkdir(parents=True, exist_ok=True)
        self.global_file().write_text("[codex\nsubagent = nope", encoding="utf-8")
        status, payload = self.get("/api/models")
        self.assertEqual(status, 409)
        self.assertIn("invalid model configuration", payload["error"])


class CatalogRouteTests(ModelsServerTests):
    def test_catalog_lists_models_and_caches_for_a_minute(self):
        status, payload = self.get("/api/models/codex")
        self.assertEqual(status, 200)
        self.assertEqual(payload["platform"], "codex")
        self.assertEqual(payload["status"], "ok")
        self.assertIs(payload["cached"], False)
        ids = [item["id"] for item in payload["models"]]
        self.assertEqual(ids, ["gpt-6-sol", "gpt-6-luna"])
        self.assertEqual(payload["models"][0]["efforts"][:3], ["low", "medium", "high"])
        self.assertEqual(self.cli.list_calls("codex", ["debug", "models"]), 1)

        status, cached = self.get("/api/models/codex")
        self.assertIs(cached["cached"], True)
        self.assertEqual(self.cli.list_calls("codex", ["debug", "models"]), 1, "second read is served from cache")

        status, refreshed = self.get("/api/models/codex?refresh=1")
        self.assertIs(refreshed["cached"], False)
        self.assertEqual(self.cli.list_calls("codex", ["debug", "models"]), 2)

    def test_unknown_platform_is_404_and_bad_refresh_is_400(self):
        status, _ = self.get("/api/models/gemini")
        self.assertEqual(status, 404)
        status, _ = self.get("/api/models/codex/extra")
        self.assertEqual(status, 404)
        status, _ = self.get("/api/models/codex?refresh=yes")
        self.assertEqual(status, 400)
        status, _ = self.get("/api/models/codex?refresh=1&refresh=1")
        self.assertEqual(status, 400)

    def test_missing_cli_is_reported_as_detail_not_as_an_error(self):
        status, payload = self.get("/api/models/cursor")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "missing")
        self.assertIn("Cursor Agent CLI", payload["detail"])
        self.assertEqual(self.cli.calls, [], "a missing binary is never executed")

    def test_failed_cli_list_is_an_error_catalog_with_the_exit_reason(self):
        self.cli.codex_rc = 1
        status, payload = self.get("/api/models/codex")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "error")
        self.assertIn("exited 1", payload["detail"])
        self.assertEqual(payload["models"], [])


class WriteTests(ModelsServerTests):
    def test_global_choice_is_saved_and_read_back_after_reload(self):
        status, payload = self.post(self.choice())
        self.assertEqual(status, 200, payload)
        self.assertIs(payload["saved"], True)
        self.assertEqual(payload["status"], "verified")
        self.assertIsNone(payload["warning"])
        self.assertEqual(self.read_toml(self.global_file()),
                         {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        status, overview = self.get(f"/api/models?project={self.project_id}")
        row = self.row(overview, "global", "codex", "subagent")
        self.assertEqual((row["model"], row["effort"], row["status"], row["scope"]),
                         ("gpt-6-luna", "max", "verified", "global"))
        project_row = self.row(overview, "project", "codex", "subagent")
        self.assertEqual((project_row["model"], project_row["scope"]), ("gpt-6-luna", "global"))
        self.assertIsNone(project_row["override"])

    def test_global_write_refreshes_the_lock_for_that_platform(self):
        self.post(self.choice())
        lock = json.loads((self.home / ".auto-orchestrator" / registry.LOCK_NAME).read_text(encoding="utf-8"))
        record = lock["codex"]["subagent"]
        self.assertEqual((record["model"], record["status"]), ("gpt-6-luna", "verified"))
        self.assertEqual(self.cli.list_calls("codex", ["debug", "models"]), 2,
                         "one CLI call to validate the choice and one to refresh the lock")

    def test_project_override_beats_global_and_leaves_global_alone(self):
        self.post(self.choice(model="gpt-6-sol", effort="high"))
        status, payload = self.post(self.choice(scope="project", model="gpt-6-luna", effort="low"))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["project"], self.project_id)
        self.assertEqual(self.read_toml(self.project_file()),
                         {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "low"}}})
        self.assertEqual(self.read_toml(self.global_file()),
                         {"codex": {"subagent": {"model": "gpt-6-sol", "effort": "high"}}})
        status, overview = self.get(f"/api/models?project={self.project_id}")
        effective = self.row(overview, "project", "codex", "subagent")
        self.assertEqual((effective["model"], effective["effort"], effective["scope"]), ("gpt-6-luna", "low", "project"))
        self.assertEqual(effective["override"], {"model": "gpt-6-luna", "effort": "low"})
        global_row = self.row(overview, "global", "codex", "subagent")
        self.assertEqual((global_row["model"], global_row["effort"]), ("gpt-6-sol", "high"))

    def test_project_lock_is_written_next_to_the_project_config(self):
        self.post(self.choice(scope="project", model="gpt-6-luna", effort=None))
        lock_file = self.project / ".auto-orchestrator" / registry.LOCK_NAME
        self.assertTrue(lock_file.exists())
        record = json.loads(lock_file.read_text(encoding="utf-8"))["codex"]["subagent"]
        self.assertEqual(record["status"], "verified")

    def test_removal_global_and_project_keep_other_entries(self):
        self.post(self.choice(platform="opencode", role="orchestrator", model="opencode-go/deepseek-v4.1-flash", effort=None))
        self.post(self.choice(model="gpt-6-sol", effort="high", role="orchestrator"))
        self.post(self.choice(scope="project", model="gpt-6-luna", effort="low", role="orchestrator"))
        status, payload = self.post(self.choice(role="orchestrator", model=None, effort=None))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "unset")
        self.assertEqual(self.read_toml(self.global_file()), {
            "opencode": {"orchestrator": {"model": "opencode-go/deepseek-v4.1-flash"}},
        }, "other platforms in the same file survive a removal")
        self.assertEqual(self.read_toml(self.project_file())["codex"]["orchestrator"]["model"], "gpt-6-luna")

        status, payload = self.post(self.choice(scope="project", role="orchestrator", model=None, effort=None))
        self.assertEqual(status, 200, payload)
        self.assertNotIn("codex", self.read_toml(self.project_file()))
        status, overview = self.get(f"/api/models?project={self.project_id}")
        self.assertEqual(self.row(overview, "project", "codex", "orchestrator")["status"], "unset")
        self.assertEqual(self.row(overview, "project", "opencode", "orchestrator")["scope"], "global")

    def test_other_platforms_and_roles_are_preserved_on_every_write(self):
        self.global_file().parent.mkdir(parents=True, exist_ok=True)
        self.global_file().write_text(
            '[opencode]\norchestrator = { model = "opencode-go/deepseek-v4-pro" }\n',
            encoding="utf-8")
        self.post(self.choice())
        data = self.read_toml(self.global_file())
        self.assertEqual(data["opencode"], {"orchestrator": {"model": "opencode-go/deepseek-v4-pro"}})
        self.assertEqual(data["codex"]["subagent"]["model"], "gpt-6-luna")

    def test_parallel_writes_do_not_lose_each_other(self):
        errors: list = []

        def write(platform, role, model):
            try:
                status, payload = self.post(self.choice(platform=platform, role=role, model=model, effort=None))
                if status != 200:
                    errors.append((platform, role, status, payload))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [
            threading.Thread(target=write, args=("codex", "subagent", "gpt-6-luna")),
            threading.Thread(target=write, args=("codex", "orchestrator", "gpt-6-sol")),
            threading.Thread(target=write, args=("opencode", "subagent", "opencode-go/deepseek-v4-pro")),
            threading.Thread(target=write, args=("opencode", "orchestrator", "opencode-go/deepseek-v4.1-flash")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        data = self.read_toml(self.global_file())
        self.assertEqual(data["codex"], {"subagent": {"model": "gpt-6-luna"}, "orchestrator": {"model": "gpt-6-sol"}})
        self.assertEqual(data["opencode"]["subagent"]["model"], "opencode-go/deepseek-v4-pro")
        self.assertEqual(data["opencode"]["orchestrator"]["model"], "opencode-go/deepseek-v4.1-flash")

    def test_unverified_choice_is_saved_with_a_warning(self):
        self.cli.codex_rc = 1
        status, payload = self.post(self.choice(model="gpt-6-sol", effort=None))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "unverified")
        self.assertTrue(payload["warning"])
        self.assertEqual(self.read_toml(self.global_file())["codex"]["subagent"]["model"], "gpt-6-sol")

    def test_claude_without_its_cli_saves_alias_as_unverified(self):
        self.server.models._which = which_for(())
        status, payload = self.post(self.choice(platform="claude", model="haiku", effort="medium"))
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "unverified")
        self.assertIn("claude CLI not found", payload["warning"])

    def test_invalid_model_is_refused_with_400_and_nothing_is_written(self):
        for model, effort in (("gpt-9-nope", None), ("gpt-6-luna", "ultra"), ("gpt 6", None),
                              ("gpt-6-luna", "bogus"), ("x" * 201, None)):
            with self.subTest(model=model, effort=effort):
                status, payload = self.post(self.choice(model=model, effort=effort))
                self.assertEqual(status, 400, payload)
                self.assertTrue(payload["error"])
        self.assertFalse(self.global_file().exists())

    def test_effort_is_refused_without_a_model(self):
        status, payload = self.post(self.choice(model=None, effort="high"))
        self.assertEqual(status, 400)
        self.assertIn("effort needs a model", payload["error"])

    def test_project_write_on_an_unknown_project_is_404(self):
        status, _ = self.post(self.choice(scope="project", project="p_0000000000000000"))
        self.assertEqual(status, 404)
        self.assertFalse(self.project_file().exists())

    def test_demo_mode_reads_nothing_and_refuses_writes(self):
        self.global_file().parent.mkdir(parents=True, exist_ok=True)
        real = '[codex]\nsubagent = { model = "gpt-6-luna" }\n'
        self.global_file().write_text(real, encoding="utf-8")
        demo = DashboardServer(("127.0.0.1", 0), Store(Path(self.tmp.name), demo=True),
                               approvals_home=self.home, models_home=self.home,
                               models_runner=self.cli, models_which=which_for(self.platforms_with_cli))
        thread = threading.Thread(target=demo.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = demo.server_address[:2]
            origin = f"http://127.0.0.1:{port}"
            connection = http.client.HTTPConnection(host, port, timeout=30)
            connection.request("GET", "/api/models", headers={"Origin": origin})
            response = connection.getresponse()
            payload = json.loads(response.read())
            connection.close()
            self.assertEqual(response.status, 200)
            self.assertIs(payload["demo"], True)
            self.assertIs(payload["editable"], False)
            codex = self.row(payload, "global", "codex", "subagent")
            self.assertEqual(codex["model"], "demo-fast", "synthetic values, never the file contents")
            self.assertNotEqual(codex["model"], "gpt-6-luna")

            connection = http.client.HTTPConnection(host, port, timeout=30)
            connection.request("GET", "/api/models/codex", headers={"Origin": origin})
            catalog = json.loads(connection.getresponse().read())
            connection.close()
            self.assertEqual(catalog["status"], "demo")

            body = json.dumps(self.choice(model="gpt-6-sol", effort=None)).encode("utf-8")
            connection = http.client.HTTPConnection(host, port, timeout=30)
            connection.request("POST", "/api/models", body=body, headers={
                "Origin": origin, "X-AO-CSRF": demo.csrf, "Content-Type": "application/json",
                "Content-Length": str(len(body))})
            response = connection.getresponse()
            refused = json.loads(response.read())
            connection.close()
            self.assertEqual(response.status, 403)
            self.assertIn("disabled in demo mode", refused["error"])
        finally:
            demo.shutdown()
            demo.server_close()
            thread.join(timeout=5)
        self.assertEqual(self.global_file().read_text(encoding="utf-8"), real)
        self.assertEqual(self.cli.calls, [], "demo mode runs no CLI")


class WriteGuardTests(ModelsServerTests):
    def assert_refused(self, status, expected, *, path=None):
        self.assertEqual(status, expected)
        self.assertFalse(self.global_file().exists(), "a refused write changes nothing")

    def test_missing_or_foreign_origin_is_403(self):
        status, _ = self.post(self.choice(), origin="")
        self.assert_refused(status, 403)
        status, _ = self.post(self.choice(), origin="http://evil.example")
        self.assert_refused(status, 403)
        status, _ = self.post(self.choice(), origin=f"https://127.0.0.1:{self.port}")
        self.assert_refused(status, 403)

    def test_bad_or_missing_csrf_is_403(self):
        status, _ = self.post(self.choice(), csrf="wrong")
        self.assert_refused(status, 403)
        status, _ = self.post(self.choice(), csrf="")
        self.assert_refused(status, 403)

    def test_cross_site_and_bad_host_are_refused(self):
        body = json.dumps(self.choice()).encode("utf-8")
        status, _ = self.raw("POST", "/api/models", headers=self.post_headers() + [
            ("Sec-Fetch-Site", "cross-site"), ("Content-Length", str(len(body)))], body=body)
        self.assert_refused(status, 403)
        status, _ = self.raw("POST", "/api/models", headers=[
            ("Host", "evil.example"), ("Origin", "http://evil.example"), ("X-AO-CSRF", self.csrf),
            ("Content-Type", "application/json"), ("Content-Length", str(len(body)))], body=body)
        self.assert_refused(status, 403)

    def test_wrong_content_type_is_415(self):
        status, _ = self.post(self.choice(), content_type="text/plain")
        self.assert_refused(status, 415)

    def test_content_type_parameters_are_allowed(self):
        status, _ = self.post(self.choice(), content_type="application/json; charset=utf-8")
        self.assertEqual(status, 200)

    def test_oversize_body_is_413(self):
        body = b"{" + b" " * (MODEL_BODY_LIMIT + 1) + b"}"
        status, _ = self.post(raw_body=body)
        self.assert_refused(status, 413)

    def test_missing_content_length_is_411_and_invalid_is_400(self):
        headers = self.post_headers()
        status, _ = self.raw("POST", "/api/models", headers=headers, body=b"{}")
        self.assert_refused(status, 411)
        status, _ = self.raw("POST", "/api/models", headers=headers + [("Content-Length", "abc")], body=b"{}")
        self.assert_refused(status, 400)

    def test_empty_body_and_bad_json_are_400(self):
        status, _ = self.post(raw_body=b"")
        self.assertEqual(status, 400)
        status, payload = self.post(raw_body=b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "Request body must be JSON")
        self.assertFalse(self.global_file().exists())

    def test_body_shape_is_strict(self):
        cases = [
            ([], "Body must be a JSON object"),
            (self.choice(extra_field=1), "exactly"),
            ({k: v for k, v in self.choice().items() if k != "effort"}, "exactly"),
            (dict(self.choice(), project=self.project_id), "exactly"),
            (self.choice(scope="team"), "scope must be global or project"),
            (dict(self.choice(scope="project"), project=None), "project must be a project id"),
            (self.choice(platform="gemini"), "Unknown platform"),
            (self.choice(platform=5), "Unknown platform"),
            (self.choice(role="lead"), "Unknown role"),
            (self.choice(role="orchestrator "), "Unknown role"),
            (self.choice(model=True), "model must be a string"),
            (self.choice(model=""), "model must be a string"),
            (self.choice(effort="HIGH"), "effort must be null or one of"),
            (self.choice(effort=3), "effort must be null or one of"),
        ]
        for payload, message in cases:
            with self.subTest(payload=payload):
                status, response = self.post(payload)
                self.assertEqual(status, 400, response)
                self.assertIn(message, response["error"])
        self.assertFalse(self.global_file().exists())

    def test_project_scope_needs_a_registered_project(self):
        status, _ = self.post(self.choice(scope="project", project="p_zzzz"))
        self.assertEqual(status, 404)
        status, _ = self.post(self.choice(scope="project", project=None))
        self.assertEqual(status, 400)

    def test_unavailable_project_root_is_409_for_writes(self):
        self.catalog.projects[self.project_id].error = "Project root is unavailable"
        status, _ = self.post(self.choice(scope="project"))
        self.assertEqual(status, 409)

    def test_methods_and_routes_keep_405_with_the_updated_message(self):
        status, body = self.raw("POST", "/api/models/codex", headers=self.post_headers(
            extra=[("Content-Length", "2")]), body=b"{}")
        self.assertEqual(status, 405)
        self.assertIn(b"approval decisions and model choices", body)
        for method in ("PUT", "DELETE", "PATCH"):
            with self.subTest(method=method):
                status, _ = self.raw(method, "/api/models", headers=[("Origin", self.origin)])
                self.assertEqual(status, 405)
        status, _ = self.raw("POST", "/api/models", headers=[("Origin", "http://attacker.example")], body=b"{}")
        self.assertEqual(status, 403)
        self.assertEqual(self.cli.calls, [], "rejected writes never run a CLI")

    def test_untrusted_host_is_refused_on_reads(self):
        status, _ = self.raw("GET", "/api/models", headers=[("Host", "evil.example")])
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
