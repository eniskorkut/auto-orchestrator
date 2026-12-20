#!/usr/bin/env python3
"""Per-platform orchestrator/subagent model configuration (stdlib only).

Two TOML files hold ``{platform: {role: {model, effort}}}``:

* global:  ``<home>/.auto-orchestrator/models.toml``
* project: ``<root>/.auto-orchestrator/models.toml``

A project role entry replaces the global role entry entirely. ``check`` asks
each CLI for its own model catalog (no model is called, no tokens are spent),
classifies every configured role as verified / unverified / invalid and stores
the result in ``models.lock.json``. ``resolve`` is the dispatch gate: it only
returns a model whose lock entry is verified and still matches the config.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

try:
    from tools.capabilities import _default_runner
    from tools.run_owner import atomic_write_json
except ModuleNotFoundError:
    from capabilities import _default_runner  # type: ignore
    from run_owner import atomic_write_json  # type: ignore

# ``_default_runner`` applies ``_clean_probe_env`` (API keys stripped) itself.

PLATFORMS = ("codex", "opencode", "claude", "antigravity", "cursor")
ROLES = ("orchestrator", "subagent")
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")

CONFIG_DIR = ".auto-orchestrator"
CONFIG_NAME = "models.toml"
LOCK_NAME = "models.lock.json"

_BINARIES = {
    "codex": ("codex",),
    "opencode": ("opencode",),
    "cursor": ("agent", "cursor-agent"),
    "antigravity": ("agy",),
    "claude": ("claude",),
}
_LIST_ARGS = {
    "codex": ("debug", "models"),
    "opencode": ("models",),
    "cursor": ("models",),
    "antigravity": ("models",),
}
_MISSING_DETAIL = {
    "codex": "codex CLI not found on PATH; install the Codex CLI and sign in, then re-run model_setup",
    "opencode": "opencode CLI not found on PATH; install OpenCode, then re-run model_setup",
    "cursor": "Cursor Agent CLI (agent) not found on PATH; install it and run `agent login`, then re-run model_setup",
    "antigravity": "Antigravity CLI (agy) not found on PATH; install the Antigravity CLI and sign in with your Google account, then re-run model_setup",
    "claude": "claude CLI not found on PATH; install Claude Code, then re-run model_setup (aliases are listed but not verified until then)",
}
_AUTH_DETAIL = {
    "cursor": "Cursor Agent is not signed in; run `agent login`, then re-run model_setup",
    "antigravity": "Antigravity CLI is not signed in; sign in with the Google account linked to Antigravity, then re-run model_setup",
}
_DEFAULT_AUTH_DETAIL = "CLI reports that sign-in is required; sign in to it, then re-run model_setup"

# Phrases that always mean "not signed in" for the CLIs that print them.
_EXPLICIT_AUTH_MARKERS = ("authentication required", "not logged in")
# Broader markers, only trusted when the command failed or printed no models.
_AUTH_MARKERS = (
    "not signed in",
    "login required",
    "please log in",
    "please login",
    "unauthorized",
    "run 'agent login'",
)

_CLAUDE_ALIASES = (
    "default", "best", "fable", "sonnet", "opus", "haiku", "opusplan",
    "sonnet[1m]", "opus[1m]",
    "claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
)
_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Antigravity (`agy models`) encodes reasoning effort as an id suffix
# (``gemini-4-carbon-high``). Longest suffix first so ``xhigh`` wins over ``high``.
_AGY_SUFFIX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_AGY_PROGRESS_PREFIXES = ("Fetching",)

_OPENCODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._/:\[\]+-]+$")
_LINE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:\[\]+-]*$")
_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?)")


class ModelConfigError(ValueError):
    """Raised for malformed configuration or a dispatch gate failure."""


# -- validation --------------------------------------------------------------

def _check_platform(platform: str) -> None:
    if platform not in PLATFORMS:
        raise ModelConfigError(
            f"unknown platform {platform!r}; expected one of {', '.join(PLATFORMS)}"
        )


def _check_role(role: str) -> None:
    if role not in ROLES:
        raise ModelConfigError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")


def _validate_model(value, where: str) -> str:
    if not isinstance(value, str):
        raise ModelConfigError(f"{where}.model must be a string")
    if not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ModelConfigError(f"{where}.model must be a non-empty model id without spaces")
    return value


def _validate_effort(value, where: str):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ModelConfigError(f"{where}.effort must be a string")
    if value not in EFFORTS:
        raise ModelConfigError(
            f"{where}.effort {value!r} is not one of {', '.join(EFFORTS)}"
        )
    return value


def _validate_scope(raw, source) -> dict:
    """Validate one parsed TOML document; return {platform: {role: entry}}."""
    result: dict = {}
    for platform, roles in raw.items():
        if platform not in PLATFORMS:
            raise ModelConfigError(
                f"{source}: unknown platform {platform!r}; expected one of {', '.join(PLATFORMS)}"
            )
        if not isinstance(roles, dict):
            raise ModelConfigError(f"{source}: [{platform}] must contain role tables")
        for role, entry in roles.items():
            if role not in ROLES:
                raise ModelConfigError(
                    f"{source}: [{platform}] unknown role {role!r}; expected one of {', '.join(ROLES)}"
                )
            where = f"{source}: {platform}.{role}"
            if not isinstance(entry, dict):
                raise ModelConfigError(
                    f'{where} must be an inline table such as {{ model = "...", effort = "..." }}'
                )
            unknown = sorted(set(entry) - {"model", "effort"})
            if unknown:
                raise ModelConfigError(f"{where} has unknown field(s): {', '.join(unknown)}")
            if "model" not in entry:
                raise ModelConfigError(f"{where} is missing 'model'")
            result.setdefault(platform, {})[role] = {
                "model": _validate_model(entry["model"], where),
                "effort": _validate_effort(entry.get("effort"), where),
            }
    return result


# -- config files ------------------------------------------------------------

def global_config_path(home=None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / CONFIG_DIR / CONFIG_NAME


def project_config_path(root) -> Path:
    return Path(root) / CONFIG_DIR / CONFIG_NAME


def read_scope(path) -> dict:
    """Read one config file without merging. Missing file -> empty dict."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        raw = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ModelConfigError(f"{path}: invalid model configuration: {exc}") from exc
    return _validate_scope(raw, str(path))


