"""Offline tests for task card docs, tests, E2E and worker rules (temp vaults, fake registry)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import task_card as tc
from tools import vault


class FakeRegistry:
    def resolve(self, platform, role, root=None):
        return {"model": "gpt-6-luna", "effort": "max", "status": "verified"}


def add_decision(root, title, body):
    path = vault.write_note(root, "decision", title, body, status="accepted")
    return re.match(r"ADR-\d{4,}", path.name).group(0)


class WorkerCardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        self.root = self.base / "project"  # outside-the-project files go next to it, in base
        self.root.mkdir()
        vault.init_vault(self.root, project_name="Demo")

    def write_doc(self, rel: str, text: str = "# doc\n") -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return rel

    def new_task(self, title="Login endpoint", goal="Implement login.", **kwargs):
        kwargs.setdefault("platform", "codex")
        kwargs.setdefault("registry", FakeRegistry())
        return tc.create_task(self.root, title, goal, **kwargs)

    def task_count(self) -> int:
        return len(vault.list_notes(self.root, kind="task"))


class DocReferenceTests(WorkerCardTestCase):
    def test_relative_md_path_is_stored_posix_and_shown(self):
        self.write_doc("docs/adr/notes.md")
        result = self.new_task(docs=["./docs//adr/notes.md", "docs/adr/notes.md"])
        self.assertEqual(result["card"].count("docs/adr/notes.md"), 1)  # de-duplicated
        note = vault.get_note(self.root, result["task_id"])
        self.assertIn("## Docs\n\n- docs/adr/notes.md", note["body"])
        self.assertIn("## Read first\n- docs/adr/notes.md\n", result["card"])

    def test_backslashes_are_separators_only_on_windows(self):
        self.write_doc("docs/notes.md")
        self.assertEqual(tc._doc_ref(self.root, "docs\\notes.md", windows=True), "docs/notes.md")
        if os.name == "nt":
            self.skipTest("the OS itself treats a backslash as a separator, so no POSIX-named file exists")
        with self.assertRaises(tc.TaskCardError) as ctx:
            tc._doc_ref(self.root, "docs\\notes.md", windows=False)  # a POSIX file name, not found
        self.assertIn("not found", str(ctx.exception))

    def test_absolute_paths_are_rejected(self):
        for raw in ("/etc/hosts.md", "C:/Users/x.md", "C:\\Users\\x.md", "\\\\server\\share.md"):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(tc.TaskCardError, "project-relative"):
                    self.new_task(docs=[raw])

    def test_parent_directory_escape_is_rejected(self):
        self.write_doc("secret.md")
        for raw in ("../secret.md", "docs/../../secret.md", "docs/../secret.md"):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(tc.TaskCardError, "escapes the project root"):
                    self.new_task(docs=[raw])
        self.assertEqual(self.task_count(), 0)

    def test_symlink_resolving_outside_the_root_is_rejected(self):
        outside = self.base / "outside-doc.md"
        outside.write_text("secret\n", encoding="utf-8")
        link = self.root / "docs" / "link.md"
        link.parent.mkdir()
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        with self.assertRaisesRegex(tc.TaskCardError, "outside the project root"):
            self.new_task(docs=["docs/link.md"])
        self.assertEqual(self.task_count(), 0)

    def test_missing_doc_is_rejected_before_anything_is_written(self):
        with self.assertRaisesRegex(tc.TaskCardError, "doc not found: docs/missing.md"):
            self.new_task(docs=["docs/missing.md"])
        self.assertEqual(self.task_count(), 0)
        self.assertEqual(list((self.root / ".vault" / "tasks").glob("*.md")), [])

    def test_non_md_file_is_rejected(self):
        self.write_doc("docs/readme.txt")
        with self.assertRaisesRegex(tc.TaskCardError, "must be a .md file"):
            self.new_task(docs=["docs/readme.txt"])

    def test_a_directory_is_not_a_doc(self):
        (self.root / "docs.md").mkdir()
        with self.assertRaisesRegex(tc.TaskCardError, "doc not found"):
            self.new_task(docs=["docs.md"])

    def test_vault_path_is_refused_in_favour_of_the_id(self):
        with self.assertRaisesRegex(tc.TaskCardError, "referenced by id"):
            self.new_task(docs=[".vault/decisions/ADR-0001-x.md"])

    def test_vault_id_must_exist_and_is_shown_as_a_command(self):
        with self.assertRaisesRegex(tc.TaskCardError, "ADR-0042 is not a note in the vault"):
            self.new_task(docs=["ADR-0042"])
        adr = add_decision(self.root, "Use JWT for auth", "## Decision\n\nUse JWT tokens.")
        result = self.new_task(docs=[adr])
        self.assertIn(f"## Read first\n- {tc.vault_command(self.root)} get {adr}\n", result["card"])
        self.assertIn(f"## Docs\n\n- {adr}", vault.get_note(self.root, result["task_id"])["body"])

    def test_mixed_docs_keep_order(self):
        self.write_doc("a.md")
        adr = add_decision(self.root, "Use SQLite", "## Decision\n\nUse SQLite.")
        result = self.new_task(docs=["a.md", adr])
        lines = result["card"].split("## Read first\n", 1)[1].split("\n## ", 1)[0].splitlines()
        self.assertEqual(lines, ["- a.md", f"- {tc.vault_command(self.root)} get {adr}"])


class DecisionStatusTests(WorkerCardTestCase):
    """A decision is a source of truth for a Worker only when it is accepted."""

    def add_decision_with_status(self, title, status):
        path = vault.write_note(self.root, "decision", title, f"## Decision\n\n{title}.", status=status)
        return re.match(r"ADR-\d{4,}", path.name).group(0)

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tc.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_proposed_decision_is_refused_and_no_task_file_is_written(self):
        adr = self.add_decision_with_status("Export format", "proposed")
        with self.assertRaises(tc.TaskCardError) as ctx:
            self.new_task(docs=[adr])
        self.assertEqual(
            str(ctx.exception),
            f"decision {adr} is still open (status proposed): ask the user, then accept it before delegating")
        self.assertEqual(self.task_count(), 0)
        self.assertEqual(list((self.root / ".vault" / "tasks").glob("T-*.md")), [])

    def test_accepted_decision_is_allowed_after_update_note(self):
        adr = self.add_decision_with_status("Export format", "proposed")
        with self.assertRaisesRegex(tc.TaskCardError, "is still open"):
            self.new_task(docs=[adr])
        vault.update_note(self.root, adr, status="accepted")
        result = self.new_task(docs=[adr])
        self.assertEqual(self.task_count(), 1)
        self.assertIn(f"## Docs\n\n- {adr}", vault.get_note(self.root, result["task_id"])["body"])
        self.assertIn(f"get {adr}", result["card"])

    def test_rejected_deprecated_and_superseded_decisions_are_refused_with_the_status(self):
        for status in ("rejected", "deprecated", "superseded"):
            with self.subTest(status=status):
                adr = self.add_decision_with_status(f"Old {status}", status)
                with self.assertRaises(tc.TaskCardError) as ctx:
                    self.new_task(docs=[adr])
                self.assertEqual(
                    str(ctx.exception),
                    f"decision {adr} is {status}, not accepted: reference the decision that replaced it")
        self.assertEqual(self.task_count(), 0)

    def test_task_note_is_allowed_whatever_its_status(self):
        earlier = self.new_task(title="Earlier login work")["task_id"]
        for status in ("todo", "doing", "blocked", "done"):
            with self.subTest(status=status):
                vault.update_note(self.root, earlier, status=status)
                result = self.new_task(title=f"Follow-up {status}", docs=[earlier])
                self.assertIn(f"get {earlier}", result["card"])

    def test_doc_ref_checks_the_decision_status_directly(self):
        adr = self.add_decision_with_status("Use SQLite", "proposed")
        with self.assertRaisesRegex(tc.TaskCardError, "is still open"):
            tc._doc_ref(self.root, adr, windows=False)
        vault.update_note(self.root, adr, status="accepted")
        self.assertEqual(tc._doc_ref(self.root, adr, windows=False), adr)

    def test_cli_refuses_a_proposed_decision_with_exit_2(self):
        adr = self.add_decision_with_status("Export format", "proposed")
        code, _, err = self.run_cli(["--root", str(self.root), "new", "--title", "CLI", "--goal", "g",
                                     "--platform", "opencode", "--no-model", "--doc", adr,
                                     "--e2e", "none: check"])
        self.assertEqual(code, 2)
        self.assertIn("is still open (status proposed)", err)
        self.assertEqual(self.task_count(), 0)


class WorkerCardTests(WorkerCardTestCase):
    def test_round_trip_through_build_card_matches_the_created_card(self):
        self.write_doc("docs/notes.md")
        adr = add_decision(self.root, "Use JWT for auth", "## Decision\n\nUse JWT tokens.")
        result = self.new_task(docs=["docs/notes.md", adr], tests=["python3 -m unittest tests.test_login"],
                               e2e="Log in with a valid account and see the dashboard",
                               constraints=["keep the API stable"], acceptance=["login returns 200"],
                               files=["src/login.py"])
        self.assertEqual(tc.build_card(self.root, result["task_id"]), result["card"])
        note = vault.get_note(self.root, result["task_id"])
        self.assertIn("## Tests\n\n- python3 -m unittest tests.test_login", note["body"])
        self.assertIn("## E2E\n\nLog in with a valid account and see the dashboard", note["body"])

    def test_subagent_card_layout_and_worker_rules_last(self):
        self.write_doc("docs/notes.md")
        card = self.new_task(docs=["docs/notes.md"], tests=["unit: login"], e2e="Log in").get("card")
        order = [line for line in card.splitlines() if line.startswith("## ")]
        self.assertEqual(order, ["## Goal", "## Constraints", "## Read first", "## Tests", "## E2E test",
                                 "## Relevant decisions (do not contradict)", "## Files",
                                 "## Memory protocol", "## Worker rules"])
        self.assertTrue(card.endswith("\n"))
        last = card.rstrip("\n").splitlines()[-1]
        self.assertEqual(last, "- End your reply with one line, exactly one of: E2E: passed | "
                               "E2E: failed - <reason> | E2E: not run - <reason>")
        self.assertIn("- Do only this task. Do not start other agents or delegate further.", card)
        self.assertIn("- If blocked, stop and say why.", card)
        self.assertIn("A check you did not run is not passed.", card)

    def test_subagent_without_e2e_asks_for_the_default_scenario(self):
        card = self.new_task()["card"]
        self.assertIn("## E2E test\nExercise the changed behaviour end to end as a user would.", card)
        self.assertNotIn("## Read first", card)
        self.assertNotIn("## Tests", card)

    def test_none_reason_is_shown_and_no_e2e_run_is_asked(self):
        card = self.new_task(e2e="none: copy change only, no user-visible behaviour")["card"]
        self.assertIn("## E2E test\nNot required: copy change only, no user-visible behaviour. "
                      "Do not ask for an E2E run; end your reply with: "
                      "E2E: not run - copy change only, no user-visible behaviour", card)
        self.assertNotIn("Exercise the changed behaviour", card)

    def test_none_is_case_insensitive_and_needs_a_reason(self):
        card = self.new_task(e2e="NONE: docs only")["card"]
        self.assertIn("Not required: docs only.", card)
        for bad in ("none", "None:", "none:   ", "NONE :"):
            with self.subTest(e2e=bad):
                with self.assertRaisesRegex(tc.TaskCardError, "needs a reason"):
                    self.new_task(e2e=bad)
        self.assertEqual(self.task_count(), 1)  # the refused attempts wrote nothing

    def test_a_scenario_that_starts_with_none_is_not_the_no_e2e_form(self):
        card = self.new_task(e2e="none of the buttons work after a reload")["card"]
        self.assertIn("## E2E test\nnone of the buttons work after a reload", card)

    def test_e2e_is_one_line_and_empty_e2e_is_default(self):
        card = self.new_task(e2e="Open the page,\n  then submit.")["card"]
        self.assertIn("## E2E test\nOpen the page, then submit.", card)
        card = self.new_task(title="Blank", e2e="   ")["card"]
        self.assertIn("Exercise the changed behaviour", card)

    def test_orchestrator_card_has_no_worker_rules(self):
        result = self.new_task(role="orchestrator", e2e="Run the release plan", tests=["plan check"])
        card = result["card"]
        self.assertNotIn("## Worker rules", card)
        self.assertNotIn("E2E: passed", card)
        self.assertIn("## E2E test\nRun the release plan", card)
        self.assertIn("## Tests\n- plan check", card)
        orch_no_e2e = self.new_task(title="Plan two", role="orchestrator")["card"]
        self.assertNotIn("## E2E test", orch_no_e2e)

    def test_docs_tests_and_e2e_survive_degradation_of_big_tasks(self):
        files = [f"f/{i}.py" for i in range(200)]
        for i in range(20):
            add_decision(self.root, f"Decision {i} about auth", "## Decision\n\n" + "Use auth. " * 20)
        self.write_doc("docs/one.md")
        self.write_doc("docs/two.md")
        result = self.new_task(title="Big", goal="g " * 3000, files=files,
                               docs=["docs/one.md", "docs/two.md"],
                               tests=["test alpha", "test beta"], e2e="Scenario ZETA end to end")
        card = result["card"]
        self.assertLessEqual(len(card.encode("utf-8")), tc.CARD_LIMIT)
        self.assertRegex(card, r"- … \d+ more\n")  # files were degraded
        self.assertIn("## Read first\n- docs/one.md\n- docs/two.md\n", card)
        self.assertIn("## Tests\n- test alpha\n- test beta\n", card)
        self.assertIn("## E2E test\nScenario ZETA end to end\n", card)

    def test_required_sections_too_big_raise_and_write_nothing(self):
        names = []
        for i in range(20):
            names.append(self.write_doc(f"docs/{'n' * 90}-{i}.md"))
        with self.assertRaisesRegex(tc.TaskCardError, "exceeds 2048 bytes.*docs, tests or e2e"):
            self.new_task(docs=names)
        self.assertEqual(self.task_count(), 0)
        with self.assertRaisesRegex(tc.TaskCardError, "exceeds"):
            self.new_task(e2e="x" * 2000)
        self.assertEqual(self.task_count(), 0)

    def test_old_note_without_new_sections_still_renders(self):
        body = ("## Goal\n\nOld goal text.\n\n## Constraints\n\n_none_\n\n## Acceptance\n\n_none_\n\n"
                "## Files\n\n- a.py\n\n## Notes\n\n_none_")
        path = vault.write_note(self.root, "task", "Old task", body, platform="codex", role="subagent",
                                model="m", effort="low", decisions=[])
        task_id = re.match(r"T-\d{4,}", path.name).group(0)
        card = tc.build_card(self.root, task_id)
        self.assertIn("# T-0001 Old task", card)
        self.assertIn("## Goal\nOld goal text.", card)
        self.assertNotIn("## Read first", card)
        self.assertNotIn("## Tests", card)
        self.assertIn("## E2E test\nExercise the changed behaviour", card)
        self.assertTrue(card.rstrip().endswith("E2E: not run - <reason>"))

    def test_finishing_keeps_the_new_sections(self):
        result = self.new_task(docs=[], tests=["t1"], e2e="scenario")
        tc.finish_task(self.root, result["task_id"], status="done", summary="ok", e2e="passed")
        note = vault.get_note(self.root, result["task_id"])
        self.assertIn("## Tests\n\n- t1", note["body"])
        self.assertIn("## E2E\n\nscenario", note["body"])
        self.assertIn("## Notes\n\n**done:** ok", note["body"])
        self.assertEqual(tc.build_card(self.root, result["task_id"]), result["card"])


class CliFlagTests(WorkerCardTestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tc.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_new_accepts_repeatable_doc_test_and_e2e(self):
        self.write_doc("docs/a.md")
        code, out, err = self.run_cli(["--root", str(self.root), "new", "--title", "CLI", "--goal", "g",
                                       "--platform", "codex", "--role", "subagent", "--no-model",
                                       "--doc", "docs/a.md", "--doc", "docs/a.md",
                                       "--test", "unit one", "--test", "unit two",
                                       "--e2e", "Click the button", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertIn("## Read first\n- docs/a.md\n", payload["card"])
        self.assertIn("## Tests\n- unit one\n- unit two\n", payload["card"])
        self.assertIn("## E2E test\nClick the button", payload["card"])
        self.assertEqual(payload["card"].count("docs/a.md"), 1)

    def test_bad_doc_and_bare_none_exit_2(self):
        code, _, err = self.run_cli(["--root", str(self.root), "new", "--title", "CLI", "--goal", "g",
                                     "--platform", "codex", "--no-model", "--doc", "../x.md"])
        self.assertEqual(code, 2)
        self.assertIn("task card error: doc escapes the project root", err)
        code, _, err = self.run_cli(["--root", str(self.root), "new", "--title", "CLI", "--goal", "g",
                                     "--platform", "codex", "--no-model", "--e2e", "none"])
        self.assertEqual(code, 2)
        self.assertIn("needs a reason", err)
        self.assertEqual(self.task_count(), 0)



class VaultCommandTests(WorkerCardTestCase):
    def test_relative_form_when_the_project_has_tools_vault(self):
        (self.root / "tools").mkdir()
        (self.root / "tools" / "vault.py").write_text("", encoding="utf-8")
        self.assertEqual(tc.vault_command(self.root, windows=False), "python3 tools/vault.py")
        self.assertEqual(tc.vault_command(self.root, windows=True), "python tools/vault.py")

    def test_absolute_form_next_to_task_card_when_the_project_has_no_tools(self):
        self.assertEqual(tc.vault_command(self.root, windows=False),
                         f"python3 {shlex.quote(str(tc.VAULT_SCRIPT))}")
        self.assertEqual(tc.vault_command(self.root, windows=True), f"python {tc.VAULT_SCRIPT}")
        self.assertTrue(tc.VAULT_SCRIPT.is_file())

    def test_paths_with_spaces_are_quoted_for_each_shell(self):
        script = Path("/opt/my tools/vault.py")
        shown = str(script)  # the host spells it with its own separators (backslashes on Windows)
        with mock.patch.object(tc, "VAULT_SCRIPT", script):
            self.assertEqual(tc.vault_command(self.root, windows=False), f"python3 '{shown}'")
            self.assertEqual(tc.vault_command(self.root, windows=True), f'python "{shown}"')

    def test_default_interpreter_follows_the_host_os(self):
        expected = "python" if os.name == "nt" else "python3"
        self.assertTrue(tc.vault_command(self.root).startswith(expected + " "))

    def test_card_protocol_and_read_first_use_the_command(self):
        adr = add_decision(self.root, "Use JWT", "## Decision\n\nUse JWT.")
        card = self.new_task(docs=[adr])["card"]
        cmd = tc.vault_command(self.root)
        self.assertIn("- Run these from the project root (the agent's cwd).\n", card)
        self.assertIn(f'- More context: {cmd} search "<query>" --json\n', card)
        self.assertIn(f"- Record findings/decisions ONLY via: {cmd} inbox-add --agent <you> "
                      f'--platform codex --title "..." (body on stdin)\n', card)
        self.assertIn(f"- {cmd} get {adr}\n", card)

    def test_long_absolute_path_keeps_an_ordinary_card_whole(self):
        long_path = Path("/" + "/".join(["very-long-directory-name-" + "x" * 20] * 8) + "/tools/vault.py")
        with mock.patch.object(tc, "VAULT_SCRIPT", long_path):
            card = self.new_task(goal="Add login.", files=["src/login.py", "src/session.py"],
                                 constraints=["keep the cookie name"],
                                 acceptance=["login returns 200"])["card"]
        self.assertLessEqual(len(card.encode("utf-8")), tc.CARD_LIMIT)
        self.assertNotRegex(card, r"… \d+ more")
        self.assertIn("## Goal\nAdd login.\n", card)
        self.assertIn("- src/login.py\n- src/session.py\n", card)
        self.assertIn("- keep the cookie name\n", card)
        self.assertIn("- login returns 200\n", card)
        self.assertIn(str(long_path), card)

    def test_worker_rules_ask_for_assumptions_or_a_stop(self):
        card = self.new_task()["card"]
        self.assertIn("- If the docs are unclear or contradict the task, list each assumption in your "
                      "reply, one line starting Assumption:. If a wrong guess would be costly, stop and "
                      "report instead.", card)
        orchestrator = self.new_task(title="Plan", role="orchestrator")["card"]
        self.assertNotIn("Assumption:", orchestrator)


@unittest.skipUnless(os.name == "posix", "runs the card's command lines with /bin/sh")
class CardCommandRunTests(unittest.TestCase):
    """The exact command lines from a card, run through the shell in a project path with a space."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name).resolve() / "my project"
        self.project.mkdir()
        vault.init_vault(self.project, project_name="Demo")
        self.adr = add_decision(self.project, "Use JWT for auth", "## Decision\n\nUse JWT tokens.")
        (self.project / "docs").mkdir()
        (self.project / "docs" / "login.md").write_text("# login\n", encoding="utf-8")

    def make_card(self) -> str:
        return tc.create_task(self.project, "Login", "Log in.", platform="codex",
                              docs=[self.adr, "docs/login.md"],
                              e2e="Open the login page, sign in, expect the dashboard",
                              registry=FakeRegistry())["card"]

    def line_after(self, card: str, prefix: str) -> str:
        return next(line[len(prefix):] for line in card.splitlines() if line.startswith(prefix))

    def run_card_lines(self, card: str) -> None:
        get_line = next(line[2:] for line in card.splitlines()
                        if line.startswith("- ") and line.endswith(f" get {self.adr}"))
        got = self.shell(get_line)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("Use JWT tokens.", got.stdout)

        search = self.line_after(card, "- More context: ").replace('"<query>"', '"JWT"')
        found = self.shell(search)
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertIn(self.adr, found.stdout)

        inbox = self.line_after(card, "- Record findings/decisions ONLY via: ")
        inbox = inbox.split(" (body on stdin)")[0].replace("<you>", "tester").replace('"..."', '"Login note"')
        queued = self.shell(inbox, stdin="The login redirect needs a session check.")
        self.assertEqual(queued.returncode, 0, queued.stderr)
        self.assertEqual(len(vault.inbox_list(self.project)), 1)

    def shell(self, command: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run(command, shell=True, cwd=str(self.project), input=stdin,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_absolute_form_runs_from_a_spaced_project_without_tools(self):
        self.assertFalse((self.project / "tools").exists())
        card = self.make_card()
        self.assertIn(str(tc.VAULT_SCRIPT), card)
        self.run_card_lines(card)

    def test_relative_form_runs_when_the_project_has_tools_vault(self):
        (self.project / "tools").mkdir()
        shutil.copy(tc.VAULT_SCRIPT, self.project / "tools" / "vault.py")
        card = self.make_card()
        self.assertIn("python3 tools/vault.py search", card)
        self.run_card_lines(card)


if __name__ == "__main__":
    unittest.main()
