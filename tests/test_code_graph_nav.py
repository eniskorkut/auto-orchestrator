"""Tests for the code navigation commands of tools/code_graph.py: grep, callers, callees, impact,
find, advise, consent, --json, migration of old databases and CLI exit codes. No network."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import code_graph  # noqa: E402
import graph_python  # noqa: E402

CLI = ROOT / "tools" / "code_graph.py"

CORE = """\
def helper(x):
    return x + 1


def run(value):
    first = helper(value)
    return helper(first)


def loop_a():
    return loop_b()


def loop_b():
    return loop_a()


class Service:
    def run(self):
        return helper(0)
"""

MAIN = """\
from pkg.core import run


def main():
    return run(1)


def chain():
    return main()
"""

TEST_CORE = """\
from pkg.core import helper, run


def test_run():
    assert run(1) == 3


def test_helper():
    assert helper(1) == 2
"""

NOTES = """\
MESSAGE = "Günlük token limitiniz doldu"


def kontrol():
    return MESSAGE
"""


def _write(base: Path, rel: str, text) -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _registry_and_home(tmp_path, monkeypatch):
    code_graph.clear_registry()
    code_graph.register(graph_python.PythonExtractor())
    home = tmp_path / "home"
    monkeypatch.setenv("AUTO_ORCHESTRATOR_HOME", str(home))
    yield
    code_graph.clear_registry()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, "pkg/core.py", CORE)
    _write(root, "app/main.py", MAIN)
    _write(root, "tests/test_core.py", TEST_CORE)
    _write(root, "pkg/notes.py", NOTES)
    return root


@pytest.fixture
def indexed(repo: Path) -> Path:
    code_graph.update(repo)
    return repo


def _cli(root: Path, *args, env_extra=None):
    env = dict(os.environ)
    env["AUTO_ORCHESTRATOR_HOME"] = str(root.parent / "home")
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(CLI), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120,
    )


# ---------------------------------------------------------------- grep

def test_grep_needs_no_db_and_creates_none(repo: Path):
    result = code_graph.search_text(repo, "helper")
    assert result["total"] >= 3
    assert not code_graph.db_path(repo).exists()
    assert not (repo / ".auto-orchestrator").exists()


def test_grep_reports_enclosing_symbol_and_module_level(repo: Path):
    result = code_graph.search_text(repo, "first = helper(value)")
    assert len(result["matches"]) == 1
    match = result["matches"][0]
    assert match["file"] == "pkg/core.py"
    assert match["line"] == 6
    assert match["symbol"] == "run"
    assert match["is_test"] is False

    module = code_graph.search_text(repo, "MESSAGE = ")
    assert module["matches"][0]["symbol"] is None


def test_grep_method_gets_qualified_symbol(repo: Path):
    match = code_graph.search_text(repo, "return helper(0)")["matches"][0]
    assert match["symbol"] == "Service.run"


def test_grep_unicode_text(repo: Path):
    match = code_graph.search_text(repo, "Günlük token limitiniz doldu")["matches"]
    assert [(m["file"], m["line"], m["symbol"]) for m in match] == [("pkg/notes.py", 1, None)]


def test_grep_no_tests_and_lang_filter(repo: Path):
    with_tests = code_graph.search_text(repo, "helper")
    without = code_graph.search_text(repo, "helper", include_tests=False)
    assert any(m["is_test"] for m in with_tests["matches"])
    assert not any(m["is_test"] for m in without["matches"])
    assert code_graph.search_text(repo, "helper", lang="ts")["total"] == 0


def test_grep_limit_and_truncation(repo: Path):
    result = code_graph.search_text(repo, "helper", limit=1)
    assert len(result["matches"]) == 1
    assert result["truncated"] is True


def test_grep_regex_and_bad_regex(repo: Path):
    result = code_graph.search_text(repo, r"def (helper|run)\(", regex=True)
    assert {m["symbol"] for m in result["matches"]} == {"helper", "run", "Service.run"}
    with pytest.raises(ValueError):
        code_graph.search_text(repo, "(", regex=True)


def test_grep_skips_skip_dirs_and_secret_files(repo: Path):
    _write(repo, ".env", "SECRET=grep_me_please\n")
    _write(repo, "node_modules/x/a.py", "grep_me_please = 1\n")
    _write(repo, "binary.py", b"grep_me_please\x00\x01")
    assert code_graph.search_text(repo, "grep_me_please")["total"] == 0


def test_grep_text_in_non_code_file(repo: Path):
    _write(repo, "docs/readme.md", "Timeout waiting for worker lease\n")
    match = code_graph.search_text(repo, "Timeout waiting")["matches"][0]
    assert match["file"] == "docs/readme.md"
    assert match["symbol"] is None


# ---------------------------------------------------------------- callers

def test_callers_lines_and_direct_rows(indexed: Path):
    rows = code_graph.callers(indexed, "helper")
    by_symbol = {r["symbol"]: r for r in rows}
    assert by_symbol["run"]["line"] == 6
    # one row per calling symbol; "lines" keeps the first call site (extractor dedupes repeated calls)
    assert by_symbol["run"]["lines"] == [6]
    assert by_symbol["run"]["path"] == "pkg/core.py"
    assert by_symbol["run"]["is_test"] is False
    assert by_symbol["test_helper"]["line"] == 9
    assert by_symbol["test_helper"]["is_test"] is True
    assert all(r["level"] == 1 for r in rows if r["symbol"] in ("run", "test_helper"))


def test_callers_transitive_levels(indexed: Path):
    rows = code_graph.callers(indexed, "helper", depth=3)
    levels = {r["symbol"]: r["level"] for r in rows}
    assert levels["run"] == 1
    assert levels["main"] == 2
    assert levels["test_run"] == 2
    assert levels["chain"] == 3


def test_callers_cycle_is_safe_and_deduplicated(indexed: Path):
    rows = code_graph.callers(indexed, "loop_a", depth=10)
    symbols = [r["symbol"] for r in rows]
    assert sorted(symbols) == ["loop_a", "loop_b"]
    assert len(symbols) == len(set(symbols))


def test_callers_unknown_name_returns_empty(indexed: Path):
    assert code_graph.callers(indexed, "no_such_name") == []


def test_callers_rejects_bad_depth(indexed: Path):
    with pytest.raises(ValueError):
        code_graph.callers(indexed, "helper", depth=0)


# ---------------------------------------------------------------- callees

def test_callees_levels_and_candidates(indexed: Path):
    rows = code_graph.callees(indexed, "main", depth=2)
    first = [r for r in rows if r["level"] == 1]
    # "run" is defined twice (a function and Service.run), so the call stays unresolved
    # and every definition is listed as a candidate.
    assert {r["target"] for r in first} == {"pkg/core.py::run", "pkg/core.py::Service.run"}
    assert {r["candidates"] for r in first} == {2}
    assert {r["line"] for r in first} == {5}
    second = [r for r in rows if r["level"] == 2]
    assert {r["callee"] for r in second} == {"helper"}
    assert {r["symbol"] for r in second} == {"run", "Service.run"}
    assert second[0]["line"] == 6


def test_callees_resolved_when_name_is_unique(indexed: Path):
    rows = code_graph.callees(indexed, "chain", depth=1)
    assert [(r["callee"], r["target"], r["candidates"]) for r in rows] == [
        ("main", "app/main.py::main", 1)]


def test_callees_cycle_terminates(indexed: Path):
    rows = code_graph.callees(indexed, "loop_a", depth=10)
    assert [(r["level"], r["callee"]) for r in rows] == [(1, "loop_b"), (2, "loop_a")]


def test_callees_unresolved_lists_candidates(indexed: Path):
    _write(indexed, "other/extra.py", "def helper():\n    return 0\n\n\ndef use():\n    return helper()\n")
    code_graph.update(indexed)
    rows = code_graph.callees(indexed, "use")
    assert rows[0]["callee"] == "helper"
    assert rows[0]["candidates"] == 2


# ---------------------------------------------------------------- impact

def test_symbol_impact_splits_direct_indirect_and_test_files(indexed: Path):
    data = code_graph.symbol_impact(indexed, "helper", depth=2)
    direct = {r["symbol"] for r in data["direct"]}
    indirect = {r["symbol"] for r in data["indirect"]}
    assert {"run", "test_helper", "Service.run"} <= direct
    assert {"main", "test_run"} <= indirect
    assert "app/main.py" in data["production_files"]
    assert "pkg/core.py" in data["direct_files"]
    assert data["test_files"] == ["tests/test_core.py"]
    assert "tests/test_core.py" not in data["production_files"]
    assert data["definitions"][0]["symbol"] == "helper"


def test_symbol_impact_depth_one_has_no_indirect(indexed: Path):
    data = code_graph.symbol_impact(indexed, "helper", depth=1)
    assert data["indirect"] == []


def test_impact_target_dispatch_file_and_symbol(indexed: Path):
    kind, rows = code_graph.impact_target(indexed, "pkg/core.py", depth=1)
    assert kind == "path"
    assert "app/main.py" in [r["path"] for r in rows]
    kind, data = code_graph.impact_target(indexed, "helper")
    assert kind == "symbol"
    assert data["target"] == "helper"


def test_file_impact_keeps_list_behaviour(indexed: Path):
    rows = code_graph.impact(indexed, "pkg/core.py", depth=1)
    assert isinstance(rows, list)
    assert {"path", "depth", "via"} <= set(rows[0])


# ---------------------------------------------------------------- find

def test_find_definitions_with_line(indexed: Path):
    rows = code_graph.find(indexed, "run")
    locations = sorted((r["symbol"], r["path"], r["line"]) for r in rows)
    assert locations == [("Service.run", "pkg/core.py", 19), ("run", "pkg/core.py", 5)]


def test_find_qualified_name(indexed: Path):
    rows = code_graph.find(indexed, "Service.run")
    assert [(r["kind"], r["symbol"]) for r in rows] == [("method", "Service.run")]


# ---------------------------------------------------------------- advise

@pytest.mark.parametrize("question, tool", [
    ("hata logunda 'Günlük token limitiniz doldu' görüyorum", "grep"),
    ("HTTP 429 hatası nerede çıkıyor", "grep"),
    ("load_client imzasını değiştirirsem kimler etkilenir?", "graph"),
    ("who calls parse_config?", "graph"),
    ("bu fonksiyonun çağıranları neler", "graph"),
    ("sayfa başlığını nasıl değiştiririm", "grep"),
    ("error log says timeout and callers of save should be found", "graph"),
])
def test_advise_choice(question, tool):
    result = code_graph.advise(question)
    assert result["tool"] == tool
    assert result["reason"]


def test_advise_reason_mentions_quoted_text():
    assert "quoted text" in code_graph.advise("'bu mesaj' ne demek")["reason"]


# ---------------------------------------------------------------- consent

def test_consent_states_and_global_all(repo: Path):
    assert code_graph.consent_status(repo) == "unset"
    assert code_graph.set_consent(repo, "project") == "project"
    assert code_graph.consent_status(repo) == "project"
    assert code_graph.set_consent(repo, "never") == "never"
    other = repo.parent / "other"
    other.mkdir()
    assert code_graph.set_consent(repo, "all") == "all"
    assert code_graph.global_consent_path().exists()
    assert code_graph.consent_status(other) == "all"


def test_consent_project_choice_overrides_global_all(repo: Path):
    code_graph.set_consent(repo, "all")
    other = repo.parent / "other"
    other.mkdir()
    code_graph.set_consent(other, "never")
    assert code_graph.consent_status(other) == "never"
    assert code_graph.consent_status(repo) == "all"


def test_consent_rejects_unknown_choice(repo: Path):
    with pytest.raises(ValueError):
        code_graph.set_consent(repo, "maybe")


def test_consent_file_location(repo: Path):
    code_graph.set_consent(repo, "project")
    path = repo / ".auto-orchestrator" / "graph" / "consent.json"
    assert json.loads(path.read_text(encoding="utf-8"))["choice"] == "project"


def test_consent_cli_status_and_set(repo: Path):
    proc = _cli(repo, "consent", "--status")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "unset"
    proc = _cli(repo, "consent", "--set", "project")
    assert proc.returncode == 0, proc.stderr
    proc = _cli(repo, "--json", "consent", "--status")
    assert json.loads(proc.stdout)["status"] == "project"
    proc = _cli(repo, "consent", "--set", "bogus")
    assert proc.returncode == 2


def test_update_by_hand_is_not_blocked_by_consent(repo: Path):
    assert code_graph.consent_status(repo) == "unset"
    proc = _cli(repo, "update")
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------- no graph.db

def test_graph_queries_without_db_say_so_and_create_nothing(repo: Path):
    with pytest.raises(code_graph.GraphMissing):
        code_graph.callers(repo, "helper")
    with pytest.raises(code_graph.GraphMissing):
        code_graph.summary(repo)
    assert not code_graph.db_path(repo).exists()


@pytest.mark.parametrize("args", [["callers", "helper"], ["callees", "run"], ["impact", "helper"],
                                  ["find", "run"], ["status"], ["symbols", "pkg/core.py"]])
def test_cli_graph_commands_without_db_exit_1(repo: Path, args):
    proc = _cli(repo, *args)
    assert proc.returncode == 1
    assert "update" in proc.stderr
    assert not code_graph.db_path(repo).exists()


def test_cli_json_error_without_db(repo: Path):
    proc = _cli(repo, "--json", "callers", "helper")
    assert proc.returncode == 1
    assert "error" in json.loads(proc.stdout)
    assert not code_graph.db_path(repo).exists()


def test_cli_grep_and_advise_work_without_db(repo: Path):
    proc = _cli(repo, "grep", "Günlük token")
    assert proc.returncode == 0, proc.stderr
    assert "pkg/notes.py:1" in proc.stdout
    assert "module level" in proc.stdout
    proc = _cli(repo, "advise", "callers of run")
    assert proc.returncode == 0
    assert "tool: graph" in proc.stdout
    assert not code_graph.db_path(repo).exists()


# ---------------------------------------------------------------- migration

OLD_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO meta VALUES ('schema_version', '1');
CREATE TABLE files (path TEXT PRIMARY KEY, hash TEXT NOT NULL, extractor TEXT, error TEXT);
CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
                    path TEXT NOT NULL, line INTEGER NOT NULL DEFAULT 0);
CREATE TABLE edges (src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL,
                    confidence TEXT NOT NULL, resolved_dst TEXT);
"""


