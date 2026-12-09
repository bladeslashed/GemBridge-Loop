#!/usr/bin/env python3
"""End-to-end tests for gembridge-loop (goal mode, open mode, cross-turn resume, MCP stdio)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from loop_store import LoopStore


def test_goal_mode_and_resume() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "test.db"
        store = LoopStore(db)

        started = store.start_loop(
            mode="goal",
            title="Fix auth",
            goal="Make auth tests pass",
            criteria=["Fix token bug", "Tests green"],
            verify_cmd='python -c "import sys; sys.exit(1)"',
            cwd=tmp,
            max_iterations=5,
        )
        lid = started["loop_id"]
        assert started["status"] == "ACTIVE"
        assert started["mode"] == "goal"

        # Iteration 1: verify fails, 1 criterion done -> CONTINUE
        cp1 = store.checkpoint_loop(
            loop_id=lid,
            summary="Fixed token parsing",
            completed_criteria=["Fix token bug"],
            next_step="Fix failing test",
            scratchpad="token.py line 42 fixed",
        )
        assert cp1["status"] == "ACTIVE"
        assert cp1["action_status"] == "CONTINUE"
        assert cp1["iteration"] == 1
        assert cp1["remaining_criteria"] == ["Tests green"]
        assert cp1["last_verify_exit_code"] == 1

        # Cross-turn resume via status() without loop_id
        st = store.get_status()
        assert st["loop_id"] == lid
        assert st["next_step"] == "Fix failing test"
        assert st["scratchpad"] == "token.py line 42 fixed"
        assert len(st["recent_history"]) == 1

        # Swap verify_cmd to passing and mark final criterion -> DONE
        with store._connect() as conn:
            conn.execute(
                "UPDATE loops SET verify_cmd = ? WHERE id = ?",
                ('python -c "print(\'ok\')"', lid),
            )
        cp2 = store.checkpoint_loop(
            loop_id=lid,
            summary="All tests pass",
            completed_criteria=["Tests green"],
            next_step="",
        )
        assert cp2["status"] == "DONE"
        assert cp2["action_status"] == "DONE"
        assert cp2["last_verify_exit_code"] == 0


def test_open_mode_unlimited_and_stop() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "test_open.db"
        store = LoopStore(db)

        started = store.start_loop(
            mode="open",
            title="Endless refactor",
            instructions="Keep finding and fixing small issues",
            cwd=tmp,
        )
        lid = started["loop_id"]
        assert started["mode"] == "open"
        assert started["max_iterations"] == 0

        for i in range(1, 4):
            cp = store.checkpoint_loop(
                loop_id=lid,
                summary=f"Pass {i}",
                next_step=f"Do pass {i + 1}",
                scratchpad=f"notes {i}",
            )
            assert cp["status"] == "ACTIVE"
            assert cp["action_status"] == "CONTINUE"
            assert cp["iteration"] == i

        stopped = store.stop_loop(loop_id=lid, reason="User done")
        assert stopped["status"] == "STOPPED"

        # Subsequent checkpoint after external stop immediately returns STOPPED
        cp_after = store.checkpoint_loop(loop_id=lid, summary="Should not run")
        assert cp_after["status"] == "STOPPED"


def test_mcp_stdio_protocol() -> None:
    server_py = Path(__file__).resolve().parent / "server.py"
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["GEMBRIDGE_LOOP_DB"] = str(Path(tmp) / "mcp.db")
        proc = subprocess.Popen(
            [sys.executable, str(server_py)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout

        def rpc(obj: dict) -> dict:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            assert line, f"EOF from server; stderr={proc.stderr.read()}"
            return json.loads(line)

        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        assert init["result"]["serverInfo"]["name"] == "gembridge-loop"

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()

        tools_res = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = [t["name"] for t in tools_res["result"]["tools"]]
        assert tool_names == ["start", "checkpoint", "status", "stop", "list"]

        call_start = rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "start", "arguments": {"mode": "open", "title": "Just loop"}},
            }
        )
        payload = json.loads(call_start["result"]["content"][0]["text"])
        assert payload["mode"] == "open"
        assert payload["status"] == "ACTIVE"

        call_cp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "checkpoint", "arguments": {"summary": "Did loop 1", "next_step": "Do loop 2"}},
            }
        )
        cp_payload = json.loads(call_cp["result"]["content"][0]["text"])
        assert cp_payload["action_status"] == "CONTINUE"
        assert cp_payload["iteration"] == 1

        proc.stdin.close()
        proc.wait(timeout=5)
        assert proc.returncode == 0


def test_lease_lock_and_sleep() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "test_lease.db"
        store = LoopStore(db)
        started = store.start_loop(mode="open", title="Lease test", cwd=tmp)
        lid = started["loop_id"]

        # First status() claims a 600s lease -> ACTIVE
        s1 = store.get_status(loop_id=lid, claim_lease_sec=600)
        assert s1["status"] == "ACTIVE"
        assert s1["locked_until"]

        # Second overlapping status() sees BUSY
        s2 = store.get_status(loop_id=lid, claim_lease_sec=600)
        assert s2["status"] == "BUSY"

        # Checkpoint releases lease and sets a 30-minute sleep
        cp = store.checkpoint_loop(loop_id=lid, summary="Launched training", sleep_minutes=30)
        assert cp["status"] == "ACTIVE"
        assert cp["locked_until"] == ""
        assert cp["sleep_until"]

        # Next tick during cooldown sees SLEEPING
        s3 = store.get_status(loop_id=lid, claim_lease_sec=600)
        assert s3["status"] == "SLEEPING"


if __name__ == "__main__":
    test_goal_mode_and_resume()
    test_open_mode_unlimited_and_stop()
    test_lease_lock_and_sleep()
    test_mcp_stdio_protocol()
    print("ALL TESTS PASSED")
