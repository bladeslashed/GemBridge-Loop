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
        assert tool_names[:5] == ["start", "checkpoint", "status", "stop", "list"]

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


def test_bridge_multi_loop_endpoints() -> None:
    from http.server import ThreadingHTTPServer
    import threading
    import urllib.request
    from bridge_server import BridgeHandler

    with tempfile.TemporaryDirectory() as tmp:
        store = LoopStore(Path(tmp) / "bridge.db")
        l1 = store.start_loop(mode="open", title="Loop Alpha", cwd=tmp)["loop_id"]
        l2 = store.start_loop(mode="open", title="Loop Beta", cwd=tmp)["loop_id"]
        # Put Loop Beta to sleep so we can verify independent per-loop readiness
        store.checkpoint_loop(loop_id=l2, summary="Sleeping", sleep_minutes=15)

        class TestHandler(BridgeHandler):
            pass

        TestHandler.store = store
        srv = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(path: str, method: str = "GET", body: dict | None = None) -> dict:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"} if data else {},
                )
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            loops_res = req("/loops")
            assert loops_res["ok"] is True
            assert loops_res["count"] == 2
            assert loops_res["status"] == "ACTIVE"
            by_id = {x["loop_id"]: x for x in loops_res["loops"]}
            assert by_id[l1]["status"] == "ACTIVE"
            assert by_id[l2]["status"] == "SLEEPING"

            # /next for l1 should send with targeted loop_id; /next for l2 should not send
            n1 = req("/next", "POST", {"loop_id": l1})
            assert n1["should_send"] is True
            assert l1 in n1["prompt"]

            n1_custom = req("/next", "POST", {"loop_id": l1, "prompt": "Keep going on {loop_id}!"})
            assert n1_custom["prompt"] == f"Keep going on {l1}!"

            n1_custom_no_ph = req("/next", "POST", {"loop_id": l1, "prompt": "Keep going!"})
            assert n1_custom_no_ph["prompt"] == f"Keep going! (loop_id: {l1})"

            n2 = req("/next", "POST", {"loop_id": l2})
            assert n2["should_send"] is False
            assert n2["status"] == "SLEEPING"

            # Put l1 to sleep via POST /sleep (e.g. 5-hour quota cooldown)
            sl = req("/sleep", "POST", {"loop_id": l1, "sleep_minutes": 45, "reason": "5h quota"})
            assert sl["ok"] is True
            assert sl["status"] == "SLEEPING"
            n1_sleeping = req("/next", "POST", {"loop_id": l1})
            assert n1_sleeping["should_send"] is False
            assert n1_sleeping["status"] == "SLEEPING"

            # Manual force wake on /next clears sleep and sends immediately
            n1_forced = req("/next", "POST", {"loop_id": l1, "force": True})
            assert n1_forced["should_send"] is True
            assert n1_forced["status"] == "ACTIVE"

            # Manual force wake on /next also clears a stale BUSY lease
            store.get_status(loop_id=l1, claim_lease_sec=600)
            n1_busy = req("/next", "POST", {"loop_id": l1})
            assert n1_busy["should_send"] is False
            assert n1_busy["status"] == "BUSY"
            n1_force_busy = req("/next", "POST", {"loop_id": l1, "force": True})
            assert n1_force_busy["should_send"] is True
            assert n1_force_busy["status"] == "ACTIVE"

            # Stopping l1 leaves l2 untouched
            st_stop = req("/stop", "POST", {"loop_id": l1, "reason": "done alpha"})
            assert st_stop["status"] == "STOPPED"
            loops_after = req("/loops")
            assert loops_after["count"] == 1
            assert loops_after["loops"][0]["loop_id"] == l2
        finally:
            srv.shutdown()
            srv.server_close()