def _make_old_db(root: Path) -> Path:
    path = code_graph.db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.executescript(OLD_SCHEMA)
    con.execute("INSERT INTO files VALUES ('old.py', 'x', 'python-ast', NULL)")
    con.commit()
    con.close()
    return path


def test_old_db_queries_refuse_and_leave_file_alone(repo: Path):
    path = _make_old_db(repo)
    before = path.read_bytes()
    with pytest.raises(code_graph.GraphStale):
        code_graph.callers(repo, "helper")
    assert path.read_bytes() == before
    proc = _cli(repo, "callers", "helper")
    assert proc.returncode == 1
    assert "older version" in proc.stderr


def test_old_db_is_rebuilt_by_update(repo: Path):
    _make_old_db(repo)
    stats = code_graph.update(repo)
    assert stats["errors"] == 0
    con = sqlite3.connect(str(code_graph.db_path(repo)))
    version = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    columns = {row[1] for row in con.execute("PRAGMA table_info(edges)")}
    con.close()
    assert version == code_graph.SCHEMA_VERSION
    assert "line" in columns
    rows = {r["symbol"]: r for r in code_graph.callers(repo, "helper")}
    assert rows["run"]["line"] == 6


# ---------------------------------------------------------------- BOM and update errors

def test_python_file_with_utf8_bom_is_indexed(repo: Path):
    _write(repo, "bom.py", b"\xef\xbb\xbfdef bom_fn():\n    return 1\n")
    stats = code_graph.update(repo)
    assert stats["errors"] == 0
    assert [s["name"] for s in code_graph.file_symbols(repo, "bom.py")] == ["bom_fn"]


