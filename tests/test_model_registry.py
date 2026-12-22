"""Offline tests for per-platform model registry and setup (no real CLI calls)."""
from __future__ import annotations

import io
import json
import re
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from tools import model_registry as registry
from tools import model_setup


CODEX_PATH = "/usr/local/bin/codex"
WINDOWS_CODEX = r"C:\Users\dev\AppData\Roaming\npm\codex.cmd"

CODEX_JSON = json.dumps({"models": [
    {
        "slug": "gpt-6-sol",
        "display_name": "GPT-6-Sol",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [
            {"effort": e} for e in ("low", "medium", "high", "xhigh", "max", "ultra")
        ],
    },
    {
        "slug": "gpt-6-luna",
        "display_name": "GPT-6-Luna",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [
            {"effort": e} for e in ("low", "medium", "high", "xhigh", "max")
        ],
    },
]})


# Verbatim `agy models` output (agy 1.6.0, signed in).
AGY_MODELS_OUTPUT = (
    'Fetching available models...\n'
    'gemini-4-neon-high\tGemini 4 Neon (High)\n'
    'gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n'
    'gemini-4-neon-medium\tGemini 4 Neon (Medium)\n'
    'gemini-4-neon-low\tGemini 4 Neon (Low)\n'
    'gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n'
    'gemini-4-carbon-high\tGemini 4 Carbon (High)\n'
    'gemini-4-carbon-low\tGemini 4 Carbon (Low)\n'
    'gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n'
    'gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)\n'
    'gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n'
    'gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n'
    'gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n'
    'gemini-pro-orchestrator\tOrchestrator (Carbon)\n'
    'claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n'
    'claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n'
    'claude-opus-5-5-high\tClaude Opus 5.5 (High)\n'
    'claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)\n'
    'claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)\n'
    'claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n'
)


class FakeRunner:
    """Maps (binary name without extension, args) to (rc, stdout, stderr)."""

    def __init__(self, responses=None, raises=None):
        self.responses = dict(responses or {})
        self.raises = dict(raises or {})
        self.calls: list = []

    def __call__(self, argv, timeout):
        self.calls.append((list(argv), timeout))
        name = re.split(r"[\\/]", argv[0])[-1].rsplit(".", 1)[0]
        key = (name, tuple(argv[1:]))
        if key in self.raises:
            raise self.raises[key]
        if key not in self.responses:
            return SimpleNamespace(returncode=127, stdout="", stderr=f"unexpected call {key}")
        rc, out, err = self.responses[key]
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def make_which(mapping):
    return lambda name: mapping.get(name)


def codex_runner(extra=None):
    responses = {
        ("codex", ("debug", "models")): (0, CODEX_JSON, ""),
        ("codex", ("--version",)): (0, "codex-cli 0.164.0\n", ""),
    }
    responses.update(extra or {})
    return FakeRunner(responses)


def codex_which(path=CODEX_PATH):
    return make_which({"codex": path})


