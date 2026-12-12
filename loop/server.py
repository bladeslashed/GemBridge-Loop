#!/usr/bin/env python3
"""
Zero-dependency stdio MCP server for gembridge-loop.

Designed to be registered in GemBridge's Local MCP Hub in 'direct' mode
(server name: 'loop'), exposing:
  - loop__start
  - loop__checkpoint
  - loop__status
  - loop__stop
  - loop__list

Uses newline-delimited JSON-RPC 2.0 over stdin/stdout (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import json
import sys
from typing import Any

from loop_store import LoopStore

SERVER_NAME = "gembridge-loop"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "start",
        "description": (
            "Start a persistent loop that survives across Gemini App turn limits and Scheduled Tasks. "
            "Supports mode='goal' (loops until all criteria + optional verify_cmd pass) and "
            "mode='open' (goal-less loop that keeps looping until manually stopped or max_iterations is reached)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["goal", "open"],
                    "default": "goal",
                    "description": "'goal' to loop until criteria/verify_cmd pass; 'open' for a goal-less loop that just keeps looping.",
                },
                "title": {
                    "type": "string",
                    "description": "Short display label for this loop.",
                },
                "goal": {
                    "type": "string",
                    "description": "Target goal description (required when mode='goal'; optional/ignored when mode='open').",
                },
                "instructions": {
                    "type": "string",
                    "description": "Standing instructions carried into every iteration (especially useful for mode='open').",
                },
                "criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Checklist of completion criteria (used in mode='goal').",
                },
                "verify_cmd": {
                    "type": "string",
                    "description": "Optional shell command run in cwd on each checkpoint (e.g. 'pytest -q' or 'npm test').",
                },
                "verify_timeout_sec": {
                    "type": "integer",
                    "default": 60,
                    "minimum": 1,
                    "maximum": 180,
                    "description": "Timeout in seconds for verify_cmd (default 60, max 180).",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory where verify_cmd runs.",
                },
                "max_iterations": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Safety cap on iterations (default 20 for 'goal', 0 = unlimited for 'open').",
                },
                "scratchpad": {
                    "type": "string",
                    "description": "Initial persistent working notes carried across turns.",
                },
                "continue_prompt": {
                    "type": "string",
                    "description": "Optional per-loop continuation message override (supports {loop_id}; empty falls back to global default).",
                },
            },
        },
        "annotations": {
            "title": "Start Persistent Loop",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "checkpoint",
        "description": (
            "Record progress for an active loop, optionally run verify_cmd, persist next_step and scratchpad "
            "for cross-turn resume, and receive CONTINUE / DONE / STOPPED / MAX_ITERATIONS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {
                    "type": "string",
                    "description": "Loop ID (defaults to the most recently updated active loop if omitted).",
                },
                "summary": {
                    "type": "string",
                    "description": "What was accomplished in this iteration.",
                },
                "completed_criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact criterion strings completed during this iteration (mode='goal').",
                },
                "next_step": {
                    "type": "string",
                    "description": "Exact next action to take on the next iteration or Scheduled Task tick.",
                },
                "scratchpad": {
                    "type": "string",
                    "description": "Updated persistent working memory (replaces previous scratchpad if provided).",
                },
                "run_verify": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to run verify_cmd on this checkpoint (default true).",
                },
                "mark_goal_done": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true to finish a mode='goal' loop that has no criteria and no verify_cmd.",
                },
                "sleep_minutes": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "maximum": 720,
                    "description": "Optional cooldown in minutes before the next scheduled tick should resume (e.g. 30-60 while a long training run executes).",
                },
                "continue_prompt": {
                    "type": "string",
                    "description": "Optional per-loop continuation message override (omit to keep current; pass empty string to reset to global default).",
                },
            },
        },
        "annotations": {
            "title": "Checkpoint Loop Progress",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "status",
        "description": (
            "Inspect an existing active loop (or a specific loop_id), including goal/instructions, remaining_criteria, "
            "last_summary, next_step, scratchpad, and recent_history. Call this ONLY when resuming/checking an existing loop "
            "(always pass loop_id if provided). When the user starts a NEW task in a chat, call loop__start directly instead "
            "of calling status() so you never hijack another chat's active loop."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {
                    "type": "string",
                    "description": "Optional loop ID; defaults to the latest ACTIVE loop.",
                },
                "claim_lease_sec": {
                    "type": "integer",
                    "default": 600,
                    "minimum": 0,
                    "maximum": 3600,
                    "description": "Lease duration in seconds (default 600) to prevent overlapping staggered ticks; pass 0 for a read-only peek.",
                },
            },
        },
        "annotations": {
            "title": "Get Loop Status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "stop",
        "description": "Stop an active loop (or all active loops if stop_all=true) so it no longer returns CONTINUE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {
                    "type": "string",
                    "description": "Loop ID to stop (defaults to latest ACTIVE loop if omitted).",
                },
                "stop_all": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true to stop all currently active loops.",
                },
                "reason": {
                    "type": "string",
                    "default": "Stopped by user",
                    "description": "Reason for stopping the loop.",
                },
            },
        },
        "annotations": {
            "title": "Stop Loop",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "list",
        "description": "List recent loops stored in SQLite, optionally filtered by status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["ACTIVE", "DONE", "STOPPED", "MAX_ITERATIONS"],
                    "description": "Optional status filter.",
                },
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                },
            },
        },
        "annotations": {
            "title": "List Loops",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


def _write_message(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _int_arg(args: dict[str, Any], key: str, default: int) -> int:
    val = args.get(key)
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ValueError(f"'{key}' must be an integer, not boolean")
    return int(val)


def _opt_int_arg(args: dict[str, Any], key: str) -> int | None:
    val = args.get(key)
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"'{key}' must be an integer, not boolean")
    return int(val)


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    val = args.get(key)
    if val is None or val == "":
        return default
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _handle_tool_call(store: LoopStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == "start":
            data = store.start_loop(
                mode=args.get("mode") or "goal",
                title=args.get("title") or "",
                goal=args.get("goal") or "",
                instructions=args.get("instructions") or "",
                criteria=args.get("criteria"),
                verify_cmd=args.get("verify_cmd") or "",
                verify_timeout_sec=_int_arg(args, "verify_timeout_sec", 60),
                cwd=args.get("cwd") or "",
                max_iterations=_opt_int_arg(args, "max_iterations"),
                scratchpad=args.get("scratchpad") or "",
                continue_prompt=args.get("continue_prompt") or "",
            )
        elif name == "checkpoint":
            data = store.checkpoint_loop(
                loop_id=args.get("loop_id"),
                summary=args.get("summary") or "",
                completed_criteria=args.get("completed_criteria"),
                next_step=args.get("next_step") or "",
                scratchpad=args.get("scratchpad"),
                run_verify=_bool_arg(args, "run_verify", True),
                mark_goal_done=_bool_arg(args, "mark_goal_done", False),
                sleep_minutes=_int_arg(args, "sleep_minutes", 0),
                continue_prompt=args.get("continue_prompt") if "continue_prompt" in args else None,
            )
        elif name == "status":
            data = store.get_status(
                loop_id=args.get("loop_id"),
                claim_lease_sec=_int_arg(args, "claim_lease_sec", 600),
            )
        elif name == "stop":
            if _bool_arg(args, "stop_all", False):
                data = store.stop_all(reason=args.get("reason") or "Stopped by user")
            else:
                data = store.stop_loop(
                    loop_id=args.get("loop_id"),
                    reason=args.get("reason") or "Stopped by user",
                )
        elif name == "list":
            data = store.list_loops(
                status=args.get("status"),
                limit=_int_arg(args, "limit", 20),
            )
        else:
            return {
                "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"Unknown tool: {name}"})}],
                "isError": True,
            }

        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
            "isError": False,
        }
    except Exception as exc:
        return {
            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
            "isError": True,
        }


def main() -> None:
    store = LoopStore()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_message(_error_response(None, -32700, f"Parse error: {exc}"))
            continue
        if not isinstance(req, dict):
            _write_message(_error_response(None, -32600, "Invalid Request: expected JSON object"))
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        raw_params = req.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if req_id is not None:
                _write_message(_error_response(req_id, -32602, "params must be an object"))
            continue

        # Notifications have no id and require no response
        if req_id is None and method.startswith("notifications/"):
            continue

        if method == "initialize":
            proto = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            _write_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                        "instructions": (
                            "Persistent loop controller for GemBridge. Supports 'goal' loops (run until criteria "
                            "and verify_cmd pass) and 'open' loops (goal-less loops that run until stopped). "
                            "Always call status() at the start of a Scheduled Task turn, and checkpoint() after each step."
                        ),
                    },
                }
            )
        elif method == "ping":
            _write_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _write_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                _write_message(_error_response(req_id, -32602, "arguments must be an object"))
                continue
            result = _handle_tool_call(store, tool_name, tool_args)
            _write_message({"jsonrpc": "2.0", "id": req_id, "result": result})
        elif req_id is not None:
            _write_message(_error_response(req_id, -32601, f"Method not found: {method}"))


if __name__ == "__main__":
    main()
