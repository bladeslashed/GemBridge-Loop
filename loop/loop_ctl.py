#!/usr/bin/env python3
"""
Local CLI for inspecting, starting, and stopping gembridge-loop sessions from your terminal.
"""

from __future__ import annotations

import argparse
import json
import sys

from loop_store import LoopStore


def main() -> None:
    parser = argparse.ArgumentParser(description="Control gembridge-loop sessions locally.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List recent loops")
    p_list.add_argument("--status", choices=["ACTIVE", "DONE", "STOPPED", "MAX_ITERATIONS"])
    p_list.add_argument("--limit", type=int, default=20)

    p_status = sub.add_parser("status", help="Show active loop or a specific loop_id")
    p_status.add_argument("loop_id", nargs="?")

    p_stop = sub.add_parser("stop", help="Stop a specific loop (or latest active loop)")
    p_stop.add_argument("loop_id", nargs="?")
    p_stop.add_argument("--reason", default="Stopped locally via CLI")

    p_stop_all = sub.add_parser("stop-all", help="Stop all active loops")
    p_stop_all.add_argument("--reason", default="Stopped all loops via CLI")

    p_sleep = sub.add_parser("sleep", help="Put a loop to sleep for N minutes")
    p_sleep.add_argument("minutes", type=int)
    p_sleep.add_argument("--id", dest="loop_id", default=None)
    p_sleep.add_argument("--reason", default="Paused via CLI")

    p_wake = sub.add_parser("wake", help="Clear sleep/lease on a loop immediately")
    p_wake.add_argument("loop_id", nargs="?")

    p_prompt = sub.add_parser("set-prompt", help="Set or clear a per-loop continuation message")
    p_prompt.add_argument("loop_id", nargs="?")
    p_prompt_grp = p_prompt.add_mutually_exclusive_group(required=True)
    p_prompt_grp.add_argument("--prompt", default=None, help="Custom continuation message for this loop")
    p_prompt_grp.add_argument("--clear", action="store_true", help="Clear per-loop override and revert to global default")

    p_goal = sub.add_parser("start-goal", help="Start a goal-based loop")
    p_goal.add_argument("--title", default="")
    p_goal.add_argument("--goal", required=True)
    p_goal.add_argument("--instructions", default="")
    p_goal.add_argument("--criteria", action="append", default=[])
    p_goal.add_argument("--verify", default="")
    p_goal.add_argument("--cwd", default="")
    p_goal.add_argument("--max-iterations", type=int, default=20)
    p_goal.add_argument("--prompt", default="", help="Optional per-loop continuation message override")

    p_open = sub.add_parser("start-open", help="Start a goal-less loop that just keeps looping")
    p_open.add_argument("--title", default="Open Loop")
    p_open.add_argument("--instructions", default="")
    p_open.add_argument("--verify", default="")
    p_open.add_argument("--cwd", default="")
    p_open.add_argument("--max-iterations", type=int, default=0, help="0 = unlimited")
    p_open.add_argument("--prompt", default="", help="Optional per-loop continuation message override")

    args = parser.parse_args()
    store = LoopStore()

    try:
        if args.cmd == "list":
            res = store.list_loops(status=args.status, limit=args.limit)
        elif args.cmd == "status":
            res = store.get_status(loop_id=args.loop_id, claim_lease_sec=0)
        elif args.cmd == "stop":
            res = store.stop_loop(loop_id=args.loop_id, reason=args.reason)
        elif args.cmd == "stop-all":
            res = store.stop_all(reason=args.reason)
        elif args.cmd == "sleep":
            res = store.sleep_loop(loop_id=args.loop_id, sleep_minutes=args.minutes, reason=args.reason)
        elif args.cmd == "wake":
            res = store.clear_sleep(loop_id=args.loop_id)
        elif args.cmd == "set-prompt":
            res = store.set_continue_prompt(
                loop_id=args.loop_id,
                continue_prompt="" if args.clear else (args.prompt or ""),
            )
        elif args.cmd == "start-goal":
            res = store.start_loop(
                mode="goal",
                title=args.title,
                goal=args.goal,
                instructions=args.instructions,
                criteria=args.criteria,
                verify_cmd=args.verify,
                cwd=args.cwd,
                max_iterations=args.max_iterations,
                continue_prompt=args.prompt,
            )
        elif args.cmd == "start-open":
            res = store.start_loop(
                mode="open",
                title=args.title,
                instructions=args.instructions,
                verify_cmd=args.verify,
                cwd=args.cwd,
                max_iterations=args.max_iterations,
                continue_prompt=args.prompt,
            )
        else:
            sys.exit(1)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    if isinstance(res, dict) and res.get("ok") is False:
        sys.exit(1)


if __name__ == "__main__":
    main()