def quiet(func, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = func(*args, **kwargs)
    return code, out.getvalue(), err.getvalue()


class ConfigTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.root = self.base / "project"
        self.home.mkdir()
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def write_global(self, text):
        path = registry.global_config_path(self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_project(self, text):
        path = registry.project_config_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class MergeAndValidationTests(ConfigTestBase):
    def test_missing_files_give_empty_config(self):
        self.assertEqual(registry.load_config(root=self.root, home=self.home), {})

    def test_project_role_replaces_global_role_entirely(self):
        self.write_global(
            '[codex]\n'
            'orchestrator = { model = "gpt-6-sol", effort = "medium" }\n'
            'subagent = { model = "gpt-6-luna", effort = "max" }\n'
            '[claude]\nsubagent = { model = "haiku", effort = "medium" }\n'
        )
        self.write_project('[codex]\nsubagent = { model = "gpt-6-sol" }\n')
        merged = registry.load_config(root=self.root, home=self.home)
        self.assertEqual(merged["codex"]["orchestrator"],
                         {"model": "gpt-6-sol", "effort": "medium", "scope": "global"})
        # Project role entry replaces the global one: its effort is not inherited.
        self.assertEqual(merged["codex"]["subagent"],
                         {"model": "gpt-6-sol", "effort": None, "scope": "project"})
        self.assertEqual(merged["claude"]["subagent"]["scope"], "global")

    def test_invalid_toml_names_the_file(self):
        path = self.write_global("[codex\norchestrator = {")
        with self.assertRaises(registry.ModelConfigError) as ctx:
            registry.load_config(home=self.home)
        self.assertIn(str(path), str(ctx.exception))

    def test_unknown_platform_and_role_are_errors(self):
        self.write_global('[gemini]\nsubagent = { model = "x" }\n')
        with self.assertRaisesRegex(registry.ModelConfigError, "unknown platform 'gemini'"):
            registry.load_config(home=self.home)
        self.write_global('[codex]\nreviewer = { model = "gpt-6-sol" }\n')
        with self.assertRaisesRegex(registry.ModelConfigError, "unknown role 'reviewer'"):
            registry.load_config(home=self.home)

    def test_non_string_model_and_bad_effort_are_errors(self):
        self.write_global('[codex]\nsubagent = { model = 5 }\n')
        with self.assertRaisesRegex(registry.ModelConfigError, "must be a string"):
            registry.load_config(home=self.home)
        self.write_global('[codex]\nsubagent = { model = "gpt-6-luna", effort = "extreme" }\n')
        with self.assertRaisesRegex(registry.ModelConfigError, "not one of"):
            registry.load_config(home=self.home)
        self.write_global('[codex]\nsubagent = "gpt-6-luna"\n')
        with self.assertRaises(registry.ModelConfigError):
            registry.load_config(home=self.home)


class WriterTests(ConfigTestBase):
    def test_round_trip_through_tomllib(self):
        data = {
            "cursor": {"subagent": {"model": "composer-2", "effort": None}},
            "codex": {
                "orchestrator": {"model": "gpt-6-sol", "effort": "medium"},
                "subagent": {"model": "gpt-6-luna", "effort": "max"},
            },
            "opencode": {"orchestrator": {"model": "opencode-go/gpt-6-luna#high", "effort": None}},
            "claude": {"subagent": {"model": "sonnet[1m]", "effort": "xhigh"}},
            "antigravity": {"orchestrator": {"model": 'odd"name', "effort": "low"}},
        }
        path = registry.project_config_path(self.root)
        registry.write_scope(path, data)
        parsed = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["codex"]["subagent"], {"model": "gpt-6-luna", "effort": "max"})
        self.assertEqual(parsed["cursor"]["subagent"], {"model": "composer-2"})
        self.assertEqual(registry.read_scope(path), data)

    def test_output_is_deterministic_in_platform_and_role_order(self):
        data = {
            "cursor": {"subagent": {"model": "a", "effort": None}},
            "codex": {
                "subagent": {"model": "b", "effort": None},
                "orchestrator": {"model": "c", "effort": None},
            },
        }
        text = registry.dump_config(data)
        self.assertLess(text.index("[codex]"), text.index("[cursor]"))
        self.assertLess(text.index("orchestrator ="), text.index("subagent ="))
        self.assertEqual(text, registry.dump_config(data))
        self.assertIn('orchestrator = { model = "c" }', text)

    def test_atomic_write_leaves_no_temp_file(self):
        path = registry.global_config_path(self.home)
        registry.write_scope(path, {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        self.assertEqual([p.name for p in path.parent.iterdir()], ["models.toml"])


class CatalogParsingTests(ConfigTestBase):
    def test_codex_json_is_parsed_without_spending_tokens(self):
        runner = codex_runner()
        catalog = registry.list_models("codex", runner=runner, which=codex_which())
        self.assertEqual(catalog["status"], "ok")
        self.assertEqual(catalog["source"], "codex debug models")
        self.assertEqual(catalog["cli_version"], "0.164.0")
        luna = next(m for m in catalog["models"] if m["id"] == "gpt-6-luna")
        self.assertEqual(luna["display"], "GPT-6-Luna")
        self.assertEqual(luna["efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(luna["default_effort"], "medium")
        self.assertFalse(luna["fixed_effort"])
        commands = [argv[1:] for argv, _ in runner.calls]
        self.assertIn(["debug", "models"], commands)
        self.assertFalse(any("exec" in argv or "run" in argv for argv in commands))

    def test_codex_missing_binary_is_missing_not_exception(self):
        catalog = registry.list_models("codex", runner=FakeRunner(), which=make_which({}))
        self.assertEqual(catalog["status"], "missing")
        self.assertIn("install", catalog["detail"])

    def test_opencode_lines_skip_log_noise_and_keep_variant_check(self):
        runner = FakeRunner({("opencode", ("models",)): (
            0,
            "INFO  2026-01-01 starting up\n"
            "evren/deepseek-v4-flash\n"
            "opencode-go/gpt-6-luna\n"
            "\n",
            "",
        )})
        catalog = registry.list_models("opencode", runner=runner, which=make_which({"opencode": "/bin/opencode"}))
        self.assertEqual(catalog["status"], "ok")
        self.assertEqual([m["id"] for m in catalog["models"]],
                         ["evren/deepseek-v4-flash", "opencode-go/gpt-6-luna"])
        self.assertIsNone(catalog["models"][0]["efforts"])
        status, reason = registry.classify(
            {"model": "opencode-go/gpt-6-luna#high", "effort": "high"}, catalog)
        self.assertEqual(status, "verified")
        self.assertIn("not checkable", reason)

    def test_cursor_auth_required_is_unverified(self):
        runner = FakeRunner({("agent", ("models",)): (
            1, "", "Error: Authentication required. Run 'agent login'.",
        )})
        catalog = registry.list_models("cursor", runner=runner, which=make_which({"agent": "/bin/agent"}))
        self.assertEqual(catalog["status"], "auth_required")
        status, reason = registry.classify({"model": "composer-2", "effort": None}, catalog)
        self.assertEqual(status, "unverified")
        self.assertIn("agent login", reason)

    def test_cursor_tolerates_dash_and_bullet_formats_and_fallback_binary(self):
        runner = FakeRunner({("cursor-agent", ("models",)): (
            0, "Available models:\nauto - Auto\n- composer-2 - Composer 2\n* gpt-5.2-high (default)\n", "",
        )})
        catalog = registry.list_models(
            "cursor", runner=runner, which=make_which({"cursor-agent": "/bin/cursor-agent"}))
        self.assertEqual(catalog["status"], "ok")
        self.assertEqual([m["id"] for m in catalog["models"]], ["auto", "composer-2", "gpt-5.2-high"])
        self.assertEqual(runner.calls[0][0][0], "/bin/cursor-agent")

    def test_agy_missing_is_unverified_with_install_hint(self):
        catalog = registry.list_models("antigravity", runner=FakeRunner(), which=make_which({}))
        self.assertEqual(catalog["status"], "missing")
        status, reason = registry.classify({"model": "gemini-4-carbon", "effort": "medium"}, catalog)
        self.assertEqual(status, "unverified")
        self.assertIn("Antigravity CLI", reason)

    def test_agy_missing_binary_detail_names_cli(self):
        catalog = registry.list_models("antigravity", runner=FakeRunner(), which=make_which({}))
        self.assertIn("agy", catalog["detail"])


    def test_claude_missing_lists_aliases_but_none_is_verified(self):
        catalog = registry.list_models("claude", runner=FakeRunner(), which=make_which({}))
        self.assertEqual(catalog["status"], "missing")
        self.assertIsNone(catalog["cli_version"])
        self.assertIn("claude CLI not found on PATH", catalog["detail"])
        self.assertIn("haiku", [item["id"] for item in catalog["models"]])
        status, reason = registry.classify({"model": "haiku", "effort": "medium"}, catalog)
        self.assertEqual(status, "unverified")
        self.assertIn("claude CLI not found on PATH", reason)
        status, _ = registry.classify({"model": "claude-haiku-5-5", "effort": "ultra"}, catalog)
        self.assertEqual(status, "invalid")
        status, reason = registry.classify({"model": "claude-haiku-9", "effort": None}, catalog)
        self.assertEqual(status, "invalid")
        self.assertIn("not offered by claude", reason)

    def test_claude_installed_aliases_verified_without_sign_in_check(self):
        runner = FakeRunner({("claude", ("--version",)): (0, "2.1.0 (Claude Code)\n", "")})
        catalog = registry.list_models("claude", runner=runner,
                                       which=make_which({"claude": "/usr/local/bin/claude"}))
        self.assertEqual(catalog["status"], "static")
        self.assertEqual(catalog["cli_version"], "2.1.0")
        self.assertIn("sign-in not checked", catalog["detail"])
        self.assertEqual(runner.calls[0][0], ["/usr/local/bin/claude", "--version"])
        status, reason = registry.classify({"model": "haiku", "effort": "medium"}, catalog)
        self.assertEqual(status, "verified")
        self.assertEqual(reason, "validated against documented aliases (no CLI list; sign-in not checked)")
        status, _ = registry.classify({"model": "claude-haiku-5-5", "effort": "ultra"}, catalog)
        self.assertEqual(status, "invalid")

    def test_windows_cmd_path_is_passed_to_runner_unchanged(self):
        runner = codex_runner()
        registry.list_models("codex", runner=runner, which=codex_which(WINDOWS_CODEX))
        self.assertEqual(runner.calls[0][0][0], WINDOWS_CODEX)
        self.assertTrue(all(argv[0] == WINDOWS_CODEX for argv, _ in runner.calls))

    def test_runner_exception_becomes_error_status(self):
        runner = FakeRunner(raises={("codex", ("debug", "models")): subprocess.TimeoutExpired("codex", 20)})
        catalog = registry.list_models("codex", runner=runner, which=codex_which())
        self.assertEqual(catalog["status"], "error")
        self.assertIn("TimeoutExpired", catalog["detail"])

    def test_unknown_platform_rejected(self):
        with self.assertRaises(registry.ModelConfigError):
            registry.list_models("gemini", runner=FakeRunner(), which=make_which({}))


def agy_catalog(output=AGY_MODELS_OUTPUT):
    runner = FakeRunner({
        ("agy", ("models",)): (0, output, ""),
        ("agy", ("--version",)): (0, "agy 1.6.0\n", ""),
    })
    return registry.list_models("antigravity", runner=runner, which=make_which({"agy": "/opt/homebrew/bin/agy"}))


class AntigravityCatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = agy_catalog()
        self.by_id = {m["id"]: m for m in self.catalog["models"]}

    def test_fixture_parses_and_counts(self):
        self.assertEqual(self.catalog["status"], "ok")
        self.assertEqual(self.catalog["cli_version"], "1.6.0")
        full = [m for m in self.catalog["models"] if m["fixed_effort"] and m["efforts"] and len(m["efforts"]) == 1]
        self.assertEqual(len(full), 19 - 2)  # 17 suffixed full ids; 2 orchestrator profiles are fixed
        self.assertEqual(len(self.catalog["models"]), 24)  # 17 full + 5 base + 2 profiles
        self.assertEqual(self.by_id["gemini-4-carbon-high"]["display"], "Gemini 4 Carbon (High)")
        self.assertEqual(self.by_id["gemini-4-carbon-high"]["efforts"], ["high"])

    def test_progress_line_is_ignored(self):
        self.assertFalse(any("Fetching" in m["id"] or "Fetching" in m["display"] for m in self.catalog["models"]))

    def test_base_models_group_efforts_in_effort_order(self):
        carbon = self.by_id["gemini-4-carbon"]
        self.assertEqual(carbon["display"], "Gemini 4 Carbon")
        self.assertEqual(carbon["efforts"], ["low", "medium", "high"])
        self.assertEqual(carbon["default_effort"], "medium")
        self.assertFalse(carbon["fixed_effort"])
        neon = self.by_id["gemini-4-neon"]
        self.assertEqual(neon["efforts"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(neon["default_effort"], "medium")
        self.assertEqual(self.by_id["claude-sonnet-5-5"]["efforts"], ["low", "medium", "high"])

    def test_xhigh_is_not_split_as_high(self):
        self.assertIn("xhigh", self.by_id["gemini-4-neon"]["efforts"])
        self.assertNotIn("gemini-4-neon-x", self.by_id)
        self.assertEqual(self.by_id["gemini-4-neon-xhigh"]["efforts"], ["xhigh"])

    def test_full_ids_are_fixed_single_effort_entries(self):
        full = self.by_id["gemini-4-carbon-low"]
        self.assertTrue(full["fixed_effort"])
        self.assertEqual(full["efforts"], ["low"])
        self.assertIsNone(full["default_effort"])

    def test_orchestrator_profiles_are_fixed_without_efforts(self):
        for profile_id in ("gemini-pro-orchestrator", "gemini-pro-orchestrator-neon"):
            self.assertTrue(self.by_id[profile_id]["fixed_effort"])
            self.assertIsNone(self.by_id[profile_id]["efforts"])

    def test_unparseable_output_is_error(self):
        catalog = agy_catalog("Fetching available models...\n")
        self.assertEqual(catalog["status"], "error")
        self.assertIn("no models could be parsed", catalog["detail"])


class AntigravityClassifyTests(unittest.TestCase):
    def setUp(self):
        self.catalog = agy_catalog()

    def test_profile_with_effort_is_invalid_and_without_is_verified(self):
        status, reason = registry.classify(
            {"model": "gemini-pro-orchestrator", "effort": "high"}, self.catalog)
        self.assertEqual(status, "invalid")
        self.assertIn("effort is fixed for this profile; omit effort", reason)
        status, _ = registry.classify({"model": "gemini-pro-orchestrator", "effort": None}, self.catalog)
        self.assertEqual(status, "verified")

    def test_base_with_listed_effort_is_verified(self):
        status, _ = registry.classify({"model": "gemini-4-carbon", "effort": "high"}, self.catalog)
        self.assertEqual(status, "verified")

    def test_base_with_unlisted_effort_is_invalid_and_lists_allowed(self):
        status, reason = registry.classify({"model": "gemini-4-carbon", "effort": "xhigh"}, self.catalog)
        self.assertEqual(status, "invalid")
        self.assertIn("allowed: low, medium, high", reason)

    def test_base_without_effort_is_verified(self):
        status, _ = registry.classify({"model": "gemini-4-carbon", "effort": None}, self.catalog)
        self.assertEqual(status, "verified")

    def test_full_id_config_is_verified_without_effort(self):
        status, _ = registry.classify({"model": "gemini-4-carbon-high", "effort": None}, self.catalog)
        self.assertEqual(status, "verified")

    def test_full_id_with_effort_is_invalid(self):
        status, reason = registry.classify({"model": "gemini-4-carbon-high", "effort": "high"}, self.catalog)
        self.assertEqual(status, "invalid")
        self.assertIn("omit effort", reason)

    def test_unknown_antigravity_model_is_invalid(self):
        status, reason = registry.classify({"model": "gemini-4-carbn", "effort": None}, self.catalog)
        self.assertEqual(status, "invalid")
        self.assertIn("gemini-4-carbon", reason)


class AntigravityModelArgTests(unittest.TestCase):
    def setUp(self):
        self.catalog = agy_catalog()

    def test_base_with_effort_uses_full_id_when_listed(self):
        self.assertEqual(registry.antigravity_model_arg("gemini-4-carbon", "high", self.catalog),
                         ["--model", "gemini-4-carbon-high"])

    def test_base_with_effort_falls_back_to_effort_flag(self):
        catalog = {"platform": "antigravity", "status": "ok", "detail": "", "models": [
            {"id": "gemini-4-carbon", "display": "Gemini 4 Carbon", "efforts": ["low", "high"],
             "default_effort": None, "fixed_effort": False},
        ]}
        self.assertEqual(registry.antigravity_model_arg("gemini-4-carbon", "high", catalog),
                         ["--model", "gemini-4-carbon", "--effort", "high"])

    def test_base_without_effort_is_model_only(self):
        self.assertEqual(registry.antigravity_model_arg("gemini-4-carbon", None, self.catalog),
                         ["--model", "gemini-4-carbon"])

    def test_full_id_without_effort_is_model_only(self):
        self.assertEqual(registry.antigravity_model_arg("gemini-4-carbon-low", None, self.catalog),
                         ["--model", "gemini-4-carbon-low"])

    def test_profile_or_full_id_with_effort_is_refused(self):
        with self.assertRaises(registry.ModelConfigError):
            registry.antigravity_model_arg("gemini-pro-orchestrator", "medium", self.catalog)
        with self.assertRaises(registry.ModelConfigError):
            registry.antigravity_model_arg("gemini-4-carbon-high", "high", self.catalog)


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.codex = registry.list_models("codex", runner=codex_runner(), which=codex_which())

    def test_effort_outside_model_list_is_invalid(self):
        status, reason = registry.classify({"model": "gpt-6-luna", "effort": "ultra"}, self.codex)
        self.assertEqual(status, "invalid")
        self.assertIn("not offered", reason)

    def test_unknown_model_is_invalid_with_suggestion(self):
        status, reason = registry.classify({"model": "gpt-6-solx", "effort": None}, self.codex)
        self.assertEqual(status, "invalid")
        self.assertIn("closest: gpt-6-sol", reason)

    def test_no_effort_is_verified(self):
        status, _ = registry.classify({"model": "gpt-6-sol", "effort": None}, self.codex)
        self.assertEqual(status, "verified")

    def test_failed_catalog_statuses_are_unverified(self):
        for status_name in ("missing", "auth_required", "error"):
            catalog = {"platform": "codex", "status": status_name, "models": [], "detail": "fix it"}
            status, reason = registry.classify({"model": "gpt-6-sol", "effort": None}, catalog)
            self.assertEqual(status, "unverified")
            self.assertEqual(reason, "fix it")


class CheckResolveTests(ConfigTestBase):
    def test_check_writes_lock_and_resolve_passes_when_verified(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        results = registry.check(home=self.home, runner=codex_runner(), which=codex_which())
        record = results["codex"]["subagent"]
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["cli_version"], "0.164.0")
        self.assertEqual(record["display"], "GPT-6-Luna")
        lock = json.loads(registry.lock_path(home=self.home).read_text(encoding="utf-8"))
        self.assertEqual(set(lock["codex"]["subagent"]),
                         {"model", "effort", "status", "reason", "display", "cli_version", "checked_at"})
        self.assertTrue(lock["codex"]["subagent"]["checked_at"].endswith("+00:00"))
        self.assertEqual(
            registry.resolve("codex", "subagent", home=self.home),
            {"model": "gpt-6-luna", "effort": "max", "status": "verified"},
        )

    def test_resolve_gate_refuses_unverified_platform(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"antigravity": {"orchestrator": {"model": "gemini-4-carbon", "effort": "medium"}}})
        registry.check(home=self.home, runner=FakeRunner(), which=make_which({}))
        with self.assertRaisesRegex(registry.ModelConfigError, "platform not verified; run model_setup"):
            registry.resolve("antigravity", "orchestrator", home=self.home, auto_check=False)

    def test_resolve_refuses_when_config_changed_after_check(self):
        path = registry.global_config_path(self.home)
        registry.write_scope(path, {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        registry.check(home=self.home, runner=codex_runner(), which=codex_which())
        registry.write_scope(path, {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "low"}}})
        with self.assertRaisesRegex(registry.ModelConfigError, "not verified"):
            registry.resolve("codex", "subagent", home=self.home, auto_check=False)

    def test_resolve_refuses_unconfigured_or_never_checked(self):
        with self.assertRaisesRegex(registry.ModelConfigError, "not configured"):
            registry.resolve("codex", "orchestrator", home=self.home, auto_check=False)
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": None}}})
        with self.assertRaisesRegex(registry.ModelConfigError, "not verified"):
            registry.resolve("codex", "subagent", home=self.home, auto_check=False)

    def test_check_without_config_writes_nothing(self):
        self.assertEqual(registry.check(home=self.home, runner=FakeRunner(), which=make_which({})), {})
        self.assertFalse(registry.lock_path(home=self.home).exists())

    def test_lock_goes_to_project_when_project_config_exists(self):
        registry.write_scope(registry.project_config_path(self.root),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        registry.check(root=self.root, home=self.home, runner=codex_runner(), which=codex_which())
        self.assertTrue(registry.lock_path(root=self.root, home=self.home).exists())
        self.assertFalse((self.home / ".auto-orchestrator" / "models.lock.json").exists())
        self.assertEqual(
            registry.resolve("codex", "subagent", root=self.root, home=self.home)["model"],
            "gpt-6-luna")


CLAUDE_PATH = "/usr/local/bin/claude"


def claude_runner():
    return FakeRunner({("claude", ("--version",)): (0, "2.1.0 (Claude Code)\n", "")})


class ClaudeCliPresenceTests(ConfigTestBase):
    """A claude lock entry follows whether the CLI is on PATH; `which` is always injected."""

    def setUp(self):
        super().setUp()
        registry.write_scope(registry.global_config_path(self.home),
                             {"claude": {"subagent": {"model": "haiku", "effort": "medium"}}})

    def resolve(self, which, auto_check=True):
        return registry.resolve("claude", "subagent", home=self.home, runner=claude_runner(),
                                which=which, auto_check=auto_check)

    def lock_status(self):
        lock = json.loads(registry.lock_path(home=self.home).read_text(encoding="utf-8"))
        return lock["claude"]["subagent"]["status"]

    def test_cli_missing_at_check_is_unverified_and_refused(self):
        registry.check(home=self.home, runner=FakeRunner(), which=make_which({}))
        self.assertEqual(self.lock_status(), "unverified")
        with self.assertRaisesRegex(registry.ModelConfigError, "platform not verified.*claude CLI not found"):
            self.resolve(make_which({}), auto_check=False)

    def test_cli_installed_after_unverified_check_is_verified_at_next_dispatch(self):
        registry.check(home=self.home, runner=FakeRunner(), which=make_which({}))
        with self.assertRaisesRegex(registry.ModelConfigError, "claude CLI not found"):
            self.resolve(make_which({}))
        resolved = self.resolve(make_which({"claude": CLAUDE_PATH}))
        self.assertEqual(resolved, {"model": "haiku", "effort": "medium", "status": "verified"})
        self.assertEqual(self.lock_status(), "verified")

    def test_cli_removed_after_verified_check_is_refused_at_dispatch(self):
        registry.check(home=self.home, runner=claude_runner(), which=make_which({"claude": CLAUDE_PATH}))
        self.assertEqual(self.lock_status(), "verified")
        self.assertEqual(self.resolve(make_which({"claude": CLAUDE_PATH}), auto_check=False)["status"],
                         "verified")
        with self.assertRaisesRegex(registry.ModelConfigError, "claude CLI not found"):
            self.resolve(make_which({}), auto_check=False)
        self.assertEqual(self.lock_status(), "verified")  # no check ran, so the lock was not rewritten
        with self.assertRaisesRegex(registry.ModelConfigError, "claude CLI not found"):
            self.resolve(make_which({}))
        self.assertEqual(self.lock_status(), "unverified")  # the dispatch check rewrote it

    def test_old_lock_entry_verified_without_cli_is_corrected_on_dispatch(self):
        path = registry.lock_path(home=self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"claude": {"subagent": {
            "model": "haiku", "effort": "medium", "status": "verified", "display": "haiku",
            "reason": "validated against documented aliases (no CLI list)", "cli_version": None,
            "checked_at": "2026-01-01T00:00:00+00:00",
        }}}), encoding="utf-8")
        with self.assertRaisesRegex(registry.ModelConfigError, "claude CLI not found"):
            self.resolve(make_which({}))
        self.assertEqual(self.lock_status(), "unverified")

    def test_status_rows_show_the_last_check_until_rechecked(self):
        registry.check(home=self.home, runner=claude_runner(), which=make_which({"claude": CLAUDE_PATH}))
        row = next(r for r in registry.status_rows(home=self.home)
                   if r["platform"] == "claude" and r["role"] == "subagent")
        self.assertEqual(row["status"], "verified")  # read-only: no PATH lookup, the lock is shown as written


class CliTests(ConfigTestBase):
    def test_claude_alias_can_be_chosen_without_cli_but_stays_unusable(self):
        code, out, _ = quiet(model_setup.main, [
            "--set", "claude.subagent=haiku:medium", "--home", str(self.home), "--scope", "global"],
            runner=FakeRunner(), which=make_which({}))
        self.assertEqual(code, 0)
        self.assertIn("claude.subagent saved as unverified", out)
        self.assertEqual(registry.load_config(home=self.home)["claude"]["subagent"]["model"], "haiku")

        code, _, err = quiet(model_setup.main, [
            "--set", "claude.subagent=claude-haiku-9", "--home", str(self.home), "--scope", "global"],
            runner=FakeRunner(), which=make_which({}))
        self.assertEqual(code, 2)
        self.assertIn("not offered by claude", err)
        self.assertEqual(registry.load_config(home=self.home)["claude"]["subagent"]["model"], "haiku")

        code, out, _ = quiet(model_setup.main, ["--check", "--json", "--home", str(self.home)],
                             runner=FakeRunner(), which=make_which({}))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["claude"]["subagent"]["status"], "unverified")

        code, out, _ = quiet(registry.main, ["list", "claude"], runner=FakeRunner(), which=make_which({}))
        self.assertEqual(code, 1)
        self.assertIn("claude: missing", out)
        self.assertIn("haiku", out)

    def test_wizard_can_choose_a_claude_alias_without_cli(self):
        answers = iter(["haiku", "medium", "", "y"])  # model, effort, subagent skipped, save
        code, out, _ = quiet(model_setup.main, ["--home", str(self.home), "--platform", "claude"],
                             runner=FakeRunner(), which=make_which({}),
                             input_fn=lambda prompt="": next(answers))
        self.assertEqual(code, 1)  # saved, but unverified until the CLI is installed
        self.assertIn("note: claude CLI not found on PATH", out)
        config = registry.load_config(home=self.home)
        self.assertEqual(config["claude"]["orchestrator"], {"model": "haiku", "effort": "medium", "scope": "global"})
        self.assertNotIn("subagent", config["claude"])

    def test_check_exit_codes(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        code, out, _ = quiet(registry.main, ["check", "--home", str(self.home)],
                             runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 0)
        self.assertIn("verified", out)

        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "ultra"}}})
        code, out, _ = quiet(registry.main, ["check", "--home", str(self.home)],
                             runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 2)
        self.assertIn("invalid", out)

        registry.write_scope(registry.global_config_path(self.home),
                             {"antigravity": {"orchestrator": {"model": "gemini-4-carbon", "effort": "low"}}})
        code, _, _ = quiet(registry.main, ["check", "--home", str(self.home)],
                           runner=FakeRunner(), which=make_which({}))
        self.assertEqual(code, 1)

    def test_check_with_broken_config_exits_two(self):
        self.write_global("[codex\n")
        code, _, err = quiet(registry.main, ["check", "--home", str(self.home)],
                             runner=FakeRunner(), which=make_which({}))
        self.assertEqual(code, 2)
        self.assertIn("invalid model configuration", err)

    def test_list_json(self):
        code, out, _ = quiet(registry.main, ["list", "codex", "--json"],
                             runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["models"][0]["id"], "gpt-6-sol")

    def test_setup_set_writes_only_after_validation(self):
        code, _, err = quiet(model_setup.main, [
            "--set", "codex.subagent=gpt-6-luna:ultra", "--home", str(self.home), "--scope", "global"],
            runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 2)
        self.assertFalse(registry.global_config_path(self.home).exists())

        code, out, _ = quiet(model_setup.main, [
            "--set", "codex.subagent=gpt-6-luna:max", "--home", str(self.home),
            "--scope", "global", "--check", "--json"],
            runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["codex"]["subagent"]["status"], "verified")
        config = registry.load_config(home=self.home)
        self.assertEqual(config["codex"]["subagent"]["effort"], "max")

        code, _, _ = quiet(model_setup.main, [
            "--unset", "codex.subagent", "--home", str(self.home), "--scope", "global"],
            runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 0)
        self.assertEqual(registry.load_config(home=self.home), {})

    def test_setup_scope_project_requires_root(self):
        code, _, err = quiet(model_setup.main, ["--set", "codex.subagent=gpt-6-luna",
                                                "--scope", "project", "--home", str(self.home)],
                             runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 2)
        self.assertIn("--root", err)

    def test_parse_assignment_splits_only_known_efforts(self):
        self.assertEqual(model_setup.parse_assignment("codex.subagent=gpt-6-luna:max"),
                         ("codex", "subagent", "gpt-6-luna", "max"))
        self.assertEqual(model_setup.parse_assignment("cursor.orchestrator=model:thinking"),
                         ("cursor", "orchestrator", "model:thinking", None))
        with self.assertRaises(registry.ModelConfigError):
            model_setup.parse_assignment("codex.reviewer=gpt-6-luna")
        with self.assertRaises(registry.ModelConfigError):
            model_setup.parse_assignment("codex.subagent")

    def test_wizard_reprompts_invalid_effort_and_saves(self):
        answers = iter([
            "1", "medium",            # codex orchestrator: gpt-6-sol, medium
            "gpt-6-luna", "ultra",    # codex subagent: ultra refused by gpt-6-luna
            "max",                    # re-asked effort
            "", "",                   # opencode skipped
            "", "",                   # claude skipped
            "", "",                   # antigravity skipped
            "", "",                   # cursor skipped
            "y",                      # save
        ])
        code, out, _ = quiet(model_setup.main, ["--home", str(self.home)],
                             runner=codex_runner(), which=codex_which(),
                             input_fn=lambda prompt="": next(answers))
        self.assertEqual(code, 0)
        self.assertIn("invalid", out)
        config = registry.load_config(home=self.home)
        self.assertEqual(config["codex"]["orchestrator"]["model"], "gpt-6-sol")
        self.assertEqual(config["codex"]["subagent"], {"model": "gpt-6-luna", "effort": "max", "scope": "global"})


class DynamicGateTests(ConfigTestBase):
    """Auto-recheck on dispatch, per-run overrides and the status table.

    Every test injects a runner and `which`, so no real CLI is run.
    """

    def config(self, effort="max"):
        return {"codex": {"subagent": {"model": "gpt-6-luna", "effort": effort}}}

    def test_stale_entry_is_rechecked_automatically(self):
        path = registry.global_config_path(self.home)
        registry.write_scope(path, self.config("max"))
        registry.check(home=self.home, runner=codex_runner(), which=codex_which())
        registry.write_scope(path, self.config("low"))
        runner = codex_runner()
        resolved = registry.resolve("codex", "subagent", home=self.home,
                                    runner=runner, which=codex_which())
        self.assertEqual(resolved, {"model": "gpt-6-luna", "effort": "low", "status": "verified"})
        self.assertTrue(runner.calls, "the stale platform must be re-listed")
        lock = json.loads(registry.lock_path(home=self.home).read_text(encoding="utf-8"))
        self.assertEqual(lock["codex"]["subagent"]["effort"], "low")

    def test_never_checked_entry_is_checked_on_dispatch(self):
        registry.write_scope(registry.global_config_path(self.home), self.config())
        resolved = registry.resolve("codex", "subagent", home=self.home,
                                    runner=codex_runner(), which=codex_which())
        self.assertEqual(resolved["status"], "verified")

    def test_auto_check_still_refuses_an_unverified_result(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"antigravity": {"orchestrator": {"model": "gemini-4-carbon", "effort": "medium"}}})
        with self.assertRaisesRegex(registry.ModelConfigError, "platform not verified"):
            registry.resolve("antigravity", "orchestrator", home=self.home,
                             runner=FakeRunner(), which=make_which({}))

    def test_auto_check_refuses_a_config_the_cli_no_longer_offers(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-gone", "effort": None}}})
        with self.assertRaisesRegex(registry.ModelConfigError, "not verified"):
            registry.resolve("codex", "subagent", home=self.home,
                             runner=codex_runner(), which=codex_which())

    def test_auto_check_does_not_touch_other_platforms(self):
        registry.write_scope(registry.global_config_path(self.home), {
            "codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}},
            "antigravity": {"orchestrator": {"model": "gemini-4-carbon", "effort": "medium"}},
        })
        runner = codex_runner()
        registry.resolve("codex", "subagent", home=self.home, runner=runner, which=codex_which())
        lock = json.loads(registry.lock_path(home=self.home).read_text(encoding="utf-8"))
        self.assertNotIn("antigravity", lock)
        self.assertTrue(all(argv[0] == CODEX_PATH or argv[0].endswith("codex")
                            for argv, _ in runner.calls))

    def test_override_is_validated_and_never_saved(self):
        result = registry.resolve_override("codex", "gpt-6-sol", "high",
                                           runner=codex_runner(), which=codex_which())
        self.assertEqual(result, {"model": "gpt-6-sol", "effort": "high", "status": "verified"})
        self.assertFalse(registry.lock_path(home=self.home).exists())
        self.assertFalse(registry.global_config_path(self.home).exists())

    def test_override_refuses_invalid_and_unverified(self):
        with self.assertRaisesRegex(registry.ModelConfigError, "refused \\(invalid\\)"):
            registry.resolve_override("codex", "gpt-6-nope", None,
                                      runner=codex_runner(), which=codex_which())
        with self.assertRaisesRegex(registry.ModelConfigError, "refused \\(invalid\\)"):
            registry.resolve_override("codex", "gpt-6-luna", "ultra",
                                      runner=codex_runner(), which=codex_which())
        with self.assertRaisesRegex(registry.ModelConfigError, "refused \\(unverified\\)"):
            registry.resolve_override("codex", "gpt-6-luna", None,
                                      runner=FakeRunner(), which=make_which({}))

    def test_status_rows_mark_stale_without_running_cli(self):
        path = registry.global_config_path(self.home)
        registry.write_scope(path, self.config("max"))
        registry.check(home=self.home, runner=codex_runner(), which=codex_which())
        rows = registry.status_rows(home=self.home)
        subagent = next(r for r in rows if r["platform"] == "codex" and r["role"] == "subagent")
        self.assertEqual(subagent["status"], "verified")
        registry.write_scope(path, self.config("low"))
        rows = registry.status_rows(home=self.home)
        subagent = next(r for r in rows if r["platform"] == "codex" and r["role"] == "subagent")
        self.assertEqual(subagent["status"], registry.STALE_LABEL)
        table = registry.render_status(rows)
        self.assertIn("stale (auto-recheck on next dispatch)", table)
        self.assertIn("not set", table)
        self.assertEqual(registry.status_exit_code(rows), 1)

    def test_doctor_models_read_only_and_refresh(self):
        from tools import doctor
        path = registry.global_config_path(self.home)
        registry.write_scope(path, self.config("max"))
        registry.check(home=self.home, runner=codex_runner(), which=codex_which())
        registry.write_scope(path, self.config("low"))
        lock_before = registry.lock_path(home=self.home).read_text(encoding="utf-8")
        code, text = doctor.models_check(None, self.home)
        self.assertIn(registry.STALE_LABEL, text)
        self.assertEqual(code, 1)
        self.assertEqual(registry.lock_path(home=self.home).read_text(encoding="utf-8"), lock_before)
        # refresh re-runs the checks with the real CLI path, so inject it through registry.check
        original = registry.check
        registry.check = lambda root=None, home=None: original(
            root=root, home=home, runner=codex_runner(), which=codex_which())
        try:
            code, text = doctor.models_check(None, self.home, refresh=True)
        finally:
            registry.check = original
        self.assertEqual(code, 0)
        self.assertIn("verified", text)


class WizardPresentationTests(ConfigTestBase):
    def run_wizard(self, answers, *args):
        answers = iter(answers)
        return quiet(model_setup.main, ["--home", str(self.home), *args],
                     runner=codex_runner(), which=codex_which(),
                     input_fn=lambda prompt="": next(answers))

    def test_number_or_id_blank_keep_and_dash_clear(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        code, out, _ = self.run_wizard([
            "2", "high",     # codex orchestrator: list entry 2 (gpt-6-luna), effort high
            "",              # codex subagent: blank keeps gpt-6-luna:max
            "", "", "", "", "", "", "", "",   # remaining platforms, both roles skipped
            "y",
        ], "--platform", "codex")
        self.assertEqual(code, 0, out)
        config = registry.load_config(home=self.home)
        self.assertEqual(config["codex"]["orchestrator"]["model"], "gpt-6-luna")
        self.assertEqual(config["codex"]["subagent"]["effort"], "max")

    def test_dash_clears_a_scope_value(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        code, out, _ = self.run_wizard([
            "", "-", "y",
        ], "--platform", "codex")
        # Nothing is configured any more, so the check exit code is 1 (same rule as `check`).
        self.assertEqual(code, 1, out)
        self.assertIn("no models configured", out)
        self.assertNotIn("subagent", registry.load_config(home=self.home).get("codex", {}))

    def test_fixed_profile_and_full_id_messages(self):
        catalog = {"platform": "antigravity", "status": "ok", "detail": "x", "models": [
            {"id": "gemini-4-carbon-high", "display": "Gemini 4 Carbon (High)", "efforts": ["high"],
             "default_effort": None, "fixed_effort": True},
            {"id": "gemini-pro-orchestrator", "display": "Orchestrator", "efforts": None,
             "default_effort": None, "fixed_effort": True},
        ]}
        lines = []
        effort = model_setup._ask_effort("antigravity orchestrator", "gemini-4-carbon-high",
                                         catalog, None, lambda p="": "", lines.append)
        self.assertIsNone(effort)
        self.assertIn("effort is part of the model id", "\n".join(lines))
        self.assertNotIn("fixed by this profile", "\n".join(lines))
        lines.clear()
        effort = model_setup._ask_effort("antigravity orchestrator", "gemini-pro-orchestrator",
                                         catalog, None, lambda p="": "", lines.append)
        self.assertIsNone(effort)
        self.assertIn("this profile has a fixed effort", "\n".join(lines))

    def test_effort_prompt_lists_allowed_values(self):
        catalog = codex_runner() and registry.list_models("codex", runner=codex_runner(), which=codex_which())
        prompts = []
        answers = iter(["max"])
        model_setup._ask_effort("codex subagent", "gpt-6-luna", catalog, None,
                                lambda prompt="": (prompts.append(prompt), next(answers))[1], lambda t: None)
        self.assertIn("low, medium, high, xhigh, max", prompts[0])

    def test_non_tty_without_set_prints_guidance_and_exits_one(self):
        from unittest import mock
        with mock.patch.object(model_setup, "_stdin_is_tty", return_value=False):
            code, out, err = quiet(model_setup.main, ["--home", str(self.home)],
                                   runner=codex_runner(), which=codex_which())
        self.assertEqual(code, 1)
        self.assertIn("--show", err)
        self.assertFalse(registry.global_config_path(self.home).exists())

    def test_show_prints_effective_table_without_cli(self):
        registry.write_scope(registry.global_config_path(self.home),
                             {"codex": {"subagent": {"model": "gpt-6-luna", "effort": "max"}}})
        runner = codex_runner()
        code, out, _ = quiet(model_setup.main, ["--show", "--home", str(self.home)],
                             runner=runner, which=codex_which())
        self.assertEqual(code, 0)
        self.assertIn("gpt-6-luna", out)
        self.assertIn("PLATFORM", out)
        self.assertEqual(runner.calls, [])

    def test_scope_prompt_appears_only_with_root(self):
        prompts = []
        answers = iter(["2", "", "", "", "", "", "", "", "", "", "n"])
        def fake_input(prompt=""):
            prompts.append(prompt)
            return next(answers)
        code, out, _ = quiet(model_setup.main, ["--root", str(self.root), "--home", str(self.home),
                                                 "--platform", "codex"],
                             runner=codex_runner(), which=codex_which(), input_fn=fake_input)
        self.assertTrue(any(p.startswith("Scope:") for p in prompts))
        self.assertFalse(registry.project_config_path(self.root).exists())


class EndOfInputTests(ConfigTestBase):
    def answers_then_eof(self, answers):
        pending = iter(answers)

        def input_fn(prompt=""):
            try:
                return next(pending)
            except StopIteration:
                raise EOFError
        return input_fn

    def assert_skipped_without_writing(self, input_fn):
        code_path = registry.global_config_path(self.home)
        out_stream, err_stream = io.StringIO(), io.StringIO()
        with redirect_stdout(out_stream), redirect_stderr(err_stream):
            result = model_setup.interactive_setup(
                root=self.root, home=self.home, runner=codex_runner(), which=codex_which(),
                input_fn=input_fn)
        self.assertIs(result, False)
        self.assertIn("model wizard skipped", out_stream.getvalue())
        self.assertNotIn("Traceback", out_stream.getvalue() + err_stream.getvalue())
        self.assertFalse(code_path.exists())
        self.assertFalse(registry.project_config_path(self.root).exists())

    def test_eof_at_scope_question_skips_wizard(self):
        self.assert_skipped_without_writing(self.answers_then_eof([]))

    def test_eof_mid_wizard_skips_and_writes_nothing(self):
        # Scope "global", then EOF at the first model question.
        self.assert_skipped_without_writing(self.answers_then_eof(["1"]))

    def test_eof_mid_wizard_after_a_model_choice_still_writes_nothing(self):
        # Scope "global", choose codex orchestrator model 1, then EOF before the save question.
        self.assert_skipped_without_writing(self.answers_then_eof(["1", "1"]))

    def test_keyboard_interrupt_is_not_swallowed(self):
        def input_fn(prompt=""):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            quiet(model_setup.interactive_setup, root=self.root, home=self.home,
                  runner=codex_runner(), which=codex_which(), input_fn=input_fn)


class OverrideRunnerTests(ConfigTestBase):
    def test_plan_reports_override_source(self):
        from tools import agent_runner

        class Registry:
            def __init__(self):
                self.overrides = []

            def resolve(self, platform, role, *, root):
                return {"model": "gpt-6-sol", "effort": "low"}

            def resolve_override(self, platform, model, effort=None):
                self.overrides.append((platform, model, effort))
                return {"model": model, "effort": effort, "status": "verified"}

        reg = Registry()
        plan = agent_runner.describe_plan("codex", "subagent", "hi", root=self.root,
                                          transport="cli", registry=reg, model="gpt-6-luna", effort="max")
        self.assertEqual((plan["model"], plan["effort"], plan["model_source"]), ("gpt-6-luna", "max", "override"))
        self.assertEqual(reg.overrides, [("codex", "gpt-6-luna", "max")])
        plan = agent_runner.describe_plan("codex", "subagent", "hi", root=self.root,
                                          transport="cli", registry=reg)
        self.assertEqual((plan["model"], plan["model_source"]), ("gpt-6-sol", "config"))
        plan = agent_runner.describe_plan("codex", "subagent", "hi", root=self.root,
                                          transport="cli", registry=reg, effort="high")
        self.assertEqual(reg.overrides[-1], ("codex", "gpt-6-sol", "high"))
        self.assertEqual(plan["model_source"], "override")


if __name__ == "__main__":
    unittest.main()
