#!/usr/bin/env python3
"""CLI helper for inspecting and steering GemBridge Agent Swarms."""

from __future__ import annotations

import argparse
import json
import sys

from swarm_store import SwarmStore


def main() -> None:
    parser = argparse.ArgumentParser(description="GemBridge Agent Swarm CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show active or specific swarm state")
    p_status.add_argument("--id", dest="swarm_id", default=None)

    p_list = sub.add_parser("list", help="List swarms")
    p_list.add_argument("--status", choices=["ACTIVE", "DONE", "STOPPED"], default=None)

    p_board = sub.add_parser("board", help="Print the shared message board")
    p_board.add_argument("--id", dest="swarm_id", default=None)
    p_board.add_argument("--limit", type=int, default=40)

    p_post = sub.add_parser("post", help="Post to the shared board (e.g. to steer a worker)")
    p_post.add_argument("--id", dest="swarm_id", default=None)
    p_post.add_argument("--as", dest="handle", default="user")
    p_post.add_argument("--kind", default="update")
    p_post.add_argument("body", nargs="+")

    p_kill = sub.add_parser("kill", help="Shut down a specific worker")
    p_kill.add_argument("handle")
    p_kill.add_argument("--id", dest="swarm_id", default=None)
    p_kill.add_argument("--reason", default="Killed via CLI")

    p_stop = sub.add_parser("stop", help="Close an active swarm")
    p_stop.add_argument("--id", dest="swarm_id", default=None)
    p_stop.add_argument("--status", choices=["DONE", "STOPPED"], default="STOPPED")
    p_stop.add_argument("--reason", default="Stopped via CLI")

    args = parser.parse_args()
    store = SwarmStore()

    try:
        res: dict | None = None
        if args.cmd == "status":
            res = store.get_swarm_state(swarm_id=args.swarm_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "list":
            res = store.list_swarms(status=args.status)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "board":
            st = store.get_swarm_state(swarm_id=args.swarm_id, post_limit=max(1, args.limit))
            if not st.get("swarm"):
                print("No swarm found.")
                sys.exit(1)
            sw = st["swarm"]
            print(f"=== {sw['title']} ({sw['swarm_id']} · {sw['status']}) ===")
            for p in st["posts"]:
                print(f"[#{p['id']} {p['created_at']} @{p['author']} ({p['kind']})]")
                print(f"  {p['body']}\n")
        elif args.cmd == "post":
            res = store.post_message(
                swarm_id=args.swarm_id,
                author_handle=args.handle,
                body=" ".join(args.body),
                kind=args.kind,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "kill":
            res = store.kill_member(swarm_id=args.swarm_id, handle=args.handle, reason=args.reason)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "stop":
            res = store.stop_swarm(swarm_id=args.swarm_id, status=args.status, reason=args.reason)
            print(json.dumps(res, indent=2, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
        sys.exit(1)

    if isinstance(res, dict) and res.get("ok") is False:
        sys.exit(1)


if __name__ == "__main__":
    main()
