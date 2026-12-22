from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from tools import vault
from tools.project_memory import ProjectMemory
from tools.vault import VaultError


class LinkVaultTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "project"
        self.root.mkdir()
        vault.init_vault(self.root, project_name="Demo")
        self.vdir = vault.vault_dir(self.root)

    def _dec(self, title, status="accepted", **fields) -> str:
        path = vault.write_note(self.root, "decision", title, f"Body of {title}.",
                                status=status, **fields)
        return vault._id_from_name(path.name)

    def _meta(self, note_id) -> dict:
        return vault.get_note(self.root, note_id)["meta"]

    def _rewrite_meta(self, note_id, **changes) -> None:
        path = vault._require_note(self.vdir, note_id)
        note = vault._load(path)
        meta = dict(note["meta"])
        meta.update(changes)
        path.write_text(vault.render_note(meta, note["body"]), encoding="utf-8")

    def _cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vault.main([*argv, "--root", str(self.root)])
        return code, out.getvalue(), err.getvalue()

    def _tree(self) -> dict[str, bytes]:
        found = {}
        for dirpath, _, names in os.walk(self.vdir / "decisions"):
            for name in names:
                p = Path(dirpath) / name
                found[p.name] = p.read_bytes()
        return found


class LinkFieldTests(LinkVaultTestCase):
    def test_new_decision_gets_empty_link_lists_and_task_has_none(self):
        a = self._dec("Use SQLite")
        meta = self._meta(a)
        self.assertEqual(meta["depends_on"], [])
        self.assertEqual(meta["related"], [])
        path = vault.write_note(self.root, "task", "Do it", "Goal text")
        self.assertNotIn("depends_on", vault.get_note(self.root, vault._id_from_name(path.name))["meta"])

    def test_ids_are_stored_as_full_stem_wikilinks(self):
        self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=["ADR-0001"], related=["ADR-0001-use-sqlite"])
        meta = self._meta(b)
        self.assertEqual(meta["depends_on"], ["[[ADR-0001-use-sqlite]]"])
        self.assertEqual(meta["related"], [])  # same target in both: kept only in depends_on

    def test_frontmatter_round_trips_with_link_fields(self):
        self._dec("Use SQLite")
        self._dec("Schema v2", depends_on=["ADR-0001"])
        self._dec("Export format", depends_on=["ADR-0002"], related=["ADR-0001"])
        path = vault._require_note(self.vdir, "ADR-0003")
        text = path.read_text(encoding="utf-8")
        meta, body = vault.parse_note(text)
        self.assertEqual(meta["depends_on"], ["[[ADR-0002-schema-v2]]"])
        self.assertEqual(meta["related"], ["[[ADR-0001-use-sqlite]]"])
        self.assertEqual(vault.render_note(meta, body), text)
        keys = [line.split(":")[0] for line in text.splitlines()[1:]
                if line and not line.startswith(" ") and ":" in line]
        self.assertLess(keys.index("superseded_by"), keys.index("depends_on"))
        self.assertLess(keys.index("depends_on"), keys.index("related"))
        self.assertLess(keys.index("related"), keys.index("date"))

    def test_task_rejects_link_fields(self):
        self._dec("Use SQLite")
        with self.assertRaises(VaultError):
            vault.write_note(self.root, "task", "Do it", "Goal", depends_on=["ADR-0001"])

    def test_unknown_decision_and_task_targets_are_refused(self):
        self._dec("Use SQLite")
        vault.write_note(self.root, "task", "Do it", "Goal")
        with self.assertRaisesRegex(VaultError, "ADR-0009"):
            self._dec("Next", depends_on=["ADR-0009"])
        with self.assertRaisesRegex(VaultError, "must name a decision"):
            self._dec("Next", related=["T-0001"])

    def test_self_link_is_refused_on_update(self):
        a = self._dec("Use SQLite")
        with self.assertRaisesRegex(VaultError, "cannot link to itself"):
            vault.link_note(self.root, a, depends_on=[a])
        with self.assertRaisesRegex(VaultError, "cannot link to itself"):
            vault.link_note(self.root, a, related=[a])

    def test_duplicates_removed_and_order_kept(self):
        self._dec("Use SQLite")
        self._dec("Schema v2")
        self._dec("Export", depends_on=["ADR-0002", "ADR-0001", "ADR-0002"],
                  related=["ADR-0001", "ADR-0002"])
        meta = self._meta("ADR-0003")
        self.assertEqual(meta["depends_on"], ["[[ADR-0002-schema-v2]]", "[[ADR-0001-use-sqlite]]"])
        self.assertEqual(meta["related"], [])

    def test_refused_create_leaves_no_note_and_no_used_id(self):
        self._dec("Use SQLite")
        ids_before = sorted(os.listdir(self.vdir / ".ids"))
        files_before = sorted(os.listdir(self.vdir / "decisions"))
        with self.assertRaises(VaultError):
            self._dec("Broken", depends_on=["ADR-0042"])
        self.assertEqual(sorted(os.listdir(self.vdir / ".ids")), ids_before)
        self.assertEqual(sorted(os.listdir(self.vdir / "decisions")), files_before)
        self.assertEqual(self._dec("Next"), "ADR-0002")

    def test_set_depends_on_replaces_the_list(self):
        self._dec("Use SQLite")
        self._dec("Schema v2")
        self._dec("Export", depends_on=["ADR-0001"])
        code, _, err = self._cli("update", "ADR-0003", "--set", "depends_on=ADR-0002")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._meta("ADR-0003")["depends_on"], ["[[ADR-0002-schema-v2]]"])

    def test_old_note_without_link_fields_still_works(self):
        a = self._dec("Use SQLite", status="proposed")
        path = vault._require_note(self.vdir, a)
        note = vault._load(path)
        meta = {k: v for k, v in note["meta"].items() if k not in ("depends_on", "related")}
        path.write_text(vault.render_note(meta, note["body"]), encoding="utf-8")
        self.assertEqual(vault.get_note(self.root, a)["meta"].get("depends_on"), None)
        result = vault.affected(self.root, a)
        self.assertEqual(result["direct"], [])
        vault.update_note(self.root, a, title="Use SQLite v2")
        self.assertEqual(self._meta(a)["title"], "Use SQLite v2")
        self.assertEqual(vault.affected(self.root, a)["direct"], [])