def test_update_errors_are_reported_per_file(repo: Path):
    _write(repo, "broken.py", "def (:\n")
    stats = code_graph.update(repo)
    assert stats["errors"] == 1


# ---------------------------------------------------------------- CLI exit codes and --json

def test_cli_callers_text_and_json(indexed: Path):
    proc = _cli(indexed, "callers", "helper", "--depth", "2")
    assert proc.returncode == 0, proc.stderr
    assert "pkg/core.py:6  run" in proc.stdout
    assert "L2" in proc.stdout
    proc = _cli(indexed, "callers", "helper", "--json")
    assert proc.returncode == 0
    assert any(r["symbol"] == "run" for r in json.loads(proc.stdout))


def test_cli_json_before_or_after_command(indexed: Path):
    before = _cli(indexed, "--json", "impact", "helper", "--depth", "2")
    after = _cli(indexed, "impact", "helper", "--depth", "2", "--json")
    assert before.returncode == after.returncode == 0
    assert json.loads(before.stdout) == json.loads(after.stdout)
    assert json.loads(before.stdout)["kind"] == "symbol"


def test_cli_impact_path_json(indexed: Path):
    proc = _cli(indexed, "--json", "impact", "pkg/core.py", "--depth", "1")
    data = json.loads(proc.stdout)
    assert data["kind"] == "path"
    assert "app/main.py" in [r["path"] for r in data["rows"]]


