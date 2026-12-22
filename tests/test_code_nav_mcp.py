"""Offline tests for the code_grep and code_graph MCP tools in tools/mcp_bridge.py.

Every test uses a temp project and a temp AUTO_ORCHESTRATOR_HOME, so the real home
(consent file, global consent) is never read or written.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import code_graph as cg
from tools import mcp_bridge as mb

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "tools" / "mcp_bridge.py"

A_PY = "def f():\n    pass\n\n\ndef g():\n    f()\n"


class _Isolated(unittest.TestCase):
    """Temp project, temp home, and AUTO_ORCHESTRATOR_HOME pointing at the temp home."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        (self.root / "a.py").write_text(A_PY, encoding="utf-8")
        self._saved_env = os.environ.get("AUTO_ORCHESTRATOR_HOME")
        os.environ["AUTO_ORCHESTRATOR_HOME"] = str(self.home)
        self.bridge = mb.Bridge(self.root, self.home, env={"AO_PLATFORM": "codex"})

    def tearDown(self):
        if self._saved_env is None:
            os.environ.pop("AUTO_ORCHESTRATOR_HOME", None)
        else:
            os.environ["AUTO_ORCHESTRATOR_HOME"] = self._saved_env
        self._tmp.cleanup()

    def call(self, tool, **arguments):
        return self.bridge.call_tool(tool, arguments)

    @staticmethod
    def text(result) -> str:
        return result["content"][0]["text"]

    def db_exists(self) -> bool:
        return cg.db_path(self.root).exists()

    def set_consent(self, choice: str):
        cg.set_consent(self.root, choice)


class CodeGrepTests(_Isolated):
    def test_grep_finds_definition_and_creates_no_graph(self):
        result = self.call("code_grep", pattern="def f")
        self.assertFalse(result["isError"])
        self.assertIn("a.py:1", self.text(result))
        self.assertNotIn("a.py:5", self.text(result))
        self.assertFalse(self.db_exists())
        self.assertFalse((self.root / ".auto-orchestrator").exists())

    def test_grep_needs_no_consent_and_ignores_unset_state(self):
        self.assertEqual(cg.consent_status(self.root), "unset")
        result = self.call("code_grep", pattern="pass")
        self.assertFalse(result["isError"])
        self.assertIn("a.py:2", self.text(result))
        self.assertFalse(self.db_exists())

    def test_grep_regex_and_lang_filter(self):
        result = self.call("code_grep", pattern=r"def [fg]\(", regex=True, lang="py")
        self.assertFalse(result["isError"])
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["total"], 2)
        ts_only = self.call("code_grep", pattern="def f", lang="ts")
        self.assertEqual(self.text(ts_only), "no matches")

    def test_grep_limit_reports_truncation(self):
        result = self.call("code_grep", pattern="def", limit=1)
        self.assertFalse(result["isError"])
        self.assertTrue(result["_meta"]["auto-orchestrator/data"]["truncated"])
        self.assertIn("showing 1 of 2 matches", self.text(result))

    def test_grep_excludes_tests_when_asked(self):
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("def f_test():\n    pass\n", encoding="utf-8")
        with_tests = self.call("code_grep", pattern="def f")
        without = self.call("code_grep", pattern="def f", include_tests=False)
        self.assertIn("[test]", self.text(with_tests))
        self.assertNotIn("test_a.py", self.text(without))


