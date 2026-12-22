from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from tools import vault
from tools.project_memory import ProjectMemory
from tools.vault import VaultError


def _index_rows(root: Path) -> list[tuple]:
    db = root / ".auto-orchestrator" / "vault-index.sqlite3"
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(
            "SELECT path, id, kind, title, status, body FROM notes ORDER BY path"
        ).fetchall()
    finally:
        conn.close()


class VaultTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "project"
        self.root.mkdir()
        self.home = Path(self.temp.name).resolve() / "home"
        self.home.mkdir()
        vault.init_vault(self.root, project_name="Demo")


class FrontmatterTests(unittest.TestCase):
    def test_round_trip_with_lists_wikilinks_quotes_and_colons(self):
        meta = {
            "type": "decision",
            "id": "ADR-0001",
            "title": 'Use: "SQLite" # index only',
            "status": "accepted",
            "supersedes": None,
            "superseded_by": "[[ADR-0002-next]]",
            "date": "2026-12-18",
            "deciders": ["Enis", "Codex: lead"],
            "decisions": ["[[T-0001-a]]", "[[T-0002-b]]"],
            "empty": [],
            "numeric_text": "123",
            "bool_text": "true",
            "confidence": 0.75,
            "count": 3,
            "flag": False,
        }
        body = "## Context\n\nLine one.\n\n## Decision\n\nDo it: now."
        text = vault.render_note(meta, body)
        parsed_meta, parsed_body = vault.parse_note(text)
        self.assertEqual(parsed_meta, meta)
        self.assertEqual(parsed_body, body)
        self.assertEqual(vault.render_note(parsed_meta, parsed_body), text)

    def test_crlf_input_is_read_as_lf(self):
        text = "---\r\ntitle: \"A\"\r\nstatus: todo\r\n---\r\n\r\nbody\r\n"
        meta, body = vault.parse_note(text)
        self.assertEqual(meta, {"title": "A", "status": "todo"})
        self.assertEqual(body, "body")

    def test_unterminated_frontmatter_is_rejected(self):
        with self.assertRaises(VaultError):
            vault.parse_note("---\ntitle: x\n")


class SlugAndNameTests(unittest.TestCase):
    def test_windows_unsafe_titles_slugify(self):
        self.assertEqual(vault.slugify('a:b*c?d"e<f>g|h\\i/j'), "a-b-c-d-e-f-g-h-i-j")
        self.assertEqual(vault.slugify("Use SQLite / FTS5!"), "use-sqlite-fts5")
        self.assertEqual(vault.slugify("   "), "note")
        self.assertRegex(vault.slugify("Ünïcödé Título ş"), r"^[a-z0-9-]+$")

    def test_slug_is_capped_and_has_no_trailing_dash(self):
        slug = vault.slugify("word " * 40)
        self.assertLessEqual(len(slug), 50)
        self.assertFalse(slug.endswith("-"))

    def test_reserved_names_are_not_used_as_slugs(self):
        for name in ("CON", "prn", "Aux", "nul", "COM1", "lpt9"):
            self.assertTrue(vault.slugify(name).upper() not in vault._RESERVED_NAMES)

    def test_reserved_name_guard_for_link_names(self):
        with self.assertRaises(VaultError):
            vault._safe_component("CON.txt", "link name")
        with self.assertRaises(VaultError):
            vault._safe_component("trailing.", "link name")