class LinkCommandTests(LinkVaultTestCase):
    def test_link_works_on_accepted_decision_and_body_stays_immutable(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2")
        before = vault._require_note(self.vdir, a).read_text(encoding="utf-8")
        vault.link_note(self.root, a, related=[b])
        self.assertEqual(self._meta(a)["related"], [f"[[{vault._require_note(self.vdir, b).stem}]]"])
        after = vault._require_note(self.vdir, a).read_text(encoding="utf-8")
        self.assertEqual(vault.parse_note(after)[1], vault.parse_note(before)[1])
        with self.assertRaisesRegex(VaultError, "immutable"):
            vault.update_note(self.root, a, body="A different answer")

    def test_link_with_no_option_is_an_error(self):
        a = self._dec("Use SQLite")
        code, _, err = self._cli("link", a)
        self.assertEqual(code, 2)
        self.assertIn("needs", err)

    def test_remove_drops_a_link_and_unlinked_remove_is_refused(self):
        self._dec("Use SQLite")
        self._dec("Schema v2", depends_on=["ADR-0001"])
        vault.link_note(self.root, "ADR-0002", remove=["ADR-0001"])
        self.assertEqual(self._meta("ADR-0002")["depends_on"], [])
        with self.assertRaisesRegex(VaultError, "not linked"):
            vault.link_note(self.root, "ADR-0002", remove=["ADR-0001"])

    def test_cycle_is_refused_with_chain_and_file_unchanged(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=[a])
        self._dec("Export format", depends_on=[b])
        before = self._tree()
        with self.assertRaises(VaultError) as ctx:
            vault.link_note(self.root, a, depends_on=["ADR-0003"])
        self.assertIn("ADR-0001 -> ADR-0003 -> ADR-0002 -> ADR-0001", str(ctx.exception))
        self.assertEqual(self._tree(), before)

    def test_cycle_refused_from_cli_with_exit_2(self):
        self._dec("Use SQLite")
        self._dec("Schema v2", depends_on=["ADR-0001"])
        self._dec("Export format", depends_on=["ADR-0002"])
        before = self._tree()
        code, _, err = self._cli("link", "ADR-0001", "--depends-on", "ADR-0003")
        self.assertEqual(code, 2)
        self.assertIn("cycle", err)
        self.assertEqual(self._tree(), before)


class AffectedTests(LinkVaultTestCase):
    def test_indirect_chain_a_b_c(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=[a])
        c = self._dec("Export format", depends_on=[b])
        result = vault.affected(self.root, a)
        self.assertEqual([r["id"] for r in result["direct"]], [b])
        self.assertEqual([r["id"] for r in result["indirect"]], [c])
        self.assertEqual(result["related"], [])
        self.assertEqual(result["tasks"], [])
        self.assertEqual(set(result["direct"][0]), {"id", "title", "status", "path"})
        self.assertEqual(vault.affected(self.root, c)["direct"], [])

    def test_related_is_listed_in_either_direction(self):
        a = self._dec("Use SQLite")
        b = self._dec("Export format", related=[a])
        self.assertEqual([r["id"] for r in vault.affected(self.root, a)["related"]], [b])
        self.assertEqual([r["id"] for r in vault.affected(self.root, b)["related"]], [a])

    def test_superseded_dependent_is_hidden_but_traversal_goes_on(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v1", status="superseded", depends_on=[a])
        c = self._dec("Export format", depends_on=[b])
        result = vault.affected(self.root, a)
        self.assertEqual(result["direct"], [])
        self.assertEqual([r["id"] for r in result["indirect"]], [c])
        self.assertNotIn(b, [r["id"] for r in result["indirect"]])

    def test_tasks_through_the_chain_are_listed(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=[a])
        c = self._dec("Export format", depends_on=[b])
        task = vault.write_note(self.root, "task", "Ship export", "Goal", decisions=[c])
        task_id = vault._id_from_name(task.name)
        self.assertEqual([r["id"] for r in vault.affected(self.root, a)["tasks"]], [task_id])

    def test_hand_edited_cycle_does_not_hang(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=[a])
        self._rewrite_meta(a, depends_on=[f"[[{vault._require_note(self.vdir, b).stem}]]"])
        result = vault.affected(self.root, a)
        self.assertEqual([r["id"] for r in result["direct"]], [b])
        self.assertEqual(result["indirect"], [])
        result_b = vault.affected(self.root, b)
        self.assertEqual([r["id"] for r in result_b["direct"]], [a])
        self.assertEqual(result_b["indirect"], [])

    def test_match_is_by_id_so_a_renamed_title_still_matches(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=[a])
        path = vault._require_note(self.vdir, b)
        renamed = path.with_name(f"{b}-renamed-later.md")
        note = vault._load(path)
        meta = dict(note["meta"])
        meta["title"] = "Totally different title"
        renamed.write_text(vault.render_note(meta, note["body"]), encoding="utf-8")
        path.unlink()
        result = vault.affected(self.root, a)
        self.assertEqual([r["id"] for r in result["direct"]], [b])

    def test_affected_refuses_a_task(self):
        vault.write_note(self.root, "task", "Do it", "Goal")
        with self.assertRaises(VaultError):
            vault.affected(self.root, "T-0001")

    def test_affected_cli_prints_sections_with_none(self):
        a = self._dec("Use SQLite")
        self._dec("Schema v2", depends_on=[a])
        code, out, _ = self._cli("affected", a)
        self.assertEqual(code, 0)
        self.assertIn("Direct dependents (depends_on):\nADR-0002  accepted  Schema v2", out)
        self.assertIn("Indirect dependents:\n- none", out)
        code, out, _ = self._cli("--json", "affected", a)
        self.assertEqual(sorted(json.loads(out)), ["direct", "id", "indirect", "related", "tasks"])


class SupersedeAndMemoryTests(LinkVaultTestCase):
    def test_supersede_cli_prints_re_check_block(self):
        a = self._dec("Use SQLite")
        self._dec("Schema v2", depends_on=[a])
        self._dec("Export format", depends_on=["ADR-0002"], related=[a])
        code, out, err = self._cli("supersede", a, "--title", "Use DuckDB", "--body", "Use DuckDB.")
        self.assertEqual(code, 0, err)
        self.assertIn("Re-check, they depend on ADR-0001:", out)
        block = out.split("Re-check, they depend on ADR-0001:\n", 1)[1]
        self.assertIn("ADR-0002", block)
        self.assertIn("ADR-0003", block)

    def test_supersede_json_has_affected_and_no_block_without_dependents(self):
        a = self._dec("Use SQLite")
        code, out, _ = self._cli("--json", "supersede", a, "--title", "Use DuckDB", "--body", "x")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["affected"]["direct"], [])
        code, out, _ = self._cli("supersede", "ADR-0002", "--title", "Plain", "--body", "y")
        self.assertNotIn("Re-check", out)

    def test_supersede_does_not_rewrite_dependent_links(self):
        a = self._dec("Use SQLite")
        b = self._dec("Schema v2", depends_on=[a])
        vault.supersede(self.root, a, "Use DuckDB", "Use DuckDB.")
        self.assertEqual(self._meta(b)["depends_on"], [f"[[{vault._require_note(self.vdir, a).stem}]]"])

    def test_memory_line_names_depends_on_ids_for_accepted_only(self):
        a = self._dec("Use SQLite")
        self._dec("Schema v2", depends_on=[a])
        self._dec("Export format", status="proposed", depends_on=[a])
        text = vault.write_memory_index(self.root).read_text(encoding="utf-8")
        self.assertIn("- [[ADR-0002-schema-v2]] - Schema v2", text)
        line = [ln for ln in text.splitlines() if "ADR-0002-schema-v2" in ln][0]
        self.assertTrue(line.endswith(" [depends on ADR-0001]"), line)
        self.assertNotIn("ADR-0003-export-format] - Export", text)

    def test_memory_caps_hold_with_many_links(self):
        base = self._dec("Base")
        for i in range(120):
            self._dec(f"Decision number {i} with a fairly long title for the index", depends_on=[base])
        path = vault.write_memory_index(self.root)
        text = path.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), vault.MEMORY_MAX_LINES)
        self.assertLessEqual(len(text.encode("utf-8")), vault.MEMORY_MAX_BYTES)

    def test_ledger_sync_keeps_link_fields(self):
        with ProjectMemory(self.root) as memory:
            old = memory.add_decision(topic="Old", decision="old way")
            memory.add_decision(topic="New", decision="new way", supersedes=old["decision_id"])
        vault.sync_from_ledger(self.root)
        rows = {r["title"]: r for r in vault.list_notes(self.root, kind="decision")}
        old_id = vault._id_from_name(Path(rows["Old"]["path"]).name)
        new_id = vault._id_from_name(Path(rows["New"]["path"]).name)
        vault.link_note(self.root, new_id, depends_on=[old_id], related=[old_id])
        self.assertEqual(self._meta(new_id)["related"], [])
        with ProjectMemory(self.root) as memory:
            memory.add_decision(topic="Newer", decision="newest way",
                                supersedes=rows["New"]["ledger_id"])
        vault.sync_from_ledger(self.root)
        self.assertEqual(self._meta(new_id)["depends_on"], [f"[[{Path(rows['Old']['path']).stem}]]"])
        self.assertEqual(vault.sync_from_ledger(self.root)["updated"], 0)


class CliNewDecisionTests(LinkVaultTestCase):
    def test_new_decision_cli_writes_depends_on_and_drops_overlapping_related(self):
        self._dec("Use SQLite")
        code, _, err = self._cli("new-decision", "--title", "Schema v2", "--status", "accepted",
                                 "--body", "Schema.", "--depends-on", "ADR-0001",
                                 "--related", "ADR-0001")
        self.assertEqual(code, 0, err)
        meta = self._meta("ADR-0002")
        self.assertEqual(meta["depends_on"], ["[[ADR-0001-use-sqlite]]"])
        self.assertEqual(meta["related"], [])

    def test_new_task_has_no_link_options(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                vault.main(["new-task", "--title", "x", "--depends-on", "ADR-0001",
                            "--root", str(self.root)])


if __name__ == "__main__":
    unittest.main()