class CodeGraphConsentTests(_Isolated):
    def test_unset_returns_open_question_and_builds_nothing(self):
        result = self.call("code_graph", action="callers", name="f")
        self.assertFalse(result["isError"])
        text = self.text(result)
        self.assertIn("Only this project (recommended)", text)
        self.assertIn("consent --set", text)
        self.assertFalse(self.db_exists())
        self.assertFalse(cg.project_consent_path(self.root).exists())
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["consent"], "unset")

    def test_unset_applies_to_every_graph_action(self):
        for args in ({"action": "find", "name": "f"}, {"action": "callees", "name": "g"},
                     {"action": "impact", "name": "f"}):
            result = self.call("code_graph", **args)
            self.assertIn("Only this project", self.text(result), args)
        self.assertFalse(self.db_exists())

    def test_never_points_to_code_grep_and_builds_nothing(self):
        self.set_consent("never")
        result = self.call("code_graph", action="find", name="f")
        self.assertFalse(result["isError"])
        self.assertIn("code_grep", self.text(result))
        self.assertFalse(self.db_exists())

    def test_advise_needs_no_consent_and_builds_nothing(self):
        result = self.call("code_graph", action="advise", question="who calls f?")
        self.assertFalse(result["isError"])
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["tool"], "graph")
        self.assertFalse(self.db_exists())
        grep = self.call("code_graph", action="advise", question="the error message 'boom'")
        self.assertEqual(grep["_meta"]["auto-orchestrator/data"]["tool"], "grep")

    def test_project_consent_callers_finds_g(self):
        self.set_consent("project")
        result = self.call("code_graph", action="callers", name="f")
        self.assertFalse(result["isError"])
        self.assertIn("g", self.text(result))
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["total"], 1)
        self.assertTrue(self.db_exists())

    def test_project_consent_find_callees_and_impact(self):
        self.set_consent("project")
        found = self.call("code_graph", action="find", name="f")
        self.assertIn("a.py:1", self.text(found))
        callees = self.call("code_graph", action="callees", name="g")
        self.assertIn("f", self.text(callees))
        impact = self.call("code_graph", action="impact", name="f")
        self.assertFalse(impact["isError"])
        self.assertIn("direct (1):", self.text(impact))
        file_impact = self.call("code_graph", action="impact", name="a.py")
        self.assertFalse(file_impact["isError"])

    def test_all_consent_is_honoured_through_global_file(self):
        cg.set_consent(self.root, "all")
        self.assertTrue((self.home / ".auto-orchestrator" / "graph-consent.json").exists())
        result = self.call("code_graph", action="callers", name="f")
        self.assertIn("g", self.text(result))
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["consent"], "all")

    def test_graph_rows_are_capped(self):
        self.set_consent("project")
        body = "".join(f"def h{i}():\n    f()\n\n\n" for i in range(35))
        (self.root / "many.py").write_text(body, encoding="utf-8")
        result = self.call("code_graph", action="callers", name="f")
        data = result["_meta"]["auto-orchestrator/data"]
        self.assertEqual(data["total"], 36)
        self.assertTrue(data["truncated"])
        self.assertIn("showing 30 of 36 rows", self.text(result))


class CodeNavArgumentTests(_Isolated):
    def assertError(self, tool, **arguments):
        result = self.call(tool, **arguments)
        self.assertTrue(result["isError"], (tool, arguments))
        self.assertTrue(self.text(result), (tool, arguments))
        return self.text(result)

    def test_grep_bad_arguments(self):
        self.assertIn("pattern is required", self.assertError("code_grep"))
        self.assertError("code_grep", pattern="")
        self.assertError("code_grep", pattern=5)
        self.assertError("code_grep", pattern="x", limit=0)
        self.assertError("code_grep", pattern="x", limit=101)
        self.assertError("code_grep", pattern="x", limit=True)
        self.assertError("code_grep", pattern="x", lang="rb")
        self.assertIn("invalid regex", self.assertError("code_grep", pattern="(", regex=True))
        self.assertFalse(self.db_exists())

    def test_graph_bad_arguments(self):
        self.assertIn("action is required", self.assertError("code_graph"))
        self.assertError("code_graph", action="bogus")
        self.assertError("code_graph", action="callers")
        self.assertError("code_graph", action="callers", name="")
        self.assertError("code_graph", action="callers", name=3)
        self.assertError("code_graph", action="advise")
        self.assertError("code_graph", action="find", name="f", depth=0)
        self.assertError("code_graph", action="callers", name="f", depth=6)
        self.assertError("code_graph", action="callers", name="f", depth="2")
        self.assertFalse(self.db_exists())