class VaultCoreTests(VaultTestCase):
    def test_init_is_idempotent_and_keeps_user_obsidian_files(self):
        obsidian = self.root / ".vault" / ".obsidian"
        obsidian.mkdir(parents=True, exist_ok=True)
        (obsidian / "workspace.json").write_text('{"user": true}', encoding="utf-8")
        vault.init_vault(self.root, project_name="Demo")
        first = {p.name: p.read_bytes() for p in obsidian.iterdir()}
        vault.init_vault(self.root, project_name="Demo")
        second = {p.name: p.read_bytes() for p in obsidian.iterdir()}
        self.assertEqual(first, second)
        self.assertEqual(json.loads((obsidian / "app.json").read_text(encoding="utf-8")),
                         {"attachmentFolderPath": "attachments"})
        self.assertEqual((obsidian / "workspace.json").read_text(encoding="utf-8"),
                         '{"user": true}')
        self.assertTrue((self.root / ".vault" / "MEMORY.md").is_file())

    def test_ids_are_sequential(self):
        first = vault.write_note(self.root, "decision", "First choice", "## Decision\n\nA")
        second = vault.write_note(self.root, "decision", "Second choice", "B")
        task = vault.write_note(self.root, "task", "Build it", "Goal text", platform="codex")
        self.assertTrue(first.name.startswith("ADR-0001-"))
        self.assertTrue(second.name.startswith("ADR-0002-"))
        self.assertTrue(task.name.startswith("T-0001-"))
        self.assertTrue(first.name.endswith("first-choice.md"))

    def test_concurrent_writers_get_unique_ids(self):
        errors: list[BaseException] = []
        paths: list[Path] = []
        lock = threading.Lock()

        def worker(n: int):
            try:
                for i in range(6):
                    path = vault.write_note(self.root, "decision", f"Parallel {n}-{i}", "body")
                    with lock:
                        paths.append(path)
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        ids = [p.name.split("-")[1] for p in paths]
        self.assertEqual(len(ids), 48)
        self.assertEqual(len(set(ids)), 48)

    def test_decision_sections_are_templated_when_missing(self):
        path = vault.write_note(self.root, "decision", "Plain", "just some context")
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Context", text)
        self.assertIn("## Decision", text)
        self.assertIn("## Consequences", text)

    def test_get_and_list_return_meta_without_body_in_list(self):
        vault.write_note(self.root, "task", "Ship it", "Goal", platform="cursor", status="doing")
        note = vault.get_note(self.root, "T-0001")
        self.assertEqual(note["meta"]["platform"], "cursor")
        self.assertIn("## Goal", note["body"])
        rows = vault.list_notes(self.root, kind="task", status="doing")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("body", rows[0])
        self.assertEqual(rows[0]["title"], "Ship it")

    def test_invalid_platform_and_status_are_rejected(self):
        with self.assertRaises(VaultError):
            vault.write_note(self.root, "task", "Bad", "x", platform="gemini")
        with self.assertRaises(VaultError):
            vault.write_note(self.root, "decision", "Bad", "x", status="done")
        with self.assertRaises(VaultError):
            vault.write_note(self.root, "decision", "Bad", "x", unknown_field="y")

    def test_accepted_decision_body_edit_is_refused_but_status_change_allowed(self):
        path = vault.write_note(self.root, "decision", "Stable", "## Decision\n\nKeep")
        vault.update_note(self.root, "ADR-0001", status="accepted")
        with self.assertRaises(VaultError):
            vault.update_note(self.root, "ADR-0001", body="## Decision\n\nChanged")
        vault.update_note(self.root, "ADR-0001", status="deprecated")
        meta = vault.get_note(self.root, "ADR-0001")["meta"]
        self.assertEqual(meta["status"], "deprecated")
        self.assertEqual(path.name.split("-")[0], "ADR")

    def test_update_of_proposed_decision_body_is_allowed(self):
        vault.write_note(self.root, "decision", "Draft", "## Decision\n\nv1")
        vault.update_note(self.root, "ADR-0001", body="## Decision\n\nv2")
        self.assertIn("v2", vault.get_note(self.root, "ADR-0001")["body"])

    def test_supersede_links_both_ways(self):
        vault.write_note(self.root, "decision", "Old way", "## Decision\n\nold", status="accepted")
        new_path = vault.supersede(self.root, "ADR-0001", "New way", "## Decision\n\nnew",
                                   status="accepted")
        old = vault.get_note(self.root, "ADR-0001")["meta"]
        new = vault.get_note(self.root, "ADR-0002")["meta"]
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], f"[[{new_path.stem}]]")
        self.assertEqual(new["supersedes"], "[[ADR-0001-old-way]]")
        with self.assertRaises(VaultError):
            vault.supersede(self.root, "ADR-0001", "Again", "x")

    def test_path_traversal_is_rejected(self):
        for bad in ("../../etc/passwd", "../secret", "ADR-0001/../../x"):
            with self.assertRaises(VaultError):
                vault.get_note(self.root, bad)
        outside = self.root / "outside.md"
        outside.write_text("---\ntitle: x\n---\nbody\n", encoding="utf-8")
        with self.assertRaises(VaultError):
            vault.promote(self.root, str(outside), kind="decision")
        with self.assertRaises(VaultError):
            vault.reject(self.root, "../../outside.md", "no")
        self.assertTrue(outside.exists())