def test_atomic_lease_and_null_mcp_args() -> None:
    import concurrent.futures
    from server import _handle_tool_call
    from swarm_store import SwarmStore

    with tempfile.TemporaryDirectory() as tmp:
        store = LoopStore(Path(tmp) / "race.db")
        swarm_store = SwarmStore(store.db_path)
        lid = store.start_loop(mode="open", title="Concurrent Lease", cwd=tmp)["loop_id"]

        # 6 concurrent callers trying to claim a 600s lease: strictly 1 must win, 5 must see BUSY
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda _: store.get_status(loop_id=lid, claim_lease_sec=600)["status"], range(6)))
        assert results.count("ACTIVE") == 1, f"Expected exactly 1 lease winner, got {results}"
        assert results.count("BUSY") == 5, f"Expected 5 BUSY callers, got {results}"

        # Explicit JSON null values in MCP tool args must not raise TypeError
        res_cp = _handle_tool_call(
            store,
            swarm_store,
            "checkpoint",
            {"loop_id": lid, "summary": "null-safe", "sleep_minutes": None, "run_verify": None},
        )
        assert res_cp["isError"] is False
        res_st = _handle_tool_call(store, swarm_store, "status", {"loop_id": lid, "claim_lease_sec": None})
        assert res_st["isError"] is False
        res_ls = _handle_tool_call(store, swarm_store, "list", {"limit": None})
        assert res_ls["isError"] is False


def test_run_verify_false_blocks_stale_done() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = LoopStore(Path(tmp) / "verify.db")
        lid = store.start_loop(
            mode="goal",
            goal="Verify must run on final checkpoint",
            criteria=["step 1", "step 2"],
            verify_cmd="echo ok",
            cwd=tmp,
        )["loop_id"]

        # Iter 1: verify_cmd passes (exit 0), but step 2 remains
        cp1 = store.checkpoint_loop(loop_id=lid, summary="s1", completed_criteria=["step 1"], run_verify=True)
        assert cp1["action_status"] == "CONTINUE"
        assert cp1["last_verify_exit_code"] == 0

        # Iter 2: mark step 2 done, but skip verification (run_verify=False) -> must NOT mark DONE
        cp2 = store.checkpoint_loop(loop_id=lid, summary="s2", completed_criteria=["step 2"], run_verify=False)
        assert cp2["action_status"] == "CONTINUE", f"Expected CONTINUE when run_verify=False, got {cp2['action_status']}"
        assert cp2["recent_history"][-1]["verify_exit_code"] is None

        # Iter 3: run verification -> now DONE
        cp3 = store.checkpoint_loop(loop_id=lid, summary="s3", run_verify=True)
        assert cp3["action_status"] == "DONE"
        assert cp3["status"] == "DONE"