def load_config(root=None, home=None) -> dict:
    """Return ``{platform: {role: {model, effort, scope}}}`` with project overrides."""
    sources = [("global", global_config_path(home))]
    if root is not None:
        sources.append(("project", project_config_path(root)))
    merged: dict = {}
    for scope, path in sources:
        for platform, roles in read_scope(path).items():
            for role, entry in roles.items():
                merged.setdefault(platform, {})[role] = {
                    "model": entry["model"],
                    "effort": entry["effort"],
                    "scope": scope,
                }
    return merged


def _toml_string(value: str) -> str:
    # json.dumps quoting is valid TOML basic-string syntax for validated values.
    return json.dumps(value, ensure_ascii=False)


_TOML_HEADER = "# Managed by tools/model_registry.py and tools/model_setup.py."


def dump_config(data: dict) -> str:
    """Deterministic TOML for ``{platform: {role: {model, effort}}}``."""
    _validate_scope(data, "<memory>")
    blocks = [_TOML_HEADER]
    for platform in PLATFORMS:
        roles = data.get(platform)
        if not roles:
            continue
        lines = [f"[{platform}]"]
        for role in ROLES:
            entry = roles.get(role)
            if entry is None:
                continue
            fields = [f"model = {_toml_string(entry['model'])}"]
            if entry.get("effort") is not None:
                fields.append(f"effort = {_toml_string(entry['effort'])}")
            lines.append(f"{role} = {{ {', '.join(fields)} }}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def write_scope(path, data: dict) -> None:
    """Atomically replace one config file (tmp file + os.replace, UTF-8, LF)."""
    text = dump_config(data)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# -- lock file ---------------------------------------------------------------

def lock_path(root=None, home=None) -> Path:
    """Lock lives next to the most specific config that exists."""
    if root is not None and project_config_path(root).exists():
        return Path(root) / CONFIG_DIR / LOCK_NAME
    base = Path(home) if home is not None else Path.home()
    return base / CONFIG_DIR / LOCK_NAME


def _read_lock(path) -> dict:
    path = Path(path)
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -- catalogs ----------------------------------------------------------------

def _model(model_id, display, efforts, default, fixed) -> dict:
    return {
        "id": model_id,
        "display": display,
        "efforts": efforts,
        "default_effort": default,
        "fixed_effort": bool(fixed),
    }


def _result(platform, status, models, source, cli_version, detail) -> dict:
    return {
        "platform": platform,
        "status": status,
        "models": models,
        "source": source,
        "cli_version": cli_version,
        "detail": detail,
    }


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:300]
    return ""