class ToolResultShapeTests(_Isolated):
    """The answer is plain text in content; machine data is only under _meta (never structuredContent)."""

    def test_results_with_data_never_send_structured_content(self):
        self.set_consent("project")
        results = [
            self.call("code_grep", pattern="def f"),
            self.call("code_grep", pattern="no_such_text_anywhere"),
            self.call("code_graph", action="callers", name="f"),
            self.call("code_graph", action="callers", name="no_such_symbol"),
            self.call("code_graph", action="advise", question="who calls f?"),
        ]
        for result in results:
            self.assertNotIn("structuredContent", result)
            self.assertEqual(result["content"][0]["type"], "text")
            self.assertIn("auto-orchestrator/data", result["_meta"])

    def test_grep_hit_file_and_line_are_in_the_text(self):
        result = self.call("code_grep", pattern="def f")
        self.assertIn("a.py:1", self.text(result))
        self.assertNotIn("structuredContent", result)

    def test_unset_consent_question_is_in_the_text(self):
        result = self.call("code_graph", action="callers", name="f")
        self.assertIn(mb.GRAPH_QUESTION, self.text(result))
        self.assertNotIn("structuredContent", result)


class UnavailableNoteTests(_Isolated):
    def test_unavailable_files_add_one_note_line(self):
        self.set_consent("project")
        self.call("code_graph", action="callers", name="f")  # build the graph for real first
        stats = {"error": None, "unavailable_files": 2,
                 "unavailable": {"javascript": "tree-sitter missing",
                                 "typescript": "tree-sitter-typescript missing"}}
        with mock.patch.object(cg, "update", return_value=stats):
            result = self.call("code_graph", action="callers", name="f")
        self.assertFalse(result["isError"])
        notes = [line for line in self.text(result).splitlines() if line.startswith("note: ")]
        self.assertEqual(notes, ["note: 2 file(s) were not refreshed: tree-sitter missing; "
                                 "tree-sitter-typescript missing"])

    def test_note_is_added_when_the_query_has_no_results(self):
        self.set_consent("project")
        self.call("code_graph", action="callers", name="f")
        stats = {"error": None, "unavailable_files": 1, "unavailable": {"javascript": "tree-sitter missing"}}
        with mock.patch.object(cg, "update", return_value=stats):
            result = self.call("code_graph", action="callers", name="no_such_symbol")
        self.assertEqual(self.text(result), "no results\nnote: 1 file(s) were not refreshed: tree-sitter missing")

    def test_no_note_when_nothing_was_unavailable(self):
        self.set_consent("project")
        self.call("code_graph", action="callers", name="f")
        stats = {"error": None, "unavailable_files": 0, "unavailable": {}}
        with mock.patch.object(cg, "update", return_value=stats):
            result = self.call("code_graph", action="callers", name="f")
        self.assertNotIn("note:", self.text(result))


class ToolListTests(unittest.TestCase):
    def test_tools_list_contains_both_tools(self):
        names = {tool["name"] for tool in mb.TOOLS}
        self.assertIn("code_grep", names)
        self.assertIn("code_graph", names)

    def test_stdio_tools_list_over_real_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "project"
            root.mkdir()
            home = base / "home"
            home.mkdir()
            env = dict(os.environ)
            env["AUTO_ORCHESTRATOR_HOME"] = str(home)
            env.pop("AO_A2A_DEPTH", None)
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "test", "version": "0"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ]
            payload = "".join(json.dumps(m) + "\n" for m in messages)
            proc = subprocess.run(
                [sys.executable, str(MODULE), "serve", "--root", str(root), "--home", str(home)],
                input=payload.encode("utf-8"), capture_output=True, timeout=60, env=env, cwd=str(REPO))
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            replies = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
            names = {tool["name"] for tool in replies[1]["result"]["tools"]}
            self.assertIn("code_grep", names)
            self.assertIn("code_graph", names)
            self.assertFalse(cg.db_path(root).exists())


if __name__ == "__main__":
    unittest.main()
