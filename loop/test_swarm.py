#!/usr/bin/env python3
"""End-to-end tests for GemBridge Agent Swarm & dynamic chat subagent delegation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import urllib.request

from bridge_server import BridgeHandler, ReuseThreadingHTTPServer
from loop_store import LoopStore
from server import _handle_tool_call
from swarm_store import SwarmStore


def test_adhoc_delegate_and_parent_wakeup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "swarm.db"
        lstore = LoopStore(db)
        sstore = SwarmStore(db)

        # 1. Delegate without pre-creating a swarm -> auto-creates delegation swarm & SPAWNING subagent
        mcp_res = _handle_tool_call(
            lstore,
            sstore,
            "swarm_delegate",
            {
                "brief": "Audit auth middleware for race conditions",
                "handle": "auditor",
                "parent_handle": "coordinator",
                "account_slot": "u/3",
                "open_in_new_window": True,
                "park_parent": True,
            },
        )
        assert mcp_res["isError"] is False, mcp_res
        res = json.loads(mcp_res["content"][0]["text"])
        assert res["ok"] is True
        sid = res["swarm_id"]
        sub = res["subagent"]
        assert sub["handle"] == "auditor"
        assert sub["status"] == "SPAWNING"
        assert sub["parent_handle"] == "coordinator"
        assert sub["account_slot"] == "u/3"
        assert sub["open_in_new_window"] is True
        assert res["parent_parked"] is True

        # Coordinator should now be WAITING (zero-token parked)
        st = sstore.get_swarm_state(swarm_id=sid)
        by_h = {m["handle"]: m for m in st["members"]}
        assert by_h["coordinator"]["status"] == "WAITING"
        assert by_h["auditor"]["status"] == "SPAWNING"

        # 2. Extension opens new chat tab on /u/3/app/chat99999 and calls ack_spawn
        ack = sstore.ack_spawn(
            swarm_id=sid,
            handle="auditor",
            chat_path="/u/3/app/chat99999",
            account_slot="u/3",
        )
        assert ack["ok"] is True
        assert ack["member"]["status"] == "ACTIVE"
        assert ack["member"]["chat_path"] == "/u/3/app/chat99999"

        # 3. Subagent can delegate a nested sub-subagent on the same swarm
        nested = sstore.delegate_subagent(
            swarm_id=sid,
            brief="Write regression test for auth race",
            parent_handle="auditor",
            role="verifier",
            park_parent=True,
        )
        assert nested["ok"] is True
        sub2 = nested["subagent"]["handle"]
        assert sub2.startswith("sub-verifier-")
        assert nested["subagent"]["parent_handle"] == "auditor"
        assert nested["subagent"]["status"] == "SPAWNING"

        # 4. Nested subagent finishes and @mentions @auditor -> wakes @auditor!
        post1 = sstore.post_message(
            swarm_id=sid,
            author_handle=sub2,
            body="@auditor Regression test added and passing.",
            kind="verdict",
            park=True,
        )
        assert "auditor" in post1["woken_members"]

        # 5. @auditor reports final verdict mentioning @coordinator -> wakes @coordinator!
        post2 = sstore.post_message(
            swarm_id=sid,
            author_handle="auditor",
            body="@coordinator Audit complete, 1 race fixed and verified.",
            kind="verdict",
            park=True,
        )
        assert "coordinator" in post2["woken_members"]


def test_bridge_swarm_delegate_endpoint() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "bridge_swarm.db"
        lstore = LoopStore(db)
        sstore = SwarmStore(db)

        class TestHandler(BridgeHandler):
            pass

        TestHandler.store = lstore
        TestHandler.swarm_store = sstore
        srv = ReuseThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def req(path: str, method: str = "GET", payload: dict | None = None) -> dict:
                data = json.dumps(payload).encode("utf-8") if payload is not None else None
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"} if data else {},
                )
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            d = req(
                "/swarm/delegate",
                "POST",
                {"brief": "Check docs", "handle": "docs-helper", "account_slot": "u/4"},
            )
            assert d["ok"] is True
            sid = d["swarm_id"]

            state = req("/swarm/state")
            assert state["swarm"]["swarm_id"] == sid
            assert any(m["handle"] == "docs-helper" and m["status"] == "SPAWNING" for m in state["members"])

            ack = req(
                "/swarm/spawn-ack",
                "POST",
                {"swarm_id": sid, "handle": "docs-helper", "chat_path": "/u/4/app/abc12345", "account_slot": "u/4"},
            )
            assert ack["ok"] is True
            assert ack["member"]["status"] == "ACTIVE"
        finally:
            srv.shutdown()
            srv.server_close()




def test_default_single_window_tabs() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = SwarmStore(Path(tmp) / "loops.db")
        created = store.create_swarm(
            title="Single Window Default Test",
            goal="Verify workers default to same-window tabs unless open_in_new_window=True",
            workers=[
                {"handle": "w_default", "brief": "default tab"},
                {"handle": "w_win", "brief": "explicit window", "open_in_new_window": True},
            ],
        )
        by_h = {m["handle"]: m for m in created["members"]}
        assert by_h["w_default"]["open_in_new_window"] is False
        assert by_h["w_win"]["open_in_new_window"] is True
        store.delegate_subagent(swarm_id=created["swarm"]["swarm_id"], handle="d_default", brief="default tab")
        store.delegate_subagent(
            swarm_id=created["swarm"]["swarm_id"], handle="d_win", brief="explicit win", open_in_new_window=True
        )
        by_h2 = {m["handle"]: m for m in store.get_swarm_state(swarm_id=created["swarm"]["swarm_id"])["members"]}
        assert by_h2["d_default"]["open_in_new_window"] is False
        assert by_h2["d_win"]["open_in_new_window"] is True


def test_stall_unresponsive_active_member_escalation_and_cap() -> None:
    from datetime import datetime, timedelta

    with tempfile.TemporaryDirectory() as tmp:
        store = SwarmStore(Path(tmp) / "stall_active.db")
        created = store.create_swarm(
            title="Stall Active Test",
            goal="Catch unresponsive ACTIVE verifier like sw_0f06b951",
            workers=[{"handle": "verifier", "role": "verifier", "brief": "Verify changes"}],
        )
        sid = created["swarm"]["swarm_id"]
        store.ack_spawn(swarm_id=sid, handle="verifier", chat_path="/u/2/app/verif1234", account_slot="u/2")
        store.park_member(swarm_id=sid, handle="coordinator")

        # Simulate verifier actively working (BUSY lease): must NOT trigger stall even if updated_at is old
        old_ts = (datetime.now().astimezone() - timedelta(seconds=400)).isoformat(timespec="seconds")
        future_lock = (datetime.now().astimezone() + timedelta(seconds=300)).isoformat(timespec="seconds")
        with store._connect() as conn:
            conn.execute(
                "UPDATE swarm_members SET updated_at = ?, locked_until = ? WHERE swarm_id = ? AND handle = 'verifier'",
                (old_ts, future_lock, sid),
            )
        assert store.check_stall(sid, stall_sec=180) is False

        # Now expire verifier's lease so it is stuck ACTIVE with unread mention #1 -> Alert #1 re-pings @verifier
        with store._connect() as conn:
            conn.execute(
                "UPDATE swarm_members SET updated_at = ?, locked_until = '' WHERE swarm_id = ? AND handle = 'verifier'",
                (old_ts, sid),
            )
        assert store.check_stall(sid, stall_sec=180) is True
        st1 = store.get_swarm_state(swarm_id=sid)
        last1 = st1["posts"][-1]
        assert last1["author"] == "monitor"
        assert last1["mentions"] == ["verifier"]
        assert "[stall]" in last1["body"] and "#1" in last1["body"]

        # Immediate second check inside cooldown -> must NOT spam
        assert store.check_stall(sid, stall_sec=180) is False

        # After cooldown elapses with still no reply -> Alert #2 escalates to @coordinator!
        with store._connect() as conn:
            conn.execute(
                "UPDATE swarms SET stall_notified_at = ?, updated_at = ? WHERE id = ?",
                (old_ts, old_ts, sid),
            )
            conn.execute(
                "UPDATE swarm_members SET updated_at = ? WHERE swarm_id = ? AND handle = 'verifier'",
                (old_ts, sid),
            )
        assert store.check_stall(sid, stall_sec=180) is True
        st2 = store.get_swarm_state(swarm_id=sid)
        last2 = st2["posts"][-1]
        assert last2["author"] == "monitor"
        assert last2["mentions"] == ["coordinator"]
        assert "@verifier" in last2["body"]

        # Alert #3 allowed; Alert #4 capped (MAX_STALL_ALERTS = 3)
        with store._connect() as conn:
            conn.execute("UPDATE swarms SET stall_notified_at = ?, updated_at = ? WHERE id = ?", (old_ts, old_ts, sid))
            conn.execute("UPDATE swarm_members SET updated_at = ? WHERE swarm_id = ? AND handle = 'verifier'", (old_ts, sid))
        assert store.check_stall(sid, stall_sec=180) is True
        with store._connect() as conn:
            conn.execute("UPDATE swarms SET stall_notified_at = ?, updated_at = ? WHERE id = ?", (old_ts, old_ts, sid))
            conn.execute("UPDATE swarm_members SET updated_at = ? WHERE swarm_id = ? AND handle = 'verifier'", (old_ts, sid))
        assert store.check_stall(sid, stall_sec=180) is False


def test_stall_spawning_timeout() -> None:
    from datetime import datetime, timedelta

    with tempfile.TemporaryDirectory() as tmp:
        store = SwarmStore(Path(tmp) / "stall_spawn.db")
        created = store.create_swarm(
            title="Spawn Timeout Test",
            goal="Detect worker stuck in SPAWNING",
            workers=[{"handle": "stuck_worker", "brief": "Do work"}],
        )
        sid = created["swarm"]["swarm_id"]
        store.park_member(swarm_id=sid, handle="coordinator")
        old_ts = (datetime.now().astimezone() - timedelta(seconds=150)).isoformat(timespec="seconds")
        with store._connect() as conn:
            conn.execute(
                "UPDATE swarm_members SET updated_at = ? WHERE swarm_id = ? AND handle = 'stuck_worker'",
                (old_ts, sid),
            )
        assert store.check_stall(sid, stall_sec=180, spawn_timeout_sec=90) is True
        st = store.get_swarm_state(swarm_id=sid)
        assert st["posts"][-1]["mentions"] == ["coordinator"]
        assert "SPAWNING" in st["posts"][-1]["body"]
        by_h = {m["handle"]: m for m in st["members"]}
        assert by_h["coordinator"]["status"] == "ACTIVE"


def test_stall_all_waiting_and_dedicated_monitor() -> None:
    from datetime import datetime, timedelta

    with tempfile.TemporaryDirectory() as tmp:
        store = SwarmStore(Path(tmp) / "stall_monitor.db")
        created = store.create_swarm(
            title="Monitor Test",
            goal="Wake dedicated @monitor on all-WAITING deadlock",
            workers=[{"handle": "backend", "brief": "Implement feature"}],
            include_monitor=True,
        )
        sid = created["swarm"]["swarm_id"]
        by_h = {m["handle"]: m for m in created["members"]}
        assert "monitor" in by_h and by_h["monitor"]["role"] == "monitor"

        # Spawn and park everyone (backend posts result without @coordinator!)
        store.ack_spawn(swarm_id=sid, handle="backend", chat_path="/u/1/app/back1234", account_slot="u/1")
        store.ack_spawn(swarm_id=sid, handle="monitor", chat_path="/u/0/app/mon12345", account_slot="u/0")
        store.park_member(swarm_id=sid, handle="monitor")
        store.park_member(swarm_id=sid, handle="coordinator")
        store.post_message(swarm_id=sid, author_handle="backend", body="Done with backend slice!", kind="update", park=True)

        old_ts = (datetime.now().astimezone() - timedelta(seconds=300)).isoformat(timespec="seconds")
        with store._connect() as conn:
            conn.execute("UPDATE swarms SET updated_at = ? WHERE id = ?", (old_ts, sid))

        # Alert #1 wakes dedicated @monitor!
        assert store.check_all_stalls(stall_sec=180) == 1
        st = store.get_swarm_state(swarm_id=sid)
        by_h2 = {m["handle"]: m for m in st["members"]}
        assert by_h2["monitor"]["status"] == "ACTIVE"
        assert st["posts"][-1]["mentions"] == ["monitor"]
        assert "unaddressed:" in st["posts"][-1]["body"]


if __name__ == "__main__":
    test_adhoc_delegate_and_parent_wakeup()
    test_bridge_swarm_delegate_endpoint()
    test_default_single_window_tabs()
    test_stall_unresponsive_active_member_escalation_and_cap()
    test_stall_spawning_timeout()
    test_stall_all_waiting_and_dedicated_monitor()
    print("ALL SWARM TESTS PASSED")