def _probe_version(run, path: str):
    try:
        proc = run([path, "--version"], 10.0)
    except Exception:
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    for line in (_text(proc.stdout) + "\n" + _text(proc.stderr)).splitlines():
        match = _VERSION_RE.search(line)
        if match:
            return match.group(1)
    return None


def _has_auth(text: str, *, broad: bool) -> bool:
    lowered = text.lower()
    if any(marker in lowered for marker in _EXPLICIT_AUTH_MARKERS):
        return True
    return broad and any(marker in lowered for marker in _AUTH_MARKERS)


def _parse_codex(out: str):
    data = _extract_json(out)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return None
    models = []
    for item in data["models"]:
        if not isinstance(item, dict) or not isinstance(item.get("slug"), str) or not item["slug"]:
            continue
        efforts = None
        levels = item.get("supported_reasoning_levels")
        if isinstance(levels, list):
            names = [
                level["effort"]
                for level in levels
                if isinstance(level, dict) and isinstance(level.get("effort"), str)
            ]
            efforts = names or None
        default = item.get("default_reasoning_level")
        display = item.get("display_name")
        models.append(_model(
            item["slug"],
            display if isinstance(display, str) and display else item["slug"],
            efforts,
            default if isinstance(default, str) else None,
            False,
        ))
    return models


def _extract_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
        return value
    except ValueError:
        return None


