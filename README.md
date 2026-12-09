# GemBridge-Loop

A fork of [**mingzi206-gh/GemBridge**](https://github.com/mingzi206-gh/GemBridge) that adds a persistent multi-turn loop architecture (`loop/`), hands-free browser auto-continuation, and a native Rust loop database viewer.

> For base GemBridge installation, Local Control Center setup, and core MCP tools, see the original repository: [**github.com/mingzi206-gh/GemBridge**](https://github.com/mingzi206-gh/GemBridge).

## Features Added in This Fork

All additions live under [`loop/`](./loop/) with zero modifications to upstream GemBridge core files:

### 1. Persistent Loop MCP Server (`loop/server.py`, `loop/loop_store.py`)
- Zero-dependency Python 3.11+ stdio MCP server backed by SQLite WAL (`loops.db`).
- Exposes `loop_start`, `loop_status`, `loop_checkpoint`, `loop_stop`, and `loop_list`.
- **Two Loop Modes:**
  - **`goal`**: continues until all `criteria` are checked off and `verify_cmd` (if set) exits `0`.
  - **`open`**: goal-less loop driven by standing `instructions` until manually stopped or `max_iterations` is reached (`0` = unlimited).
- **Overlap Lease Locking (`BUSY`):** `loop_status` claims a lease (`locked_until`, default 600s) so concurrent browser ticks or watchdog schedules never collide; `loop_checkpoint` releases it immediately.
- **Adaptive Cooldown Sleep (`SLEEPING`):** `loop_checkpoint(..., sleep_minutes=N)` sets `sleep_until` so the loop pauses cleanly while waiting on long builds, training runs, or evals instead of burning turns polling.

### 2. CLI Controller & Test Suite (`loop/loop_ctl.py`, `loop/test_loop.py`)
- Start, inspect, list, or stop loops directly from the command line (`start-goal`, `start-open`, `status`, `list`, `stop`).
- Self-contained test suite (`python loop/test_loop.py`).

### 3. Loopback Bridge & Browser Auto-Continuation (`loop/bridge_server.py`, `loop/start-bridge.bat`, `loop/extension/`)
- Local-only (`127.0.0.1:8799`) HTTP bridge reading the same `loops.db`.
- Unpacked Chrome / Opera GX Manifest V3 extension (**GemBridge Loop Driver**) that pins to your active `gemini.google.com` chat tab and automatically sends the continuation prompt ~3.5s after a turn finishes—automatically skipping while `SLEEPING` or `BUSY`.

### 4. Native Rust DB Viewer (`loop/loop-viewer/`)
- Standalone native desktop app (`eframe` / `egui`) with statically bundled SQLite (`rusqlite`)—no runtime DLLs required.
- Inspects active/past loops, criteria, scratchpads, `sleep_until` / `locked_until`, and `loop_history`.
- Includes a read-only **SQL Query** tab, one-click **Clear Sleep/Lease**, single-loop **Stop**, and an optional **Cloud** mode for querying a `gemini-mcp-gateway` endpoint.

### 5. Gemini Skill (`loop/skill/SKILL.md`)
- Ready-to-import `gembridge-loop` skill with explicit instructions for `BUSY`/`SLEEPING` handling, mandatory `sleep_minutes` checkpointing, and wake-up reporting.

---

## Quick Setup (New Features)

1. **Install & run base GemBridge** following the [original GemBridge README](https://github.com/mingzi206-gh/GemBridge#readme).
2. **Register the Loop MCP server** in GemBridge Local Control Center (`http://127.0.0.1:8787/ui` → **Local MCP Hub**):
   - **Name:** `loop` | **Mode:** `direct`
   - **Command:** `python` | **Args:** `<repo-path>/loop/server.py`
3. **Import the skill:** load [`loop/skill/SKILL.md`](./loop/skill/SKILL.md) into Gemini as `gembridge-loop`.
4. **Enable browser auto-continuation (optional):**
   - Run `loop/start-bridge.bat` (or `python3 loop/bridge_server.py`).
   - Load `loop/extension/` as an unpacked extension in `chrome://extensions` (or `opera://extensions`), then click **Attach This Chat** on your Gemini tab.
5. **Build the Rust DB viewer (optional):**
   ```bash
   cd loop/loop-viewer
   cargo build --release
   ```

See [`loop/README.md`](./loop/README.md) for CLI examples and environment variables.

## Credits
- Built on top of [**mingzi206-gh/GemBridge**](https://github.com/mingzi206-gh/GemBridge).