class AcceptedDecisionBodyTests(VaultTestCase):
    """An accepted decision stores its answer under ## Decision, never with _pending_ placeholders."""

    def decision_body(self, adr: str) -> str:
        return vault.get_note(self.root, adr)["body"].strip()

    def test_new_accepted_decision_with_a_plain_body_stores_the_answer_under_decision(self):
        path = vault.write_note(self.root, "decision", "Export format", "CSV with a header row",
                                status="accepted")
        self.assertEqual(self.decision_body("ADR-0001"), "## Decision\n\nCSV with a header row")
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("_pending_", text)
        self.assertNotIn("## Context", text)

    def test_new_accepted_decision_cli_stores_the_answer_under_decision(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = vault.main(["new-decision", "--root", str(self.root), "--title", "Export format",
                               "--status", "accepted", "--body", "CSV with a header row"])
        self.assertEqual(code, 0)
        body = self.decision_body("ADR-0001")
        self.assertEqual(body, "## Decision\n\nCSV with a header row")
        self.assertNotIn("_pending_", body)

    def test_accepted_body_that_already_has_a_decision_heading_is_kept_as_written(self):
        body = "## Decision\n\nCSV\n\n## Consequences\n\nSmall files only."
        vault.write_note(self.root, "decision", "Export format", body, status="accepted")
        self.assertEqual(self.decision_body("ADR-0001"), body)

    def test_proposed_and_empty_accepted_decisions_keep_today_s_templated_body(self):
        vault.write_note(self.root, "decision", "Open question", "CSV or JSON?")
        open_body = self.decision_body("ADR-0001")
        self.assertIn("## Context\n\nCSV or JSON?", open_body)
        self.assertIn("## Decision\n\n_pending_", open_body)
        vault.write_note(self.root, "decision", "Empty answer", "", status="accepted")
        empty_body = self.decision_body("ADR-0002")
        self.assertIn("## Context\n\n_TBD_", empty_body)
        self.assertIn("## Decision\n\n_pending_", empty_body)

    def test_supersede_with_status_accepted_stores_the_answer_under_decision(self):
        vault.write_note(self.root, "decision", "Old way", "## Decision\n\nold", status="accepted")
        vault.supersede(self.root, "ADR-0001", "New way", "CSV and JSON", status="accepted")
        self.assertEqual(self.decision_body("ADR-0002"), "## Decision\n\nCSV and JSON")

    def test_promote_with_status_accepted_stores_the_answer_under_decision(self):
        path = vault.inbox_add(self.root, "Use WAL mode for the index.", agent="codex",
                               proposed_kind="decision", title="WAL mode")
        vault.promote(self.root, path.name, kind="decision", status="accepted")
        self.assertEqual(self.decision_body("ADR-0001"), "## Decision\n\nUse WAL mode for the index.")

    def test_update_with_status_and_body_in_one_call_stores_the_answer(self):
        vault.write_note(self.root, "decision", "Export target", "Which target?")
        vault.update_note(self.root, "ADR-0001", status="accepted", body="orders.csv")
        note = vault.get_note(self.root, "ADR-0001")
        self.assertEqual(note["meta"]["status"], "accepted")
        self.assertEqual(note["body"].strip(), "## Decision\n\norders.csv")
        self.assertNotIn("_pending_", note["body"])

    def test_cli_update_with_status_and_body_in_one_command(self):
        vault.write_note(self.root, "decision", "Export target", "Which target?")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = vault.main(["update", "ADR-0001", "--root", str(self.root), "--status", "accepted",
                               "--body", "orders.csv"])
        self.assertEqual(code, 0)
        note = vault.get_note(self.root, "ADR-0001")
        self.assertEqual(note["meta"]["status"], "accepted")
        self.assertEqual(note["body"].strip(), "## Decision\n\norders.csv")

    def test_update_of_accepted_decision_body_stays_refused(self):
        vault.write_note(self.root, "decision", "Stable", "## Decision\n\nKeep", status="accepted")
        with self.assertRaises(VaultError):
            vault.update_note(self.root, "ADR-0001", status="accepted", body="changed")

    def test_ledger_synced_decision_keeps_its_own_decision_section(self):
        with ProjectMemory(self.root) as memory:
            memory.add_decision(topic="Storage engine", decision="Use SQLite",
                                rationale="Simple and local")
        vault.sync_from_ledger(self.root)
        body = self.decision_body("ADR-0001")
        self.assertEqual(body.count("## Decision"), 1)
        self.assertIn("## Context\n\nSimple and local\n\n## Options", body)
        self.assertIn("## Decision\n\nUse SQLite\n\n## Consequences", body)
        self.assertNotIn("_pending_", body)


class InboxTests(VaultTestCase):
    def test_add_list_promote_moves_original_to_processed(self):
        path = vault.inbox_add(self.root, "Use WAL mode for the index.\n", agent="codex",
                               platform="codex", session_id="s1", title="WAL mode")
        self.assertTrue(path.is_file())
        items = vault.inbox_list(self.root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], path.name)
        self.assertEqual(items[0]["agent"], "codex")

        created = vault.promote(self.root, path.name, kind="decision")
        self.assertTrue(created.name.startswith("ADR-0001-"))
        self.assertEqual(vault.inbox_list(self.root), [])
        processed = self.root / ".vault" / "inbox" / ".processed" / path.name
        self.assertTrue(processed.is_file())
        self.assertIn(f"[[{created.stem}]]", processed.read_text(encoding="utf-8"))
        self.assertFalse(path.exists())
        note = vault.get_note(self.root, "ADR-0001")
        self.assertEqual(note["meta"]["agent"], "codex")
        self.assertIn("## Context", note["body"])

    def test_promote_task_with_target_appends_to_existing_task(self):
        vault.write_note(self.root, "task", "Target task", "Goal")
        path = vault.inbox_add(self.root, "Extra note", agent="claude", target="T-0001",
                               proposed_kind="task")
        result = vault.promote(self.root, path.name)
        self.assertEqual(result.name, "T-0001-target-task.md")
        self.assertIn("Extra note", vault.get_note(self.root, "T-0001")["body"])

    def test_reject_moves_with_reason(self):
        path = vault.inbox_add(self.root, "Not useful", agent="cursor")
        dest = vault.reject(self.root, path.name, "duplicate of ADR-0001")
        self.assertEqual(dest.parent.name, ".rejected")
        meta, _ = vault.parse_note(dest.read_text(encoding="utf-8"))
        self.assertEqual(meta["rejected_reason"], "duplicate of ADR-0001")
        self.assertEqual(vault.inbox_list(self.root), [])

    def test_inbox_body_required_and_capped(self):
        with self.assertRaises(VaultError):
            vault.inbox_add(self.root, "   \n", agent="codex")
        with self.assertRaises(VaultError):
            vault.inbox_add(self.root, "x" * (64 * 1024 + 1), agent="codex")

    def test_promoting_twice_fails(self):
        path = vault.inbox_add(self.root, "once", agent="codex", proposed_kind="decision")
        vault.promote(self.root, path.name)
        with self.assertRaises(VaultError):
            vault.promote(self.root, path.name)

    def test_accepted_target_is_not_appended_to(self):
        vault.write_note(self.root, "decision", "Locked", "## Decision\n\nx", status="accepted")
        path = vault.inbox_add(self.root, "change", agent="codex", target="ADR-0001",
                               proposed_kind="decision")
        with self.assertRaises(VaultError):
            vault.promote(self.root, path.name)
        self.assertTrue(path.is_file())

    def test_promote_and_reject_accept_id_without_md(self):
        first = vault.inbox_add(self.root, "Use WAL mode.", agent="codex", proposed_kind="decision")
        stem = first.name[: -len(".md")]  # what `search` shows as the id
        created = vault.promote(self.root, stem, kind="decision")
        self.assertTrue(created.name.startswith("ADR-0001-"))
        self.assertTrue((self.root / ".vault" / "inbox" / ".processed" / first.name).is_file())

        second = vault.inbox_add(self.root, "Not useful", agent="cursor")
        dest = vault.reject(self.root, second.name[: -len(".md")], "duplicate")
        self.assertEqual(dest.name, second.name)
        self.assertEqual(dest.parent.name, ".rejected")

    def test_id_without_md_as_inbox_relative_path(self):
        path = vault.inbox_add(self.root, "Relative path form", agent="codex", proposed_kind="decision")
        stem = path.name[: -len(".md")]
        created = vault.promote(self.root, f"inbox/{stem}", kind="decision")
        self.assertTrue(created.name.startswith("ADR-0001-"))
        self.assertFalse(path.exists())

    def test_ids_with_dots_get_md_appended_not_replaced(self):
        path = vault.inbox_add(self.root, "Dotted id", agent="codex", proposed_kind="decision")
        dotted = path.with_name("codex.v1.2-note.md")
        path.rename(dotted)
        created = vault.promote(self.root, "codex.v1.2-note", kind="decision")
        self.assertTrue(created.name.startswith("ADR-0001-"))
        self.assertTrue((self.root / ".vault" / "inbox" / ".processed" / dotted.name).is_file())

    def test_bad_refs_are_still_refused(self):
        path = vault.inbox_add(self.root, "Still pending", agent="codex", proposed_kind="decision")
        outside = Path(self.temp.name).resolve() / "outside-id"
        bad_refs = ["", " ", ".", "..", "../x", "../../outside", "inbox/..", "inbox/.processed/x",
                    "inbox/.processed/x.md", "inbox/../decisions/ADR-0001", "decisions/ADR-0001",
                    str(outside), str(outside) + ".md"]
        for bad in bad_refs:
            with self.assertRaises(VaultError, msg=repr(bad)):
                vault.promote(self.root, bad, kind="decision")
            with self.assertRaises(VaultError, msg=repr(bad)):
                vault.reject(self.root, bad, "no")
        self.assertTrue(path.is_file())
        claimed = self.root / ".vault" / "inbox" / ".processing"
        self.assertEqual(list(claimed.iterdir()) if claimed.is_dir() else [], [])


