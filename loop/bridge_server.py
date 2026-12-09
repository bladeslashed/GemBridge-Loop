#!/usr/bin/env python3
"""
Loopback-only HTTP bridge (http://127.0.0.1:8799) for the gembridge-loop Chrome extension.

Zero external dependencies (Python 3.11+ stdlib). Reads/writes the same SQLite DB
used by server.py and loop_ctl.py.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any

from loop_store import LoopStore

DEFAULT_PORT = int(os.environ.get("GEMBRIDGE_LOOP_BRIDGE_PORT", "8799"))
DEFAULT_CONTINUE_PROMPT = "Use @gembridge-loop and @Gembridge to continue my active GemBridge loop."


class BridgeHandler(BaseHTTPRequestHandler):
    store: LoopStore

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

    def do_OPTIONS(self) -> None:
        self._send_json(200, {"ok": True})

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(200, {"ok": True, "service": "gembridge-loop-bridge"})
            return
        if self.path == "/status":
            data = self.store.get_status(claim_lease_sec=0)
            self._send_json(200, data)
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body: dict[str, Any] = {}
        if length > 0:
            try:
                body = json.loads(self.rfile.read(min(length, 65536)).decode("utf-8"))
            except Exception:
                body = {}

        if self.path == "/next":
            # Peek without claiming lease (the agent itself claims lease on loop__status)
            st = self.store.get_status(claim_lease_sec=0)
            status = st.get("status", "IDLE")
            if status == "ACTIVE":
                prompt = str(body.get("prompt") or DEFAULT_CONTINUE_PROMPT).strip()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "should_send": True,
                        "status": "ACTIVE",
                        "loop_id": st.get("loop_id", ""),
                        "mode": st.get("mode", ""),
                        "title": st.get("title", ""),
                        "iteration": st.get("iteration", 0),
                        "max_iterations": st.get("max_iterations", 0),
                        "prompt": prompt,
                    },
                )
            else:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "should_send": False,
                        "status": status,
                        "loop_id": st.get("loop_id", ""),
                        "title": st.get("title", ""),
                        "iteration": st.get("iteration", 0),
                        "sleep_until": st.get("sleep_until", ""),
                        "locked_until": st.get("locked_until", ""),
                    },
                )
            return

        if self.path == "/stop":
            reason = str(body.get("reason") or "Stopped from Chrome extension")
            res = self.store.stop_all(reason=reason)
            self._send_json(200, res)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


def main() -> None:
    parser = argparse.ArgumentParser(description="Run loopback HTTP bridge for gembridge-loop extension.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    store = LoopStore()

    class BoundHandler(BridgeHandler):
        pass

    BoundHandler.store = store
    server = ThreadingHTTPServer(("127.0.0.1", args.port), BoundHandler)
    print(f"[gembridge-loop] Bridge listening on http://127.0.0.1:{args.port} (DB: {store.db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
