from __future__ import annotations

import hashlib
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tools.dashboard import Store
from tools.event_model import (
    EventModelError,
    RunSequencer,
    SequenceConflict,
    normalize_events,
    normalize_run_event,
)
from tools.office_model import (
    DISPATCHING_DETAIL,
    delegated_item,
    NO_BINDING_DETAIL,
    ROLE_ROOMS,
    STALE_DETAIL,
    WORKING_DETAIL,
    build_inspector,
    build_office,
)
from tools.supervisor import Supervisor

PROJECT_ID = "p_" + "1" * 16
HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64


def agent(agent_id="a_000000000001", name="Ada", role="Engineer", platform="opencode",
          **extra):
    value = {
        "agent_definition_id": agent_id,
        "name": name,
        "role": role,
        "platform": platform,
        "model": None,
        "color": "#7dd3fc",
        "created_at": 0,
    }
    value.update(extra)
    return value


def project(*agents, project_id=PROJECT_ID):
    return {
        "project_id": project_id,
        "name": "Test Lab",
        "description": "",
        "root": "/tmp/test-project",
        "theme": "ai",
        "created_at": 0,
        "updated_at": 0,
        "agents": list(agents),
    }


def binding(agent_id="a_000000000001", run_id="run-1", native_hash=HASH_A,
            task_id=None, session_id=None):
    return {
        "agent_definition_id": agent_id,
        "native_hash": native_hash,
        "run_id": run_id,
        "session_id": session_id,
        "task_id": task_id,
        "bound_at": 0,
    }


def write_run(root: Path, run_id: str, events: list[dict]) -> Path:
    path = root / ".auto-orchestrator" / "runs" / f"{run_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return path


def write_policy(root: Path) -> str:
    policy = {
        "version": 1,
        "auto_verify": True,
        "required_checks": [{"id": "unit", "tool": "bash", "command": "python -m unittest"}],
    }
    raw = (json.dumps(policy, separators=(",", ":")) + "\n").encode()
    path = root / ".auto-orchestrator" / "verification.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def terminal_run(started: float, status: str, native_hash: str = HASH_A) -> list[dict]:
    return [
        {"event": "start", "platform": "opencode", "time": started},
        {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": native_hash,
         "time": started + 1},
        {"event": "agent-stop", "agent_id": "a1b2c3d4", "time": started + 5},
        {"event": "finish", "status": status, "verified": False, "time": started + 6},
    ]


class OfficeTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)