class SearchAndIndexTests(VaultTestCase):
    def test_search_finds_by_body_word_and_kind(self):
        vault.write_note(self.root, "decision", "Storage", "We chose zebracache for hot reads.")
        vault.write_note(self.root, "task", "Cache task", "Wire zebracache into the API.")
        hits = vault.search(self.root, "zebracache")
        self.assertEqual({h["kind"] for h in hits}, {"decision", "task"})
        only_tasks = vault.search(self.root, "zebracache", kind="task")
        self.assertEqual([h["kind"] for h in only_tasks], ["task"])
        for hit in hits:
            self.assertLessEqual(len(hit["snippet"]), 160)
            self.assertEqual(set(hit), {"id", "title", "kind", "status", "path", "snippet"})
        self.assertEqual(vault.search(self.root, "nothingmatchesthis"), [])

    def test_search_falls_back_without_fts(self):
        vault.write_note(self.root, "decision", "Fallback", "uniqueword123 present")
        real_has_fts = vault._has_fts
        with mock.patch.object(vault, "_has_fts", side_effect=lambda conn: False):
            hits = vault.search(self.root, "uniqueword123")
        self.assertEqual(len(hits), 1)
        self.assertIs(vault._has_fts, real_has_fts)

    def test_rebuild_index_equals_incremental_index(self):
        vault.write_note(self.root, "decision", "One", "alpha body")
        vault.write_note(self.root, "task", "Two", "beta body", platform="codex")
        vault.inbox_add(self.root, "gamma body", agent="claude")
        vault.update_note(self.root, "ADR-0001", status="accepted")
        incremental = _index_rows(self.root)
        count = vault.rebuild_index(self.root)
        self.assertEqual(count, 3)
        self.assertEqual(_index_rows(self.root), incremental)

    def test_index_lives_outside_the_vault(self):
        vault.write_note(self.root, "decision", "Where", "body")
        self.assertTrue((self.root / ".auto-orchestrator" / "vault-index.sqlite3").is_file())
        self.assertFalse(any(self.root.joinpath(".vault").rglob("*.sqlite3")))