def test_string_coercion_and_concurrent_verify() -> None:
    import concurrent.futures
    from server import _handle_tool_call
    from swarm_store import SwarmStore

    with tempfile.TemporaryDirectory() as tmp:
        store = LoopStore(Path(tmp) / "coerce.db")
        swarm_store = SwarmStore(store.db_path)
        # Single-string criteria + empty max_iterations must not split into chars or crash
        r1 = _handle_tool_call(
            store,
            swarm_store,
            "start",
            {"mode": "goal", "goal": "Single string criteria", "criteria": "finish task", "max_iterations": "", "cwd": tmp},
        )
        assert r1["isError"] is False
        d1 = json.loads(r1["content"][0]["text"])
        assert d1["remaining_criteria"] == ["finish task"]
        lid1 = d1["loop_id"]

        # String "false" for stop_all must NOT stop all loops
        lid2 = store.start_loop(mode="open", title="Keep Alive", cwd=tmp)["loop_id"]
        r_stop = _handle_tool_call(store, swarm_store, "stop", {"loop_id": lid1, "stop_all": "false", "reason": "just one"})
        assert r_stop["isError"] is False
        assert store.get_status(loop_id=lid2, claim_lease_sec=0)["status"] == "ACTIVE"

        # Concurrent verify_cmd checkpoint while another loop writes must not hit SQLITE_BUSY_SNAPSHOT
        lid3 = store.start_loop(
            mode="goal",
            goal="Slow verify",
            criteria=["ok"],
            verify_cmd="python -c \"import time; time.sleep(0.3); print('ok')\"" if sys.platform != "win32" else "Start-Sleep -Milliseconds 300; Write-Output ok",
            cwd=tmp,
        )["loop_id"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_verify = ex.submit(store.checkpoint_loop, loop_id=lid3, summary="v", completed_criteria=["ok"], run_verify=True)
            f_other = ex.submit(store.checkpoint_loop, loop_id=lid2, summary="concurrent write")
            res_v = f_verify.result()
            res_o = f_other.result()
        assert res_v["status"] == "DONE", f"Expected DONE, got {res_v}"
        assert res_o["ok"] is True


def test_per_loop_continue_prompt_and_precedence() -> None:
    from http.server import ThreadingHTTPServer
    import threading
    import urllib.request
    from bridge_server import BridgeHandler
    from server import _handle_tool_call
    from swarm_store import SwarmStore

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "prompts.db"
        store = LoopStore(db)
        swarm_store = SwarmStore(db)
        l_custom = store.start_loop(
            mode="open",
            title="Custom Prompt Loop",
            continue_prompt="Run physics audit for {loop_id}",
            cwd=tmp,
        )["loop_id"]
        l_default = store.start_loop(mode="open", title="Default Prompt Loop", cwd=tmp)["loop_id"]

        assert store.get_status(loop_id=l_custom, claim_lease_sec=0)["continue_prompt"] == "Run physics audit for {loop_id}"
        assert store.get_status(loop_id=l_default, claim_lease_sec=0)["continue_prompt"] == ""

        # Checkpoint omitting continue_prompt preserves existing override; empty string clears it
        cp_keep = _handle_tool_call(store, swarm_store, "checkpoint", {"loop_id": l_custom, "summary": "keep"})
        assert cp_keep["isError"] is False
        assert json.loads(cp_keep["content"][0]["text"])["continue_prompt"] == "Run physics audit for {loop_id}"

        class TestHandler(BridgeHandler):
            pass

        TestHandler.store = store
        srv = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(path: str, method: str = "GET", body: dict | None = None) -> dict:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"} if data else {},
                )
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # GET /loops includes continue_prompt per loop
            snap = req("/loops")
            by_id = {x["loop_id"]: x for x in snap["loops"]}
            assert by_id[l_custom]["continue_prompt"] == "Run physics audit for {loop_id}"
            assert by_id[l_default]["continue_prompt"] == ""

            # Precedence 1: per-loop override beats global default prompt
            n_custom = req("/next", "POST", {"loop_id": l_custom, "prompt": "Global baseline {loop_id}"})
            assert n_custom["prompt_source"] == "loop"
            assert n_custom["prompt"] == f"Run physics audit for {l_custom}"

            # Precedence 2: loop without override uses global default prompt
            n_global = req("/next", "POST", {"loop_id": l_default, "prompt": "Global baseline {loop_id}"})
            assert n_global["prompt_source"] == "global"
            assert n_global["prompt"] == f"Global baseline {l_default}"

            # Precedence 3: neither set falls back to built-in default
            n_builtin = req("/next", "POST", {"loop_id": l_default})
            assert n_builtin["prompt_source"] == "default"
            assert l_default in n_builtin["prompt"]

            # POST /prompt updates per-loop override (even without {loop_id}, targeted suffix is appended)
            upd = req("/prompt", "POST", {"loop_id": l_default, "continue_prompt": "Focus on UI tests"})
            assert upd["ok"] is True
            assert upd["continue_prompt"] == "Focus on UI tests"
            n_upd = req("/next", "POST", {"loop_id": l_default, "prompt": "Global baseline"})
            assert n_upd["prompt_source"] == "loop"
            assert n_upd["prompt"] == f"Focus on UI tests (loop_id: {l_default})"

            # POST /prompt with empty string resets back to global default
            clr = req("/prompt", "POST", {"loop_id": l_default, "continue_prompt": ""})
            assert clr["ok"] is True
            assert clr["continue_prompt"] == ""
            n_clr = req("/next", "POST", {"loop_id": l_default, "prompt": "Global baseline"})
            assert n_clr["prompt_source"] == "global"
            assert n_clr["prompt"] == f"Global baseline (loop_id: {l_default})"
        finally:
            srv.shutdown()
            srv.server_close()

        # Checkpoint with empty continue_prompt clears override via MCP
        cp_clr = _handle_tool_call(store, swarm_store, "checkpoint", {"loop_id": l_custom, "summary": "reset", "continue_prompt": ""})
        assert cp_clr["isError"] is False
        assert json.loads(cp_clr["content"][0]["text"])["continue_prompt"] == ""


