#!/usr/bin/env python3
"""Resolve private host aliases and run the public Paseo CLI against them."""

from __future__ import annotations

import argparse
import concurrent.futures
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from paseo_desktop_registry import (
    DesktopRegistryError,
    load_profiles,
    target_from_profile,
)


APP_NAME = "paseo-cross-host"
CONFIG_VERSION = 1
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RUN_WORKSPACE_RE = re.compile(r"(?m)^(?:Created|Using) workspace\s+(\S+)")

REMOTE_CONTEXT_ENV = frozenset(
    {
        "PASEO_ACTIVITY_TOKEN",
        "PASEO_AGENT_ID",
        "PASEO_BRANCH_NAME",
        "PASEO_SCRIPTNAME",
        "PASEO_TERMINAL_ACTIVITY_URL",
        "PASEO_TERMINAL_ID",
        "PASEO_WORKSPACE_ID",
        "PASEO_WORKTREE_PATH",
        "PASEO_WORKTREE_PORT",
    }
)
REMOTE_CONTEXT_PREFIXES = ("PASEO_CALLER_", "PASEO_PARENT_")

ALLOWED_TOP_LEVEL = {
    "agent",
    "archive",
    "attach",
    "chat",
    "clone",
    "delete",
    "heartbeat",
    "import",
    "inspect",
    "logs",
    "loop",
    "ls",
    "permit",
    "provider",
    "run",
    "schedule",
    "script",
    "send",
    "stop",
    "terminal",
    "wait",
    "workspace",
}

BLOCKED_TOP_LEVEL = {
    "daemon",
    "hooks",
    "hub",
    "onboard",
    "restart",
    "speech",
    "start",
    "status",
}


