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
from swarm_store import SwarmStore

SERVER_NAME = "gembridge-loop"
SERVER_VERSION = "0.5.0"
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
    {
        "name": "swarm_create",
        "description": (
            "Create a new multi-agent swarm (Antigravity /swarm style) with a coordinator, named workers "
            "(@backend, @tests, @verifier, etc.), a shared append-only board, and optional isolated git worktrees."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["goal", "workers"],
            "properties": {
                "title": {"type": "string", "description": "Short display title for the swarm."},
                "goal": {"type": "string", "description": "Overall swarm objective and verification criteria."},
                "repo_root": {"type": "string", "description": "Repository root path (used for optional git worktrees)."},
                "base_branch": {"type": "string", "description": "Optional base git branch for worker worktrees."},
                "use_worktrees": {"type": "boolean", "default": False, "description": "Create an isolated git worktree per worker."},
                "account_slots": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Account URL prefixes for round-robin tab spawning, e.g. ['u/0', 'u/1'].",
                },
                "coordinator_kind": {
                    "type": "string",
                    "enum": ["web", "antigravity", "external"],
                    "default": "web",
                    "description": "Coordinator runtime: 'web' (Gemini Web tab, default), 'antigravity', or 'external'.",
                },
                "workers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["handle", "brief"],
                        "properties": {
                            "handle": {"type": "string", "description": "Short worker name without spaces, e.g. 'backend' or 'verifier'."},
                            "role": {"type": "string", "enum": ["worker", "verifier", "monitor"], "default": "worker"},
                            "brief": {"type": "string", "description": "Public task brief posted to the board."},
                            "owned_paths": {"type": "array", "items": {"type": "string"}},
                            "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                            "verify_cmd": {"type": "string"},
                            "use_worktree": {"type": "boolean"},
                            "account_slot": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "swarm_delegate",
        "description": (
            "Dynamically delegate a subagent by opening a new Gemini chat tab (or window) via the Chrome extension. "
            "Attaches to the active swarm or auto-creates a delegation swarm if none exists, delivers the brief, "
            "and instructs the subagent to @mention parent_handle when done."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["brief"],
            "properties": {
                "brief": {"type": "string", "description": "Self-contained task prompt/brief for the new subagent chat."},
                "handle": {"type": "string", "description": "Optional short handle (e.g. 'researcher', 'tests'); auto-generated if omitted."},
                "parent_handle": {"type": "string", "default": "coordinator", "description": "Handle of the delegating agent (woken when subagent reports back)."},
                "swarm_id": {"type": "string", "description": "Optional swarm ID (defaults to active swarm, or auto-creates one)."},
                "role": {"type": "string", "enum": ["worker", "verifier", "monitor"], "default": "worker"},
                "owned_paths": {"type": "array", "items": {"type": "string"}},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                "verify_cmd": {"type": "string"},
                "use_worktree": {"type": "boolean", "default": False},
                "repo_root": {"type": "string"},
                "base_branch": {"type": "string"},
                "account_slot": {"type": "string", "description": "Optional Google account slot (e.g. 'u/0', 'u/1', 'u/2', 'u/3'); auto round-robin if omitted."},
                "open_in_new_window": {"type": "boolean", "default": True, "description": "Open the subagent in a dedicated browser window (default true to prevent background-tab throttling)."},
                "park_parent": {"type": "boolean", "default": False, "description": "Park parent_handle in WAITING state immediately until the subagent @mentions it."},
                "coordinator_kind": {
                    "type": "string",
                    "enum": ["web", "antigravity", "external"],
                    "default": "web",
                    "description": "Optional coordinator runtime ('web' default, 'antigravity', or 'external').",
                },
            },
        },
    },
    {
        "name": "swarm_wait",
        "description": (
            "Block and poll SQLite cleanly (short read-only connections, no write locks) until "
            "unread posts mention @<handle> or @all, all handles in wait_for post an update/verdict "
            "or enter WAITING/KILLED, the swarm becomes DONE/STOPPED, or timeout_sec expires."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "swarm_id": {"type": "string", "description": "Swarm ID (defaults to latest ACTIVE swarm)."},
                "handle": {"type": "string", "default": "coordinator", "description": "Waiting member handle (default 'coordinator')."},
                "wait_for": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional worker handles to wait for (returns when all post update/verdict or enter WAITING/KILLED).",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": 300,
                    "minimum": 0,
                    "maximum": 3600,
                    "description": "Maximum seconds to block (0 for immediate non-blocking poll; default 300).",
                },
                "poll_interval_sec": {
                    "type": "number",
                    "default": 1.5,
                    "minimum": 0.02,
                    "maximum": 30,
                    "description": "Polling interval in seconds (default 1.5).",
                },
            },
        },
        "annotations": {
            "title": "Wait for Swarm Updates",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "swarm_read",
        "description": "Read unread posts from the shared swarm board as a specific @handle, claiming a lease.",
        "inputSchema": {
            "type": "object",
            "required": ["handle"],
            "properties": {
                "swarm_id": {"type": "string", "description": "Swarm ID (defaults to latest ACTIVE swarm)."},
                "handle": {"type": "string", "description": "Your member handle, e.g. 'coordinator', 'backend', or 'verifier'."},
                "claim_lease_sec": {"type": "integer", "default": 600, "minimum": 0, "maximum": 3600},
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "swarm_post",
        "description": (
            "Post a message to the shared swarm board with @mentions (e.g. '@verifier', '@coordinator', '@workers', '@all'). "
            "Automatically wakes mentioned WAITING members. Set park=true to park yourself at zero token cost after posting."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["handle", "body"],
            "properties": {
                "swarm_id": {"type": "string"},
                "handle": {"type": "string", "description": "Author handle."},
                "body": {"type": "string", "description": "Message body (include @handle mentions to wake peers)."},
                "kind": {"type": "string", "enum": ["brief", "update", "question", "review", "verdict"], "default": "update"},
                "park": {"type": "boolean", "default": False, "description": "If true, park author as WAITING after posting."},
            },
        },
    },
    {
        "name": "swarm_park",
        "description": "Park a swarm member in WAITING state (zero tokens / zero nudges) until another member @mentions it.",
        "inputSchema": {
            "type": "object",
            "required": ["handle"],
            "properties": {
                "swarm_id": {"type": "string"},
                "handle": {"type": "string"},
                "note": {"type": "string", "description": "Optional short note posted before parking."},
            },
        },
    },
    {
        "name": "swarm_kill",
        "description": "Permanently shut down a swarm worker (cannot be restarted).",
        "inputSchema": {
            "type": "object",
            "required": ["handle"],
            "properties": {
                "swarm_id": {"type": "string"},
                "handle": {"type": "string"},
                "reason": {"type": "string", "default": "Killed by coordinator"},
            },
        },
    },
    {
        "name": "swarm_status",
        "description": "Inspect the full swarm state: roster, board posts, and mention graph.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "swarm_id": {"type": "string"},
                "post_limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "swarm_stop",
        "description": "Close an active swarm (mark DONE or STOPPED) and shut down all remaining workers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "swarm_id": {"type": "string"},
                "status": {"type": "string", "enum": ["DONE", "STOPPED"], "default": "DONE"},
                "reason": {"type": "string", "default": "Completed by coordinator"},
            },
        },
    },
    {
        "name": "swarm_list",
        "description": "List recent swarms stored in SQLite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ACTIVE", "DONE", "STOPPED"]},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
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