def _parse_lines(out: str, id_re) -> list:
    models: list = []
    seen: set = set()
    for raw in out.splitlines():
        line = re.sub(r"\s*\((default|current)\)\s*$", "", raw.strip())
        line = re.sub(r"^[-*•]\s+", "", line)
        if not line:
            continue
        model_id, display = line, line
        if " - " in line:
            model_id, display = (part.strip() for part in line.split(" - ", 1))
        if " " in model_id or not id_re.match(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        models.append(_model(model_id, display or model_id, None, None, False))
    return models


def _split_agy_effort(model_id: str):
    """``gemini-4-carbon-high`` -> (``gemini-4-carbon``, ``high``); no suffix -> (None, None)."""
    for effort in sorted(_AGY_SUFFIX_EFFORTS, key=len, reverse=True):
        suffix = "-" + effort
        if model_id.endswith(suffix) and len(model_id) > len(suffix):
            return model_id[: -len(suffix)], effort
    return None, None


def _parse_agy(out: str) -> list:
    """Parse ``agy models`` rows of the form ``<id>TAB<display>``.

    Each suffixed id yields its own full-id entry (fixed effort) and contributes
    to a base-model entry whose efforts are derived from the suffixes seen.
    Ids without a suffix are fixed-effort profiles.
    """
    rows: list = []
    seen: set = set()
    for raw in out.splitlines():
        line = raw.strip()
        if not line or "\t" not in line:
            # Progress lines ("Fetching available models...") carry no tab.
            continue
        model_id, _, display = line.partition("\t")
        model_id, display = model_id.strip(), display.strip() or model_id.strip()
        if not model_id or " " in model_id or not _LINE_ID_RE.match(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        rows.append((model_id, display))

    bases: dict = {}
    group_efforts: dict = {}
    models: list = []
    for model_id, display in rows:
        base, effort = _split_agy_effort(model_id)
        if effort is None:
            models.append(_model(model_id, display, None, None, True))
            continue
        if base not in bases:
            stripped = re.sub(rf"\s*\({re.escape(effort)}\)\s*$", "", display, flags=re.IGNORECASE)
            bases[base] = _model(base, stripped or base, None, None, False)
            models.append(bases[base])
            group_efforts[base] = set()
        group_efforts[base].add(effort)
        models.append(_model(model_id, display, [effort], None, True))

    for base, model in bases.items():
        efforts = sorted(group_efforts[base], key=EFFORTS.index)
        model["efforts"] = efforts
        model["default_effort"] = "medium" if "medium" in efforts else None
    return models


def _claude_catalog(which, run) -> dict:
    """Claude Code has no model list, so the documented aliases are the catalog.

    Without the CLI the aliases are still listed (so they can be chosen), but the
    status is ``missing``: classify keeps every entry unverified until it is installed.
    """
    path = which("claude")
    models = [
        _model(alias, alias, list(_CLAUDE_EFFORTS), None, False)
        for alias in _CLAUDE_ALIASES
    ]
    if not path:
        return _result("claude", "missing", models, "static", None, _MISSING_DETAIL["claude"])
    version = _probe_version(run, str(path))
    detail = "documented aliases only (Claude Code has no model-list command); sign-in not checked"
    return _result("claude", "static", models, "static", version, detail)


def list_models(platform, *, runner=None, which=None, timeout=20.0) -> dict:
    """List one CLI's models without calling any model. Never raises on CLI failure."""
    _check_platform(platform)
    which = which or shutil.which
    run = runner or _default_runner
    if platform == "claude":
        return _claude_catalog(which, run)

    path = None
    name = _BINARIES[platform][0]
    for candidate in _BINARIES[platform]:
        found = which(candidate)
        if found:
            path, name = str(found), candidate
            break
    source = f"{name} {' '.join(_LIST_ARGS[platform])}"
    if path is None:
        return _result(platform, "missing", [], source, None, _MISSING_DETAIL[platform])

    cli_version = _probe_version(run, path)
    try:
        proc = run([path, *_LIST_ARGS[platform]], timeout)
    except Exception as exc:  # timeouts, OS errors, broken runners
        return _result(platform, "error", [], source, cli_version,
                       f"{source} failed: {exc.__class__.__name__}: {exc}")

    code = getattr(proc, "returncode", 1)
    out = _text(getattr(proc, "stdout", ""))
    err = _text(getattr(proc, "stderr", ""))
    combined = out + "\n" + err

    if platform in ("cursor", "antigravity") and _has_auth(combined, broad=False):
        return _result(platform, "auth_required", [], source, cli_version,
                       _AUTH_DETAIL.get(platform, _DEFAULT_AUTH_DETAIL))

    if platform == "codex":
        models = _parse_codex(out) if code == 0 else None
    elif platform == "opencode":
        models = _parse_lines(out, _OPENCODE_ID_RE) if code == 0 else None
    elif platform == "antigravity":
        models = _parse_agy(out) if code == 0 else None
    else:
        models = _parse_lines(out, _LINE_ID_RE) if code == 0 else None

    if not models:
        if _has_auth(combined, broad=True):
            return _result(platform, "auth_required", [], source, cli_version,
                           _AUTH_DETAIL.get(platform, _DEFAULT_AUTH_DETAIL))
        if code != 0:
            return _result(platform, "error", [], source, cli_version,
                           f"{source} exited {code}: {_first_line(err) or _first_line(out)}")
        return _result(platform, "error", [], source, cli_version,
                       f"no models could be parsed from `{source}` output")

    return _result(platform, "ok", models, source, cli_version,
                   f"{len(models)} model(s) listed by {name}")


# -- classification ----------------------------------------------------------

def _lookup_key(platform, model: str) -> str:
    if platform == "opencode" and "#" in model:
        return model.split("#", 1)[0]
    return model


def _find_model(catalog: dict, model: str):
    key = _lookup_key(catalog.get("platform"), model)
    for item in catalog.get("models") or []:
        if item.get("id") == key:
            return item
    return None


def classify(entry: dict, catalog: dict) -> tuple:
    """Return ``(status, reason)``; status is verified, unverified or invalid."""
    platform = catalog.get("platform", "?")
    catalog_status = catalog.get("status")
    model = entry.get("model") or ""
    effort = entry.get("effort")

    # Claude's aliases are known without its CLI, so only its "missing" case goes on to the alias checks.
    if catalog_status in ("auth_required", "error") or (catalog_status == "missing" and platform != "claude"):
        return "unverified", catalog.get("detail") or f"{platform} models could not be listed"

    if platform == "opencode" and "#" in model and not model.split("#", 1)[1]:
        return "invalid", f"model {model!r} has an empty #variant suffix"

    if effort is not None and effort not in EFFORTS:
        return "invalid", f"effort {effort!r} is not one of {', '.join(EFFORTS)}"

    found = _find_model(catalog, model)
    if found is None:
        ids = [item["id"] for item in catalog.get("models") or []]
        close = difflib.get_close_matches(_lookup_key(platform, model), ids, n=3, cutoff=0.5)
        hint = ", ".join(close) if close else "none"
        return "invalid", f"model {model!r} not offered by {platform}; closest: {hint}"

    efforts = found.get("efforts")
    if found.get("fixed_effort") and effort is not None:
        if efforts:
            return "invalid", f"effort is part of model id {model!r}; omit effort"
        return "invalid", "effort is fixed for this profile; omit effort"
    if effort is not None:
        if efforts is not None and effort not in efforts:
            return "invalid", (
                f"effort {effort!r} not offered by {model}; allowed: {', '.join(efforts)}"
            )
        if efforts is None:
            return "verified", f"effort not checkable on {platform}"

    if catalog_status == "missing":  # claude only: the alias is known, the CLI is not installed
        return "unverified", catalog.get("detail") or f"{platform} CLI not found on PATH"
    if catalog_status == "static":
        return "verified", "validated against documented aliases (no CLI list; sign-in not checked)"
    return "verified", f"listed by {platform} CLI"


def antigravity_model_arg(model: str, effort, catalog: dict) -> list:
    """argv fragment that selects ``model`` (and ``effort``) for ``agy``.

    * no effort -> ``["--model", model]``
    * fixed-effort id or profile with an effort -> ModelConfigError
    * base id + effort -> ``["--model", "<base>-<effort>"]`` when that full id is
      in the catalog, otherwise ``["--model", base, "--effort", effort]``.
    Pure: the catalog is passed in and nothing is run.
    """
    if effort is None:
        return ["--model", model]
    found = _find_model(catalog, model)
    if found is not None and found.get("fixed_effort"):
        raise ModelConfigError(f"effort is fixed for {model!r}; omit effort")
    full = f"{model}-{effort}"
    if any(item.get("id") == full for item in catalog.get("models") or []):
        return ["--model", full]
    return ["--model", model, "--effort", effort]


# -- check / resolve ---------------------------------------------------------

def check(root=None, home=None, *, runner=None, which=None, platforms=None) -> dict:
    """Classify every configured role and persist the result in the lock file."""
    config = load_config(root=root, home=home)
    if platforms is None:
        selected = set(PLATFORMS)
    else:
        for platform in platforms:
            _check_platform(platform)
        selected = set(platforms)

    results: dict = {}
    checked_at = _now()
    for platform in PLATFORMS:
        if platform not in selected or platform not in config:
            continue
        catalog = list_models(platform, runner=runner, which=which)
        roles: dict = {}
        for role in ROLES:
            entry = config[platform].get(role)
            if entry is None:
                continue
            status, reason = classify(entry, catalog)
            matched = _find_model(catalog, entry["model"])
            roles[role] = {
                "model": entry["model"],
                "effort": entry["effort"],
                "status": status,
                "reason": reason,
                "display": matched["display"] if matched else entry["model"],
                "cli_version": catalog.get("cli_version"),
                "checked_at": checked_at,
            }
        if roles:
            results[platform] = roles

    if results:
        target = lock_path(root=root, home=home)
        lock = _read_lock(target)
        for platform, roles in results.items():
            lock[platform] = roles
        atomic_write_json(target, lock)
    return results


STALE_LABEL = "stale (auto-recheck on next dispatch)"


def _lock_record(lock: dict, platform: str, role: str):
    platform_lock = lock.get(platform)
    record = platform_lock.get(role) if isinstance(platform_lock, dict) else None
    return record if isinstance(record, dict) else None


def _lock_mismatch(record, entry: dict):
    """Why the lock cannot vouch for ``entry`` (None when it matches)."""
    if record is None:
        return "never checked"
    if record.get("model") != entry["model"] or record.get("effort") != entry["effort"]:
        return "configuration changed since last check"
    return None


def resolve(platform, role, root=None, home=None, *, auto_check=True, runner=None, which=None) -> dict:
    """Dispatch gate: return the model only when its lock entry is verified.

    With ``auto_check`` (default) a missing, stale or unverified lock entry is
    re-checked for this platform first. The check is local (the CLI's own model
    list, no model call). The result is still refused unless it is verified.
    ``auto_check=False`` keeps the strict behaviour: never run a check here.
    """
    _check_platform(platform)
    _check_role(role)
    which = which or shutil.which
    config = load_config(root=root, home=home)
    entry = config.get(platform, {}).get(role)
    if entry is None:
        raise ModelConfigError(f"{platform}.{role} is not configured; run model_setup")

    record = _lock_record(_read_lock(lock_path(root=root, home=home)), platform, role)
    # A claude lock entry can say verified after the CLI was removed: look at PATH on every dispatch.
    cli_gone = platform == "claude" and not which("claude")
    needs_check = (
        record is None
        or _lock_mismatch(record, entry) is not None
        or record.get("status") != "verified"
        or cli_gone
    )
    if needs_check and auto_check:
        check(root=root, home=home, runner=runner, which=which, platforms=[platform])
        record = _lock_record(_read_lock(lock_path(root=root, home=home)), platform, role)

    if record is None:
        raise ModelConfigError(f"platform not verified; run model_setup ({platform}.{role}: never checked)")
    mismatch = _lock_mismatch(record, entry)
    if mismatch:
        raise ModelConfigError(f"platform not verified; run model_setup ({platform}.{role}: {mismatch})")
    if record.get("status") != "verified":
        raise ModelConfigError(
            f"platform not verified; run model_setup ({platform}.{role}: {record.get('reason') or record.get('status')})"
        )
    if cli_gone:
        raise ModelConfigError(
            f"platform not verified; run model_setup ({platform}.{role}: {_MISSING_DETAIL['claude']})"
        )
    return {"model": entry["model"], "effort": entry["effort"], "status": "verified"}


def resolve_override(platform, model, effort=None, *, runner=None, which=None) -> dict:
    """Validate a one-off ``model``/``effort`` against the live CLI list.

    Nothing is written to any config or lock file. Only a verified pair is
    returned; invalid, unverified (CLI missing or not signed in) pairs are refused.
    """
    _check_platform(platform)
    _validate_model(model, f"{platform} override")
    _validate_effort(effort, f"{platform} override")
    catalog = list_models(platform, runner=runner, which=which)
    status, reason = classify({"model": model, "effort": effort}, catalog)
    if status != "verified":
        raise ModelConfigError(f"{platform} override {model!r} refused ({status}): {reason}")
    return {"model": model, "effort": effort, "status": "verified"}


def status_rows(root=None, home=None) -> list:
    """One row per platform/role with the effective config and its lock state.

    Read-only: no CLI is run and the lock is not written. A configured entry
    whose lock is missing or older than the config is ``STALE_LABEL``.
    """
    config = load_config(root=root, home=home)
    lock = _read_lock(lock_path(root=root, home=home))
    rows = []
    for platform in PLATFORMS:
        for role in ROLES:
            row = {
                "platform": platform, "role": role, "model": None, "effort": None,
                "scope": None, "status": "not set", "reason": "", "checked_at": None,
            }
            entry = config.get(platform, {}).get(role)
            if entry is not None:
                row.update(model=entry["model"], effort=entry["effort"], scope=entry["scope"])
                record = _lock_record(lock, platform, role)
                mismatch = _lock_mismatch(record, entry)
                if mismatch:
                    row.update(status=STALE_LABEL, reason=mismatch)
                else:
                    row.update(status=record["status"], reason=record.get("reason") or "",
                               checked_at=record.get("checked_at"))
            rows.append(row)
    return rows


def status_exit_code(rows: list) -> int:
    """0 when every configured role is verified; 2 invalid; 1 otherwise."""
    configured = [row for row in rows if row["model"] is not None]
    if not configured:
        return 1
    statuses = {row["status"] for row in configured}
    if "invalid" in statuses:
        return 2
    if statuses - {"verified"}:
        return 1
    return 0


# -- output ------------------------------------------------------------------

def use_color(stream=None) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    stream = stream if stream is not None else sys.stdout
    isatty = getattr(stream, "isatty", None)
    return os.name != "nt" and bool(isatty and isatty())


def emit(text: str = "") -> None:
    """Print without crashing on consoles that cannot encode the text."""
    stream = sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    line = text + "\n"
    try:
        stream.write(line)
    except UnicodeEncodeError:
        stream.write(line.encode(encoding, errors="replace").decode(encoding, errors="replace"))
    stream.flush()


_COLORS = {"verified": "32", "unverified": "33", "invalid": "31"}
_STATUS_COLORS = _COLORS
_STALE_COLOR = "33"


def render_check(results: dict, *, color: bool = False) -> str:
    rows = [("PLATFORM", "ROLE", "MODEL", "EFFORT", "STATUS", "REASON")]
    for platform in PLATFORMS:
        for role in ROLES:
            record = results.get(platform, {}).get(role)
            if record is None:
                continue
            rows.append((
                platform, role, record["model"], record["effort"] or "-",
                record["status"], record["reason"],
            ))
    if len(rows) == 1:
        return "no models configured"
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    lines = []
    for index, row in enumerate(rows):
        cells = [row[i].ljust(widths[i]) for i in range(5)] + [row[5]]
        if index and color and row[4] in _COLORS:
            cells[4] = f"\033[{_COLORS[row[4]]}m{cells[4]}\033[0m"
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def render_status(rows: list, *, color: bool = False, show_unset: bool = True) -> str:
    """Table for ``status_rows``; unset slots are shown as ``not set`` unless hidden."""
    header = ("PLATFORM", "ROLE", "MODEL", "EFFORT", "SCOPE", "STATUS", "REASON")
    table = [header]
    for row in rows:
        if row["model"] is None and not show_unset:
            continue
        table.append((
            row["platform"], row["role"], row["model"] or "-", row["effort"] or "-",
            row["scope"] or "-", row["status"], row["reason"] or "",
        ))
    if len(table) == 1:
        return "no models configured; run model_setup to choose orchestrator and subagent models"
    widths = [max(len(line[i]) for line in table) for i in range(6)]
    lines = []
    for index, line in enumerate(table):
        cells = [line[i].ljust(widths[i]) for i in range(6)] + [line[6]]
        if index and color:
            code = _STATUS_COLORS.get(line[5], _STALE_COLOR if line[5] == STALE_LABEL else None)
            if code:
                cells[5] = f"\033[{code}m{cells[5]}\033[0m"
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def check_exit_code(results: dict) -> int:
    statuses = [
        record["status"] for roles in results.values() for record in roles.values()
    ]
    if "invalid" in statuses:
        return 2
    if "unverified" in statuses or not statuses:
        return 1
    return 0


# -- CLI ---------------------------------------------------------------------

def _cmd_check(args, runner, which) -> int:
    results = check(root=args.root, home=args.home, runner=runner, which=which)
    code = check_exit_code(results)
    if args.json:
        emit(json.dumps(results, indent=2, ensure_ascii=True))
    elif not results:
        emit("no models configured; run model_setup to choose orchestrator and subagent models")
    else:
        emit(render_check(results, color=use_color()))
    return code


def _cmd_list(args, runner, which) -> int:
    catalog = list_models(args.platform, runner=runner, which=which)
    if args.json:
        emit(json.dumps(catalog, indent=2, ensure_ascii=True))
    else:
        emit(f"{args.platform}: {catalog['status']} ({catalog['detail']})")
        if catalog["cli_version"]:
            emit(f"cli version: {catalog['cli_version']}")
        for item in catalog["models"]:
            efforts = ", ".join(item["efforts"]) if item["efforts"] else "unknown"
            extra = []
            if item["default_effort"]:
                extra.append(f"default {item['default_effort']}")
            if item["fixed_effort"]:
                extra.append("fixed effort")
            suffix = f" [{'; '.join(extra)}]" if extra else ""
            emit(f"  {item['id']}  ({item['display']})  efforts: {efforts}{suffix}")
    return 0 if catalog["status"] in ("ok", "static") else 1


def main(argv=None, *, runner=None, which=None) -> int:
    parser = argparse.ArgumentParser(description="Validate per-platform model configuration.")
    sub = parser.add_subparsers(dest="command", required=True)

    check_parser = sub.add_parser("check", help="validate configured models and write the lock file")
    check_parser.add_argument("--root", help="project root (enables project overrides)")
    check_parser.add_argument("--home", help="home directory for the global config")
    check_parser.add_argument("--json", action="store_true")

    list_parser = sub.add_parser("list", help="list one platform's models (no tokens spent)")
    list_parser.add_argument("platform", choices=PLATFORMS)
    list_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            return _cmd_check(args, runner, which)
        return _cmd_list(args, runner, which)
    except ModelConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
