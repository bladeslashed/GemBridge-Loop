# GemBridge Persistent Loop Architecture

A self-contained, zero-dependency persistent loop extension for [GemBridge](https://github.com/mingzi206-gh/GemBridge) that lets an AI agent keep working across Gemini App turn limits—supporting both **goal-based loops** (run until criteria & verification pass) and **open loops** (run continuously until stopped)—with overlap lease locking, adaptive sleep cooldowns, hands-free browser auto-continuation, and a native Rust SQLite/Cloud DB viewer.

## Architecture Overview

| Component | Path | Purpose |
| :--- | :--- | :--- |
| **MCP Loop & Swarm Server** | `server.py`, `loop_store.py`, `swarm_store.py` | Zero-dependency Python 3.11+ stdio MCP server backed by SQLite WAL (`loops.db`). Exposes `start/checkpoint/status/stop/list` and `swarm_create/read/post/park/kill/status/stop/list`. |
| **CLI Controllers** | `loop_ctl.py`, `swarm_ctl.py` | Command-line tools to start, inspect, steer, list, or stop loops and swarms from your terminal. |
| **Loopback HTTP Bridge & Swarm UI** | `bridge_server.py`, `swarm_ui.py`, `start-bridge.bat` | Local-only (`127.0.0.1:8799`) HTTP bridge for the Chrome extension plus a live **Swarm Board / Members / Graph Replay** web dashboard at `http://127.0.0.1:8799/swarm`. |
| **Browser Auto-Continuation & Swarm Extension** | `extension/` | Unpacked Chrome / Opera GX MV3 extension (`v0.5.0`) supporting multiple concurrent loops across tabs/accounts AND auto-spawning / `@mention`-driven Agent Swarm tabs (round-robin across `u/0`, `u/1`). |
| **Native Rust DB Viewer** | `loop-viewer/` | Native `eframe`/`egui` desktop app with statically bundled SQLite (`rusqlite`) to inspect loops, criteria, scratchpads, iteration history, run read-only SQL queries, clear sleep/leases, or stop individual loops. Also supports querying a `gemini-mcp-gateway` Cloud endpoint via `~/.gemini-mcp/config.json`. |
| **Gemini Skill** | `skill/SKILL.md` | Ready-to-import `gembridge-loop` skill instructing the agent how to start, resume, checkpoint, and sleep loops cleanly. |

### Key State Machine Features
- **Two Loop Modes:**
  - `goal`: loops until all `criteria` are checked off and `verify_cmd` (if configured) exits `0`.
  - `open`: goal-less loop driven by standing `instructions` until manually stopped or `max_iterations` is reached (`0` = unlimited).
- **Overlap Lease Locking (`BUSY`):** Calling `loop_status` claims a lease (`locked_until`, default 600s) so concurrent browser ticks or watchdog schedules never collide on the same loop. `loop_checkpoint` releases the lease immediately.
- **Adaptive Cooldown Sleep (`SLEEPING`):** Passing `sleep_minutes` to `loop_checkpoint` sets `sleep_until`, pausing the loop until the timer expires so the agent does not waste turns polling long builds, training runs, or evals.

---

## Quick Start

### 1. Register the MCP Server in GemBridge
Open the GemBridge Local Control Center (`http://127.0.0.1:8787/ui`) → **Local MCP Hub** and add a stdio server:

- **Name:** `loop`
- **Mode:** `direct`
- **Command:** `python` (or the full path to your Python 3.11+ executable)
- **Args:** `<path-to-this-folder>/server.py`
- **Env (optional):**
  - `GEMBRIDGE_LOOP_DB=<path-to-this-folder>/loops.db`
  - `GEMBRIDGE_LOOP_DEFAULT_CWD=<your-workspace-path>`

### 2. Import the Gemini Skill
Import `skill/SKILL.md` into Gemini as `gembridge-loop`.

### 3. Enable Browser Auto-Continuation (Optional, Recommended)
1. Start the local HTTP bridge:
   - **Windows:** double-click `start-bridge.bat`
   - **macOS / Linux:** `python3 bridge_server.py`
2. Open `chrome://extensions` (or `opera://extensions`), enable **Developer mode**, click **Load unpacked**, and select the `extension/` folder.
3. Open your Gemini Web chat tab, click the **GemBridge Loop Driver** icon, and click **Attach This Chat**.

### 4. Build the Native Rust DB Viewer (Optional)
Requires the Rust toolchain (`cargo` / `rustc`):

```bash
cd loop-viewer
cargo build --release
```

The standalone binary is produced at `loop-viewer/target/release/loop-viewer.exe` (or `loop-viewer` on macOS/Linux). Copy it next to `loops.db` or point the **DB Path** input to your `loops.db` file.

---

## CLI Usage (`loop_ctl.py`)

```bash
# Start a goal-based loop
python loop_ctl.py start-goal --title "Fix auth" --goal "All auth tests pass" --criteria "Fix token bug" --criteria "Tests green" --verify "pytest -q" --cwd "/path/to/repo"

# Start an open (goal-less) loop
python loop_ctl.py start-open --title "Continuous polish" --instructions "Find and fix one high-impact issue per turn" --cwd "/path/to/repo"

# Check status / list / stop
python loop_ctl.py status
python loop_ctl.py list
python loop_ctl.py stop
```

## Running Tests

```bash
python test_loop.py
```

## Security & Privacy Notes
- `loops.db` is created locally on first run and excluded via `.gitignore`.
- `bridge_server.py` binds strictly to `127.0.0.1` (loopback only).
- No API keys, tokens, or personal paths are stored in this repository.