def test_timezone_parsing_and_corrupt_lease_recovery() -> None:
    from datetime import datetime, timedelta, timezone
    from loop_store import _is_future, _parse_iso, _to_local_iso

    future_z = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past_z = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%Sz")
    assert _parse_iso(f"  {future_z}  ") is not None
    assert _is_future(f"  {future_z}  ") is True
    assert _is_future(f" {past_z} ") is False
    assert _parse_iso(None) is None
    assert _to_local_iso(f" {future_z} ") != ""

    with tempfile.TemporaryDirectory() as tmp:
        store = LoopStore(Path(tmp) / "corrupt.db")
        lid = store.start_loop(mode="open", title="Corrupt Lease Recovery", cwd=tmp)["loop_id"]
        # Inject corrupted non-ISO timestamps into locked_until & sleep_until
        with store._connect(immediate=True) as conn:
            conn.execute(
                "UPDATE loops SET locked_until = 'not-a-timestamp', sleep_until = 'bad-ts' WHERE id = ?",
                (lid,),
            )
        # Claiming a lease must succeed instead of permanently deadlocking on SQLite datetime() IS NULL
        st = store.get_status(loop_id=lid, claim_lease_sec=300)
        assert st["status"] == "ACTIVE", f"Expected ACTIVE after corrupt lease recovery, got {st}"
        assert st["locked_until"] and _is_future(st["locked_until"])


def test_bridge_malformed_json_and_error_handling() -> None:
    from http.server import ThreadingHTTPServer
    import threading
    import urllib.error
    import urllib.request
    from bridge_server import BridgeHandler
    from swarm_store import SwarmStore

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "bridge_err.db"
        store = LoopStore(db)
        swarm_store = SwarmStore(db)
        lid = store.start_loop(mode="open", title="Must Survive Bad Stop", cwd=tmp)["loop_id"]

        class TestHandler(BridgeHandler):
            pass

        TestHandler.store = store
        TestHandler.swarm_store = swarm_store
        srv = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def raw_post(path: str, payload_bytes: bytes) -> tuple[int, dict]:
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=payload_bytes,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            # Malformed JSON on /stop must return 400 and NOT stop active loops
            code, body = raw_post("/stop", b'{"loop_id": "broken')
            assert code == 400 and body["ok"] is False
            assert store.get_status(loop_id=lid, claim_lease_sec=0)["status"] == "ACTIVE"

            # Non-object JSON on /stop must return 400 and NOT stop active loops
            code2, body2 = raw_post("/stop", b"[1, 2, 3]")
            assert code2 == 400 and body2["ok"] is False
            assert store.get_status(loop_id=lid, claim_lease_sec=0)["status"] == "ACTIVE"

            # Oversized body (> 64 KiB) must return 413
            code3, body3 = raw_post("/next", b"{" + b" " * 70000 + b"}")
            assert code3 == 413 and body3["ok"] is False
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    test_goal_mode_and_resume()
    test_open_mode_unlimited_and_stop()
    test_lease_lock_and_sleep()
    test_mcp_stdio_protocol()
    test_bridge_multi_loop_endpoints()
    test_atomic_lease_and_null_mcp_args()
    test_run_verify_false_blocks_stale_done()
    test_string_coercion_and_concurrent_verify()
    test_per_loop_continue_prompt_and_precedence()
    test_timezone_parsing_and_corrupt_lease_recovery()
    test_bridge_malformed_json_and_error_handling()
    print("ALL TESTS PASSED")