class CrossHostError(RuntimeError):
    """A user-actionable cross-host configuration or invocation error."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _config_dir() -> Path:
    override = os.environ.get("PASEO_CROSS_HOST_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return (
            Path(base) / APP_NAME
            if base
            else Path.home() / "AppData" / "Roaming" / APP_NAME
        )
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".config") / APP_NAME


def _registry_path() -> Path:
    return _config_dir() / "hosts.json"


def _empty_registry() -> dict[str, Any]:
    return {"version": CONFIG_VERSION, "hosts": {}}


def _read_registry() -> dict[str, Any]:
    path = _registry_path()
    if not path.exists():
        return _empty_registry()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CrossHostError(f"cannot read host registry {path}: {exc}") from exc
    if data.get("version") != CONFIG_VERSION or not isinstance(data.get("hosts"), dict):
        raise CrossHostError(f"unsupported or invalid host registry: {path}")
    return data


def _write_registry(data: dict[str, Any]) -> None:
    directory = _config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(directory, 0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".hosts.", suffix=".tmp", dir=directory)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, _registry_path())
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _validate_alias(alias: str) -> str:
    if not ALIAS_RE.fullmatch(alias):
        raise CrossHostError(
            "host alias must start with a letter or digit and contain only letters, digits, '.', '_' or '-'"
        )
    return alias


def _desktop_alias(label: Any, server_id: str, used: set[str]) -> str:
    candidate = label.strip() if isinstance(label, str) else ""
    candidate = re.sub(r"[^A-Za-z0-9._-]+", "-", candidate).strip("._-")
    if not candidate:
        candidate = f"host-{server_id[-8:]}"
    candidate = candidate[:64]
    if candidate not in used:
        return candidate
    suffix = f"-{server_id[-8:]}"
    base = candidate[: 64 - len(suffix)]
    unique = f"{base}{suffix}"
    counter = 2
    while unique in used:
        marker = f"-{counter}"
        unique = f"{base[: 64 - len(marker)]}{marker}"
        counter += 1
    return unique


def _desktop_records() -> tuple[dict[str, dict[str, Any]], str | None]:
    try:
        profiles, directory = load_profiles()
    except DesktopRegistryError as exc:
        raise CrossHostError(str(exc)) from exc
    hosts: dict[str, dict[str, Any]] = {}
    used: set[str] = set()
    for profile in profiles:
        server_id = profile["serverId"]
        alias = _desktop_alias(profile.get("label"), server_id, used)
        used.add(alias)
        hosts[alias] = {
            "credential": {"kind": "desktop", "value": server_id},
            "description": "",
            "tags": [],
            "repos": {},
            "created_at": profile.get("createdAt"),
            "updated_at": profile.get("updatedAt"),
            "source": "paseo-desktop",
            "_desktop_profile": profile,
        }
    return hosts, str(directory) if directory else None


def _combined_hosts() -> tuple[dict[str, Any], dict[str, dict[str, Any]], str | None]:
    registry = _read_registry()
    desktop, desktop_path = _desktop_records()
    by_server_id = {
        record["credential"]["value"]: (alias, record)
        for alias, record in desktop.items()
    }
    combined = dict(desktop)
    for alias, local in registry["hosts"].items():
        if not isinstance(local, dict):
            continue
        credential = local.get("credential")
        kind = credential.get("kind") if isinstance(credential, dict) else None
        server_id = credential.get("value") if kind == "desktop" else None
        native = by_server_id.get(server_id) if isinstance(server_id, str) else None
        if native:
            native_alias, native_record = native
            combined.pop(native_alias, None)
            merged = dict(native_record)
            for key in (
                "description",
                "tags",
                "repos",
                "created_at",
                "updated_at",
            ):
                if key in local:
                    merged[key] = local[key]
            combined[alias] = merged
        else:
            copied = dict(local)
            copied.setdefault("source", "local")
            combined[alias] = copied
    return registry, combined, desktop_path


def _persistable_host(record: dict[str, Any]) -> dict[str, Any]:
    return {
        key: record[key]
        for key in (
            "credential",
            "description",
            "tags",
            "repos",
            "created_at",
            "updated_at",
        )
        if key in record
    }


def _target_from_text(text: str, source: str) -> str:
    stripped = text.strip()
    if not stripped:
        raise CrossHostError(f"empty Paseo target in {source}")
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, str):
        stripped = payload.strip()
    elif isinstance(payload, dict):
        for key in ("url", "offerUrl", "pairingUrl", "target"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                stripped = value.strip()
                break
        else:
            raise CrossHostError(f"no pairing URL or target field found in {source}")
    if "\n" in stripped or "\r" in stripped:
        raise CrossHostError(f"invalid multiline Paseo target in {source}")
    if len(stripped) > 16384:
        raise CrossHostError(f"Paseo target in {source} is unexpectedly large")
    return stripped


def _credential_from_args(args: argparse.Namespace) -> dict[str, str]:
    supplied = sum(
        value is not None for value in (args.target, args.target_file, args.target_env)
    )
    if supplied > 1:
        raise CrossHostError(
            "choose only one of --target, --target-file, or --target-env"
        )
    if args.target is not None:
        return {"kind": "inline", "value": _target_from_text(args.target, "--target")}
    if args.target_file is not None:
        path = Path(args.target_file).expanduser().absolute()
        if not path.is_file():
            raise CrossHostError(f"target file does not exist: {path}")
        _target_from_text(path.read_text(encoding="utf-8"), str(path))
        return {"kind": "file", "value": str(path)}
    if args.target_env is not None:
        if not ENV_RE.fullmatch(args.target_env):
            raise CrossHostError("invalid environment variable name")
        value = os.environ.get(args.target_env)
        if value is None:
            raise CrossHostError(f"environment variable is not set: {args.target_env}")
        _target_from_text(value, args.target_env)
        return {"kind": "env", "value": args.target_env}
    if not sys.stdin.isatty():
        raise CrossHostError(
            "no target source provided; use --target-file or --target-env for non-interactive setup"
        )
    target = _target_from_text(
        getpass.getpass("Paseo host target: "), "interactive input"
    )
    return {"kind": "inline", "value": target}


def _resolve_target(record: dict[str, Any]) -> str:
    credential = record.get("credential")
    if not isinstance(credential, dict):
        raise CrossHostError("host credential is missing")
    kind = credential.get("kind")
    value = credential.get("value")
    if not isinstance(value, str):
        raise CrossHostError("host credential reference is invalid")
    if kind == "inline":
        return _target_from_text(value, "inline credential")
    if kind == "env":
        target = os.environ.get(value)
        if target is None:
            raise CrossHostError(
                f"required host environment variable is not set: {value}"
            )
        return _target_from_text(target, value)
    if kind == "file":
        path = Path(value).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CrossHostError(f"cannot read host target file {path}: {exc}") from exc
        return _target_from_text(text, str(path))
    if kind == "desktop":
        profile = record.get("_desktop_profile")
        if not isinstance(profile, dict):
            raise CrossHostError(
                "Paseo Desktop host is no longer available; refresh the host list"
            )
        try:
            return target_from_profile(profile)
        except DesktopRegistryError as exc:
            raise CrossHostError(str(exc)) from exc
    raise CrossHostError(f"unsupported host credential kind: {kind}")


def _target_kind(target: str) -> str:
    if "#offer=" in target and target.startswith("https://"):
        return "pairing-offer"
    if target.startswith("tcp://"):
        return "tcp"
    if target.startswith(("http://", "https://", "ws://", "wss://")):
        return "url"
    if ":" in target:
        return "direct"
    return "other"


def _require_host(
    alias: str, *, for_update: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    alias = _validate_alias(alias)
    registry, hosts, _ = _combined_hosts()
    record = hosts.get(alias)
    if not isinstance(record, dict):
        raise CrossHostError(f"unknown host alias: {alias}")
    if for_update:
        local = registry["hosts"].get(alias)
        if not isinstance(local, dict):
            local = _persistable_host(record)
            registry["hosts"][alias] = local
        record = local
    return registry, record


def _safe_host(alias: str, record: dict[str, Any], *, detail: bool) -> dict[str, Any]:
    credential = record.get("credential", {})
    kind = (
        credential.get("kind", "unknown") if isinstance(credential, dict) else "unknown"
    )
    safe: dict[str, Any] = {
        "alias": alias,
        "description": record.get("description", ""),
        "tags": record.get("tags", []),
        "credential_kind": kind,
        "source": record.get(
            "source", "paseo-desktop" if kind == "desktop" else "local"
        ),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }
    if detail:
        if kind in {"file", "env"}:
            safe["credential_reference"] = credential.get("value")
        elif kind == "desktop":
            safe["credential_reference"] = "<paseo-desktop-registry>"
        else:
            safe["credential_reference"] = "<stored-inline>"
        safe["repos"] = record.get("repos", {})
        try:
            safe["target_kind"] = _target_kind(_resolve_target(record))
        except CrossHostError as exc:
            safe["target_kind"] = "unavailable"
            safe["credential_error"] = str(exc)
    return safe


def _emit_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _paseo_binary() -> str:
    configured = os.environ.get("PASEO_BIN")
    if configured:
        resolved = shutil.which(configured)
        if resolved:
            return resolved
        path = Path(configured).expanduser()
        if path.is_file():
            return str(path)
        raise CrossHostError(
            f"PASEO_BIN does not resolve to an executable: {configured}"
        )
    resolved = shutil.which("paseo")
    if resolved:
        return resolved
    candidates = [
        Path("/Applications/Paseo.app/Contents/Resources/bin/paseo"),
        Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        / "Paseo"
        / "resources"
        / "bin"
        / "paseo.cmd",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise CrossHostError("paseo CLI was not found; install it or set PASEO_BIN")


def _redact(text: str, target: str) -> str:
    return text.replace(target, "<redacted-host-target>") if target else text


def _run_paseo(
    target: str | None,
    paseo_args: list[str],
    *,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if target is not None:
        for name in tuple(environment):
            if name in REMOTE_CONTEXT_ENV or name.startswith(REMOTE_CONTEXT_PREFIXES):
                environment.pop(name, None)
        environment["PASEO_HOST"] = target
    return subprocess.run(
        [_paseo_binary(), *paseo_args],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        timeout=timeout,
    )


def _command_uses_json(values: list[str]) -> bool:
    for index, value in enumerate(values):
        if value == "--json" or value == "--format=json":
            return True
        if value == "--format" and index + 1 < len(values):
            return values[index + 1] == "json"
    return False


def _run_command_index(values: list[str]) -> int | None:
    if values and values[0] == "run":
        return 0
    if len(values) > 1 and values[:2] == ["agent", "run"]:
        return 1
    return None


def _option_value(values: list[str], option: str) -> str | None:
    prefix = f"{option}="
    for index, value in enumerate(values):
        if value.startswith(prefix):
            candidate = value[len(prefix) :].strip()
            return candidate or None
        if value == option and index + 1 < len(values):
            candidate = values[index + 1].strip()
            return candidate or None
    return None


def _parse_json_document(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        raise CrossHostError("Paseo returned no JSON output")
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    candidates: list[tuple[int, Any]] = []
    for match in re.finditer(r"[\[{]", text):
        try:
            value, end = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        candidates.append((end - match.start(), value))
    if not candidates:
        raise CrossHostError("Paseo returned invalid JSON output")
    return max(candidates, key=lambda candidate: candidate[0])[1]


def _run_workspace_id(
    paseo_args: list[str], payload: dict[str, Any], stderr: str
) -> str | None:
    for key in ("workspaceId", "workspace_id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    workspace = payload.get("workspace")
    if isinstance(workspace, dict):
        value = workspace.get("id") or workspace.get("workspaceId")
        if isinstance(value, str) and value.strip():
            return value.strip()
    explicit = _option_value(paseo_args, "--workspace")
    if explicit:
        return explicit
    matches = RUN_WORKSPACE_RE.findall(stderr)
    return matches[-1] if matches else None


def _normalize_run_json(
    alias: str,
    paseo_args: list[str],
    completed: subprocess.CompletedProcess[str],
) -> dict[str, Any]:
    payload = _parse_json_document(completed.stdout)
    if not isinstance(payload, dict):
        raise CrossHostError("Paseo run returned JSON that is not an object")
    agent_id = payload.get("agentId") or payload.get("agent_id") or payload.get("id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise CrossHostError("Paseo run JSON did not include an agent ID")
    workspace_id = _run_workspace_id(paseo_args, payload, completed.stderr)
    if not workspace_id:
        raise CrossHostError(
            f"Paseo created agent {agent_id}, but its workspace ID could not be determined"
        )
    result: dict[str, Any] = {
        "host": alias,
        "agentId": agent_id.strip(),
        "workspaceId": workspace_id,
    }
    for key in ("status", "provider", "cwd", "title"):
        if key in payload:
            result[key] = payload[key]
    return result


def _should_normalize_run_json(values: list[str]) -> bool:
    run_index = _run_command_index(values)
    return (
        run_index is not None
        and _command_uses_json(values)
        and _option_value(values[run_index + 1 :], "--output-schema") is None
    )


def _passthrough_args(values: list[str]) -> list[str]:
    result = list(values)
    if result and result[0] == "--":
        result.pop(0)
    if not result:
        raise CrossHostError("missing Paseo command after '--'")
    if any(value == "--host" or value.startswith("--host=") for value in result):
        raise CrossHostError("do not pass --host; select the configured alias instead")
    command = result[0]
    if command in BLOCKED_TOP_LEVEL:
        raise CrossHostError(f"the local-only Paseo command '{command}' is blocked")
    if command not in ALLOWED_TOP_LEVEL:
        raise CrossHostError(
            f"unsupported Paseo command for cross-host execution: {command}"
        )
    return result


def _is_consequential(values: list[str]) -> bool:
    first = values[0]
    second = values[1] if len(values) > 1 else ""
    if first in {"archive", "delete", "stop"}:
        return True
    if first == "agent" and second in {
        "archive",
        "delete",
        "detach",
        "mode",
        "reload",
        "stop",
        "update",
    }:
        return True
    if first == "workspace" and second == "archive":
        return True
    if first == "terminal" and second not in {"ls", "capture"}:
        return True
    if first == "script" and second in {"start", "stop"}:
        return True
    if first in {"heartbeat", "loop"}:
        return True
    if first == "schedule" and second not in {"ls", "inspect", "logs"}:
        return True
    if first == "permit" and second not in {"ls", "inspect"}:
        return True
    if first == "chat" and second not in {"ls", "read"}:
        return True
    return False


def _agent_count(payload: Any) -> int | None:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        agents = payload.get("agents")
        if isinstance(agents, list):
            return len(agents)
        items = payload.get("items")
        if isinstance(items, list):
            return len(items)
    return None


def cmd_host_add(args: argparse.Namespace) -> int:
    alias = _validate_alias(args.alias)
    registry, hosts, _ = _combined_hosts()
    if alias in hosts and not args.force:
        raise CrossHostError(
            f"host alias already exists: {alias}; use --force to replace it"
        )
    credential = _credential_from_args(args)
    repos: dict[str, str] = {}
    for mapping in args.repo:
        key, separator, remote_path = mapping.partition("=")
        if not separator or not key or not remote_path:
            raise CrossHostError("repository mappings must use KEY=REMOTE_PATH")
        repos[key] = remote_path
    existing = registry["hosts"].get(alias, hosts.get(alias, {}))
    now = _utc_now()
    registry["hosts"][alias] = {
        "credential": credential,
        "description": args.description or "",
        "tags": sorted(set(args.tag)),
        "repos": repos,
        "created_at": existing.get("created_at", now)
        if isinstance(existing, dict)
        else now,
        "updated_at": now,
    }
    _write_registry(registry)
    result = _safe_host(alias, registry["hosts"][alias], detail=True)
    if args.json:
        _emit_json(result)
    else:
        print(f"saved host alias '{alias}' ({result['target_kind']})")
    return 0


def cmd_host_list(args: argparse.Namespace) -> int:
    _, hosts_by_alias, _ = _combined_hosts()
    hosts = [
        _safe_host(alias, record, detail=False)
        for alias, record in sorted(hosts_by_alias.items())
    ]
    if args.json:
        _emit_json(hosts)
    elif not hosts:
        print("No configured hosts.")
    else:
        for host in hosts:
            tags = ",".join(host["tags"]) or "-"
            description = host["description"] or "-"
            print(f"{host['alias']}\t{host['credential_kind']}\t{tags}\t{description}")
    return 0


def cmd_host_show(args: argparse.Namespace) -> int:
    _, record = _require_host(args.alias)
    safe = _safe_host(args.alias, record, detail=True)
    if args.json:
        _emit_json(safe)
    else:
        print(f"alias: {safe['alias']}")
        print(f"description: {safe['description'] or '-'}")
        print(f"tags: {', '.join(safe['tags']) or '-'}")
        print(f"credential: {safe['credential_kind']} ({safe['credential_reference']})")
        print(f"target kind: {safe['target_kind']}")
        print(f"repos: {len(safe['repos'])}")
    return 0


def cmd_host_remove(args: argparse.Namespace) -> int:
    alias = _validate_alias(args.alias)
    if not args.yes:
        raise CrossHostError("host removal requires --yes")
    registry, hosts, _ = _combined_hosts()
    if alias not in registry["hosts"]:
        if alias in hosts:
            raise CrossHostError(
                f"host '{alias}' is managed by Paseo Desktop; remove it in Paseo"
            )
        raise CrossHostError(f"unknown host alias: {alias}")
    was_desktop_override = (
        registry["hosts"][alias].get("credential", {}).get("kind") == "desktop"
    )
    del registry["hosts"][alias]
    _write_registry(registry)
    if args.json:
        _emit_json(
            {
                "removed": alias,
                "host_remains_in_paseo": was_desktop_override,
            }
        )
    else:
        if was_desktop_override:
            print(f"cleared local overrides for Paseo Desktop host '{alias}'")
        else:
            print(f"removed host alias '{alias}'")
    return 0


def cmd_path_set(args: argparse.Namespace) -> int:
    registry, record = _require_host(args.alias, for_update=True)
    repos = record.setdefault("repos", {})
    if not isinstance(repos, dict):
        raise CrossHostError(f"invalid repository mappings for host: {args.alias}")
    repos[args.key] = args.remote_path
    record["updated_at"] = _utc_now()
    _write_registry(registry)
    if args.json:
        _emit_json(
            {"alias": args.alias, "key": args.key, "remote_path": args.remote_path}
        )
    else:
        print(args.remote_path)
    return 0


def cmd_path_get(args: argparse.Namespace) -> int:
    _, record = _require_host(args.alias)
    repos = record.get("repos", {})
    remote_path = repos.get(args.key) if isinstance(repos, dict) else None
    if not isinstance(remote_path, str):
        raise CrossHostError(
            f"no remote path mapping for '{args.key}' on host '{args.alias}'"
        )
    if args.json:
        _emit_json({"alias": args.alias, "key": args.key, "remote_path": remote_path})
    else:
        print(remote_path)
    return 0


def cmd_path_remove(args: argparse.Namespace) -> int:
    registry, record = _require_host(args.alias, for_update=True)
    repos = record.get("repos", {})
    if not isinstance(repos, dict) or args.key not in repos:
        raise CrossHostError(
            f"no remote path mapping for '{args.key}' on host '{args.alias}'"
        )
    if not args.yes:
        raise CrossHostError("path removal requires --yes")
    del repos[args.key]
    record["updated_at"] = _utc_now()
    _write_registry(registry)
    if args.json:
        _emit_json({"alias": args.alias, "removed_key": args.key})
    else:
        print(f"removed path mapping '{args.key}' from '{args.alias}'")
    return 0


def _probe_one(alias: str, record: dict[str, Any], timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    try:
        target = _resolve_target(record)
        completed = _run_paseo(target, ["ls", "--global", "--json"], timeout=timeout)
        elapsed = round((time.monotonic() - started) * 1000)
        if completed.returncode != 0:
            message = _redact((completed.stderr or completed.stdout).strip(), target)
            return {
                "alias": alias,
                "reachable": False,
                "agent_count": None,
                "duration_ms": elapsed,
                "error": message[-1000:] or f"paseo exited {completed.returncode}",
            }
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return {
                "alias": alias,
                "reachable": True,
                "agent_count": None,
                "duration_ms": elapsed,
                "warning": "Paseo returned non-JSON output",
            }
        return {
            "alias": alias,
            "reachable": True,
            "agent_count": _agent_count(payload),
            "duration_ms": elapsed,
        }
    except (CrossHostError, OSError, subprocess.TimeoutExpired) as exc:
        return {
            "alias": alias,
            "reachable": False,
            "agent_count": None,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "error": str(exc),
        }


def cmd_probe(args: argparse.Namespace) -> int:
    _, hosts, _ = _combined_hosts()
    aliases = args.aliases or sorted(hosts)
    for alias in aliases:
        _validate_alias(alias)
        if alias not in hosts:
            raise CrossHostError(f"unknown host alias: {alias}")
    if not aliases:
        raise CrossHostError("no hosts configured")
    workers = min(max(1, args.workers), len(aliases))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            alias: executor.submit(_probe_one, alias, hosts[alias], args.timeout)
            for alias in aliases
        }
        results = [futures[alias].result() for alias in aliases]
    if args.json:
        _emit_json(results)
    else:
        for result in results:
            state = "reachable" if result["reachable"] else "unreachable"
            count = result["agent_count"] if result["agent_count"] is not None else "-"
            detail = result.get("error") or result.get("warning") or ""
            print(f"{result['alias']}\t{state}\tagents={count}\t{detail}")
    return 0 if all(result["reachable"] for result in results) else 1


def cmd_exec(args: argparse.Namespace) -> int:
    _, record = _require_host(args.alias)
    target = _resolve_target(record)
    paseo_args = _passthrough_args(args.paseo_args)
    if _is_consequential(paseo_args) and not args.allow_destructive:
        raise CrossHostError(
            "this operation changes or removes remote state; retry with --allow-destructive "
            "only after confirming the exact host and target"
        )
    try:
        completed = _run_paseo(target, paseo_args, timeout=args.timeout)
    except subprocess.TimeoutExpired as exc:
        raise CrossHostError(
            f"remote Paseo command timed out after {args.timeout}s"
        ) from exc
    if completed.returncode == 0 and _should_normalize_run_json(paseo_args):
        _emit_json(_normalize_run_json(args.alias, paseo_args, completed))
        return 0
    if completed.stdout:
        sys.stdout.write(_redact(completed.stdout, target))
    if completed.stderr:
        sys.stderr.write(_redact(completed.stderr, target))
    return completed.returncode


def cmd_doctor(args: argparse.Namespace) -> int:
    registry, hosts, desktop_path = _combined_hosts()
    desktop_hosts = sum(
        record.get("source") == "paseo-desktop" for record in hosts.values()
    )
    checks: dict[str, Any] = {
        "registry": str(_registry_path()),
        "configured_hosts": len(hosts),
        "local_registry_hosts": len(registry["hosts"]),
        "paseo_desktop_hosts": desktop_hosts,
        "paseo_desktop_registry": desktop_path,
        "paseo_binary": None,
        "paseo_version": None,
        "capabilities": {},
        "ok": False,
    }
    try:
        checks["paseo_binary"] = _paseo_binary()
        version = _run_paseo(None, ["--version"], timeout=args.timeout)
        checks["paseo_version"] = version.stdout.strip() or None
        for command in ("ls", "run", "send", "inspect", "workspace", "script"):
            completed = _run_paseo(None, [command, "--help"], timeout=args.timeout)
            text = completed.stdout + completed.stderr
            checks["capabilities"][command] = completed.returncode == 0 and (
                command in {"workspace", "script"} or "--host" in text
            )
        checks["ok"] = version.returncode == 0 and all(checks["capabilities"].values())
    except (CrossHostError, OSError, subprocess.TimeoutExpired) as exc:
        checks["error"] = str(exc)
    if args.json:
        _emit_json(checks)
    else:
        print(f"registry: {checks['registry']}")
        print(f"configured hosts: {checks['configured_hosts']}")
        print(f"Paseo Desktop hosts: {checks['paseo_desktop_hosts']}")
        print(f"paseo: {checks['paseo_binary'] or 'not found'}")
        print(f"version: {checks['paseo_version'] or 'unknown'}")
        print(f"compatible: {'yes' if checks['ok'] else 'no'}")
        if checks.get("error"):
            print(f"error: {checks['error']}")
    return 0 if checks["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resolve private aliases and run Paseo across hosts."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    host_parser = subparsers.add_parser(
        "host", help="Discover Paseo Desktop hosts and manage local aliases"
    )
    host_subparsers = host_parser.add_subparsers(dest="host_command", required=True)

    add = host_subparsers.add_parser("add", help="Add or replace a host alias")
    add.add_argument("alias")
    add.add_argument(
        "--target", help="Inline target; avoid in shell history and agent calls"
    )
    add.add_argument(
        "--target-file", help="File containing a raw target or pairing JSON"
    )
    add.add_argument("--target-env", help="Environment variable containing the target")
    add.add_argument("--description")
    add.add_argument("--tag", action="append", default=[])
    add.add_argument("--repo", action="append", default=[], metavar="KEY=REMOTE_PATH")
    add.add_argument("--force", action="store_true")
    add.add_argument("--json", action="store_true")
    add.set_defaults(handler=cmd_host_add)

    list_hosts = host_subparsers.add_parser(
        "list", help="List Paseo Desktop hosts and local aliases without targets"
    )
    list_hosts.add_argument("--json", action="store_true")
    list_hosts.set_defaults(handler=cmd_host_list)

    show = host_subparsers.add_parser("show", help="Show one redacted host record")
    show.add_argument("alias")
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=cmd_host_show)

    remove = host_subparsers.add_parser("remove", help="Remove a local alias")
    remove.add_argument("alias")
    remove.add_argument("--yes", action="store_true")
    remove.add_argument("--json", action="store_true")
    remove.set_defaults(handler=cmd_host_remove)

    path_set = host_subparsers.add_parser("path-set", help="Set a remote project path")
    path_set.add_argument("alias")
    path_set.add_argument("key")
    path_set.add_argument("remote_path")
    path_set.add_argument("--json", action="store_true")
    path_set.set_defaults(handler=cmd_path_set)

    path_get = host_subparsers.add_parser(
        "path-get", help="Resolve a remote project path"
    )
    path_get.add_argument("alias")
    path_get.add_argument("key")
    path_get.add_argument("--json", action="store_true")
    path_get.set_defaults(handler=cmd_path_get)

    path_remove = host_subparsers.add_parser(
        "path-remove", help="Remove a remote project path"
    )
    path_remove.add_argument("alias")
    path_remove.add_argument("key")
    path_remove.add_argument("--yes", action="store_true")
    path_remove.add_argument("--json", action="store_true")
    path_remove.set_defaults(handler=cmd_path_remove)

    probe = subparsers.add_parser("probe", help="Probe configured hosts concurrently")
    probe.add_argument("aliases", nargs="*")
    probe.add_argument("--timeout", type=float, default=15.0)
    probe.add_argument("--workers", type=int, default=8)
    probe.add_argument("--json", action="store_true")
    probe.set_defaults(handler=cmd_probe)

    execute = subparsers.add_parser(
        "exec",
        help="Run a Paseo command on one host",
        description="Run a Paseo command on one host. Separate remote arguments with '--'.",
    )
    execute.add_argument("alias")
    execute.add_argument("--allow-destructive", action="store_true")
    execute.add_argument("--timeout", type=float)
    execute.set_defaults(handler=cmd_exec)

    doctor = subparsers.add_parser("doctor", help="Check local CLI compatibility")
    doctor.add_argument("--timeout", type=float, default=10.0)
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(handler=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    remote_args: list[str] | None = None
    if values and values[0] == "exec":
        try:
            separator = values.index("--")
        except ValueError:
            separator = -1
        if separator >= 0:
            remote_args = values[separator + 1 :]
            values = values[:separator]
    args = parser.parse_args(values)
    if args.command == "exec":
        if remote_args is None:
            parser.error("exec requires '--' before the Paseo command")
        args.paseo_args = remote_args
    try:
        return int(args.handler(args))
    except CrossHostError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