class MemoryIndexTests(VaultTestCase):
    def test_memory_index_respects_caps_with_300_decisions(self):
        for i in range(300):
            vault.write_note(self.root, "decision", f"Decision number {i} with a fairly long title",
                             "## Decision\n\nbody", status="accepted")
        text = (self.root / ".vault" / "MEMORY.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 200)
        self.assertLessEqual(len(text.encode("utf-8")), 8192)
        self.assertIn("more, use search", text)
        self.assertIn("[[ADR-0300-", text)

    def test_memory_lists_open_tasks_and_counts(self):
        vault.write_note(self.root, "task", "Open one", "g", status="doing", platform="codex")
        vault.write_note(self.root, "task", "Finished", "g", status="done")
        text = vault.write_memory_index(self.root).read_text(encoding="utf-8")
        self.assertIn("Open one", text)
        self.assertNotIn("Finished", text)
        self.assertIn("open tasks 1", text)


class LedgerSyncTests(VaultTestCase):
    def test_no_ledger_means_zero_counts_and_no_ledger_created(self):
        self.assertEqual(vault.sync_from_ledger(self.root),
                         {"created": 0, "updated": 0, "unchanged": 0})
        self.assertFalse((self.root / ".auto-orchestrator" / "memory.sqlite3").exists())

    def test_sync_is_idempotent_and_keyed_by_ledger_id(self):
        with ProjectMemory(self.root) as memory:
            memory.add_decision(topic="Storage engine", decision="Use SQLite",
                                rationale="Simple and local")
            memory.add_decision(topic="Index model", decision="Index is rebuildable",
                                alternatives=["Server index"])
        first = vault.sync_from_ledger(self.root)
        self.assertEqual(first, {"created": 2, "updated": 0, "unchanged": 0})
        second = vault.sync_from_ledger(self.root)
        self.assertEqual(second, {"created": 0, "updated": 0, "unchanged": 2})
        rows = vault.list_notes(self.root, kind="decision")
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({r["ledger_id"] for r in rows}), 2)

    def test_sync_updates_status_and_supersede_links(self):
        with ProjectMemory(self.root) as memory:
            old = memory.add_decision(topic="Old", decision="old way")
            memory.add_decision(topic="New", decision="new way", supersedes=old["decision_id"])
        vault.sync_from_ledger(self.root)
        rows = {r["title"]: r for r in vault.list_notes(self.root, kind="decision")}
        self.assertEqual(rows["Old"]["status"], "superseded")
        self.assertEqual(rows["New"]["supersedes"], f"[[{Path(rows['Old']['path']).stem}]]")
        self.assertEqual(rows["Old"]["superseded_by"], f"[[{Path(rows['New']['path']).stem}]]")
        counts = vault.sync_from_ledger(self.root)
        self.assertEqual(counts["unchanged"], 2)


class LinkCentralTests(VaultTestCase):
    def test_posix_symlink_created_and_second_call_is_noop(self):
        if os.name == "nt":
            self.skipTest("POSIX symlink behaviour")
        central = Path(self.temp.name) / "central"
        result = vault.link_central(self.root, central, home=self.home)
        self.assertEqual(result["method"], "symlink")
        link = central / "project"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.path.realpath(link), os.path.realpath(self.root / ".vault"))
        again = vault.link_central(self.root, central, home=self.home)
        self.assertEqual(again["method"], "existing")
        registry = json.loads((self.home / ".auto-orchestrator" / "vaults.json").read_text())
        self.assertEqual(len(registry["vaults"]), 1)

    def test_refuses_existing_real_directory(self):
        central = Path(self.temp.name) / "central2"
        (central / "project").mkdir(parents=True)
        with self.assertRaises(VaultError):
            vault.link_central(self.root, central, home=self.home)
        self.assertTrue((central / "project").is_dir())
        self.assertFalse((central / "project").is_symlink())

    def test_windows_branch_falls_back_to_junction(self):
        central = Path(self.temp.name) / "central-win"
        fake_winapi = types.ModuleType("_winapi")
        fake_winapi.CreateJunction = mock.Mock()
        with mock.patch.object(vault, "_is_windows", return_value=True), \
                mock.patch.object(vault.os, "symlink", side_effect=OSError("no privilege")), \
                mock.patch.dict(sys.modules, {"_winapi": fake_winapi}):
            result = vault.link_central(self.root, central, name="proj-win", home=self.home)
        self.assertEqual(result["method"], "junction")
        fake_winapi.CreateJunction.assert_called_once_with(
            str(self.root.resolve() / ".vault"),
            str(central.resolve() / "proj-win"))
        registry = json.loads((self.home / ".auto-orchestrator" / "vaults.json").read_text())
        self.assertEqual(registry["vaults"][0]["method"], "junction")