def _float_arg(args: dict[str, Any], key: str, default: float) -> float:
    val = args.get(key)
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ValueError(f"'{key}' must be a number, not boolean")
    return float(val)


def _handle_tool_call(store: LoopStore, swarm_store: SwarmStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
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
        elif name == "swarm_create":
            data = swarm_store.create_swarm(
                title=args.get("title") or "",
                goal=args.get("goal") or "",
                workers=args.get("workers") or [],
                repo_root=args.get("repo_root") or "",
                base_branch=args.get("base_branch") or "",
                account_slots=args.get("account_slots"),
                use_worktrees=_bool_arg(args, "use_worktrees", False),
                coordinator_kind=args.get("coordinator_kind") or "web",
            )
        elif name == "swarm_delegate":
            data = swarm_store.delegate_subagent(
                brief=args.get("brief") or "",
                swarm_id=args.get("swarm_id"),
                handle=args.get("handle") or "",
                parent_handle=args.get("parent_handle") or "coordinator",
                role=args.get("role") or "worker",
                owned_paths=args.get("owned_paths"),
                forbidden_paths=args.get("forbidden_paths"),
                verify_cmd=args.get("verify_cmd") or "",
                use_worktree=_bool_arg(args, "use_worktree", False),
                repo_root=args.get("repo_root") or "",
                base_branch=args.get("base_branch") or "",
                account_slot=args.get("account_slot") or "",
                open_in_new_window=_bool_arg(args, "open_in_new_window", True),
                park_parent=_bool_arg(args, "park_parent", False),
                coordinator_kind=args.get("coordinator_kind"),
            )
        elif name == "swarm_wait":
            data = swarm_store.wait_for_updates(
                swarm_id=args.get("swarm_id"),
                handle=args.get("handle") or "coordinator",
                wait_for=args.get("wait_for"),
                timeout_sec=_float_arg(args, "timeout_sec", 300.0),
                poll_interval_sec=_float_arg(args, "poll_interval_sec", 1.5),
            )
        elif name == "swarm_read":
            data = swarm_store.read_board(
                swarm_id=args.get("swarm_id"),
                handle=args.get("handle", ""),
                claim_lease_sec=int(args.get("claim_lease_sec", 600)),
                limit=int(args.get("limit", 30)),
            )
        elif name == "swarm_post":
            data = swarm_store.post_message(
                swarm_id=args.get("swarm_id"),
                author_handle=args.get("handle", ""),
                body=args.get("body", ""),
                kind=args.get("kind", "update"),
                park=bool(args.get("park", False)),
            )
        elif name == "swarm_park":
            data = swarm_store.park_member(
                swarm_id=args.get("swarm_id"),
                handle=args.get("handle", ""),
                note=args.get("note", ""),
            )
        elif name == "swarm_kill":
            data = swarm_store.kill_member(
                swarm_id=args.get("swarm_id"),
                handle=args.get("handle", ""),
                reason=args.get("reason", "Killed by coordinator"),
            )
        elif name == "swarm_status":
            data = swarm_store.get_swarm_state(
                swarm_id=args.get("swarm_id"),
                post_limit=int(args.get("post_limit", 50)),
            )
        elif name == "swarm_stop":
            data = swarm_store.stop_swarm(
                swarm_id=args.get("swarm_id"),
                status=args.get("status", "DONE"),
                reason=args.get("reason", "Completed by coordinator"),
            )
        elif name == "swarm_list":
            data = swarm_store.list_swarms(
                status=args.get("status"),
                limit=int(args.get("limit", 20)),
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
    swarm_store = SwarmStore(store.db_path)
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
            result = _handle_tool_call(store, swarm_store, tool_name, tool_args)
            _write_message({"jsonrpc": "2.0", "id": req_id, "result": result})
        elif req_id is not None:
            _write_message(_error_response(req_id, -32601, f"Method not found: {method}"))


if __name__ == "__main__":
    main()
