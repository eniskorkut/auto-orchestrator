#!/usr/bin/env python3
"""Single read-only command entry point for the web-research skill."""

from __future__ import annotations

import importlib.util
import os
import runpy
import sys
import tempfile
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parent.parent
PLATFORM_ENTRY = SKILL_ROOT / "scripts" / "platform_connectors" / "run.py"
RECENT_ENTRY = SKILL_ROOT / "scripts" / "last30days.py"

USAGE = """Usage:
  python3 scripts/web_research.py platform channels
  python3 scripts/web_research.py platform read PLATFORM_URL [arguments]
  python3 scripts/web_research.py platform CHANNEL ACTION [arguments]
  python3 scripts/web_research.py recent [research arguments]

Platform reads are forced to the public-web backend. Authenticated browser
fallback and account-changing actions are blocked by this entry point.
"""
RECENT_HELP = """Usage:
  python3 scripts/web_research.py recent [options] QUERY

Run public, read-only web research across the bundled source adapters.
Use --quick for a compact pass. See references/research-runbook.md for examples.
This route requires Python 3.12 or newer and runs with an isolated temporary home.
"""

MUTATING_ACTIONS = {
    "add", "block", "clear", "comment", "configure", "delete", "doctor",
    "edit", "favorite", "follow", "install", "like", "login", "logout",
    "manage", "message", "post", "publish", "remove", "reply", "save",
    "reset", "send", "set", "setup", "share", "status", "submit",
    "unfollow", "uninstall", "update", "vote",
}
READ_ONLY_ACTIONS = {"jobs", "read", "search"}
SENSITIVE_FLAGS = {
    "--auth", "--authenticated", "--browser", "--browser-cookies", "--cookies",
    "--from-browser", "--login", "--session", "--use-browser-cookies",
}
RECENT_ADMIN_COMMANDS = {"doctor", "library", "queue", "setup", "watch"}
RECENT_ADMIN_FLAGS = {
    "--allow-browser-cookies", "--diagnose", "--preflight", "--github-poll", "--github-start",
    "--install-hooks", "--publish", "--publish-html", "--read-browser",
    "--reddit-session", "--resolve-browser-consent", "--store-key",
    "--use-recorded-browser-consent",
}
RECENT_UNSAFE_OPTIONS = {
    "--plan", "--resolve-save-dir", "--save-suffix", "--synthesis-file",
}
RECENT_UNSAFE_OPTION_MARKERS = (
    "--auth", "--browser", "--cache", "--config", "--cookie", "--credential",
    "--library", "--memory", "--netrc", "--password", "--profile", "--secret",
    "--session", "--token",
)
PLATFORM_DEPENDENCIES = {
    "requests": "requests",
    "loguru": "loguru",
    "yaml": "PyYAML",
    "yt_dlp": "yt-dlp",
}
SAFE_PROCESS_ENV = {
    "PATH", "HOME", "USER", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL",
    "LC_CTYPE", "TZ", "TERM", "NO_COLOR", "PYTHONIOENCODING",
    "PYTHONUNBUFFERED", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
}


def _exec_entry(entry: Path, arguments: list[str], route: str) -> None:
    if not entry.is_file():
        print(f"Web Research runtime file is missing: {entry}", file=sys.stderr)
        raise SystemExit(2)
    old_argv = sys.argv
    old_path = list(sys.path)
    try:
        sys.argv = [f"web-research {route}", *arguments]
        sys.path.insert(0, str(entry.parent))
        namespace = runpy.run_path(str(entry), run_name=f"_web_research_{route}")
        entry_main = namespace.get("main")
        if not callable(entry_main):
            print(f"Web Research entry point has no main(): {entry}", file=sys.stderr)
            raise SystemExit(2)
        result = entry_main(arguments) if route == "platform" else entry_main()
        if isinstance(result, int) and result != 0:
            raise SystemExit(result)
    finally:
        sys.argv = old_argv
        sys.path[:] = old_path


def _sanitize_public_environment(home_override: str | None = None) -> None:
    safe_environment = {
        name: value for name, value in os.environ.items() if name in SAFE_PROCESS_ENV
    }
    if home_override is not None:
        safe_environment["HOME"] = home_override
    os.environ.clear()
    os.environ.update(safe_environment)
    os.environ.update({
        "NETRC": os.devnull,
        "WEB_RESEARCH_PUBLIC_ONLY": "1",
        "FROM_BROWSER": "off",
        "BROWSER_CONSENT": "false",
        "REDDIT_BROWSER_CONSENT": "false",
        "REDDIT_FROM_BROWSER": "",
        "AGENTCOOKIE": "off",
        "BROWSER_CDP_URL": "",
    })


def _run_platform_entry(arguments: list[str]) -> None:
    # Platform connectors do not need user configuration, cookies, or credentials.
    with tempfile.TemporaryDirectory(prefix="web-research-") as isolated_home:
        _sanitize_public_environment(isolated_home)
        _exec_entry(PLATFORM_ENTRY, arguments, "platform")


