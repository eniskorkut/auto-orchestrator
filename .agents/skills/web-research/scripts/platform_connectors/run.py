#!/usr/bin/env python3
"""Dispatch supported research commands to the bundled connector package."""

from __future__ import annotations

import sys
import importlib.util
from collections.abc import Sequence


def _public_only(args: list[str]) -> list[str]:
    backends: list[str] = []
    index = 0
    while index < len(args):
        argument = args[index]
        if argument == "--backend":
            if index + 1 >= len(args):
                raise ValueError("--backend requires a value")
            backends.append(args[index + 1])
            index += 2
            continue
        if argument.startswith("--backend="):
            backends.append(argument.split("=", 1)[1])
        if argument.split("=", 1)[0].lower() in {
            "--auth", "--authenticated", "--browser", "--browser-cookies",
            "--cookies", "--from-browser", "--login", "--session",
            "--use-browser-cookies",
        }:
            raise ValueError("Authenticated browser, cookie, and session access is disabled")
        index += 1

    if not backends:
        return [*args, "--backend", "public-web"]
    if len(backends) != 1 or backends[0] != "public-web":
        raise ValueError("Platform research must use one --backend public-web value")
    return args


HELP = """Usage: python scripts/platform_connectors/run.py <command>

Commands:
  channels                      List available connectors and actions
  read <url> [options]          Read a supported public platform URL
  <channel> <action> [args]     Run a connector action

This runner dispatches to the bundled Python package in-process.
"""

DEPENDENCIES = {"requests": "requests", "loguru": "loguru", "yaml": "PyYAML", "yt_dlp": "yt-dlp"}
READ_ONLY_ACTIONS = {"jobs", "read", "search"}


def _check_dependencies() -> bool:
    missing = [name for module, name in DEPENDENCIES.items() if importlib.util.find_spec(module) is None]
    if missing:
        sys.stderr.write(
            "Missing Python dependencies: " + ", ".join(missing)
            + ". See scripts/platform_connectors/requirements.txt; nothing was installed.\n"
        )
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if not args or args in (["-h"], ["--help"], ["help"]):
        sys.stdout.write(HELP)
        return 0

    if not _check_dependencies():
        return 3

    if args[0] == "channels":
        if len(args) != 1:
            sys.stderr.write("channels accepts no extra arguments.\n")
            return 2
    elif args[0] == "read":
        if len(args) < 2:
            sys.stderr.write("A URL is required for a public read.\n")
            return 2
        try:
            args = _public_only(args)
        except ValueError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 2
    else:
        from agent_reach.channels import get_all_channels
        from agent_reach.channels.base import find_action

        channel = next((item for item in get_all_channels() if item.name == args[0]), None)
        if channel is None or len(args) < 2:
            sys.stderr.write(HELP)
            return 2
        action = find_action(channel, args[1])
        if action is None:
            sys.stderr.write(f"Unknown action for public research: {args[0]} {args[1]}\n")
            return 2
        if not action.public_web:
            sys.stderr.write("This action is not available through the public-only route.\n")
            return 2
        if action.name.lower() not in READ_ONLY_ACTIONS:
            sys.stderr.write("This action is not approved for read-only public research.\n")
            return 2
        try:
            args = _public_only(args)
        except ValueError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 2

    from agent_reach.cli import main as source_main

    original_argv = sys.argv
    try:
        sys.argv = [original_argv[0], *args]
        source_main()
    finally:
        sys.argv = original_argv
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
