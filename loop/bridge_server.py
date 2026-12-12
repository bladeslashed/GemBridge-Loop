#!/usr/bin/env python3
"""
Loopback-only HTTP bridge (http://127.0.0.1:8799) for the gembridge-loop Chrome extension.

Zero external dependencies (Python 3.11+ stdlib). Reads/writes the same SQLite DB
used by server.py and loop_ctl.py. Supports multiple concurrent loops via loop_id.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlsplit

from loop_store import LoopStore
from swarm_store import SwarmStore
from swarm_ui import SWARM_UI_HTML

DEFAULT_PORT = int(os.environ.get("GEMBRIDGE_LOOP_BRIDGE_PORT", "8799"))
DEFAULT_CONTINUE_PROMPT = "Use @gembridge-loop and @Gembridge to continue my active GemBridge loop."
DEFAULT_TARGETED_PROMPT = "Use @gembridge-loop and @Gembridge to continue loop {loop_id}."


def _as_bool(val: Any, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def format_continue_prompt(custom_prompt: str, loop_id: str, targeted: bool) -> str:
    base = (custom_prompt or "").strip()
    lid = (loop_id or "").strip()
    if not base:
        if targeted and lid:
            return DEFAULT_TARGETED_PROMPT.format(loop_id=lid)
        return DEFAULT_CONTINUE_PROMPT
    if "{loop_id}" in base:
        return base.replace("{loop_id}", lid)
    if targeted and lid and lid not in base:
        return f"{base} (loop_id: {lid})"
    return base


class BridgeHandler(BaseHTTPRequestHandler):
    store: LoopStore
    swarm_store: SwarmStore

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output quiet and clean
        pass

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(raw)

    def _active_loops_snapshot(self) -> dict[str, Any]:
        listed = self.store.list_loops(status="ACTIVE", limit=50)
        loops_out: list[dict[str, Any]] = []
        has_active = False
        has_busy = False
        has_sleeping = False
        for item in listed.get("loops", []):
            lid = item["loop_id"]
            st = self.store.get_status(loop_id=lid, claim_lease_sec=0)
            live_status = st.get("status", "ACTIVE")
            if live_status == "ACTIVE":
                has_active = True
            elif live_status == "BUSY":
                has_busy = True
            elif live_status == "SLEEPING":
                has_sleeping = True
            loops_out.append(
                {
                    "loop_id": lid,
                    "mode": st.get("mode", item.get("mode", "")),
                    "title": st.get("title", item.get("title", "")),
                    "status": live_status,
                    "iteration": st.get("iteration", item.get("iteration", 0)),
                    "max_iterations": st.get("max_iterations", item.get("max_iterations", 0)),
                    "sleep_until": st.get("sleep_until", ""),
                    "locked_until": st.get("locked_until", ""),
                    "continue_prompt": st.get("continue_prompt", ""),
                    "created_at": st.get("created_at", item.get("created_at", "")),
                    "updated_at": st.get("updated_at", item.get("updated_at", "")),
                }
            )
        if has_active:
            summary_status = "ACTIVE"
        elif has_busy:
            summary_status = "BUSY"
        elif has_sleeping:
            summary_status = "SLEEPING"
        else:
            summary_status = "IDLE"
        return {
            "ok": True,
            "count": len(loops_out),
            "status": summary_status,
            "loops": loops_out,
        }

    def _send_html(self, code: int, html_text: str) -> None:
        raw = html_text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        self._send_json(200, {"ok": True})

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)
        loop_id = (qs.get("loop_id", [""])[0] or "").strip() or None

        if route == "/health":
            self._send_json(200, {"ok": True, "service": "gembridge-loop-bridge"})
            return
        if route == "/loops":
            self._send_json(200, self._active_loops_snapshot())
            return
        if route == "/status":
            data = self.store.get_status(loop_id=loop_id, claim_lease_sec=0)
            self._send_json(200, data)
            return
        if route in ("/swarm", "/swarm/ui"):
            self._send_html(200, SWARM_UI_HTML)
            return
        if route == "/swarm/state":
            swarm_id = (qs.get("swarm_id", [""])[0] or "").strip() or None
            state = self.swarm_store.get_swarm_state(swarm_id=swarm_id)
            if state.get("swarm") and state["swarm"].get("status") == "ACTIVE":
                if self.swarm_store.check_stall(state["swarm"]["swarm_id"]):
                    state = self.swarm_store.get_swarm_state(swarm_id=state["swarm"]["swarm_id"])
            self._send_json(200, state)
            return
        if route == "/swarm/list":
            status_filter = (qs.get("status", [""])[0] or "").strip() or None
            self._send_json(200, self.swarm_store.list_swarms(status=status_filter))
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    @staticmethod
    def _as_bool(val: Any, default: bool = False) -> bool:
        if val is None or val == "":
            return default
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        route = parsed.path
        try:
            length = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            length = 0
        body: dict[str, Any] = {}
        if length > 0:
            try:
                raw_obj = json.loads(self.rfile.read(min(length, 65536)).decode("utf-8"))
                body = raw_obj if isinstance(raw_obj, dict) else {}
            except Exception:
                body = {}

        if route == "/next":
            req_loop_id = str(body.get("loop_id") or "").strip() or None
            force_wake = _as_bool(body.get("force"), False)
            # Peek without claiming lease (the agent itself claims lease on loop__status)
            st = self.store.get_status(loop_id=req_loop_id, claim_lease_sec=0)
            status = st.get("status", "IDLE")
            actual_loop_id = str(st.get("loop_id") or req_loop_id or "")
            if force_wake and status in ("SLEEPING", "BUSY") and actual_loop_id:
                self.store.clear_sleep(loop_id=actual_loop_id)
                st = self.store.get_status(loop_id=actual_loop_id, claim_lease_sec=0)
                status = st.get("status", "IDLE")
            if status == "ACTIVE":
                loop_prompt = str(st.get("continue_prompt") or "").strip()
                global_prompt = str(body.get("prompt") or "").strip()
                effective_template = loop_prompt or global_prompt
                prompt_source = "loop" if loop_prompt else ("global" if global_prompt else "default")
                prompt = format_continue_prompt(
                    effective_template,
                    actual_loop_id,
                    targeted=bool(req_loop_id),
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "should_send": True,
                        "status": "ACTIVE",
                        "loop_id": actual_loop_id,
                        "mode": st.get("mode", ""),
                        "title": st.get("title", ""),
                        "iteration": st.get("iteration", 0),
                        "max_iterations": st.get("max_iterations", 0),
                        "prompt": prompt,
                        "prompt_source": prompt_source,
                        "continue_prompt": loop_prompt,
                    },
                )
            else:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "should_send": False,
                        "status": status,
                        "loop_id": actual_loop_id,
                        "title": st.get("title", ""),
                        "iteration": st.get("iteration", 0),
                        "sleep_until": st.get("sleep_until", ""),
                        "locked_until": st.get("locked_until", ""),
                    },
                )
            return

        if route == "/sleep":
            req_loop_id = str(body.get("loop_id") or "").strip() or None
            try:
                raw_mins = body.get("sleep_minutes")
                mins = 15 if raw_mins in (None, "") else int(raw_mins)
            except (TypeError, ValueError):
                mins = 15
            reason = str(body.get("reason") or "Rate-limit / quota cooldown")
            res = self.store.sleep_loop(loop_id=req_loop_id, sleep_minutes=mins, reason=reason)
            self._send_json(200, res)
            return

        if route == "/prompt":
            req_loop_id = str(body.get("loop_id") or "").strip() or None
            raw_prompt = body.get("continue_prompt") if "continue_prompt" in body else body.get("prompt", "")
            prompt_val = "" if raw_prompt is None else str(raw_prompt)
            res = self.store.set_continue_prompt(loop_id=req_loop_id, continue_prompt=prompt_val)
            self._send_json(200 if res.get("ok") else 404, res)
            return

        if route == "/stop":
            reason = str(body.get("reason") or "Stopped from Chrome extension")
            req_loop_id = str(body.get("loop_id") or "").strip() or None
            stop_all = _as_bool(body.get("stop_all"), False)
            if req_loop_id and not stop_all:
                res = self.store.stop_loop(loop_id=req_loop_id, reason=reason)
            else:
                res = self.store.stop_all(reason=reason)
            self._send_json(200, res)
            return

        if route == "/swarm/create":
            try:
                res = self.swarm_store.create_swarm(
                    title=str(body.get("title") or ""),
                    goal=str(body.get("goal") or ""),
                    workers=body.get("workers") or [],
                    repo_root=str(body.get("repo_root") or ""),
                    base_branch=str(body.get("base_branch") or ""),
                    account_slots=body.get("account_slots"),
                    use_worktrees=self._as_bool(body.get("use_worktrees"), False),
                    coordinator_chat_path=str(body.get("coordinator_chat_path") or ""),
                    coordinator_kind=str(body.get("coordinator_kind") or "web"),
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if route == "/swarm/delegate":
            try:
                res = self.swarm_store.delegate_subagent(
                    brief=str(body.get("brief") or ""),
                    swarm_id=body.get("swarm_id"),
                    handle=str(body.get("handle") or ""),
                    parent_handle=str(body.get("parent_handle") or "coordinator"),
                    role=str(body.get("role") or "worker"),
                    owned_paths=body.get("owned_paths"),
                    forbidden_paths=body.get("forbidden_paths"),
                    verify_cmd=str(body.get("verify_cmd") or ""),
                    use_worktree=self._as_bool(body.get("use_worktree"), False),
                    repo_root=str(body.get("repo_root") or ""),
                    base_branch=str(body.get("base_branch") or ""),
                    account_slot=str(body.get("account_slot") or ""),
                    open_in_new_window=self._as_bool(body.get("open_in_new_window"), True),
                    park_parent=self._as_bool(body.get("park_parent"), False),
                    coordinator_kind=body.get("coordinator_kind"),
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if route == "/swarm/wait":
            try:
                raw_timeout = body.get("timeout_sec")
                if isinstance(raw_timeout, bool):
                    raise ValueError("'timeout_sec' must be a number, not boolean")
                timeout_sec = 300.0 if raw_timeout in (None, "") else float(raw_timeout)
                raw_interval = body.get("poll_interval_sec")
                if isinstance(raw_interval, bool):
                    raise ValueError("'poll_interval_sec' must be a number, not boolean")
                poll_interval_sec = 1.5 if raw_interval in (None, "") else float(raw_interval)
                res = self.swarm_store.wait_for_updates(
                    swarm_id=body.get("swarm_id"),
                    handle=str(body.get("handle") or "coordinator"),
                    wait_for=body.get("wait_for"),
                    timeout_sec=timeout_sec,
                    poll_interval_sec=poll_interval_sec,
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if route == "/swarm/next":
            swarm_id = str(body.get("swarm_id") or "").strip()
            handle = str(body.get("handle") or "").strip()
            if not swarm_id or not handle:
                self._send_json(400, {"ok": False, "error": "swarm_id and handle are required"})
                return
            self._send_json(200, self.swarm_store.get_member_next(swarm_id=swarm_id, handle=handle))
            return

        if route == "/swarm/spawn-ack":
            swarm_id = str(body.get("swarm_id") or "").strip()
            handle = str(body.get("handle") or "").strip()
            chat_path = str(body.get("chat_path") or "").strip()
            account_slot = str(body.get("account_slot") or "").strip()
            if not swarm_id or not handle:
                self._send_json(400, {"ok": False, "error": "swarm_id and handle are required"})
                return
            self._send_json(
                200,
                self.swarm_store.ack_spawn(
                    swarm_id=swarm_id,
                    handle=handle,
                    chat_path=chat_path,
                    account_slot=account_slot,
                ),
            )
            return

        if route == "/swarm/post":
            try:
                res = self.swarm_store.post_message(
                    swarm_id=body.get("swarm_id"),
                    author_handle=str(body.get("handle") or "user"),
                    body=str(body.get("body") or ""),
                    kind=str(body.get("kind") or "update"),
                    park=self._as_bool(body.get("park"), False),
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if route == "/swarm/kill":
            try:
                res = self.swarm_store.kill_member(
                    swarm_id=body.get("swarm_id"),
                    handle=str(body.get("handle") or ""),
                    reason=str(body.get("reason") or "Killed from Swarm UI"),
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if route == "/swarm/stop":
            try:
                res = self.swarm_store.stop_swarm(
                    swarm_id=body.get("swarm_id"),
                    status=str(body.get("status") or "STOPPED"),
                    reason=str(body.get("reason") or "Stopped from Swarm UI"),
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


class ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser(description="Run loopback HTTP bridge for gembridge-loop extension.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    store = LoopStore()
    swarm_store = SwarmStore(store.db_path)

    class BoundHandler(BridgeHandler):
        pass

    BoundHandler.store = store
    BoundHandler.swarm_store = swarm_store
    server = ReuseThreadingHTTPServer(("127.0.0.1", args.port), BoundHandler)
    print(f"[gembridge-loop] Bridge listening on http://127.0.0.1:{args.port} (DB: {store.db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