class OfficeStatusTests(OfficeTestCase):
    def test_no_binding_is_unknown_not_idle(self):
        office = build_office(project(agent()), Store(self.root).state())
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "unknown")
        self.assertEqual(entry["status_label"], "Unknown")
        self.assertEqual(entry["evidence"]["source"], "none")
        self.assertEqual(entry["evidence"]["confidence"], "unknown")
        self.assertEqual(entry["evidence"]["detail"], NO_BINDING_DETAIL)
        self.assertIsNone(entry["binding"])
        self.assertIsNone(entry["current"]["run_id"])
        self.assertEqual(office["summary"], {"agents": 1, "working": 0, "unknown": 1,
                                             "completed": 0, "unlinked": 0,
                                             "managed": 0, "delegated": 0})

    def test_failed_run_maps_to_failed(self):
        write_run(self.root, "failed-run",
                  terminal_run(time.time() - 300, "failed")[:-1]
                  + [{"event": "finish", "status": "failed", "verified": False,
                      "time": time.time() - 290}])
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="failed-run")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["status_label"], "Failed")
        self.assertEqual(entry["evidence"]["source"], "native-hook")
        self.assertTrue(entry["evidence"]["native_stop_observed"])

    def test_verified_completion_requires_gate_evidence(self):
        policy_hash = write_policy(self.root)
        started = time.time() - 400
        write_run(self.root, "verified-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
            {"event": "agent-stop", "agent_id": "a1b2c3d4", "time": started + 10},
            {"event": "check", "check_id": "unit", "exit_code": 0,
             "source": "native-tool", "policy_hash": policy_hash, "time": started + 12},
            {"event": "finish", "status": "success", "verified": False,
             "time": started + 14},
            {"event": "verified", "source": "quality-gate", "check_ids": ["unit"],
             "time": started + 15},
        ])
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="verified-run")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "completed")
        self.assertIn("quality-gate", entry["evidence"]["detail"])
        self.assertTrue(entry["evidence"]["native_stop_observed"])
        inspector = build_inspector(project(agent()), "a_000000000001", store.state(),
                                    bindings=[binding(run_id="verified-run")],
                                    detail_provider=store.detail)
        self.assertTrue(inspector["activity"]["run"]["verified"])
        self.assertEqual(inspector["evidence"]["verification"]["status"], "quality-gate")

    def test_unverified_completion_is_labelled_unverified(self):
        write_run(self.root, "plain-run", terminal_run(time.time() - 300, "success"))
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="plain-run")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "completed")
        self.assertIn("verification not attested", entry["evidence"]["detail"])
        self.assertFalse(entry["current"]["native_hash"] is None)

    def test_live_open_span_is_working_with_observed_confidence(self):
        started = time.time() - 10
        write_run(self.root, "live-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
        ])
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="live-run")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "working")
        self.assertEqual(entry["status_label"], "Working")
        self.assertEqual(entry["evidence"]["confidence"], "observed")
        self.assertEqual(entry["evidence"]["detail"], WORKING_DETAIL)
        self.assertTrue(entry["evidence"]["open_span"])
        self.assertFalse(entry["evidence"]["native_stop_observed"])

    def test_stale_open_span_is_unknown(self):
        started = time.time() - 1000
        write_run(self.root, "stale-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
        ])
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="stale-run")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "unknown")
        self.assertEqual(entry["evidence"]["detail"], STALE_DETAIL)
        self.assertTrue(entry["evidence"]["open_span"])

    def test_running_task_without_native_start_is_dispatching_inferred(self):
        supervisor = Supervisor(self.root)
        try:
            supervisor.init("supervisor-run", {
                "max_parallel": 1,
                "tasks": [{"id": "work", "role": "implementer",
                           "objective": "Implement the change", "read_scope": [],
                           "write_scope": []}],
            })
            supervisor.claim("supervisor-run")
        finally:
            supervisor.close()
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="supervisor-run",
                                                native_hash=HASH_B, task_id="work")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "dispatching")
        self.assertEqual(entry["status_label"], "Dispatching")
        self.assertEqual(entry["evidence"]["source"], "supervisor-sqlite")
        self.assertEqual(entry["evidence"]["confidence"], "inferred")
        self.assertEqual(entry["evidence"]["detail"], DISPATCHING_DETAIL)

    def test_completed_supervisor_task_uses_native_stop_evidence(self):
        supervisor = Supervisor(self.root)
        try:
            supervisor.init("done-run", {
                "max_parallel": 1,
                "native_supervision": True,
                "tasks": [{"id": "work", "role": "implementer",
                           "objective": "Implement the change", "read_scope": [],
                           "write_scope": []}],
            })
            lease = supervisor.claim("done-run")["claimed"][0]["lease"]
            supervisor.bind_native("done-run", "work", lease, "opencode",
                                   native_hash=HASH_C)
            supervisor.observe_hash("opencode", HASH_C, "start")
            supervisor.observe_hash("opencode", HASH_C, "stop")
            supervisor.change("done-run", "work", lease, "completed", result={
                "summary": "Done", "changed_files": [],
                "tests": [{"name": "unit", "status": "passed"}], "findings": [],
            })
        finally:
            supervisor.close()
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="done-run", native_hash=HASH_C,
                                                task_id="work")],
                              detail_provider=store.detail)
        entry = office["agents"][0]
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["evidence"]["source"], "supervisor-sqlite")
        self.assertTrue(entry["evidence"]["native_stop_observed"])
        self.assertIn("Task completed", entry["evidence"]["detail"])

    def test_roles_and_timing_never_create_reviewing_or_running_tests(self):
        started = time.time() - 20
        write_run(self.root, "role-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
            {"event": "check", "check_id": "tests", "exit_code": 0,
             "source": "native-tool", "time": started + 2},
        ])
        store = Store(self.root)
        office = build_office(
            project(agent(role="Reviewer"), agent("a_000000000002", "Test Bot", "tester")),
            store.state(),
            bindings=[binding(run_id="role-run")], detail_provider=store.detail)
        statuses = {entry["status"] for entry in office["agents"]}
        self.assertNotIn("reviewing", statuses)
        self.assertNotIn("running-tests", statuses)
        self.assertEqual([entry["status"] for entry in office["agents"]],
                         ["working", "unknown"])


