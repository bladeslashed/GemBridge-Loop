#!/usr/bin/env python3
"""End-to-end tests for GemBridge Agent Swarm & dynamic chat subagent delegation."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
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




def test_default_open_in_new_window() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = SwarmStore(Path(tmp) / "loops.db")
        created = store.create_swarm(
            title="Window Default Test",
            goal="Verify workers default to dedicated windows",
            workers=[
                {"handle": "w_default", "brief": "default window"},
                {"handle": "w_tab", "brief": "explicit tab", "open_in_new_window": False},
            ],
        )
        by_h = {m["handle"]: m for m in created["members"]}
        assert by_h["w_default"]["open_in_new_window"] is True
        assert by_h["w_tab"]["open_in_new_window"] is False
        store.delegate_subagent(swarm_id=created["swarm"]["swarm_id"], handle="d_win", brief="default win")
        d_tab = store.delegate_subagent(
            swarm_id=created["swarm"]["swarm_id"], handle="d_tab", brief="tab", open_in_new_window=False
        )
        by_h2 = {m["handle"]: m for m in store.get_swarm_state(swarm_id=created["swarm"]["swarm_id"])["members"]}
        assert by_h2["d_win"]["open_in_new_window"] is True
        assert by_h2["d_tab"]["open_in_new_window"] is False


def test_swarm_wait_immediate_unread_mention() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "wait_mention.db"
        lstore = LoopStore(db)
        sstore = SwarmStore(db)

        created = sstore.create_swarm(
            title="Immediate Mention Test",
            goal="Check immediate wakeup on unread mention",
            workers=[{"handle": "worker1", "brief": "Do work"}],
            coordinator_kind="antigravity",
        )
        sid = created["swarm"]["swarm_id"]

        # Advance coordinator read cursor past initial brief
        sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=0)
        # Worker posts an update mentioning @coordinator
        sstore.post_message(
            swarm_id=sid,
            author_handle="worker1",
            body="@coordinator Work complete!",
            kind="update",
            park=True,
        )

        t0 = time.monotonic()
        mcp_res = _handle_tool_call(
            lstore,
            sstore,
            "swarm_wait",
            {
                "swarm_id": sid,
                "handle": "coordinator",
                "timeout_sec": 5,
                "poll_interval_sec": 0.05,
            },
        )
        elapsed = time.monotonic() - t0
        assert mcp_res["isError"] is False, mcp_res
        res = json.loads(mcp_res["content"][0]["text"])
        assert res["ok"] is True
        assert res["reason"] == "mention", res
        assert res["swarm_id"] == sid
        assert res["swarm"]["coordinator_kind"] == "antigravity"
        assert any("@coordinator" in p["body"] for p in res["unread_posts"])
        assert len(res["members"]) == 2
        assert elapsed < 1.0, f"Expected immediate return, took {elapsed:.2f}s"

        # Also verify @all mention wakes a member
        sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=60)
        sstore.post_message(
            swarm_id=sid,
            author_handle="worker1",
            body="@all Broadcast update",
            kind="update",
        )
        res_all = sstore.wait_for_updates(
            swarm_id=sid, handle="coordinator", timeout_sec=2.0, poll_interval_sec=0.05
        )
        assert res_all["ok"] is True
        assert res_all["reason"] == "mention"


def test_swarm_wait_concurrent_verdict_unblocks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "wait_concurrent.db"
        sstore = SwarmStore(db)
        created = sstore.create_swarm(
            title="Concurrent Verdict Test",
            goal="Unblock swarm_wait from another thread",
            workers=[{"handle": "backend", "brief": "Implement feature"}],
            coordinator_kind="antigravity",
        )
        sid = created["swarm"]["swarm_id"]
        sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=60)

        def worker_thread() -> None:
            time.sleep(0.15)
            # Use a separate SwarmStore instance to verify no SQLite write-lock contention
            writer = SwarmStore(db)
            writer.post_message(
                swarm_id=sid,
                author_handle="backend",
                body="@coordinator All tests pass, verdict ready.",
                kind="verdict",
                park=True,
            )

        th = threading.Thread(target=worker_thread, daemon=True)
        th.start()
        t0 = time.monotonic()
        res = sstore.wait_for_updates(
            swarm_id=sid,
            handle="coordinator",
            timeout_sec=5.0,
            poll_interval_sec=0.05,
        )
        elapsed = time.monotonic() - t0
        th.join(timeout=2.0)

        assert res["ok"] is True
        assert res["reason"] == "mention", res
        assert res["swarm_id"] == sid
        assert any(p["kind"] == "verdict" and p["author"] == "backend" for p in res["unread_posts"])
        assert elapsed < 2.0, f"Expected prompt unblock, took {elapsed:.2f}s"


def test_swarm_wait_multi_worker_completion() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "wait_multi.db"
        sstore = SwarmStore(db)
        created = sstore.create_swarm(
            title="Multi-Worker Wait Test",
            goal="Wait for multiple workers without @coordinator mentions",
            workers=[
                {"handle": "w1", "brief": "Slice 1"},
                {"handle": "w2", "brief": "Slice 2"},
                {"handle": "w3", "brief": "Slice 3"},
            ],
            coordinator_kind="external",
        )
        sid = created["swarm"]["swarm_id"]
        sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=60)

        # Empty wait_for with timeout_sec=0 must NOT falsely report wait_for_complete
        empty_res = sstore.wait_for_updates(
            swarm_id=sid, handle="coordinator", wait_for=[], timeout_sec=0, poll_interval_sec=0.05
        )
        assert empty_res["ok"] is True
        assert empty_res["reason"] == "timeout", empty_res

        # Only w1 posts an update (not mentioning @coordinator) -> still waiting on w2 & w3
        sstore.post_message(
            swarm_id=sid,
            author_handle="w1",
            body="Slice 1 finished (no coordinator mention)",
            kind="update",
            park=False,
        )
        partial = sstore.wait_for_updates(
            swarm_id=sid,
            handle="coordinator",
            wait_for=["w1", "w2", "w3"],
            timeout_sec=0,
            poll_interval_sec=0.05,
        )
        assert partial["ok"] is True
        assert partial["reason"] == "timeout", partial

        # Background thread parks w2 and kills w3 -> all 3 targets satisfied!
        def finish_others() -> None:
            time.sleep(0.12)
            writer = SwarmStore(db)
            writer.park_member(swarm_id=sid, handle="w2")
            writer.kill_member(swarm_id=sid, handle="w3", reason="Replaced")

        th = threading.Thread(target=finish_others, daemon=True)
        th.start()
        res = sstore.wait_for_updates(
            swarm_id=sid,
            handle="coordinator",
            wait_for=["w1", "w2", "w3"],
            timeout_sec=5.0,
            poll_interval_sec=0.05,
        )
        th.join(timeout=2.0)

        assert res["ok"] is True
        assert res["reason"] == "wait_for_complete", res
        by_h = {m["handle"]: m for m in res["members"]}
        assert by_h["w2"]["status"] == "WAITING"
        assert by_h["w3"]["status"] == "KILLED"


def test_swarm_wait_timeout_and_swarm_stop() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "wait_timeout_stop.db"
        sstore = SwarmStore(db)
        created = sstore.create_swarm(
            title="Timeout and Stop Test",
            goal="Verify timeout and DONE/STOPPED exit reasons",
            workers=[{"handle": "w1", "brief": "Work"}],
        )
        sid = created["swarm"]["swarm_id"]
        sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=60)

        # timeout_sec=0 returns immediately
        t0 = time.monotonic()
        r0 = sstore.wait_for_updates(swarm_id=sid, handle="coordinator", timeout_sec=0, poll_interval_sec=1.5)
        assert r0["ok"] is True
        assert r0["reason"] == "timeout"
        assert (time.monotonic() - t0) < 0.5

        # Short positive timeout expires cleanly
        t1 = time.monotonic()
        r_short = sstore.wait_for_updates(swarm_id=sid, handle="coordinator", timeout_sec=0.15, poll_interval_sec=0.04)
        elapsed = time.monotonic() - t1
        assert r_short["ok"] is True
        assert r_short["reason"] == "timeout"
        assert elapsed >= 0.12

        # Stopping swarm unblocks wait_for_updates with swarm_done
        def stop_later() -> None:
            time.sleep(0.1)
            SwarmStore(db).stop_swarm(swarm_id=sid, status="DONE", reason="All finished")

        th = threading.Thread(target=stop_later, daemon=True)
        th.start()
        r_done = sstore.wait_for_updates(swarm_id=sid, handle="coordinator", timeout_sec=5.0, poll_interval_sec=0.04)
        th.join(timeout=2.0)
        assert r_done["ok"] is True
        assert r_done["reason"] == "swarm_done", r_done
        assert r_done["swarm"]["status"] == "DONE"


def test_coordinator_kind_persistence_and_migration() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # 1. Create legacy DB without coordinator_kind column
        legacy_db = Path(tmp) / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE swarms (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                goal TEXT NOT NULL DEFAULT '',
                repo_root TEXT NOT NULL DEFAULT '',
                base_branch TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL CHECK(status IN ('ACTIVE', 'DONE', 'STOPPED')),
                stop_reason TEXT NOT NULL DEFAULT '',
                account_slots_json TEXT NOT NULL DEFAULT '["u/0"]',
                stall_notified_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO swarms (id, title, goal, status, created_at, updated_at)
            VALUES ('sw_legacy01', 'Legacy Swarm', 'Old goal', 'ACTIVE', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        # SwarmStore init must safely ALTER TABLE and default existing rows to 'web'
        sstore = SwarmStore(legacy_db)
        st_legacy = sstore.get_swarm_state(swarm_id="sw_legacy01")
        assert st_legacy["swarm"]["coordinator_kind"] == "web"
        listed_legacy = sstore.list_swarms()
        assert any(s["swarm_id"] == "sw_legacy01" and s["coordinator_kind"] == "web" for s in listed_legacy["swarms"])

        # 2. Fresh create_swarm with coordinator_kind='antigravity'
        c = sstore.create_swarm(
            title="Antigravity Swarm",
            goal="Coordinate from Antigravity",
            workers=[{"handle": "w1", "brief": "Task 1"}],
            coordinator_kind="antigravity",
        )
        sid = c["swarm"]["swarm_id"]
        assert c["swarm"]["coordinator_kind"] == "antigravity"
        assert sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=0)["coordinator_kind"] == "antigravity"

        # 3. delegate_subagent auto-creating a swarm with coordinator_kind='external'
        db2 = Path(tmp) / "delegate_kind.db"
        sstore2 = SwarmStore(db2)
        d = sstore2.delegate_subagent(
            brief="External delegated task",
            handle="ext_worker",
            coordinator_kind="external",
        )
        assert d["ok"] is True
        assert d["coordinator_kind"] == "external"
        assert sstore2.get_swarm_state(swarm_id=d["swarm_id"])["swarm"]["coordinator_kind"] == "external"

        # 4. Invalid coordinator_kind raises ValueError
        try:
            sstore2.create_swarm(
                goal="Bad kind",
                workers=[{"handle": "w1", "brief": "x"}],
                coordinator_kind="invalid_kind",
            )
            raise AssertionError("Expected ValueError for invalid coordinator_kind")
        except ValueError:
            pass


def test_bridge_swarm_wait_and_coordinator_kind() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "bridge_wait.db"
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
            def req(path: str, method: str = "GET", payload: dict | None = None, timeout: float = 5.0) -> dict:
                data = json.dumps(payload).encode("utf-8") if payload is not None else None
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"} if data else {},
                )
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            created = req(
                "/swarm/create",
                "POST",
                {
                    "title": "HTTP Wait Test",
                    "goal": "Test /swarm/wait over HTTP",
                    "workers": [{"handle": "w1", "brief": "Run task"}],
                    "coordinator_kind": "antigravity",
                },
            )
            assert created["ok"] is True
            sid = created["swarm"]["swarm_id"]
            assert created["swarm"]["coordinator_kind"] == "antigravity"
            sstore.read_board(swarm_id=sid, handle="coordinator", claim_lease_sec=60)

            def post_after_delay() -> None:
                time.sleep(0.15)
                req(
                    "/swarm/post",
                    "POST",
                    {
                        "swarm_id": sid,
                        "handle": "w1",
                        "body": "@coordinator Done via HTTP",
                        "kind": "verdict",
                        "park": True,
                    },
                )

            poster = threading.Thread(target=post_after_delay, daemon=True)
            poster.start()
            wait_res = req(
                "/swarm/wait",
                "POST",
                {
                    "swarm_id": sid,
                    "handle": "coordinator",
                    "timeout_sec": 5,
                    "poll_interval_sec": 0.05,
                },
                timeout=6.0,
            )
            poster.join(timeout=2.0)
            assert wait_res["ok"] is True
            assert wait_res["reason"] == "mention", wait_res
            assert wait_res["swarm"]["coordinator_kind"] == "antigravity"
            assert any("@coordinator" in p["body"] for p in wait_res["unread_posts"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    test_adhoc_delegate_and_parent_wakeup()
    test_bridge_swarm_delegate_endpoint()
    test_default_open_in_new_window()
    test_swarm_wait_immediate_unread_mention()
    test_swarm_wait_concurrent_verdict_unblocks()
    test_swarm_wait_multi_worker_completion()
    test_swarm_wait_timeout_and_swarm_stop()
    test_coordinator_kind_persistence_and_migration()
    test_bridge_swarm_wait_and_coordinator_kind()
    print("ALL SWARM TESTS PASSED")
