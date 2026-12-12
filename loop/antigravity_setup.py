#!/usr/bin/env python3
"""Setup CLI and library for registering GemBridge Swarm inside Antigravity.

Registers the local `gembridge-swarm` stdio MCP server (`loop/server.py`) in
Antigravity's `mcp_config.json` and installs `ANTIGRAVITY_DELEGATE_SKILL.md`
into Antigravity's skills directory. Uses Python standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any
import urllib.error
import urllib.request

DEFAULT_SERVER_NAME = "gembridge-swarm"
DEFAULT_SKILL_DIR_NAME = "gembridge-web-delegate"
DEFAULT_SKILL_FILENAME = "SKILL.md"
DEFAULT_BRIDGE_HEALTH_URL = "http://127.0.0.1:8799/health"


def _loop_dir() -> Path:
    return Path(__file__).resolve().parent


def default_mcp_config_path() -> Path:
    return (Path.home() / ".gemini" / "antigravity" / "mcp_config.json").resolve()


def default_skills_dir() -> Path:
    return (Path.home() / ".gemini" / "antigravity" / "skills").resolve()


def default_server_script_path() -> Path:
    return (_loop_dir() / "server.py").resolve()


def default_db_path() -> Path:
    return (_loop_dir() / "loops.db").resolve()


def default_skill_source_path() -> Path:
    return (_loop_dir() / "skill" / "ANTIGRAVITY_DELEGATE_SKILL.md").resolve()


def _resolve_path(path: str | Path | None, fallback: Path) -> Path:
    if path is None or str(path).strip() == "":
        return fallback.expanduser().resolve()
    return Path(path).expanduser().resolve()


def build_server_entry(
    *,
    server_script: str | Path | None = None,
    db_path: str | Path | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Build the Antigravity `mcpServers['gembridge-swarm']` stdio config dict."""
    resolved_server = _resolve_path(server_script, default_server_script_path())
    resolved_db = _resolve_path(db_path, default_db_path())
    py_exe = str(Path(python_executable).resolve()) if python_executable else os.path.abspath(sys.executable)
    return {
        "command": py_exe,
        "args": [str(resolved_server)],
        "env": {
            "GEMBRIDGE_LOOP_DB": str(resolved_db),
        },
    }


def _load_mcp_config(config_path: Path) -> dict[str, Any]:
    """Load an existing mcp_config.json safely, validating structure."""
    if not config_path.exists():
        return {}
    raw_text = config_path.read_text(encoding="utf-8-sig")
    if not raw_text.strip():
        return {}
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected top-level JSON object in {config_path}, got {type(parsed).__name__}")
    servers = parsed.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise ValueError(f"Expected 'mcpServers' to be a JSON object in {config_path}")
    return parsed


def _backup_file(path: Path) -> Path:
    """Create a `.bak` copy next to `path` before mutating it."""
    backup_path = path.with_name(f"{path.name}.bak")
    shutil.copy2(path, backup_path)
    return backup_path


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via temp file + os.replace (Windows-safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def check_bridge_health(
    health_url: str = DEFAULT_BRIDGE_HEALTH_URL,
    timeout_sec: float = 2.0,
) -> dict[str, Any]:
    """Probe the local GemBridge Loop HTTP bridge health endpoint."""
    req = urllib.request.Request(health_url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, float(timeout_sec))) as resp:
            status_code = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                payload = {"raw": raw}
            ok = 200 <= status_code < 300 and (
                not isinstance(payload, dict) or payload.get("ok", True) is not False
            )
            return {
                "url": health_url,
                "reachable": ok,
                "status_code": status_code,
                "payload": payload,
            }
    except urllib.error.HTTPError as exc:
        return {
            "url": health_url,
            "reachable": False,
            "status_code": int(exc.code),
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "url": health_url,
            "reachable": False,
            "status_code": None,
            "error": str(exc),
        }