class InspectorTests(OfficeTestCase):
    def test_inspector_has_no_fake_terminal_model_cost_or_diff(self):
        write_run(self.root, "run-1", terminal_run(time.time() - 300, "success"))
        store = Store(self.root)
        state = store.state()
        inspector = build_inspector(project(agent()), "a_000000000001", state,
                                    bindings=[binding(run_id="run-1")],
                                    detail_provider=store.detail)
        self.assertFalse(inspector["terminal"]["supported"])
        self.assertEqual(
            inspector["terminal"]["reason"],
            "No authenticated live terminal stream is attached. "
            "Observed lifecycle events only.")
        self.assertIsNone(inspector["identity"]["verified_model"])
        self.assertEqual(inspector["identity"]["model_note"],
                         "Model is not attested by run telemetry")
        self.assertFalse(inspector["files"]["diff_available"])
        self.assertIsNone(inspector["files"]["commit"])
        self.assertIsNone(inspector["files"]["merge_ready"])
        self.assertEqual(inspector["files"]["changed_files"], [])
        encoded = json.dumps(inspector).lower()
        self.assertNotIn("cost", encoded)
        self.assertNotIn("terminal_stream\"", encoded)
        self.assertFalse(inspector["evidence"]["native_stop_observed"] is None)

    def test_inspector_without_binding_is_explicitly_empty(self):
        inspector = build_inspector(project(agent()), "a_000000000001",
                                    Store(self.root).state())
        self.assertIsNone(inspector["binding"])
        self.assertIsNone(inspector["task"])
        self.assertEqual(inspector["activity"]["events"], [])
        self.assertEqual(inspector["activity"]["checks"], [])
        self.assertEqual(inspector["files"]["changed_files"], [])
        self.assertEqual(inspector["evidence"]["diagnostics"], [])
        with self.assertRaises(ValueError):
            build_inspector(project(agent()), "a_" + "f" * 12,
                            Store(self.root).state())

    def test_inspector_normalises_events_and_drops_unknown_fields(self):
        started = time.time() - 300
        write_run(self.root, "secret-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1, "prompt": "SECRET PROMPT", "code": "SECRET CODE",
             "cwd": "/private/secret"},
            {"event": "agent-stop", "agent_id": "a1b2c3d4", "time": started + 4,
             "args": {"command": "SECRET COMMAND"}},
            {"event": "finish", "status": "success", "verified": False,
             "time": started + 5},
        ])
        store = Store(self.root)
        inspector = build_inspector(project(agent()), "a_000000000001",
                                    store.state(),
                                    bindings=[binding(run_id="secret-run")],
                                    detail_provider=store.detail)
        encoded = json.dumps(inspector)
        self.assertNotIn("SECRET", encoded)
        self.assertTrue(inspector["activity"]["events"])
        expected = {"schema_version", "project_id", "run_id", "task_id",
                    "attempt_id", "agent_id", "session_id", "platform",
                    "event_type", "timestamp", "sequence_id", "evidence_source",
                    "confidence", "payload"}
        for event in inspector["activity"]["events"]:
            self.assertEqual(set(event), expected)
            if event["event_type"] in ("agent-start", "agent-stop"):
                self.assertEqual(event["payload"].get("agent_id"), "a1b2c3d4")
            self.assertNotIn("prompt", event["payload"])
            self.assertNotIn("code", event["payload"])
        self.assertEqual(inspector["activity"]["run"]["id"], "secret-run")

    def test_unlinked_sessions_exclude_bound_spans_only(self):
        started = time.time() - 60
        write_run(self.root, "multi-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
            {"event": "agent-start", "agent_id": "b2c3d4e5", "native_hash": HASH_B,
             "time": started + 2},
            {"event": "agent-stop", "agent_id": "a1b2c3d4", "time": started + 5},
            {"event": "agent-stop", "agent_id": "b2c3d4e5", "time": started + 6},
        ])
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="multi-run", native_hash=HASH_A)],
                              detail_provider=store.detail)
        self.assertEqual(len(office["unlinked_sessions"]), 1)
        unlinked = office["unlinked_sessions"][0]
        self.assertEqual(unlinked["agent_id"], "b2c3d4e5")
        self.assertEqual(unlinked["native_hash"], HASH_B)
        self.assertEqual(unlinked["status"], "unknown")
        self.assertFalse(unlinked["open"])
        self.assertEqual(office["summary"]["unlinked"], 1)


    def test_orphan_binding_does_not_hide_unlinked_evidence(self):
        started = time.time() - 60
        write_run(self.root, "orphan-run", [
            {"event": "start", "platform": "opencode", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
            {"event": "agent-stop", "agent_id": "a1b2c3d4", "time": started + 2},
        ])
        store = Store(self.root)
        orphan = {**binding(run_id="orphan-run", native_hash=HASH_A),
                  "agent_definition_id": "a_ffffffffffff"}
        office = build_office(project(agent()), store.state(), bindings=[orphan],
                              detail_provider=store.detail)
        self.assertEqual(len(office["unlinked_sessions"]), 1)
        self.assertEqual(office["agents"][0]["status"], "unknown")


class OfficeRoomTests(OfficeTestCase):
    def _state(self, tasks):
        supervisor = Supervisor(self.root)
        try:
            supervisor.init("rooms-run", {"max_parallel": 3, "tasks": tasks})
        finally:
            supervisor.close()
        return Store(self.root).state()

    @staticmethod
    def _task(task_id, role, **extra):
        return {"id": task_id, "role": role, "objective": f"Work {task_id}",
                "read_scope": [], "write_scope": [], **extra}

    @staticmethod
    def _binding(agent_id, task_id):
        digest = hashlib.sha256(agent_id.encode()).hexdigest()
        return binding(agent_id=agent_id, run_id="rooms-run",
                       native_hash=digest, task_id=task_id)

    def test_room_assignment_matrix(self):
        tasks = [
            self._task("explicit", "implementer", department="backend"),
            self._task("assigned", "implementer", assigned_room="meeting"),
            self._task("agent-default", "implementer"),
            self._task("agent-assigned", "implementer"),
            self._task("agent-over-role", "tester"),
            self._task("tester", "tester"),
            self._task("reviewer", "reviewer"),
            self._task("explorer", "explorer"),
            self._task("implementer", "implementer"),
            self._task("unknown-dept", "implementer", department="billing"),
        ]
        agents = [
            agent("a_000000000001", role="Frontend", default_room="frontend"),
            agent("a_000000000002", role="Frontend", default_room="frontend"),
            agent("a_000000000003", default_room="frontend"),
            agent("a_000000000004", assigned_room="meeting"),
            agent("a_000000000005", default_room="frontend"),
            agent("a_000000000006"),
            agent("a_000000000007"),
            agent("a_000000000008"),
            agent("a_000000000009"),
            agent("a_000000000010"),
        ]
        bindings = [
            self._binding(f"a_{index:012d}", task["id"])
            for index, task in enumerate(tasks, start=1)
        ]
        office = build_office(project(*agents), self._state(tasks),
                              bindings=bindings)
        by_id = {entry["agent_definition_id"]: entry for entry in office["agents"]}
        expected = {
            "a_000000000001": ("backend", "task.department", "backend"),
            "a_000000000002": ("meeting", "task.department", "meeting"),
            "a_000000000003": ("frontend", "agent.default_room", None),
            "a_000000000004": ("meeting", "agent.default_room", None),
            "a_000000000005": ("frontend", "agent.default_room", None),
            "a_000000000006": ("qa", "task.role", None),
            "a_000000000007": ("review", "task.role", None),
            "a_000000000008": ("research", "task.role", None),
            "a_000000000009": ("lobby", "unassigned", None),
            "a_000000000010": ("lobby", "unassigned", "billing"),
        }
        task_roles = {
            "a_000000000001": "implementer",
            "a_000000000006": "tester",
            "a_000000000007": "reviewer",
            "a_000000000008": "explorer",
        }
        for agent_id, (room, source, department) in expected.items():
            entry = by_id[agent_id]
            self.assertEqual(entry["room"], room, agent_id)
            self.assertEqual(entry["room_source"], source, agent_id)
            self.assertEqual(entry["current"]["department"], department, agent_id)
            if agent_id in task_roles:
                self.assertEqual(entry["current"]["task_role"], task_roles[agent_id])
                self.assertEqual(entry["current"]["task_state"], "pending")
            self.assertTrue(entry["spawnable"], agent_id)
            self.assertTrue(entry["session_key"].startswith(agent_id + ":rooms-run:"))

    def test_implementer_without_explicit_department_stays_in_lobby(self):
        tasks = [self._task("work", "implementer")]
        office = build_office(project(agent()), self._state(tasks),
                              bindings=[self._binding("a_000000000001", "work")])
        entry = office["agents"][0]
        self.assertEqual((entry["room"], entry["room_source"]),
                         ("lobby", "unassigned"))
        self.assertEqual(entry["current"]["task_role"], "implementer")
        self.assertEqual(entry["current"]["task_state"], "pending")

    def test_unbound_registry_agent_has_no_spawnable_session(self):
        office = build_office(project(agent(), agent(
            "a_000000000002", name="Linus", default_room="backend")),
            Store(self.root).state())
        first, second = office["agents"]
        self.assertEqual((first["room"], first["room_source"]), ("lobby", "unassigned"))
        self.assertIsNone(first["session_key"])
        self.assertFalse(first["spawnable"])
        self.assertEqual((second["room"], second["room_source"]),
                         ("backend", "agent.default_room"))
        self.assertIsNone(second["session_key"])
        self.assertFalse(second["spawnable"])

    def test_bound_session_key_is_stable_and_prefixed(self):
        office = build_office(project(agent()), Store(self.root).state(),
                              bindings=[binding(run_id="run-1", native_hash=HASH_A)])
        entry = office["agents"][0]
        self.assertEqual(entry["session_key"],
                         f"a_000000000001:run-1:{HASH_A[:12]}")
        self.assertTrue(entry["spawnable"])

    def test_unlinked_duplicate_events_share_one_session_key(self):
        spans = [
            {"id": "a1b2c3d4", "native_hash": HASH_A, "open": False,
             "duration": 4.0},
            {"id": "a1b2c3d4", "native_hash": HASH_A, "open": False,
             "duration": 4.0},
        ]
        state = {"runs": [{"id": "dup-run", "agent_count": 2, "live": False,
                           "status": "success", "last_event_at": 10}]}

        def detail_provider(run_id):
            return {"run": state["runs"][0], "agents": spans}

        office = build_office(project(agent()), state, bindings=[],
                              detail_provider=detail_provider)
        self.assertEqual(len(office["unlinked_sessions"]), 1)
        unlinked = office["unlinked_sessions"][0]
        self.assertEqual(unlinked["session_key"], "s:dup-run:a1b2c3d4")
        self.assertEqual((unlinked["room"], unlinked["room_source"]),
                         ("lobby", "unlinked"))
        self.assertTrue(unlinked["spawnable"])

    def test_inspector_exposes_additive_room_fields(self):
        tasks = [self._task("work", "tester", department="qa")]
        state = self._state(tasks)
        inspector = build_inspector(project(agent()), "a_000000000001", state,
                                    bindings=[self._binding("a_000000000001", "work")])
        self.assertEqual(inspector["agent"]["room"], "qa")
        self.assertEqual(inspector["agent"]["room_source"], "task.department")
        self.assertTrue(inspector["agent"]["spawnable"])
        self.assertEqual(inspector["agent"]["current"]["task_role"], "tester")
        self.assertEqual(inspector["agent"]["current"]["department"], "qa")


class OfficeTeamworkRoleTests(OfficeTestCase):
    def test_v73_verification_roles_map_to_review_or_qa(self):
        roles = ("critic", "challenger", "auditor", "success-auditor")
        for role in roles:
            with self.subTest(role=role):
                self.assertIn(ROLE_ROOMS[role], ("review", "qa"))

        tasks = [{
            "id": f"task-{index}", "role": role,
            "objective": f"Verify {role}", "read_scope": [], "write_scope": [],
        } for index, role in enumerate(roles)]
        supervisor = Supervisor(self.root)
        try:
            supervisor.init("teamwork-roles", {"max_parallel": 3, "tasks": tasks})
        finally:
            supervisor.close()
        agents = [agent(f"a_{index:012d}", name=role.title())
                  for index, role in enumerate(roles, start=1)]
        bindings = [binding(agent_id=f"a_{index:012d}", run_id="teamwork-roles",
                            native_hash=hashlib.sha256(role.encode()).hexdigest(),
                            task_id=f"task-{index - 1}")
                    for index, role in enumerate(roles, start=1)]
        office = build_office(project(*agents), Store(self.root).state(),
                              bindings=bindings)
        by_id = {entry["agent_definition_id"]: entry for entry in office["agents"]}
        for index, role in enumerate(roles, start=1):
            entry = by_id[f"a_{index:012d}"]
            self.assertEqual(entry["current"]["task_role"], role)
            self.assertEqual(entry["room_source"], "task.role")
            self.assertEqual(entry["room"], ROLE_ROOMS[role])


class EventModelTests(unittest.TestCase):
    def test_unknown_fields_are_stripped_from_safe_schema(self):
        event = {
            "event": "agent-start", "time": 12.5, "agent_id": "a1b2c3d4",
            "native_hash": HASH_A, "prompt": "SECRET", "code": "SECRET",
            "cwd": "/private", "args": {"command": "SECRET"},
        }
        normalized = normalize_run_event(PROJECT_ID, "run-1", event, 1)
        self.assertEqual(set(normalized), {
            "schema_version", "project_id", "run_id", "task_id", "attempt_id",
            "agent_id", "session_id", "platform", "event_type", "timestamp",
            "sequence_id", "evidence_source", "confidence", "payload",
        })
        self.assertEqual(normalized["payload"],
                         {"agent_id": "a1b2c3d4", "native_hash_short": HASH_A[:12]})
        self.assertNotIn("SECRET", json.dumps(normalized))
        self.assertEqual(normalized["platform"], "unknown")
        self.assertEqual(normalized["evidence_source"], "native-hook")
        self.assertEqual(normalized["confidence"], "observed")

    def test_unknown_event_kind_is_explicit_and_empty(self):
        normalized = normalize_run_event(
            PROJECT_ID, "run-1",
            {"event": "tool-call", "time": 1, "prompt": "SECRET"}, 3)
        self.assertEqual(normalized["event_type"], "unknown")
        self.assertEqual(normalized["payload"], {})
        self.assertEqual(normalized["evidence_source"], "unknown")
        self.assertEqual(normalized["confidence"], "unknown")
        self.assertEqual(normalized["sequence_id"], 3)

    def test_event_ordering_is_preserved(self):
        events = [
            {"event": "start", "platform": "opencode", "time": 1.0},
            {"event": "mutation", "time": 2.0},
            {"event": "finish", "status": "success", "time": 3.0},
        ]
        normalized = normalize_events(PROJECT_ID, "run-1", events)
        self.assertEqual([event["event_type"] for event in normalized],
                         ["start", "mutation", "finish"])
        self.assertEqual([event["sequence_id"] for event in normalized], [1, 2, 3])
        self.assertEqual([event["timestamp"] for event in normalized], [1.0, 2.0, 3.0])

    def test_duplicate_or_out_of_order_sequence_is_rejected(self):
        sequencer = RunSequencer()
        self.assertEqual(sequencer.next(PROJECT_ID, "run-1"), 1)
        self.assertEqual(sequencer.next(PROJECT_ID, "run-1"), 2)
        with self.assertRaises(SequenceConflict):
            sequencer.observe(PROJECT_ID, "run-1", 2)
        with self.assertRaises(SequenceConflict):
            sequencer.observe(PROJECT_ID, "run-1", 1)
        self.assertEqual(sequencer.observe(PROJECT_ID, "run-1", 3), 3)
        self.assertEqual(sequencer.next(PROJECT_ID, "run-2"), 1)

    def test_missing_identity_and_invalid_sequence_are_rejected(self):
        for project_id, run_id, sequence in (
                ("not-a-project", "run-1", 1),
                (PROJECT_ID, "../run", 1),
                (PROJECT_ID, "run-1", 0),
                (PROJECT_ID, "run-1", True)):
            with self.assertRaises(EventModelError):
                normalize_run_event(project_id, run_id,
                                    {"event": "start", "time": 1}, sequence)
        with self.assertRaises(EventModelError):
            normalize_run_event(PROJECT_ID, "run-1", {"event": "start"}, 1)
        with self.assertRaises(EventModelError):
            normalize_run_event(PROJECT_ID, "run-1", "not-an-object", 1)

    def test_evidence_source_is_not_overstated(self):
        manual = normalize_run_event(PROJECT_ID, "run-1", {
            "event": "verified", "source": "manual", "time": 1,
        }, 1)
        self.assertEqual(manual["evidence_source"], "run-log")
        check = normalize_run_event(PROJECT_ID, "run-1", {
            "event": "check", "check_id": "unit", "exit_code": 0, "time": 1,
        }, 2)
        self.assertEqual(check["evidence_source"], "run-log")
        native = normalize_run_event(PROJECT_ID, "run-1", {
            "event": "check", "check_id": "unit", "exit_code": 0,
            "source": "native-tool", "time": 1,
        }, 3)
        self.assertEqual(native["evidence_source"], "native-tool")

    def test_check_payload_whitelists_safe_values(self):
        normalized = normalize_run_event(PROJECT_ID, "run-1", {
            "event": "check", "time": 1, "check_id": "unit", "exit_code": 0,
            "source": "native-tool", "command": "SECRET", "policy_hash": HASH_A,
        }, 1)
        self.assertEqual(normalized["payload"],
                         {"check_id": "unit", "exit_code": 0, "passed": True,
                          "source": "native-tool"})
        self.assertNotIn("SECRET", json.dumps(normalized))


def rooted(root: Path, *agents) -> dict:
    value = project(*agents)
    value["root"] = str(root)
    return value


def stamp(offset: float = 0.0) -> str:
    moment = datetime.fromtimestamp(time.time() + offset, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def task_record(task_id: str, state: str, *, role: str = "implementer",
                platform: str = "codex", model=None, effort=None, offset: float = 0.0,
                prompt: str = "SECRET-DELEGATED-PROMPT") -> dict:
    return {
        "id": task_id,
        "contextId": "ctx-" + task_id,
        "status": {"state": state, "timestamp": stamp(offset),
                   "message": {"role": "ROLE_AGENT", "parts": [{"text": prompt}]}},
        "artifacts": [{"name": "result", "parts": [{"text": prompt}]}],
        "history": [{"role": "ROLE_USER", "parts": [{"text": prompt}]}],
        "metadata": {"agentId": None, "platform": platform, "role": role,
                     "model": model, "effort": effort, "depth": 1, "vaultTaskId": None},
    }


def write_task(root: Path, record, name: str | None = None) -> Path:
    directory = root / ".auto-orchestrator" / "a2a" / "tasks"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (name or f"{record['id']}.json")
    target.write_text(json.dumps(record), encoding="utf-8")
    return target


class OfficeModelInfoTests(OfficeTestCase):
    def test_bound_span_model_is_recorded_and_inspector_verifies_it(self):
        started = time.time() - 60
        write_run(self.root, "rec-run", [
            {"event": "start", "platform": "codex", "time": started},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": started + 1},
            {"event": "agent-stop", "agent_id": "a1b2c3d4", "time": started + 5,
             "model": "gpt-6-luna", "effort": "max"},
            {"event": "finish", "status": "success", "verified": False, "time": started + 6},
        ])
        store = Store(self.root)
        bound = [binding(run_id="rec-run", native_hash=HASH_A)]
        office = build_office(project(agent(model="own-model", effort="low")), store.state(),
                              bindings=bound, detail_provider=store.detail,
                              worker_models={"opencode": {"model": "w", "effort": None}})
        self.assertEqual(office["agents"][0]["model_info"],
                         {"model": "gpt-6-luna", "effort": "max", "source": "recorded"})
        inspector = build_inspector(project(agent(model="own-model")), "a_000000000001",
                                    store.state(), bindings=bound, detail_provider=store.detail)
        self.assertEqual(inspector["identity"]["verified_model"], "gpt-6-luna")
        self.assertIsNone(inspector["identity"]["model_note"])
        self.assertEqual(inspector["agent"]["model_info"]["source"], "recorded")

    def test_unbound_agent_uses_its_own_model_as_configured(self):
        office = build_office(project(agent(model="own-model", effort="high")),
                              Store(self.root).state())
        self.assertEqual(office["agents"][0]["model_info"],
                         {"model": "own-model", "effort": "high", "source": "configured"})

    def test_working_worker_without_record_shows_setting_only_while_working(self):
        write_run(self.root, "live-run", [
            {"event": "start", "platform": "opencode", "time": time.time()},
            {"event": "agent-start", "agent_id": "a1b2c3d4", "native_hash": HASH_A,
             "time": time.time()},
        ])
        store = Store(self.root)
        bound = [binding(run_id="live-run", native_hash=HASH_A)]
        setting = {"opencode": {"model": "w-model", "effort": "low"}}
        working = build_office(project(agent()), store.state(), bindings=bound,
                               detail_provider=store.detail, worker_models=setting)
        self.assertEqual(working["agents"][0]["status"], "working")
        self.assertEqual(working["agents"][0]["model_info"],
                         {"model": "w-model", "effort": "low", "source": "configured"})
        no_setting = build_office(project(agent()), store.state(), bindings=bound,
                                  detail_provider=store.detail)
        self.assertEqual(no_setting["agents"][0]["model_info"],
                         {"model": None, "effort": None, "source": "none"})

    def test_finished_worker_without_record_never_gets_today_setting(self):
        write_run(self.root, "old-run", terminal_run(time.time() - 300, "success", HASH_A))
        store = Store(self.root)
        office = build_office(project(agent()), store.state(),
                              bindings=[binding(run_id="old-run", native_hash=HASH_A)],
                              detail_provider=store.detail,
                              worker_models={"opencode": {"model": "w-model", "effort": None}})
        self.assertEqual(office["agents"][0]["model_info"],
                         {"model": None, "effort": None, "source": "none"})

    def test_unlinked_session_branches(self):
        now = time.time()
        write_run(self.root, "recorded-unlinked", [
            {"event": "start", "platform": "codex", "time": now - 70},
            {"event": "agent-start", "agent_id": "u1u1u1u1", "native_hash": HASH_B,
             "time": now - 69},
            {"event": "agent-stop", "agent_id": "u1u1u1u1", "time": now - 68,
             "model": "gpt-6-luna", "effort": "max"},
            {"event": "finish", "status": "success", "verified": False, "time": now - 67},
        ])
        write_run(self.root, "old-unlinked", [
            {"event": "start", "platform": "opencode", "time": now - 600},
            {"event": "agent-start", "agent_id": "o2o2o2o2", "native_hash": HASH_C,
             "time": now - 599},
            {"event": "agent-stop", "agent_id": "o2o2o2o2", "time": now - 598},
            {"event": "finish", "status": "success", "verified": False, "time": now - 597},
        ])
        write_run(self.root, "live-unlinked", [
            {"event": "start", "platform": "opencode", "time": now},
            {"event": "agent-start", "agent_id": "w3w3w3w3", "native_hash": "d" * 64,
             "time": now},
        ])
        store = Store(self.root)
        setting = {"codex": {"model": "setting-codex", "effort": "low"},
                   "opencode": {"model": "setting-opencode", "effort": None}}
        office = build_office(project(), store.state(), bindings=[],
                              detail_provider=store.detail, worker_models=setting)
        by_run = {item["run_id"]: item for item in office["unlinked_sessions"]}
        self.assertEqual(by_run["recorded-unlinked"]["model_info"],
                         {"model": "gpt-6-luna", "effort": "max", "source": "recorded"})
        self.assertEqual(by_run["live-unlinked"]["status"], "working")
        self.assertEqual(by_run["live-unlinked"]["model_info"],
                         {"model": "setting-opencode", "effort": None, "source": "configured"})
        self.assertEqual(by_run["old-unlinked"]["model_info"],
                         {"model": None, "effort": None, "source": "none"})

    def test_registry_agent_without_any_model_is_none(self):
        office = build_office(project(agent()), Store(self.root).state())
        self.assertEqual(office["agents"][0]["model_info"],
                         {"model": None, "effort": None, "source": "none"})


class OfficeDelegatedTests(OfficeTestCase):
    def office(self, **kwargs):
        return build_office(rooted(self.root, agent()), Store(self.root).state(), **kwargs)

    def test_states_map_to_the_office_vocabulary(self):
        cases = {
            "TASK_STATE_COMPLETED": ("completed", "TASK_STATE_COMPLETED"),
            "TASK_STATE_FAILED": ("failed", "TASK_STATE_FAILED"),
            "TASK_STATE_REJECTED": ("failed", "TASK_STATE_REJECTED"),
            "TASK_STATE_CANCELED": ("unknown", "TASK_STATE_CANCELED"),
        }
        for index, (state, expected) in enumerate(cases.items()):
            write_task(self.root, task_record(f"t-{index:08d}-0000-0000-0000-000000000000",
                                              state, offset=-index))
        by_state = {item["task_state"]: item for item in self.office(gateway_live=True)["delegated_tasks"]}
        for state, (status, raw) in cases.items():
            self.assertEqual(by_state[state]["status"], status)
            self.assertEqual(by_state[state]["task_state"], raw)

    def test_live_states_are_working_only_while_the_gateway_serves_this_project(self):
        write_task(self.root, task_record("live-task-0001", "TASK_STATE_WORKING"))
        write_task(self.root, task_record("live-task-0002", "TASK_STATE_INPUT_REQUIRED", offset=-1))
        live = self.office(gateway_live=True)["delegated_tasks"]
        self.assertEqual({item["status"] for item in live}, {"working"})
        dead = self.office(gateway_live=False)["delegated_tasks"]
        self.assertEqual({item["status"] for item in dead}, {"unknown"})
        self.assertEqual({item["status"] for item in self.office()["delegated_tasks"]}, {"unknown"})

    def test_item_shape_model_source_and_privacy(self):
        write_task(self.root, task_record("abcdef12-3456-7890-abcd-ef1234567890",
                                          "TASK_STATE_COMPLETED", role="reviewer",
                                          platform="opencode",
                                          model="opencode-go/deepseek-v4.1-flash", effort="low"))
        write_task(self.root, task_record("nomodel00-0000-0000-0000-000000000000",
                                          "TASK_STATE_COMPLETED", model=None))
        office = self.office(gateway_live=False)
        self.assertEqual(office["summary"]["delegated"], 2)
        item = next(x for x in office["delegated_tasks"] if x["task_id"].startswith("abcdef12"))
        self.assertEqual(set(item), {"kind", "task_id", "name", "role", "platform", "status",
                                     "task_state", "last_event_at", "room", "room_source",
                                     "session_key", "spawnable", "model_info"})
        self.assertEqual(item["kind"], "delegated")
        self.assertEqual(item["name"], "reviewer \u00b7 abcdef12")
        self.assertEqual(item["session_key"], "d:abcdef12-3456-7890-abcd-ef1234567890")
        self.assertEqual((item["room"], item["room_source"], item["spawnable"]),
                         ("lobby", "delegated", False))
        self.assertEqual(item["model_info"], {"model": "opencode-go/deepseek-v4.1-flash",
                                              "effort": "low", "source": "recorded"})
        none = next(x for x in office["delegated_tasks"] if x["task_id"].startswith("nomodel00"))
        self.assertEqual(none["model_info"], {"model": None, "effort": None, "source": "none"})
        self.assertIsInstance(item["last_event_at"], float)
        self.assertNotIn("SECRET-DELEGATED-PROMPT", json.dumps(office))
        self.assertNotIn("history", json.dumps(office["delegated_tasks"]))
        self.assertNotIn("artifacts", json.dumps(office["delegated_tasks"]))

    def test_malformed_symlink_oversize_and_non_regular_files_are_skipped(self):
        directory = self.root / ".auto-orchestrator" / "a2a" / "tasks"
        directory.mkdir(parents=True)
        write_task(self.root, task_record("good-task-0001", "TASK_STATE_COMPLETED"))
        (directory / "garbage.json").write_text("{not json", encoding="utf-8")
        (directory / "list.json").write_text("[1, 2]", encoding="utf-8")
        (directory / "nostatus.json").write_text(json.dumps({"id": "nostatus-0001"}), encoding="utf-8")
        bad_state = task_record("bad-state-0001", "TASK_STATE_UNKNOWN_FUTURE")
        write_task(self.root, bad_state)
        no_meta = task_record("no-meta-0001", "TASK_STATE_COMPLETED")
        del no_meta["metadata"]
        write_task(self.root, no_meta)
        no_role = task_record("no-role-0001", "TASK_STATE_COMPLETED")
        no_role["metadata"]["role"] = None
        write_task(self.root, no_role)
        bad_id = task_record("x", "TASK_STATE_COMPLETED")
        bad_id["id"] = "bad/id"
        write_task(self.root, bad_id, name="bad-id.json")
        (directory / "folder.json").mkdir()
        big = task_record("big-task-0001", "TASK_STATE_COMPLETED")
        big["history"] = [{"text": "x" * (2 * 1024 * 1024 + 10)}]
        (directory / "big-task-0001.json").write_text(json.dumps(big), encoding="utf-8")
        ids = [item["task_id"] for item in self.office(gateway_live=False)["delegated_tasks"]]
        self.assertEqual(ids, ["good-task-0001"])

    def test_symlinked_task_file_is_skipped(self):
        directory = self.root / ".auto-orchestrator" / "a2a" / "tasks"
        directory.mkdir(parents=True)
        write_task(self.root, task_record("good-task-0001", "TASK_STATE_COMPLETED"))
        real = self.root / "outside.json"
        real.write_text(json.dumps(task_record("link-target-0001", "TASK_STATE_COMPLETED")),
                        encoding="utf-8")
        try:
            (directory / "link-task.json").symlink_to(real)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not allowed here")
        ids = [item["task_id"] for item in self.office(gateway_live=False)["delegated_tasks"]]
        self.assertEqual(ids, ["good-task-0001"])

    def test_at_most_twenty_newest_tasks_by_status_timestamp(self):
        for index in range(25):
            write_task(self.root, task_record(f"task-{index:04d}", "TASK_STATE_COMPLETED",
                                              offset=index))
        items = self.office(gateway_live=False)["delegated_tasks"]
        self.assertEqual(len(items), 20)
        self.assertEqual(items[0]["task_id"], "task-0024")
        self.assertEqual(items[-1]["task_id"], "task-0005")
        self.assertEqual(self.office(gateway_live=False)["summary"]["delegated"], 20)

    def test_missing_or_unreadable_directory_gives_an_empty_list(self):
        self.assertEqual(self.office()["delegated_tasks"], [])
        self.assertEqual(build_office(project(agent()), Store(self.root).state())["delegated_tasks"], [])

    def test_delegated_item_helper_rejects_non_records(self):
        self.assertIsNone(delegated_item(None, gateway_live=True))
        self.assertIsNone(delegated_item({"id": 5}, gateway_live=True))


if __name__ == "__main__":
    unittest.main()