class CliTests(VaultTestCase):
    def _run(self, *argv) -> str:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = vault.main(list(argv))
        self.assertEqual(code, 0)
        return buffer.getvalue()

    def test_cli_new_search_and_inbox_from_stdin(self):
        self._run("new-decision", "--root", str(self.root), "--title", "CLI choice",
                  "--body", "uses ocelotmarker", "--set", "deciders=Enis,Codex")
        out = json.loads(self._run("search", "ocelotmarker", "--root", str(self.root),
                                   "--json"))
        self.assertEqual(out[0]["id"], "ADR-0001")
        with mock.patch.object(sys, "stdin", io.StringIO("piped body")):
            with mock.patch.object(sys.stdin, "isatty", return_value=False, create=True):
                self._run("inbox-add", "--root", str(self.root), "--agent", "codex")
        rows = json.loads(self._run("inbox-list", "--root", str(self.root), "--json"))
        self.assertEqual(len(rows), 1)

    def test_cli_error_exit_code(self):
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            code = vault.main(["get", "ADR-9999", "--root", str(self.root)])
        self.assertEqual(code, 2)
        self.assertIn("vault error", buffer.getvalue())


class CliOptionPlacementTests(VaultTestCase):
    def _run(self, *argv) -> str:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = vault.main(list(argv))
        self.assertEqual(code, 0)
        return buffer.getvalue()

    def _run_stdin(self, text, *argv) -> str:
        with mock.patch.object(sys, "stdin", io.StringIO(text)):
            return self._run(*argv)

    def test_options_before_subcommand_for_init_search_and_inbox_add(self):
        fresh = self.temp_path("fresh")
        self._run("--root", str(fresh), "init")
        self.assertTrue((fresh / ".vault" / "decisions").is_dir())

        self.root_note("decision", "Use ocelotmarker storage")
        hits = json.loads(self._run("--root", str(self.root), "--json", "search", "ocelotmarker"))
        self.assertEqual(hits[0]["id"], "ADR-0001")

        added = json.loads(self._run_stdin("piped finding", "--root", str(self.root),
                                           "--json", "inbox-add", "--agent", "codex"))
        self.assertTrue(Path(added["path"]).is_file())
        self.assertIn("piped finding", Path(added["path"]).read_text(encoding="utf-8"))

    def test_options_in_both_positions_subcommand_value_wins(self):
        other = self.temp_path("other")
        vault.init_vault(other, project_name="Other")
        self.root_note("decision", "Root A choice")
        vault.write_note(other, "decision", "Root B choice", "body")

        out = json.loads(self._run("--root", str(other), "get", "ADR-0001",
                                   "--root", str(self.root), "--json"))
        self.assertEqual(out["meta"]["title"], "Root A choice")

        out = json.loads(self._run("--root", str(self.root), "--json", "get", "ADR-0001"))
        self.assertEqual(out["meta"]["title"], "Root A choice")

    def test_home_before_subcommand_reaches_link_central(self):
        central = self.temp_path("central")
        self._run("--home", str(self.home), "--json", "link-central", str(central),
                  "--root", str(self.root))
        registry = json.loads((self.home / ".auto-orchestrator" / "vaults.json").read_text())
        self.assertEqual(len(registry["vaults"]), 1)

    def test_json_output_is_valid_for_every_subcommand(self):
        def js(*argv, stdin=None):
            text = self._run_stdin(stdin, *argv) if stdin is not None else self._run(*argv)
            return json.loads(text)

        root = str(self.root)
        fresh = str(self.temp_path("json-init"))
        self.assertIn("vault", js("init", "--root", fresh, "--json"))
        self.assertIn("path", js("new-decision", "--root", root, "--json", "--title", "Pick db",
                                 "--body", "uses sqlite"))
        self.assertIn("path", js("new-task", "--root", root, "--json", "--title", "Wire cli",
                                 "--body", "do it"))
        self.assertEqual(js("get", "ADR-0001", "--root", root, "--json")["meta"]["id"], "ADR-0001")
        self.assertTrue(js("list", "--root", root, "--json"))
        self.assertTrue(js("search", "sqlite", "--root", root, "--json"))
        first = js("inbox-add", "--root", root, "--json", "--agent", "codex", stdin="first")
        second = js("inbox-add", "--root", root, "--json", "--agent", "codex", stdin="second")
        self.assertTrue(js("inbox-list", "--root", root, "--json"))
        promoted = js("promote", Path(first["path"]).name, "--root", root, "--json",
                      "--kind", "decision", "--title", "Adopt X")
        self.assertTrue(Path(promoted["path"]).is_file())
        rejected = js("reject", Path(second["path"]).name, "--root", root, "--json",
                      "--reason", "duplicate")
        self.assertTrue(Path(rejected["path"]).is_file())
        self.assertIn("path", js("log", "did a thing", "--root", root, "--json", "--agent", "codex"))
        self.assertEqual(js("sync-ledger", "--root", root, "--json")["created"], 0)
        self.assertIn("indexed", js("rebuild-index", "--root", root, "--json"))
        self.assertIn("path", js("memory", "--root", root, "--json"))
        central = str(self.temp_path("central-json"))
        link = js("link-central", central, "--root", root, "--home", str(self.home), "--json")
        # Windows without symlink rights falls back to a directory junction (documented).
        self.assertIn(link["method"], ("symlink", "junction") if os.name == "nt" else ("symlink",))
        self.assertIn("path", js("update", "ADR-0001", "--root", root, "--json", "--status",
                                 "accepted"))
        self.assertIn("path", js("supersede", "ADR-0001", "--root", root, "--json",
                                 "--title", "Pick pg", "--body", "new"))

    def test_text_output_is_human_readable_for_write_commands(self):
        root = str(self.root)
        created = self._run("new-decision", "--root", root, "--title", "Pick db", "--body", "x")
        self.assertTrue(created.startswith("created ADR-0001 -> "), created)
        self.assertTrue(created.rstrip().endswith("ADR-0001-pick-db.md"), created)
        self.assertNotIn("{'", created)

        updated = self._run("update", "ADR-0001", "--root", root, "--status", "accepted")
        self.assertTrue(updated.startswith("updated ADR-0001 -> "), updated)
        self.assertNotIn("{'", updated)

        self._run("inbox-add", "--root", root, "--agent", "codex", "--body", "finding")
        inbox_name = next((self.root / ".vault" / "inbox").glob("*.md")).name
        promoted = self._run("promote", inbox_name, "--root", root, "--kind", "decision",
                             "--title", "Adopt X")
        self.assertTrue(promoted.startswith(f"promoted {inbox_name} -> ADR-0002 ("), promoted)
        self.assertNotIn("{'", promoted)

    def test_text_list_is_one_line_per_item(self):
        self.root_note("decision", "Pick db")
        self.root_note("task", "Wire cli")
        lines = self._run("list", "--root", str(self.root)).splitlines()
        self.assertEqual(lines, ["ADR-0001  proposed  Pick db", "T-0001  todo  Wire cli"])

    def temp_path(self, name) -> Path:
        path = Path(self.temp.name).resolve() / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def root_note(self, kind, title):
        return vault.write_note(self.root, kind, title, "body")