def install_antigravity(
    *,
    mcp_config_path: str | Path | None = None,
    skills_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    server_script: str | Path | None = None,
    skill_source: str | Path | None = None,
    python_executable: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Register `gembridge-swarm` in Antigravity's mcp_config.json and install the skill."""
    cfg_path = _resolve_path(mcp_config_path, default_mcp_config_path())
    target_skills_root = _resolve_path(skills_dir, default_skills_dir())
    skill_dst = target_skills_root / DEFAULT_SKILL_DIR_NAME / DEFAULT_SKILL_FILENAME
    skill_src = _resolve_path(skill_source, default_skill_source_path())

    if not skill_src.is_file():
        raise FileNotFoundError(f"Skill source file not found: {skill_src}")

    desired_entry = build_server_entry(
        server_script=server_script,
        db_path=db_path,
        python_executable=python_executable,
    )

    config_existed = cfg_path.exists()
    existing_config = _load_mcp_config(cfg_path)
    merged_config = dict(existing_config)
    existing_servers = dict(merged_config.get("mcpServers") or {})
    previous_entry = existing_servers.get(DEFAULT_SERVER_NAME)
    mcp_changed = (not config_existed) or (previous_entry != desired_entry)
    existing_servers[DEFAULT_SERVER_NAME] = desired_entry
    merged_config["mcpServers"] = existing_servers

    skill_content = skill_src.read_text(encoding="utf-8")
    skill_existed = skill_dst.exists()
    skill_changed = (not skill_existed) or (skill_dst.read_text(encoding="utf-8") != skill_content)

    backup_path: Path | None = None
    if not dry_run:
        if mcp_changed:
            if config_existed:
                backup_path = _backup_file(cfg_path)
            serialized = json.dumps(merged_config, indent=2, ensure_ascii=False) + "\n"
            _atomic_write_text(cfg_path, serialized)
        if skill_changed:
            _atomic_write_text(skill_dst, skill_content)
    else:
        if mcp_changed and config_existed:
            backup_path = cfg_path.with_name(f"{cfg_path.name}.bak")

    other_servers = sorted(k for k in existing_servers if k != DEFAULT_SERVER_NAME)
    return {
        "ok": True,
        "action": "install",
        "dry_run": bool(dry_run),
        "server_name": DEFAULT_SERVER_NAME,
        "mcp_config_path": str(cfg_path),
        "mcp_config_changed": mcp_changed,
        "backup_path": str(backup_path) if backup_path else None,
        "server_entry": desired_entry,
        "preserved_servers": other_servers,
        "skill_source": str(skill_src),
        "skill_target": str(skill_dst),
        "skill_changed": skill_changed,
    }


def uninstall_antigravity(
    *,
    mcp_config_path: str | Path | None = None,
    skills_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove `gembridge-swarm` from mcp_config.json and remove the installed skill."""
    cfg_path = _resolve_path(mcp_config_path, default_mcp_config_path())
    target_skills_root = _resolve_path(skills_dir, default_skills_dir())
    skill_dir = target_skills_root / DEFAULT_SKILL_DIR_NAME
    skill_dst = skill_dir / DEFAULT_SKILL_FILENAME

    mcp_removed = False
    backup_path: Path | None = None
    preserved_servers: list[str] = []

    if cfg_path.exists():
        existing_config = _load_mcp_config(cfg_path)
        servers = dict(existing_config.get("mcpServers") or {})
        if DEFAULT_SERVER_NAME in servers:
            mcp_removed = True
            servers.pop(DEFAULT_SERVER_NAME, None)
            preserved_servers = sorted(servers.keys())
            updated_config = dict(existing_config)
            updated_config["mcpServers"] = servers
            if not dry_run:
                backup_path = _backup_file(cfg_path)
                serialized = json.dumps(updated_config, indent=2, ensure_ascii=False) + "\n"
                _atomic_write_text(cfg_path, serialized)
            else:
                backup_path = cfg_path.with_name(f"{cfg_path.name}.bak")
        else:
            preserved_servers = sorted(servers.keys())

    skill_removed = skill_dst.exists()
    skill_dir_removed = False
    if skill_removed:
        if not dry_run:
            skill_dst.unlink()
            try:
                if skill_dir.is_dir() and not any(skill_dir.iterdir()):
                    skill_dir.rmdir()
                    skill_dir_removed = True
            except OSError:
                skill_dir_removed = False
        else:
            try:
                remaining = [p for p in skill_dir.iterdir() if p.resolve() != skill_dst.resolve()]
                skill_dir_removed = len(remaining) == 0
            except OSError:
                skill_dir_removed = False
    elif skill_dir.is_dir():
        try:
            if not any(skill_dir.iterdir()):
                if not dry_run:
                    skill_dir.rmdir()
                skill_dir_removed = True
        except OSError:
            skill_dir_removed = False

    return {
        "ok": True,
        "action": "uninstall",
        "dry_run": bool(dry_run),
        "server_name": DEFAULT_SERVER_NAME,
        "mcp_config_path": str(cfg_path),
        "mcp_removed": mcp_removed,
        "backup_path": str(backup_path) if backup_path else None,
        "preserved_servers": preserved_servers,
        "skill_target": str(skill_dst),
        "skill_removed": skill_removed,
        "skill_dir_removed": skill_dir_removed,
    }


def get_status(
    *,
    mcp_config_path: str | Path | None = None,
    skills_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    server_script: str | Path | None = None,
    skill_source: str | Path | None = None,
    bridge_health_url: str = DEFAULT_BRIDGE_HEALTH_URL,
    bridge_timeout_sec: float = 2.0,
) -> dict[str, Any]:
    """Check Antigravity MCP config, installed skill file, and local bridge health."""
    cfg_path = _resolve_path(mcp_config_path, default_mcp_config_path())
    target_skills_root = _resolve_path(skills_dir, default_skills_dir())
    skill_dst = target_skills_root / DEFAULT_SKILL_DIR_NAME / DEFAULT_SKILL_FILENAME
    skill_src = _resolve_path(skill_source, default_skill_source_path())
    expected_entry = build_server_entry(server_script=server_script, db_path=db_path)

    mcp_status: dict[str, Any] = {
        "path": str(cfg_path),
        "exists": cfg_path.exists(),
        "valid_json": False,
        "registered": False,
        "matches_expected": False,
        "entry": None,
        "other_servers": [],
        "error": None,
    }
    if cfg_path.exists():
        try:
            parsed = _load_mcp_config(cfg_path)
            mcp_status["valid_json"] = True
            servers = parsed.get("mcpServers") or {}
            entry = servers.get(DEFAULT_SERVER_NAME)
            mcp_status["other_servers"] = sorted(k for k in servers if k != DEFAULT_SERVER_NAME)
            if isinstance(entry, dict):
                mcp_status["registered"] = True
                mcp_status["entry"] = entry
                mcp_status["matches_expected"] = entry == expected_entry
        except Exception as exc:
            mcp_status["error"] = str(exc)

    skill_exists = skill_dst.is_file()
    skill_up_to_date = False
    if skill_exists and skill_src.is_file():
        try:
            skill_up_to_date = skill_dst.read_text(encoding="utf-8") == skill_src.read_text(encoding="utf-8")
        except OSError:
            skill_up_to_date = False

    skill_status = {
        "path": str(skill_dst),
        "source_path": str(skill_src),
        "installed": skill_exists,
        "up_to_date": skill_up_to_date,
    }

    bridge_status = check_bridge_health(
        health_url=bridge_health_url,
        timeout_sec=bridge_timeout_sec,
    )

    ready = bool(
        mcp_status["registered"]
        and skill_status["installed"]
        and bridge_status["reachable"]
    )
    return {
        "ok": True,
        "action": "status",
        "ready": ready,
        "server_name": DEFAULT_SERVER_NAME,
        "mcp_config": mcp_status,
        "skill": skill_status,
        "bridge": bridge_status,
    }


def _print_human_summary(result: dict[str, Any]) -> None:
    action = result.get("action")
    prefix = "[DRY-RUN] " if result.get("dry_run") else ""
    if action == "install":
        print(f"{prefix}GemBridge Swarm -> Antigravity install")
        print(f"  MCP config : {result['mcp_config_path']} ({'updated' if result['mcp_config_changed'] else 'unchanged'})")
        if result.get("backup_path"):
            print(f"  Backup     : {result['backup_path']}")
        print(f"  Skill file : {result['skill_target']} ({'updated' if result['skill_changed'] else 'unchanged'})")
        if result.get("preserved_servers"):
            print(f"  Preserved  : {', '.join(result['preserved_servers'])}")
    elif action == "uninstall":
        print(f"{prefix}GemBridge Swarm -> Antigravity uninstall")
        print(f"  MCP config : {result['mcp_config_path']} ({'removed' if result['mcp_removed'] else 'not present'})")
        if result.get("backup_path"):
            print(f"  Backup     : {result['backup_path']}")
        print(f"  Skill file : {result['skill_target']} ({'removed' if result['skill_removed'] else 'not present'})")
    elif action == "status":
        mcp = result["mcp_config"]
        skill = result["skill"]
        bridge = result["bridge"]
        print("GemBridge Swarm -> Antigravity status")
        print(f"  Ready      : {'YES' if result['ready'] else 'NO'}")
        print(
            f"  MCP config : {'REGISTERED' if mcp['registered'] else 'MISSING'} "
            f"({mcp['path']})"
            + (f" [error: {mcp['error']}]" if mcp.get("error") else "")
        )
        print(
            f"  Skill file : {'INSTALLED' if skill['installed'] else 'MISSING'} "
            f"({'up-to-date' if skill['up_to_date'] else 'stale/missing'}) ({skill['path']})"
        )
        print(
            f"  Bridge     : {'UP' if bridge['reachable'] else 'DOWN'} ({bridge['url']})"
            + (f" [{bridge['error']}]" if bridge.get("error") else "")
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install, inspect, or uninstall the GemBridge Swarm coordinator integration for Antigravity.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="Check MCP config, skill file, and local bridge health.")
    mode.add_argument("--uninstall", action="store_true", help="Remove gembridge-swarm MCP entry and installed skill.")
    parser.add_argument("--dry-run", action="store_true", help="Preview install/uninstall changes without writing files.")
    parser.add_argument(
        "--mcp-config",
        default=None,
        help="Path to Antigravity mcp_config.json (default: ~/.gemini/antigravity/mcp_config.json).",
    )
    parser.add_argument(
        "--skills-dir",
        default=None,
        help="Path to Antigravity skills directory (default: ~/.gemini/antigravity/skills).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to GemBridge loops.db SQLite file (default: <repo>/loop/loops.db).",
    )
    parser.add_argument(
        "--bridge-url",
        default=DEFAULT_BRIDGE_HEALTH_URL,
        help=f"Bridge health URL checked by --status (default: {DEFAULT_BRIDGE_HEALTH_URL}).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if args.status:
            result = get_status(
                mcp_config_path=args.mcp_config,
                skills_dir=args.skills_dir,
                db_path=args.db,
                bridge_health_url=args.bridge_url,
            )
        elif args.uninstall:
            result = uninstall_antigravity(
                mcp_config_path=args.mcp_config,
                skills_dir=args.skills_dir,
                dry_run=args.dry_run,
            )
        else:
            result = install_antigravity(
                mcp_config_path=args.mcp_config,
                skills_dir=args.skills_dir,
                db_path=args.db,
                dry_run=args.dry_run,
            )
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err, indent=2, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_human_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