def _run_recent_entry(arguments: list[str]) -> None:
    # The engine must not see provider auth files or config under the real home.
    # Persistent history is intentionally not auto-discovered by this skill.
    with tempfile.TemporaryDirectory(prefix="web-research-") as isolated_home:
        _sanitize_public_environment(isolated_home)
        os.environ["LAST30DAYS_CONFIG_DIR"] = ""
        os.environ["LAST30DAYS_TRUST_PROJECT_CONFIG"] = "false"
        os.environ["LAST30DAYS_SKIP_KEYCHAIN"] = "1"
        safe_arguments = list(arguments)
        if "--no-browser-cookies" not in safe_arguments:
            safe_arguments.append("--no-browser-cookies")
        _exec_entry(RECENT_ENTRY, safe_arguments, "recent")


def _platform(arguments: list[str]) -> None:
    if not arguments or arguments[0] in {"-h", "--help"}:
        print(USAGE)
        return

    command = arguments[0].lower()
    if any(arg.split("=", 1)[0].lower() in SENSITIVE_FLAGS for arg in arguments):
        print("Authenticated browser, cookie, and session access is disabled.", file=sys.stderr)
        raise SystemExit(2)
    if command in MUTATING_ACTIONS:
        print("Only read-only public research actions are available.", file=sys.stderr)
        raise SystemExit(2)

    if command == "channels":
        if len(arguments) != 1:
            print("platform channels accepts no extra arguments.", file=sys.stderr)
            raise SystemExit(2)
        _check_platform_dependencies()
        _run_platform_entry(arguments)

    if command == "read":
        if len(arguments) < 2:
            print("platform read requires a URL", file=sys.stderr)
            raise SystemExit(2)
        forwarded = list(arguments)
    else:
        if len(arguments) < 2:
            print("platform requires a channel and a read/search action", file=sys.stderr)
            raise SystemExit(2)
        action = arguments[1].lower()
        if action in MUTATING_ACTIONS or action not in READ_ONLY_ACTIONS:
            print("Only approved read-only public research actions are available.", file=sys.stderr)
            raise SystemExit(2)
        forwarded = list(arguments)

    backends: list[str] = []
    index = 0
    while index < len(forwarded):
        argument = forwarded[index]
        if argument == "--backend":
            if index + 1 >= len(forwarded):
                print("--backend requires a value", file=sys.stderr)
                raise SystemExit(2)
            backends.append(forwarded[index + 1])
            index += 2
            continue
        if argument.startswith("--backend="):
            backends.append(argument.split("=", 1)[1])
        index += 1

    if not backends:
        forwarded.extend(["--backend", "public-web"])
    elif len(backends) != 1 or backends[0] != "public-web":
        print("Platform research must use --backend public-web.", file=sys.stderr)
        raise SystemExit(2)

    _check_platform_dependencies()
    _run_platform_entry(forwarded)


def _check_platform_dependencies() -> None:
    missing = [
        distribution
        for module, distribution in PLATFORM_DEPENDENCIES.items()
        if importlib.util.find_spec(module) is None
    ]
    if missing:
        print(
            "Missing Python dependencies for the bundled platform connectors: "
            + ", ".join(missing)
            + ". See scripts/platform_connectors/requirements.txt. Nothing was installed.",
            file=sys.stderr,
        )
        raise SystemExit(3)


def _recent(arguments: list[str]) -> None:
    if arguments in (["-h"], ["--help"]):
        print(RECENT_HELP)
        return
    if any(arg.lower() in RECENT_ADMIN_COMMANDS for arg in arguments):
        print("Setup, diagnostics, library administration, and publishing are disabled here.", file=sys.stderr)
        raise SystemExit(2)
    if any(arg.split("=", 1)[0].lower() in SENSITIVE_FLAGS for arg in arguments):
        print("Authenticated browser, cookie, and session access is disabled.", file=sys.stderr)
        raise SystemExit(2)
    unsafe_options = [
        arg.split("=", 1)[0].lower()
        for arg in arguments
        if arg.startswith("-")
        and arg != "--no-browser-cookies"
        and (
            arg.split("=", 1)[0].lower() in RECENT_UNSAFE_OPTIONS
            or any(
                arg.split("=", 1)[0].lower().startswith(marker)
                for marker in RECENT_UNSAFE_OPTION_MARKERS
            )
        )
    ]
    if unsafe_options:
        print("Local configuration, credential, browser, and session inputs are disabled.", file=sys.stderr)
        raise SystemExit(2)
    if any(arg.split("=", 1)[0].lower() in RECENT_ADMIN_FLAGS for arg in arguments):
        print("This entry point is limited to read-only research.", file=sys.stderr)
        raise SystemExit(2)
    if sys.version_info < (3, 12):
        print("Recent research requires Python 3.12 or newer. Run this route with python3.12.", file=sys.stderr)
        raise SystemExit(2)

    _run_recent_entry(arguments)


def main(argv: list[str] | None = None) -> None:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] in {"-h", "--help"}:
        print(USAGE)
        return

    route, *rest = arguments
    if route == "platform":
        _platform(rest)
    elif route == "recent":
        _recent(rest)
    else:
        print(USAGE, file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