class ObsidianRegisterTests(unittest.TestCase):
    PERSONAL_ID = "aaaaaaaaaaaaaaaa"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.cfg_dir = self.base / "config"
        self.cfg_dir.mkdir()
        self.cfg = self.cfg_dir / "obsidian.json"
        self.personal = self.base / "Personal"
        self.personal.mkdir()
        self.projects = self.base / "Proje Vault"
        self.projects.mkdir()
        self.original = self._write_registry({
            self.PERSONAL_ID: {"path": str(self.personal), "ts": 1, "open": True}})
        self.running = mock.patch.object(vault, "obsidian_running", return_value=False)
        self.running_mock = self.running.start()
        self.addCleanup(self.running.stop)

    def _write_registry(self, vaults) -> bytes:
        self.cfg.write_text(json.dumps({"vaults": vaults}, indent=2), encoding="utf-8")
        return self.cfg.read_bytes()

    def _reg(self, path, **kwargs):
        return vault.register_obsidian(path, config_dir=self.cfg_dir, **kwargs)

    def _backups(self) -> list[Path]:
        return sorted(self.cfg_dir.glob("obsidian.json.ao-backup-*"))

    def test_registers_keeps_other_entries_and_makes_backup(self):
        result = self._reg(self.projects)
        self.assertEqual(result["method"], "registered")
        self.assertRegex(result["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(result["uri"], f"obsidian://open?vault={result['id']}")
        data = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(data["vaults"][self.PERSONAL_ID],
                         {"path": str(self.personal), "ts": 1, "open": True})
        new = data["vaults"][result["id"]]
        self.assertEqual(new["path"], str(self.projects))
        self.assertIsInstance(new["ts"], int)
        self.assertNotIn("open", new)
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.original)
        self.assertEqual(result["backup"], str(backups[0]))

    def test_second_run_is_existing_and_writes_nothing_even_while_running(self):
        first = self._reg(self.projects)
        written = self.cfg.read_bytes()
        self.running_mock.return_value = True
        again = self._reg(self.projects)
        self.assertEqual(again["method"], "existing")
        self.assertEqual(again["id"], first["id"])
        self.assertIsNone(again["backup"])
        self.assertEqual(self.cfg.read_bytes(), written)
        self.assertEqual(len(self._backups()), 1)

    def test_nested_inside_and_parent_of_registered_vault_refused(self):
        self._reg(self.projects)
        written = self.cfg.read_bytes()
        inside = self.projects / "sub"
        inside.mkdir()
        with self.assertRaisesRegex(vault.VaultError, "overlaps"):
            self._reg(inside)
        with self.assertRaisesRegex(vault.VaultError, "overlaps"):
            self._reg(self.base)
        self.assertEqual(self.cfg.read_bytes(), written)

    def test_sibling_with_same_name_prefix_is_allowed(self):
        sibling = self.base / "Personal Two"
        sibling.mkdir()
        self.assertEqual(self._reg(sibling)["method"], "registered")
        lookalike = self.base / "PersonalX"
        lookalike.mkdir()
        self.assertEqual(self._reg(lookalike)["method"], "registered")

    def test_running_obsidian_refused_without_write(self):
        self.running_mock.return_value = True
        with self.assertRaisesRegex(vault.VaultError, "Quit Obsidian"):
            self._reg(self.projects)
        self.assertEqual(self.cfg.read_bytes(), self.original)
        self.assertEqual(self._backups(), [])

    def test_dry_run_writes_nothing_and_skips_running_check(self):
        result = self._reg(self.projects, dry_run=True)
        self.assertEqual(result["method"], "would-register")
        self.assertIsNone(result["id"])
        self.assertEqual(result["vaults"], [str(self.personal)])
        self.assertEqual(self.cfg.read_bytes(), self.original)
        self.assertEqual(self._backups(), [])
        self.running_mock.assert_not_called()

    def test_invalid_json_and_unexpected_shape_refused_without_change(self):
        self.cfg.write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(vault.VaultError, "nothing changed"):
            self._reg(self.projects)
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), "{not json")
        self.cfg.write_text('{"vaults": []}', encoding="utf-8")
        with self.assertRaisesRegex(vault.VaultError, "unexpected shape"):
            self._reg(self.projects)
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), '{"vaults": []}')

    def test_missing_obsidian_json_starts_from_empty_registry(self):
        self.cfg.unlink()
        result = self._reg(self.projects)
        self.assertIsNone(result["backup"])
        data = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(list(data["vaults"]), [result["id"]])

    def test_missing_config_folder_says_start_obsidian_once(self):
        with self.assertRaisesRegex(vault.VaultError, "Start Obsidian once"):
            vault.register_obsidian(self.projects, config_dir=self.base / "nope")

    def test_path_with_spaces_and_turkish_characters(self):
        folder = self.base / "Projeler Ğüşiöç Ş ı İ"
        folder.mkdir()
        result = self._reg(folder)
        self.assertEqual(result["method"], "registered")
        self.assertEqual(result["path"], os.path.abspath(folder))
        data = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(data["vaults"][result["id"]]["path"], str(folder))

    def test_default_config_lookup_prefers_xdg_on_linux(self):
        xdg = self.base / "xdg"
        (xdg / "obsidian").mkdir(parents=True)
        with mock.patch.object(vault.sys, "platform", "linux"), \
                mock.patch.object(vault, "_is_windows", return_value=False), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            dirs = vault._obsidian_config_dirs(None)
        self.assertEqual(dirs[0], xdg / "obsidian")
        flatpak = os.path.join(".var", "app", "md.obsidian.Obsidian", "config", "obsidian")
        self.assertTrue(str(dirs[-1]).endswith(flatpak))

    def test_running_check_maps_pgrep_exit_codes(self):
        self.running.stop()  # test the real check, not the setUp patch
        done = lambda rc: subprocess.CompletedProcess(["pgrep"], rc, "", "")
        with mock.patch.object(vault.sys, "platform", "linux"), \
                mock.patch.object(vault, "_is_windows", return_value=False):
            with mock.patch.object(vault.subprocess, "run", return_value=done(0)) as run:
                self.assertTrue(vault.obsidian_running())
                self.assertEqual(run.call_args[0][0], ["pgrep", "-x", "obsidian"])
            with mock.patch.object(vault.subprocess, "run", return_value=done(1)):
                self.assertFalse(vault.obsidian_running())
            with mock.patch.object(vault.subprocess, "run", return_value=done(2)):
                with self.assertRaisesRegex(vault.VaultError, "cannot check"):
                    vault.obsidian_running()
            with mock.patch.object(vault.subprocess, "run", side_effect=OSError("no pgrep")):
                with self.assertRaisesRegex(vault.VaultError, "cannot check"):
                    vault.obsidian_running()

    def test_cli_dry_run_json_lists_registered_vaults(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = vault.main(["register-obsidian", str(self.projects), "--dry-run",
                               "--config-dir", str(self.cfg_dir), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["method"], "would-register")
        self.assertEqual(payload["vaults"], [str(self.personal)])
        self.assertEqual(self.cfg.read_bytes(), self.original)

    def test_cli_error_returns_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = vault.main(["register-obsidian", str(self.base / "missing"),
                               "--config-dir", str(self.cfg_dir)])
        self.assertEqual(code, 2)
        self.assertIn("vault error", err.getvalue())


if __name__ == "__main__":
    unittest.main()
