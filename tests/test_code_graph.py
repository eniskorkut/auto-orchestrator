"""Tests for tools/code_graph.py: incremental store, resolution, queries and CLI."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))

import code_graph  # noqa: E402
from graph_types import Edge, ExtractResult, Node  # noqa: E402


class FakeExtractor:
    """Tiny extractor: 'def NAME' -> function node, 'import X' -> mod edge, 'call F' -> sym edge."""

    name = "fake"
    extensions = (".fake",)

    def available(self):
        return (True, "")

    def extract(self, path, text):
        result = ExtractResult()
        result.nodes.append(Node(id=path, kind="file", name=path.rsplit("/", 1)[-1], path=path, line=0))
        current = path
        for lineno, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if line.startswith("BROKEN"):
                return ExtractResult(error=f"broken line {lineno}")
            if line.startswith("def "):
                name = line[4:].strip()
                node_id = f"{path}::{name}"
                result.nodes.append(Node(id=node_id, kind="function", name=name, path=path, line=lineno))
                result.edges.append(Edge(src=path, dst=node_id, kind="defines", confidence="exact"))
                current = node_id
            elif line.startswith("import "):
                result.edges.append(Edge(src=path, dst="mod:" + line[7:].strip(),
                                         kind="imports", confidence="exact"))
            elif line.startswith("call "):
                result.edges.append(Edge(src=current, dst="sym:" + line[5:].strip(),
                                         kind="calls", confidence="inferred"))
        return result


class UnavailableExtractor:
    name = "unavail"
    extensions = (".nope",)

    def available(self):
        return (False, "not installed")

    def extract(self, path, text):
        return ExtractResult()


class GraphTestCase(unittest.TestCase):
    def setUp(self):
        code_graph.clear_registry()
        code_graph.register(FakeExtractor())
        self.tmp = tempfile.mkdtemp(prefix="cg-test-")
        self.root = Path(self.tmp)

    def tearDown(self):
        code_graph.clear_registry()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        return path

    def update(self, paths=None):
        return code_graph.update(self.root, paths)


class CodeGraphTests(GraphTestCase):
    def test_registry_get_for_and_availability(self):
        self.assertIsInstance(code_graph.get_for("x/Y.FAKE"), FakeExtractor)
        self.assertIsNone(code_graph.get_for("notes.txt"))
        code_graph.register(UnavailableExtractor())
        self.assertIsNone(code_graph.get_for("thing.nope"))
        self.assertEqual(len(code_graph.extractors()), 2)

    def test_first_update_creates_rows(self):
        self.write("a.fake", "def f\ncall g\n")
        self.write("b.fake", "def g\nimport a\n")
        stats = self.update()
        self.assertEqual(stats["scanned"], 2)
        self.assertEqual(stats["changed"], 2)
        summary = code_graph.summary(self.root)
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["nodes_by_kind"]["function"], 2)
        self.assertTrue((self.root / ".auto-orchestrator" / "graph" / "graph.db").exists())

    def test_second_update_changes_nothing(self):
        self.write("a.fake", "def f\n")
        self.update()
        stats = self.update()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["removed"], 0)

    def test_edit_reextracts_only_that_file(self):
        self.write("a.fake", "def f\n")
        self.write("b.fake", "def g\n")
        self.update()
        self.write("a.fake", "def f\ndef h\n")
        stats = self.update()
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(len(code_graph.file_symbols(self.root, "a.fake")), 2)
        self.assertEqual(len(code_graph.file_symbols(self.root, "b.fake")), 1)

    def test_deleting_file_removes_rows(self):
        self.write("a.fake", "def f\n")
        self.write("b.fake", "def g\ncall f\n")
        self.update()
        (self.root / "a.fake").unlink()
        stats = self.update()
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 1)
        self.assertEqual(code_graph.file_symbols(self.root, "a.fake"), [])
        self.assertEqual(code_graph.callers(self.root, "f")[0]["resolved_dst"], None)

    def test_resolve_links_imports_and_calls(self):
        self.write("a.fake", "def f\ncall g\n")
        self.write("b.fake", "def g\nimport a\n")
        self.update()
        callers = code_graph.callers(self.root, "g")
        self.assertEqual([c["path"] for c in callers], ["a.fake"])
        self.assertEqual(callers[0]["confidence"], "inferred")
        self.assertEqual(callers[0]["resolved_dst"], "b.fake::g")
        deps = code_graph.dependents(self.root, "a.fake")
        self.assertIn("b.fake", [d["path"] for d in deps])
        import_edge = [d for d in deps if d["kind"] == "imports"]
        self.assertEqual(import_edge[0]["confidence"], "inferred")

    def test_ambiguous_symbol_stays_unresolved(self):
        self.write("a.fake", "call h\n")
        self.write("b.fake", "def h\n")
        self.write("c.fake", "def h\n")
        self.update()
        rows = code_graph.callers(self.root, "h")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["resolved_dst"])
        self.assertEqual(code_graph.summary(self.root)["unresolved_edges"], 1)

    def test_ambiguous_module_stays_unresolved(self):
        self.write("x/m.fake", "def f\n")
        self.write("y/m.fake", "def f\n")
        self.write("a.fake", "import m\n")
        self.update()
        deps = code_graph.dependents(self.root, "x/m.fake")
        self.assertEqual(deps, [])
        self.assertEqual(code_graph.summary(self.root)["unresolved_edges"], 1)

    def test_dotted_module_resolves_by_suffix(self):
        self.write("pkg/util.fake", "def f\n")
        self.write("main.fake", "import pkg.util\n")
        self.update()
        self.assertEqual([d["path"] for d in code_graph.dependents(self.root, "pkg/util.fake")], ["main.fake"])

    def test_impact_depth_and_order(self):
        self.write("a.fake", "def f\n")
        self.write("b.fake", "import a\n")
        self.write("c.fake", "import b\n")
        self.update()
        self.assertEqual([d["path"] for d in code_graph.dependents(self.root, "a.fake")], ["b.fake"])
        depth1 = code_graph.impact(self.root, "a.fake", depth=1)
        self.assertEqual([(r["path"], r["depth"]) for r in depth1], [("b.fake", 1)])
        full = code_graph.impact(self.root, "a.fake", depth=3)
        self.assertEqual([(r["path"], r["depth"]) for r in full], [("b.fake", 1), ("c.fake", 2)])
        self.assertEqual(full[1]["via"], "b.fake")

    def test_callers_include_confidence(self):
        self.write("a.fake", "def f\ncall g\n")
        self.write("b.fake", "def g\n")
        self.update()
        rows = code_graph.callers(self.root, "g")
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(row["confidence"], ("exact", "inferred"))

    def test_skipped_dirs(self):
        self.write("normal.fake", "def f\n")
        for rel in ("node_modules/x.fake", ".hidden/y.fake", "venv/z.fake", ".venv/v.fake",
                    ".git/w.fake", "__pycache__/q.fake", "dist/d.fake", "build/b.fake",
                    ".vault/n.fake", ".auto-orchestrator/o.fake", "sub/.cache/c.fake"):
            self.write(rel, "def f\n")
        stats = self.update()
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 1)

    def test_unavailable_extractor_reported(self):
        code_graph.register(UnavailableExtractor())
        self.write("x.nope", "anything\n")
        self.write("a.fake", "def f\n")
        stats = self.update()
        self.assertEqual(stats["unavailable"], {"unavail": "not installed"})
        self.assertEqual(stats["skipped_no_extractor"], 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 1)

    def test_no_extractor_files_are_counted(self):
        self.write("readme.txt", "hello\n")
        stats = self.update()
        self.assertEqual(stats["skipped_no_extractor"], 1)
        self.assertEqual(stats["unavailable"], {})

    def test_binary_file_skipped(self):
        self.write("bin.fake", b"def f\x00\x01\x02")
        self.write("a.fake", "def f\n")
        stats = self.update()
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 1)

    def test_large_file_skipped(self):
        self.write("big.fake", b"def f\n" + b"a" * (code_graph.MAX_FILE_BYTES + 1))
        stats = self.update()
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 0)

    def test_bad_utf8_is_decoded_with_replacement(self):
        self.write("a.fake", b"def f\n\xff\xfe bad bytes\n")
        stats = self.update()
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(stats["errors"], 0)
        self.assertEqual([s["name"] for s in code_graph.file_symbols(self.root, "a.fake")], ["f"])

    def test_parse_error_is_recorded_not_raised(self):
        self.write("a.fake", "BROKEN here\n")
        self.write("b.fake", "def g\n")
        stats = self.update()
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(code_graph.summary(self.root)["files_with_errors"], 1)

    def test_paths_mode_updates_only_given_paths(self):
        self.write("a.fake", "def f\n")
        self.write("b.fake", "def g\n")
        self.update()
        self.write("a.fake", "def f\ndef f2\n")
        self.write("b.fake", "def g\ndef g2\n")
        stats = self.update(paths=["a.fake"])
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(len(code_graph.file_symbols(self.root, "b.fake")), 1)
        (self.root / "a.fake").unlink()
        stats = self.update(paths=["a.fake"])
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 1)

    def test_posix_paths_are_stored(self):
        self.write("sub/dir/z.fake", "def f\n")
        self.update()
        self.assertEqual([s["id"] for s in code_graph.file_symbols(self.root, "sub/dir/z.fake")],
                         ["sub/dir/z.fake::f"])
        self.assertEqual(code_graph.summary(self.root)["files"], 1)

    def test_cli_status_json_subprocess(self):
        self.write("a.fake", "def f\n")
        self.update()
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "code_graph.py"), "--root", self.tmp, "status", "--json"],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["files"], 1)
        self.assertEqual(data["nodes"], 2)

    def test_cli_update_and_callers_with_runner(self):
        self.write("a.fake", "def f\ncall g\n")
        self.write("b.fake", "def g\nimport a\n")
        runner = self.root.parent / (self.root.name + "_runner.py")
        runner.write_text(textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(ROOT / 'tools')!r})
            sys.path.insert(0, {str(TESTS_DIR)!r})
            import code_graph
            from test_code_graph import FakeExtractor
            code_graph.register(FakeExtractor())
            sys.exit(code_graph.main(sys.argv[1:]))
        """), encoding="utf-8")
        try:
            base = [sys.executable, str(runner), "--root", self.tmp]
            upd = subprocess.run(base + ["update"], capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertEqual(upd.returncode, 0, upd.stderr)
            proc = subprocess.run(base + ["callers", "g", "--json"], capture_output=True, text=True,
                                  encoding="utf-8", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = json.loads(proc.stdout)
            self.assertEqual([r["path"] for r in rows], ["a.fake"])
            self.assertEqual(rows[0]["confidence"], "inferred")
        finally:
            runner.unlink(missing_ok=True)


class OtherLanguageExtractor(FakeExtractor):
    """Same parsing as FakeExtractor under another name and extension: a second 'language'."""

    name = "other"
    extensions = (".other",)


class LanguageScopedTests(GraphTestCase):
    def setUp(self):
        super().setUp()
        code_graph.register(OtherLanguageExtractor())

    def test_name_does_not_resolve_into_other_language(self):
        self.write("a.fake", "def reject\n")
        self.write("b.other", "def go\ncall reject\n")
        code_graph.update(self.root)
        self.assertEqual(code_graph.callers(self.root, "reject"), [])
        summary = code_graph.summary(self.root)
        self.assertEqual(summary["unresolved_edges"], 1)
        self.assertEqual(summary["external_edges"], 1)
        self.assertEqual(summary["ambiguous_edges"], 0)

    def test_name_defined_twice_in_other_language_resolves_within_its_own(self):
        # "g" is defined in c.fake and in b.other: before, two candidates meant unresolved.
        self.write("a.fake", "def f\ncall g\n")
        self.write("c.fake", "def g\n")
        self.write("b.other", "def g\n")
        code_graph.update(self.root)
        rows = code_graph.callers(self.root, "g")
        self.assertEqual([(r["path"], r["resolved_dst"]) for r in rows], [("a.fake", "c.fake::g")])

    def test_external_name_has_no_restriction(self):
        # "ext_fn" has no definition in the graph, so a caller in any language is accepted.
        self.write("a.fake", "def f\ncall ext_fn\n")
        self.write("b.other", "def go\ncall ext_fn\n")
        code_graph.update(self.root)
        self.assertEqual(sorted(r["path"] for r in code_graph.callers(self.root, "ext_fn")),
                         ["a.fake", "b.other"])

    def test_callers_depth_two_does_not_cross_languages(self):
        self.write("a.fake", "def target\n")
        self.write("x.fake", "def mid\ncall target\n")
        self.write("z.fake", "def near\ncall mid\n")
        self.write("y.other", "def far\ncall mid\n")
        code_graph.update(self.root)
        rows = code_graph.callers(self.root, "target", depth=2)
        by_level = sorted((r["level"], r["path"], r["symbol"]) for r in rows)
        self.assertEqual(by_level, [(1, "x.fake", "mid"), (2, "z.fake", "near")])

    def test_callers_level_two_from_other_language_root_stays_in_language(self):
        self.write("a.other", "def top\n")
        self.write("b.other", "def mid\ncall top\n")
        self.write("c.fake", "def far\ncall mid\n")
        self.write("d.other", "def far2\ncall mid\n")
        code_graph.update(self.root)
        rows = code_graph.callers(self.root, "top", depth=2)
        self.assertEqual(sorted((r["level"], r["path"]) for r in rows),
                         [(1, "b.other"), (2, "d.other")])

    def test_callees_candidates_limited_to_caller_language(self):
        self.write("a.fake", "def f\ncall h\n")
        self.write("d.fake", "def h\n")
        self.write("e.fake", "def h\n")
        self.write("b.other", "def h\n")
        code_graph.update(self.root)
        rows = code_graph.callees(self.root, "f")
        self.assertEqual(sorted(r["target"] for r in rows), ["d.fake::h", "e.fake::h"])
        self.assertEqual({r["candidates"] for r in rows}, {2})

    def test_callees_other_language_only_is_unresolved_with_zero_candidates(self):
        self.write("a.fake", "def f\ncall h\n")
        self.write("b.other", "def h\n")
        code_graph.update(self.root)
        rows = code_graph.callees(self.root, "f")
        self.assertEqual([(r["target"], r["candidates"]) for r in rows], [(None, 0)])

    def test_summary_external_and_ambiguous_add_up(self):
        self.write("a.fake", "def f\ncall g\ncall nothing_here\n")
        self.write("b.fake", "def g\n")
        self.write("c.fake", "def g\n")
        self.write("d.fake", "def h\n")
        self.write("e.fake", "def caller\ncall h\n")
        code_graph.update(self.root)
        summary = code_graph.summary(self.root)
        self.assertEqual(summary["unresolved_edges"], 2)
        self.assertEqual(summary["external_edges"], 1)   # nothing_here
        self.assertEqual(summary["ambiguous_edges"], 1)  # g, two candidates
        self.assertEqual(summary["external_edges"] + summary["ambiguous_edges"],
                         summary["unresolved_edges"])

    def test_resolve_counts_match_rows(self):
        self.write("a.fake", "def f\ncall g\n")
        self.write("b.fake", "def g\n")
        self.write("c.other", "def g\ncall g\n")
        stats = code_graph.update(self.root)
        # a.fake -> b.fake::g and c.other's own call -> c.other::g: one candidate each, both resolved
        self.assertEqual(stats["resolved"], 2)
        self.assertEqual(code_graph.summary(self.root)["unresolved_edges"], 0)


class FlakyExtractor(FakeExtractor):
    """Fake extractor whose availability a test can switch off, like a missing tree-sitter."""

    name = "flaky"
    extensions = (".flaky",)

    def __init__(self):
        self.up = True

    def available(self):
        return (self.up, "tree-sitter not installed")


class UnavailableExtractorTests(GraphTestCase):
    def setUp(self):
        super().setUp()
        self.flaky = FlakyExtractor()
        code_graph.register(self.flaky)

    def test_rows_kept_when_extractor_becomes_unavailable(self):
        self.write("a.flaky", "def f\n")
        self.write("b.flaky", "def g\n")
        self.update()
        self.flaky.up = False
        stats = self.update()
        self.assertEqual(stats["removed"], 0)
        self.assertEqual(stats["unavailable_files"], 2)
        self.assertEqual(stats["skipped_no_extractor"], 2)
        self.assertEqual(stats["unavailable"], {"flaky": "tree-sitter not installed"})
        self.assertEqual(len(code_graph.file_symbols(self.root, "a.flaky")), 1)
        self.assertEqual(len(code_graph.file_symbols(self.root, "b.flaky")), 1)
        self.assertEqual(code_graph.summary(self.root)["files"], 2)

    def test_deleted_file_dropped_while_extractor_unavailable(self):
        self.write("a.flaky", "def f\n")
        self.write("b.flaky", "def g\n")
        self.update()
        self.flaky.up = False
        (self.root / "a.flaky").unlink()
        stats = self.update()
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(stats["unavailable_files"], 1)
        self.assertEqual(code_graph.file_symbols(self.root, "a.flaky"), [])
        self.assertEqual(len(code_graph.file_symbols(self.root, "b.flaky")), 1)

    def test_change_made_while_unavailable_is_reindexed_when_available(self):
        self.write("a.flaky", "def f\n")
        self.update()
        self.flaky.up = False
        self.write("a.flaky", "def f\ndef h\n")
        stats = self.update()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(len(code_graph.file_symbols(self.root, "a.flaky")), 1)
        self.flaky.up = True
        stats = self.update()
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(len(code_graph.file_symbols(self.root, "a.flaky")), 2)

    def test_unregistered_extension_is_not_counted_as_unavailable(self):
        self.write("a.flaky", "def f\n")
        self.write("readme.txt", "hello\n")
        self.update()
        self.flaky.up = False
        stats = self.update()
        self.assertEqual(stats["unavailable_files"], 1)
        self.assertEqual(stats["skipped_no_extractor"], 2)


if __name__ == "__main__":
    unittest.main()
