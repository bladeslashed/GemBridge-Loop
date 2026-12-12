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


if __name__ == "__main__":
    test_adhoc_delegate_and_parent_wakeup()
    test_bridge_swarm_delegate_endpoint()
    test_default_open_in_new_window()
    print("ALL SWARM TESTS PASSED")