def test_cli_find_and_callees(indexed: Path):
    proc = _cli(indexed, "find", "run")
    assert proc.returncode == 0
    assert "pkg/core.py:5  function  run" in proc.stdout
    proc = _cli(indexed, "callees", "main", "--depth", "2")
    assert proc.returncode == 0
    assert "main -> run" in proc.stdout
    assert "pkg/core.py::run" in proc.stdout


def test_cli_grep_json_and_no_tests(indexed: Path):
    proc = _cli(indexed, "grep", "helper", "--no-tests", "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["matches"] and not any(m["is_test"] for m in data["matches"])


def test_cli_grep_bad_regex_exit_2(indexed: Path):
    proc = _cli(indexed, "grep", "(", "--regex")
    assert proc.returncode == 2


def test_cli_callers_bad_depth_exit_2(indexed: Path):
    proc = _cli(indexed, "callers", "helper", "--depth", "0")
    assert proc.returncode == 2


def test_cli_advise_json(repo: Path):
    proc = _cli(repo, "--json", "advise", "hata logunda 'Günlük token limitiniz doldu' görüyorum")
    assert json.loads(proc.stdout)["tool"] == "grep"


def test_cli_unknown_name_is_not_an_error(indexed: Path):
    proc = _cli(indexed, "callers", "no_such_name")
    assert proc.returncode == 0
    assert "(no results)" in proc.stdout


# ---------------------------------------------------------------- TypeScript (optional)

TS_SOURCE = """\
export function fmt(v: string): string {
  return v.trim();
}

export function render(v: string) {
  return fmt(v);
}
"""


def _ts_available() -> bool:
    try:
        import tree_sitter  # noqa: F401
        import tree_sitter_javascript  # noqa: F401
        import tree_sitter_typescript  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.mark.skipif(not _ts_available(), reason="tree-sitter packages not installed")
def test_typescript_grep_symbol_and_callers(repo: Path):
    import graph_treesitter
    graph_treesitter.register_all(code_graph.register)
    _write(repo, "src/util.ts", TS_SOURCE)
    code_graph.update(repo)
    match = code_graph.search_text(repo, "return fmt(v);", lang="ts")["matches"][0]
    assert match["symbol"] == "render"
    rows = code_graph.callers(repo, "fmt")
    assert [(r["symbol"], r["line"]) for r in rows] == [("render", 6)]


def test_typescript_skips_cleanly_without_tree_sitter(repo: Path, monkeypatch):
    import graph_treesitter
    monkeypatch.setattr(graph_treesitter, "_parsers", {})
    monkeypatch.setitem(sys.modules, "tree_sitter", None)
    code_graph.register(graph_treesitter.TreeSitterJsExtractor())
    _write(repo, "src/util.ts", TS_SOURCE)
    stats = code_graph.update(repo)
    assert "tree-sitter-js" in stats["unavailable"]
    assert stats["skipped_no_extractor"] == 1
    assert stats["errors"] == 0
    assert code_graph.search_text(repo, "fmt", lang="ts")["matches"][0]["symbol"] is None


def test_update_in_fresh_process_via_package_import_finds_symbols(tmp_path: Path):
    """`from tools import code_graph` (package import, no tools/ on sys.path) must register the
    bundled extractors, index a project and find its symbols. Runs in a fresh interpreter."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
    script = textwrap.dedent("""
        import json, sys
        from tools import code_graph
        root = sys.argv[1]
        stats = code_graph.update(root)
        rows = code_graph.find(root, "f")
        print(json.dumps({
            "stats": stats,
            "find": [[r["path"], r["line"]] for r in rows],
            "bare_graph_types_loaded": "graph_types" in sys.modules,
            "package_graph_types_loaded": "tools.graph_types" in sys.modules,
        }))
    """)
    env = dict(os.environ, AUTO_ORCHESTRATOR_HOME=str(tmp_path / "home"))
    proc = subprocess.run([sys.executable, "-c", script, str(proj)], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["stats"]["error"] is None
    assert data["stats"]["scanned"] == 1
    assert data["stats"]["unavailable"].get("python-ast") is None
    assert data["find"] == [["a.py", 1]]
    assert data["package_graph_types_loaded"] is True
    assert data["bare_graph_types_loaded"] is False


def test_update_reports_when_no_extractor_can_be_loaded(repo: Path, monkeypatch, capsys):
    code_graph.clear_registry()
    monkeypatch.setattr(code_graph, "DEFAULT_EXTRACTOR_MODULES", ("no_such_graph_module_xyz",))
    _write(repo, "a.py", "def f():\n    pass\n")
    stats = code_graph.update(repo)
    assert stats["error"] and "no_such_graph_module_xyz" in stats["error"]
    assert stats["scanned"] == 0
    assert not code_graph.db_path(repo).exists()
    assert code_graph.main(["--root", str(repo), "update"]) == 1
    assert "no_such_graph_module_xyz" in capsys.readouterr().err


# ---------------------------------------------------------------- language scope (real extractors)

@pytest.mark.skipif(not _ts_available(), reason="tree-sitter packages not installed")
def test_js_reject_does_not_resolve_to_python_reject(tmp_path: Path):
    import graph_treesitter
    root = tmp_path / "proj"
    _write(root, "a.py", "def reject():\n    pass\n\ndef use():\n    reject()\n")
    _write(root, "b.js", "function go() { return new Promise((resolve, reject) => { reject(); }); }\n")
    graph_treesitter.register_all(code_graph.register)
    code_graph.update(root)
    rows = code_graph.callers(root, "reject")
    assert [(r["path"], r["line"]) for r in rows] == [("a.py", 5)]
    assert code_graph.callers(root, "reject", depth=3) == rows


@pytest.mark.skipif(not _ts_available(), reason="tree-sitter packages not installed")
def test_python_name_also_defined_in_js_resolves_to_python(tmp_path: Path):
    import graph_treesitter
    root = tmp_path / "proj"
    _write(root, "a.py", "def score():\n    pass\n\ndef use():\n    score()\n")
    _write(root, "c.js", "function score() { return 1; }\nfunction other() { return score(); }\n")
    graph_treesitter.register_all(code_graph.register)
    code_graph.update(root)
    rows = code_graph.callers(root, "score")
    resolved = {r["path"]: r["resolved_dst"] for r in rows}
    assert resolved == {"a.py": "a.py::score", "c.js": "c.js::score"}


# ---------------------------------------------------------------- install manifest exclusion

def test_manifest_excludes_installed_files_and_removes_them_later(tmp_path: Path):
    root = tmp_path / "proj"
    _write(root, "a.py", "def mine():\n    pass\n")
    _write(root, "tools/x.py", "def installed():\n    pass\n")
    stats = code_graph.update(root)
    assert stats["skipped_installed"] == 0
    assert [r["path"] for r in code_graph.find(root, "installed")] == ["tools/x.py"]

    _write(root, ".auto-orchestrator/install-manifest.json",
           json.dumps({"version": 1, "files": {"tools/x.py": "abc"}}))
    stats = code_graph.update(root)
    assert stats["skipped_installed"] == 1
    assert stats["removed"] == 1
    assert code_graph.find(root, "installed") == []
    assert not code_graph.is_indexed_path(root, "tools/x.py")
    assert [r["path"] for r in code_graph.find(root, "mine")] == ["a.py"]


def test_manifest_applies_to_paths_mode(tmp_path: Path):
    root = tmp_path / "proj"
    _write(root, "tools/x.py", "def installed():\n    pass\n")
    code_graph.update(root)
    _write(root, ".auto-orchestrator/install-manifest.json",
           json.dumps({"version": 1, "files": {"tools/x.py": "abc"}}))
    stats = code_graph.update(root, ["tools/x.py"])
    assert stats["skipped_installed"] == 1
    assert stats["removed"] == 1
    assert code_graph.find(root, "installed") == []


def test_manifest_keys_are_normalised_to_posix(tmp_path: Path):
    root = tmp_path / "proj"
    _write(root, "tools/x.py", "def installed():\n    pass\n")
    _write(root, ".auto-orchestrator/install-manifest.json",
           json.dumps({"files": {"tools\\x.py": "abc"}}))
    stats = code_graph.update(root)
    assert stats["skipped_installed"] == 1
    assert code_graph.find(root, "installed") == []


@pytest.mark.parametrize("content", ["{not json", "", "[]", '{"files": ["tools/x.py"]}', '{"version": 1}'])
def test_malformed_manifest_excludes_nothing(tmp_path: Path, content):
    root = tmp_path / "proj"
    _write(root, "tools/x.py", "def installed():\n    pass\n")
    _write(root, ".auto-orchestrator/install-manifest.json", content)
    stats = code_graph.update(root)
    assert stats["error"] is None
    assert stats["skipped_installed"] == 0
    assert [r["path"] for r in code_graph.find(root, "installed")] == ["tools/x.py"]


# ---------------------------------------------------------------- update --if-consented

def test_if_consented_unset_builds_nothing(tmp_path: Path, capsys):
    root = tmp_path / "proj"
    _write(root, "a.py", "def f():\n    pass\n")
    assert code_graph.main(["--root", str(root), "update", "--if-consented"]) == 0
    out = capsys.readouterr().out
    assert "consent is unset" in out and out.count("\n") == 1
    assert not code_graph.db_path(root).exists()
    assert not (root / ".auto-orchestrator").exists()


def test_if_consented_json_reason(tmp_path: Path, capsys):
    root = tmp_path / "proj"
    _write(root, "a.py", "def f():\n    pass\n")
    assert code_graph.main(["--root", str(root), "--json", "update", "--if-consented"]) == 0
    assert json.loads(capsys.readouterr().out) == {"skipped": "consent unset"}
    assert not code_graph.db_path(root).exists()


def test_if_consented_never_builds_nothing(tmp_path: Path, capsys):
    root = tmp_path / "proj"
    _write(root, "a.py", "def f():\n    pass\n")
    code_graph.set_consent(root, "never")
    assert code_graph.main(["--root", str(root), "--json", "update", "--if-consented"]) == 0
    assert json.loads(capsys.readouterr().out) == {"skipped": "consent never"}
    assert not code_graph.db_path(root).exists()


def test_if_consented_with_project_consent_updates(tmp_path: Path, capsys):
    root = tmp_path / "proj"
    _write(root, "a.py", "def f():\n    pass\n")
    code_graph.set_consent(root, "project")
    assert code_graph.main(["--root", str(root), "update", "--if-consented"]) == 0
    assert code_graph.db_path(root).exists()
    assert "scanned 1" in capsys.readouterr().out


# ---------------------------------------------------------------- git hook CLI wiring (fake module)

class _FakeHookError(ValueError):
    pass


@pytest.fixture
def fake_hook(monkeypatch):
    calls = []
    state = {"error": None}
    original = code_graph._import_bundled
    module = type("FakeGraphHook", (), {})()
    module.HookError = _FakeHookError

    def install(root, dry_run=False):
        calls.append(("install", dry_run))
        if state["error"]:
            raise _FakeHookError(state["error"])
        hooks = [{"name": "post-commit", "path": "/x/post-commit", "state": "installed"},
                 {"name": "post-merge", "path": "/x/post-merge", "state": "missing"}]
        if state.get("warning"):
            hooks[0]["warning"] = state["warning"]
        return {"hooks": hooks}

    def uninstall(root, dry_run=False):
        calls.append(("uninstall", dry_run))
        return {"hooks": [{"name": "post-commit", "path": "/x/post-commit", "state": "absent"}]}

    def status(root):
        calls.append(("status", None))
        return {"hooks": [{"name": "post-commit", "path": "/x/post-commit", "state": "installed"}]}

    module.install, module.uninstall, module.status = install, uninstall, status

    def fake_import(name):
        if name == "graph_hook":
            return (module, "") if state.get("present", True) else (None, "no such module")
        return original(name)

    monkeypatch.setattr(code_graph, "_import_bundled", fake_import)
    return calls, state


def test_install_hook_refused_without_consent(tmp_path: Path, fake_hook, capsys):
    calls, _ = fake_hook
    root = tmp_path / "proj"
    root.mkdir()
    assert code_graph.main(["--root", str(root), "install-hook"]) == 1
    assert calls == []
    assert "consent" in capsys.readouterr().err


def test_install_hook_refused_when_never(tmp_path: Path, fake_hook, capsys):
    calls, _ = fake_hook
    root = tmp_path / "proj"
    root.mkdir()
    code_graph.set_consent(root, "never")
    assert code_graph.main(["--root", str(root), "install-hook", "--dry-run"]) == 1
    assert calls == []


def test_install_hook_with_consent_prints_one_line_per_hook(tmp_path: Path, fake_hook, capsys):
    calls, _ = fake_hook
    root = tmp_path / "proj"
    root.mkdir()
    code_graph.set_consent(root, "project")
    assert code_graph.main(["--root", str(root), "install-hook"]) == 0
    assert calls == [("install", False)]
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["post-commit  installed  /x/post-commit", "post-merge  missing  /x/post-merge"]


def test_install_hook_dry_run_is_passed_through(tmp_path: Path, fake_hook):
    calls, _ = fake_hook
    root = tmp_path / "proj"
    root.mkdir()
    code_graph.set_consent(root, "all")
    assert code_graph.main(["--root", str(root), "install-hook", "--dry-run"]) == 0
    assert calls == [("install", True)]


def test_uninstall_hook_dry_run_needs_no_consent(tmp_path: Path, fake_hook, capsys):
    calls, _ = fake_hook
    root = tmp_path / "proj"
    root.mkdir()
    assert code_graph.main(["--root", str(root), "uninstall-hook", "--dry-run"]) == 0
    assert calls == [("uninstall", True)]
    assert capsys.readouterr().out.strip() == "post-commit  absent  /x/post-commit"


def test_hook_status_json(tmp_path: Path, fake_hook, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    assert code_graph.main(["--root", str(root), "--json", "hook-status"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["hooks"][0]["state"] == "installed"


def test_hook_error_exits_one(tmp_path: Path, fake_hook, capsys):
    _, state = fake_hook
    state["error"] = "not a git repository"
    root = tmp_path / "proj"
    root.mkdir()
    code_graph.set_consent(root, "project")
    assert code_graph.main(["--root", str(root), "install-hook"]) == 1
    assert "not a git repository" in capsys.readouterr().err


def test_missing_hook_module_fails_clearly(tmp_path: Path, fake_hook, capsys):
    _, state = fake_hook
    state["present"] = False
    root = tmp_path / "proj"
    root.mkdir()
    assert code_graph.main(["--root", str(root), "hook-status"]) == 1
    assert "graph_hook" in capsys.readouterr().err


# ---------------------------------------------------------------- advise: Turkish change/impact cues

@pytest.mark.parametrize("question, tool", [
    ("bu fonksiyonu değiştirirsem ne bozulur", "graph"),
    ("parse_config'i silersem ne olur", "graph"),
    ("bunu kim kullanıyor", "graph"),
    ("nerelerde kullanılıyor", "graph"),
    ("what happens if I change parse_config", "graph"),
    ("who uses parse_config?", "graph"),
    ("BU FONKSİYONU DEĞİŞTİRİRSEM NE BOZULUR", "graph"),
    ("vault yazma fonksiyonu nerede", "grep"),
    ("bu hata mesajı nereden geliyor", "grep"),
    ("KeyError: 'x' hatası", "grep"),
])
def test_advise_change_and_usage_questions(question, tool):
    assert code_graph.advise(question)["tool"] == tool


# ---------------------------------------------------------------- status keys

def test_status_cli_text_shows_external_and_ambiguous(repo: Path, capsys):
    _write(repo, "pkg/extra.py", "def run():\n    pass\n")
    code_graph.update(repo)
    assert code_graph.main(["--root", str(repo), "status"]) == 0
    out = capsys.readouterr().out
    assert "external" in out and "ambiguous" in out


def test_install_hook_prints_warning_line_only_when_present(tmp_path: Path, fake_hook, capsys):
    _, state = fake_hook
    root = tmp_path / "proj"
    root.mkdir()
    code_graph.set_consent(root, "project")
    assert code_graph.main(["--root", str(root), "install-hook"]) == 0
    assert "warning" not in capsys.readouterr().out
    state["warning"] = "existing post-commit hook is not ours"
    assert code_graph.main(["--root", str(root), "install-hook"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["post-commit  installed  /x/post-commit",
                     "  warning: existing post-commit hook is not ours",
                     "post-merge  missing  /x/post-merge"]
