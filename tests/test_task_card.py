"""Offline tests for subagent task cards (temp vaults, fake model registry)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import model_registry as registry
from tools import task_card as tc
from tools import vault

REPO = Path(__file__).resolve().parents[1]
TURKISH = "çşğıİöü"


class FakeRegistry:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def resolve(self, platform, role, root=None):
        self.calls.append((platform, role))
        if self.error is not None:
            raise self.error
        return {"model": "gpt-6-luna", "effort": "max", "status": "verified"}


def add_decision(root, title, body, status="accepted"):
    path = vault.write_note(root, "decision", title, body, status=status)
    return re.match(r"ADR-\d{4,}", path.name).group(0)


class TaskCardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        vault.init_vault(self.root, project_name="Demo")

    def new_task(self, title="Login endpoint", goal="Implement login.", **kwargs):
        kwargs.setdefault("platform", "codex")
        kwargs.setdefault("registry", FakeRegistry())
        return tc.create_task(self.root, title, goal, **kwargs)

    def task_meta(self, task_id):
        return vault.get_note(self.root, task_id)["meta"]


class CardSizeTests(TaskCardTestCase):
    def test_card_fits_limit_with_20_decisions_200_files_and_5kb_goal(self):
        ids = [add_decision(self.root, f"Decision {i} about auth",
                            "## Decision\n\n" + "Use the auth flow. " * 20) for i in range(20)]
        result = self.new_task(
            title="Auth flow", goal="auth flow " + "x" * 5000,
            files=[f"src/module_{i}/file_{i}.py" for i in range(200)],
        )
        links = [f"[[{Path(vault.get_note(self.root, i)['path']).stem}]]" for i in ids]
        vault.update_note(self.root, result["task_id"], decisions=links)
        card = tc.build_card(self.root, result["task_id"])
        size = len(card.encode("utf-8"))
        self.assertLessEqual(size, tc.CARD_LIMIT)
        self.assertIn("more: search", card)
        self.assertRegex(card, r"… \d+ more\n")
        self.assertIn("## Memory protocol", card)

    def test_degradation_marks_are_observable_and_header_protocol_survive(self):
        files = [f"f/{i}.py" for i in range(200)]
        result = self.new_task(title="Big task", goal="g " * 3000, files=files)
        card = tc.build_card(self.root, result["task_id"])
        self.assertTrue(card.startswith(f"# {result['task_id']} Big task\n"))
        self.assertIn("## Memory protocol", card)
        self.assertIn(f"- More context: {tc.vault_command(self.root)} search", card)
        self.assertIn("inbox-add --agent <you> --platform codex", card)
        self.assertIn("- Never edit .vault/decisions or .vault/tasks directly.", card)
        self.assertRegex(card, r"- … \d+ more\n")
        self.assertIn("…", card.split("## Goal\n", 1)[1].split("\n", 1)[0])
        self.assertLessEqual(len(card.encode("utf-8")), tc.CARD_LIMIT)

    def test_oversized_constraints_raise(self):
        with self.assertRaises(tc.TaskCardError):
            self.new_task(constraints=["c" * 500] * 10)

    def test_turkish_characters_counted_in_utf8_bytes(self):
        goal = (TURKISH * 60)
        result = self.new_task(title="Çalışma İşlemi Ölçüm", goal=goal,
                               files=[f"dosya/ğüş_{i}.md" for i in range(60)])
        card = result["card"]
        self.assertEqual(result["bytes"], len(card.encode("utf-8")))
        self.assertLessEqual(result["bytes"], tc.CARD_LIMIT)
        self.assertGreater(len(card.encode("utf-8")), len(card))

    def test_short_card_is_not_degraded(self):
        result = self.new_task(goal="Add login.", files=["a.py"])
        self.assertNotIn("more", result["card"])
        self.assertIn("## Goal\nAdd login.\n", result["card"])


class DecisionSelectionTests(TaskCardTestCase):
    def test_only_accepted_decisions_preferred(self):
        add_decision(self.root, "Use JWT for auth", "## Decision\n\nUse JWT tokens.")
        add_decision(self.root, "JWT sessions", "## Decision\n\nKeep JWT sessions.",
                     status="proposed")
        result = self.new_task(title="JWT auth", goal="tokens")
        self.assertEqual([d["status"] for d in result["decisions"]], ["accepted"])
        self.assertNotIn("(proposed)", result["card"])
        self.assertIn("Use JWT tokens.", result["card"])

    def test_proposed_is_never_listed_as_relevant_even_without_an_accepted_match(self):
        add_decision(self.root, "Postgres storage", "## Decision\n\nUse Postgres.",
                     status="proposed")
        result = self.new_task(title="Storage layer", goal="postgres migration")
        self.assertEqual(result["decisions"], [])
        self.assertIn("## Relevant decisions (do not contradict)\n- none recorded\n", result["card"])
        self.assertNotIn("Postgres", result["card"])
        self.assertNotIn("(proposed)", result["card"])

    def test_accepted_decision_is_left_out_of_the_card_once_it_is_no_longer_accepted(self):
        adr = add_decision(self.root, "Use JWT for auth", "## Decision\n\nUse JWT tokens.")
        result = self.new_task(title="JWT auth", goal="tokens")
        self.assertIn("Use JWT tokens.", result["card"])
        vault.update_note(self.root, adr, status="superseded")  # accepted -> superseded, as supersede() does
        card = tc.build_card(self.root, result["task_id"])
        self.assertNotIn("Use JWT tokens.", card)
        self.assertNotIn(adr, card)
        self.assertIn("## Relevant decisions (do not contradict)\n- none recorded\n", card)
        self.assertIn(f"[[{adr.lower()}", self.task_meta(result["task_id"])["decisions"][0].lower())  # link kept

    def test_decision_wikilinks_stored_on_task(self):
        add_decision(self.root, "Use JWT for auth", "## Decision\n\nUse JWT.")
        result = self.new_task(title="JWT auth", goal="login")
        links = self.task_meta(result["task_id"])["decisions"]
        self.assertEqual(len(links), 1)
        self.assertRegex(links[0], r"^\[\[ADR-0001-.+\]\]$")

    def test_no_decisions_renders_none_recorded(self):
        result = self.new_task(title="Unrelated", goal="zebra")
        self.assertIn("- none recorded", result["card"])


class CreateTaskTests(TaskCardTestCase):
    def test_registry_error_propagates_and_writes_nothing(self):
        err = registry.ModelConfigError("codex.subagent is not configured; run model_setup")
        with self.assertRaises(registry.ModelConfigError):
            tc.create_task(self.root, "T", "goal", platform="codex",
                           registry=FakeRegistry(error=err))
        self.assertEqual(vault.list_notes(self.root, kind="task"), [])

    def test_resolve_model_false_leaves_model_unset(self):
        registry_stub = FakeRegistry()
        result = self.new_task(resolve_model=False, registry=registry_stub)
        meta = self.task_meta(result["task_id"])
        self.assertIsNone(meta["model"])
        self.assertIsNone(meta["effort"])
        self.assertEqual(registry_stub.calls, [])
        self.assertIn("model: - · effort: -", result["card"])

    def test_model_and_role_come_from_registry(self):
        registry_stub = FakeRegistry()
        result = self.new_task(platform="claude", role="subagent", registry=registry_stub)
        meta = self.task_meta(result["task_id"])
        self.assertEqual((meta["model"], meta["effort"]), ("gpt-6-luna", "max"))
        self.assertEqual(registry_stub.calls, [("claude", "subagent")])
        self.assertIn("platform: claude · role: subagent · model: gpt-6-luna · effort: max",
                      result["card"])

    def test_invalid_platform_and_role_rejected(self):
        with self.assertRaises(tc.TaskCardError):
            self.new_task(platform="vim")
        with self.assertRaises(tc.TaskCardError):
            self.new_task(role="boss")
        self.assertEqual(vault.list_notes(self.root, kind="task"), [])

    def test_empty_title_or_goal_rejected(self):
        with self.assertRaises(tc.TaskCardError):
            self.new_task(title="   ")
        with self.assertRaises(tc.TaskCardError):
            self.new_task(goal="")

    def test_result_shape_and_log_line(self):
        result = self.new_task(title="Shape", goal="check")
        self.assertEqual(result["task_id"], "T-0001")
        self.assertTrue(Path(result["path"]).is_file())
        self.assertEqual(result["bytes"], len(result["card"].encode("utf-8")))
        logs = list((self.root / ".vault" / "log").glob("*.md"))
        self.assertTrue(any("T-0001 created: Shape" in p.read_text(encoding="utf-8") for p in logs))


class LifecycleTests(TaskCardTestCase):
    def test_start_then_finish_done_with_summary(self):
        task_id = self.new_task()["task_id"]
        tc.start_task(self.root, task_id, session_id="sess-1")
        meta = self.task_meta(task_id)
        self.assertEqual((meta["status"], meta["session_id"]), ("doing", "sess-1"))
        tc.finish_task(self.root, task_id, status="done", summary="Login works.", e2e="passed")
        meta = self.task_meta(task_id)
        self.assertEqual(meta["status"], "done")
        body = vault.get_note(self.root, task_id)["body"]
        self.assertIn("## Notes\n\n**done:** Login works.", body)
        self.assertIn("## Goal", body)

    def test_finish_blocked_keeps_earlier_notes(self):
        task_id = self.new_task()["task_id"]
        tc.finish_task(self.root, task_id, status="blocked", summary="first")
        tc.finish_task(self.root, task_id, status="blocked", summary="second")
        body = vault.get_note(self.root, task_id)["body"]
        self.assertEqual(self.task_meta(task_id)["status"], "blocked")
        self.assertIn("first", body)
        self.assertIn("second", body)
        self.assertEqual(body.count("## Notes"), 1)

    def test_invalid_transitions_rejected(self):
        task_id = self.new_task()["task_id"]
        with self.assertRaises(tc.TaskCardError):
            tc.finish_task(self.root, task_id, status="doing")
        tc.finish_task(self.root, task_id, status="done", e2e="passed")
        with self.assertRaises(tc.TaskCardError):
            tc.start_task(self.root, task_id)

    def test_decision_id_is_not_a_task(self):
        decision = add_decision(self.root, "Use SQLite", "## Decision\n\nUse SQLite.")
        with self.assertRaises(tc.TaskCardError):
            tc.build_card(self.root, decision)
        with self.assertRaises(tc.TaskCardError):
            tc.start_task(self.root, decision)


class ReviewTests(TaskCardTestCase):
    def setUp(self):
        super().setUp()
        vault.inbox_add(self.root, "Use SQLite for the local index.",
                        proposed_kind="decision", agent="sub-1", platform="codex",
                        title="Use SQLite")
        vault.inbox_add(self.root, "Scratch remark about the dashboard.",
                        proposed_kind="note", agent="sub-2", platform="claude",
                        title="Scratch")

    def test_review_lists_compact_rows(self):
        rows = tc.review_inbox(self.root)
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(set(first), {"name", "proposed_kind", "title", "agent",
                                      "platform", "target", "preview"})
        self.assertEqual(first["title"], "Use SQLite")
        self.assertIn("Use SQLite for the local index.", first["preview"])
        self.assertLessEqual(len(first["preview"]), tc.PREVIEW_CHARS)

    def test_apply_promote_reject_and_per_item_errors(self):
        rows = tc.review_inbox(self.root)
        by_kind = {r["proposed_kind"]: r["name"] for r in rows}
        result = tc.apply_review(self.root, [
            {"name": by_kind["decision"], "action": "promote"},
            {"name": by_kind["note"], "action": "reject", "reason": "not durable"},
            {"name": "missing.md", "action": "promote"},
            {"name": by_kind["note"], "action": "reject"},
            {"name": by_kind["decision"], "action": "explode"},
        ])
        self.assertEqual(result["promoted"], 1)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(result["created"], ["ADR-0001"])
        self.assertEqual(len(result["errors"]), 3)
        self.assertEqual(tc.review_inbox(self.root), [])
        self.assertEqual(vault.get_note(self.root, "ADR-0001")["meta"]["title"], "Use SQLite")

    def test_memory_index_regenerated_after_promotion(self):
        memory = self.root / ".vault" / "MEMORY.md"
        memory.unlink()
        rows = tc.review_inbox(self.root)
        decision = next(r["name"] for r in rows if r["proposed_kind"] == "decision")
        tc.apply_review(self.root, [{"name": decision, "action": "promote"}])
        self.assertTrue(memory.is_file())
        text = memory.read_text(encoding="utf-8")
        self.assertIn("proposed decisions 1", text)
        self.assertIn("inbox pending 1", text)


class CliTests(TaskCardTestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tc.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_new_prints_card_and_json_form_works(self):
        code, out, _ = self.run_cli(["--root", str(self.root), "new", "--title", "CLI task",
                                     "--goal", "Goal text", "--platform", "claude",
                                     "--file", "a.py", "--no-model"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("# T-0001 CLI task\n"))
        self.assertIn("## Memory protocol", out)

        code, out, _ = self.run_cli(["--root", str(self.root), "new", "--title", "Second",
                                     "--goal", "Goal", "--platform", "codex", "--no-model",
                                     "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["task_id"], "T-0002")
        self.assertIn("# T-0002 Second", payload["card"])

    def test_json_flag_before_or_after_command(self):
        self.new_task(title="Card me")
        _, before, _ = self.run_cli(["--json", "--root", str(self.root), "card", "T-0001"])
        _, after, _ = self.run_cli(["card", "T-0001", "--root", str(self.root), "--json"])
        self.assertEqual(json.loads(before)["card"], json.loads(after)["card"])

    def test_start_finish_review_promote_reject_commands(self):
        self.new_task(title="Flow")
        vault.inbox_add(self.root, "Decision body.", proposed_kind="decision",
                        agent="sub", platform="codex", title="Adopt X")
        vault.inbox_add(self.root, "Noise.", proposed_kind="note", agent="sub",
                        platform="codex", title="Noise")
        self.assertEqual(self.run_cli(["--root", str(self.root), "start", "T-0001",
                                       "--session", "s9"])[0], 0)
        self.assertEqual(self.task_meta("T-0001")["status"], "doing")
        self.assertEqual(self.run_cli(["--root", str(self.root), "finish", "T-0001",
                                       "--status", "done", "--summary", "ok", "--e2e", "passed"])[0], 0)
        self.assertEqual(self.task_meta("T-0001")["status"], "done")
        _, review_out, _ = self.run_cli(["--root", str(self.root), "review"])
        self.assertIn("Adopt X", review_out)
        self.assertEqual(self.run_cli(["--root", str(self.root), "promote",
                                       self.inbox_name("Adopt X")])[0], 0)
        self.assertEqual(self.run_cli(["--root", str(self.root), "reject",
                                       self.inbox_name("Noise"), "--reason", "noise"])[0], 0)
        self.assertEqual(tc.review_inbox(self.root), [])

    def test_cli_error_returns_2_with_message(self):
        code, _, err = self.run_cli(["--root", str(self.root), "card", "T-9999"])
        self.assertEqual(code, 2)
        self.assertIn("task card error", err)

    def inbox_name(self, title):
        return next(r["name"] for r in tc.review_inbox(self.root) if r["title"] == title)

    def test_script_runs_as_file_from_repo_root(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(REPO / "tools" / "task_card.py"), "--root", str(self.root),
             "new", "--title", "Script", "--goal", "Run it", "--platform", "codex", "--no-model"],
            capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(REPO),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("# T-0001 Script", proc.stdout)
        self.assertIn(f"{tc.vault_command(self.root)} inbox-add", proc.stdout)


class FinishE2EGateTests(TaskCardTestCase):
    """finish_task refuses done for subagent tasks without a passed (or not required) E2E result."""

    def task_body(self, task_id):
        return vault.get_note(self.root, task_id)["body"]

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tc.main(argv)
        return code, out.getvalue(), err.getvalue()

    def log_text(self):
        return "\n".join(p.read_text(encoding="utf-8") for p in (self.root / ".vault" / "log").glob("*.md"))

    def assert_untouched(self, task_id, status, body, log):
        self.assertEqual(self.task_meta(task_id)["status"], status)
        self.assertEqual(self.task_body(task_id), body)
        self.assertEqual(self.log_text(), log)

    def test_subagent_done_without_evidence_is_refused_and_changes_nothing(self):
        task_id = self.new_task(e2e="run X, expect 108.00 TL")["task_id"]
        body, log = self.task_body(task_id), self.log_text()
        with self.assertRaisesRegex(tc.TaskCardError, "E2E not reported"):
            tc.finish_task(self.root, task_id, status="done", summary="fine")
        self.assert_untouched(task_id, "todo", body, log)

    def test_failed_report_is_refused_and_names_the_result(self):
        task_id = self.new_task(e2e="run X, expect 108.00 TL")["task_id"]
        body, log = self.task_body(task_id), self.log_text()
        with self.assertRaises(tc.TaskCardError) as ctx:
            tc.finish_task(self.root, task_id, status="done",
                           report="Done.\n\n**E2E: failed - got 107.00 TL**")
        self.assertIn("107.00 TL", str(ctx.exception))
        self.assertIn("--report-file", str(ctx.exception))
        self.assertIn("--status blocked", str(ctx.exception))
        self.assert_untouched(task_id, "todo", body, log)

    def test_passed_report_makes_done_and_records_the_line(self):
        task_id = self.new_task(e2e="run X, expect 108.00 TL")["task_id"]
        tc.finish_task(self.root, task_id, status="done", summary="Total checked.",
                       report="Done.\n\nE2E: passed")
        self.assertEqual(self.task_meta(task_id)["status"], "done")
        body = self.task_body(task_id)
        self.assertIn("**E2E:** passed", body)
        self.assertIn("**done:** Total checked.", body)
        self.assertIn("[E2E passed]", self.log_text())

    def test_bold_quoted_and_bullet_report_lines_count(self):
        for reply in ("> **E2E: passed**", "- `E2E: passed`", "**E2E:** PASSED"):
            with self.subTest(reply=reply):
                task_id = self.new_task(title=f"Markup {len(reply)}", e2e="run X")["task_id"]
                tc.finish_task(self.root, task_id, status="done", report=f"ok\n{reply}")
                self.assertEqual(self.task_meta(task_id)["status"], "done")

    def test_none_scenario_is_done_without_a_report(self):
        task_id = self.new_task(e2e="none: docs only")["task_id"]
        tc.finish_task(self.root, task_id, status="done")
        self.assertEqual(self.task_meta(task_id)["status"], "done")
        self.assertIn("**E2E:** not required - docs only", self.task_body(task_id))

    def test_none_scenario_with_a_failed_report_is_refused(self):
        task_id = self.new_task(e2e="none: docs only")["task_id"]
        with self.assertRaisesRegex(tc.TaskCardError, "E2E failed: crash"):
            tc.finish_task(self.root, task_id, status="done", report="E2E: failed - crash")
        self.assertEqual(self.task_meta(task_id)["status"], "todo")

    def test_subagent_without_scenario_needs_a_pass(self):
        task_id = self.new_task()["task_id"]  # the card shows the default scenario
        with self.assertRaises(tc.TaskCardError):
            tc.finish_task(self.root, task_id, status="done")
        with self.assertRaises(tc.TaskCardError):
            tc.finish_task(self.root, task_id, status="done", report="no line here")
        tc.finish_task(self.root, task_id, status="done", e2e="passed")
        self.assertEqual(self.task_meta(task_id)["status"], "done")

    def test_e2e_text_forms_and_prefix(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        tc.finish_task(self.root, task_id, status="blocked", e2e="E2E: failed - login 500")
        self.assertIn("**E2E:** failed - login 500", self.task_body(task_id))
        for bad in ("maybe", "passedish", "failed", "not run -", "", "   "):
            with self.subTest(e2e=bad):
                with self.assertRaises(tc.TaskCardError):
                    tc.finish_task(self.root, task_id, status="blocked", e2e=bad)

    def test_report_and_e2e_together_are_refused(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        with self.assertRaisesRegex(tc.TaskCardError, "not both"):
            tc.finish_task(self.root, task_id, status="done", e2e="passed", report="E2E: passed")
        self.assertEqual(self.task_meta(task_id)["status"], "todo")

    def test_blocked_is_always_allowed_and_records_the_verdict(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        tc.finish_task(self.root, task_id, status="blocked", summary="no key")
        self.assertEqual(self.task_meta(task_id)["status"], "blocked")
        self.assertNotIn("**E2E:**", self.task_body(task_id))
        tc.finish_task(self.root, task_id, status="blocked", e2e="not run - no key")
        self.assertIn("**E2E:** not run - no key", self.task_body(task_id))

    def test_second_finish_replaces_the_e2e_line(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        tc.finish_task(self.root, task_id, status="blocked", summary="first", e2e="failed - a")
        tc.finish_task(self.root, task_id, status="blocked", e2e="not run - b")
        body = self.task_body(task_id)
        self.assertEqual(body.count("**E2E:**"), 1)
        self.assertIn("**E2E:** not run - b", body)
        self.assertIn("**blocked:** first", body)
        tc.finish_task(self.root, task_id, status="done", e2e="passed")
        self.assertEqual(self.task_body(task_id).count("**E2E:**"), 1)
        self.assertIn("**E2E:** passed", self.task_body(task_id))

    def test_orchestrator_done_needs_no_report_but_a_failed_one_is_refused(self):
        task_id = self.new_task(title="Plan", role="orchestrator")["task_id"]
        with self.assertRaises(tc.TaskCardError):
            tc.finish_task(self.root, task_id, status="done", report="E2E: failed - plan broke")
        tc.finish_task(self.root, task_id, status="done", summary="planned")
        self.assertEqual(self.task_meta(task_id)["status"], "done")

    def test_cli_finish_reads_report_file_and_refuses_a_failure(self):
        task_id = self.new_task(e2e="run X, expect 108.00 TL")["task_id"]
        ok = self.root / "reply-ok.md"
        ok.write_text("Done.\n\nE2E: passed\n", encoding="utf-8")
        bad = self.root / "reply-bad.md"
        bad.write_text("Done.\n\n**E2E: failed - got 107.00 TL**\n", encoding="utf-8")
        code, _, err = self.run_cli(["--root", str(self.root), "finish", task_id, "--status", "done",
                                    "--report-file", str(bad)])
        self.assertEqual(code, 2)
        self.assertIn("task card error", err)
        self.assertIn("107.00 TL", err)
        self.assertEqual(self.task_meta(task_id)["status"], "todo")
        code, _, err = self.run_cli(["--root", str(self.root), "finish", task_id, "--status", "done",
                                    "--report-file", str(ok)])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.task_meta(task_id)["status"], "done")

    def test_cli_report_file_dash_reads_stdin_and_e2e_flag_works(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        with mock.patch.object(sys, "stdin", io.StringIO("Result.\nE2E: passed\n")):
            code, _, err = self.run_cli(["--root", str(self.root), "finish", task_id,
                                        "--report-file", "-"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.task_meta(task_id)["status"], "done")
        other = self.new_task(title="Other", e2e="run Y")["task_id"]
        code, _, _ = self.run_cli(["--root", str(self.root), "finish", other, "--e2e", "not run - no key",
                                  "--status", "blocked"])
        self.assertEqual(code, 0)
        self.assertIn("**E2E:** not run - no key", self.task_body(other))
        code, _, err = self.run_cli(["--root", str(self.root), "finish", other, "--report-file",
                                    str(self.root / "missing.md")])
        self.assertEqual(code, 2)
        self.assertIn("cannot read --report-file", err)


class VaultDoneSideDoorTests(TaskCardTestCase):
    def test_vault_update_to_done_is_refused_for_a_subagent_task(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        for argv in (["update", task_id, "--status", "done"],
                     ["update", task_id, "--set", "status=done"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = vault.main(argv + ["--root", str(self.root)])
                self.assertEqual(code, 2)
                self.assertIn("task_card.py finish", err.getvalue())
                self.assertEqual(self.task_meta(task_id)["status"], "todo")

    def test_other_statuses_and_other_roles_still_update(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        self.assertEqual(vault.main(["update", task_id, "--status", "doing", "--root", str(self.root)]), 0)
        self.assertEqual(vault.main(["update", task_id, "--status", "blocked", "--root", str(self.root)]), 0)
        orch = self.new_task(title="Plan", role="orchestrator")["task_id"]
        self.assertEqual(vault.main(["update", orch, "--status", "done", "--root", str(self.root)]), 0)
        self.assertEqual(self.task_meta(orch)["status"], "done")

    def test_python_update_note_stays_free(self):
        task_id = self.new_task(e2e="run X")["task_id"]
        vault.update_note(self.root, task_id, status="done")
        self.assertEqual(self.task_meta(task_id)["status"], "done")


if __name__ == "__main__":
    unittest.main()
