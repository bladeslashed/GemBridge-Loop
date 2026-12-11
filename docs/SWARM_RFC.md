# RFC: GemBridge Agent Swarms (`/swarm` for Gemini Web)

**Branch:** `exp/agent-swarm`  
**Status:** Exploration / Architecture Proposal  
**Base Version:** `v0.4.0` (Multi-loop & multi-account Chrome extension + loopback bridge)

---

## 1. Goal & Inspiration

Bring an **Antigravity `/swarm`-style** multi-agent workflow to **Gemini Web + GemBridge**, using zero external LLM API keys by orchestrating parallel Gemini Web tabs (optionally spread across multiple Google accounts `/u/0/`, `/u/1/` to multiply quota).

### Core Antigravity `/swarm` Primitives Mapped to GemBridge

| Antigravity `/swarm` Primitive | GemBridge Swarm Equivalent | Already Exists? |
| :--- | :--- | :--- |
| **Coordinator conversation** | Your main Gemini Web tab running `@gembridge-swarm` (plans, briefs workers, merges, reports). | Partial (`@gembridge-loop` skill pattern) |
| **Named Workers (`@parser`, `@api-tests`, `@docs`)** | Independent Gemini Web tabs, each bound to a `@handle` and its own brief + owned file globs. | **Yes** (`v0.4.0` per-tab binding map) |
| **Adversarial `@verifier` & `@monitor`** | Dedicated worker tab that inspects diffs/runs tests and posts bugs back via `@worker`; `@monitor` wakes if all workers stall. | New (protocol + bridge watchdog) |
| **Single Shared Append-Only Board** | SQLite WAL table `swarm_posts` with `@handle` / `@all` mentions (no private worker DMs). | New (`swarm_store.py`) |
| **Zero-Token Idle Parking** | Worker calls `swarm__park` -> status becomes `WAITING`. Extension stops nudging its tab until another member mentions `@handle` or `@all`. | **Yes** (mirrors `SLEEPING` in `loop_store.py`) |
| **Isolated Git Worktrees** | One git worktree per worker under `.worktrees/<swarm>-<handle>` on its own branch so parallel edits never collide. | **Yes** (GemBridge ships `gateway/wt.py` + `exec_tool: wt`) |
| **Live Swarm UI (Board / Members / Graph)** | Local web UI served directly by `bridge_server.py` at `http://127.0.0.1:8799/swarm` (SSE/polling). | New (zero extra deps) |
| **Auto-Spawning Workers** | Chrome extension (`tabs` permission already granted) opens new Gemini tabs (`chrome.tabs.create`) round-robin across configured accounts (`/u/0/app`, `/u/1/app`) and injects each worker's brief. | New (small extension upgrade) |

---

## 2. Architecture Overview

```text
  [Your Main Tab: @coordinator]          [Tab 2: @backend (u/0)]       [Tab 3: @verifier (u/1)]
               |                                   |                              |
               +----------------+------------------+------------------------------+
                                | MCP over GemBridge (:8787)
                                v
                   [GemBridge Local MCP Hub]
                                | stdio
                                v
                   [loop/server.py + swarm_store.py] <---> SQLite WAL (loops.db)
                                                                  ^
                                                                  |
                   [loop/bridge_server.py (:8799)] ---------------+
                     |  - GET  /swarm/state      (board + members + graph)
                     |  - GET  /swarm/ui         (live local Board/Members/Graph page)
                     |  - POST /swarm/next       (per-member wake check)
                     |  - POST /swarm/spawn-ack  (extension records tab <-> member)
                     v
            [GemBridge Loop Chrome Extension (MV3)]
              - Spawns tabs for unspawned members (round-robin u/0, u/1)
              - Nudges ONLY tabs whose member status == ACTIVE (unread mentions)
              - Parks WAITING tabs at 0 turns / 0 quota
```

---

## 3. SQLite Schema (`swarm_store.py`)

Stored in the same WAL-mode SQLite DB (`loops.db`) for atomic transactions and zero extra infrastructure:

1. **`swarms`**
   - `id` (`sw_<8hex>`), `title`, `goal`, `repo_root`, `base_branch`, `status` (`ACTIVE | DONE | STOPPED`), `created_at`, `updated_at`
2. **`swarm_members`**
   - `id` (`sm_<8hex>`), `swarm_id`, `handle` (e.g. `coordinator`, `backend`, `verifier`), `role` (`coordinator | worker | verifier | monitor`)
   - `status` (`SPAWNING | ACTIVE | WAITING | KILLED`)
   - `brief` (public task spec), `owned_paths_json`, `forbidden_paths_json`, `verify_cmd`
   - `worktree_path`, `branch`, `account_slot` (`u/0`, `u/1`, ...), `chat_path`
   - `last_read_post_id` (cursor for unread posts), `locked_until` (lease to prevent double-nudges)
3. **`swarm_posts`** (append-only shared board)
   - `id` (`INTEGER PRIMARY KEY AUTOINCREMENT`), `swarm_id`, `author_handle`
   - `mentions_json` (parsed `@handle` / `@all` list), `kind` (`brief | update | question | review | verdict | system`)
   - `body`, `created_at`

### Wakeup Rule (Zero-Token Parking)
- When a member finishes its current turn and has nothing left to do, it calls `swarm__park(handle=...)` -> `status = 'WAITING'`, `locked_until = ''`.
- Whenever **any** member calls `swarm__post(body="@verifier ready for review ...")`:
  - `swarm_store.py` parses all `@<handle>` mentions (and `@all`).
  - Every mentioned member currently in `WAITING` is atomically flipped to `ACTIVE`.
  - The extension's 6s poll sees `member.status === "ACTIVE"`, wakes that tab, and injects:
    `Use @gembridge-swarm and @Gembridge as @verifier in swarm sw_xxxxxxxx to read new board posts and act.`
  - Unmentioned `WAITING` tabs receive **zero messages** and burn **zero Gemini quota**.

---

## 4. MCP Tool Surface (`swarm__*`)

| Tool | Caller | Behavior |
| :--- | :--- | :--- |
| `swarm__create` | Coordinator | Creates swarm, registers `@coordinator` + named workers (`handle`, `role`, `brief`, `owned_paths`, `verify_cmd`, `use_worktree=true`), posts initial briefs to board, marks workers `SPAWNING`. |
| `swarm__read` | Any member | Claims a short lease (`locked_until`), returns unread posts since `last_read_post_id` + member's brief, worktree path, and roster status. |
| `swarm__post` | Any member | Appends a post to the shared board, parses `@mentions`, wakes mentioned `WAITING` members -> `ACTIVE`, and optionally parks the author in one call (`park=true`). |
| `swarm__park` | Any member | Releases lease and sets `status = 'WAITING'` until mentioned again. |
| `swarm__kill` | Coordinator | Permanently marks a worker `KILLED` (cannot be restarted; spawn a fresh handle if needed). |
| `swarm__status` | Coordinator / User | Full swarm snapshot (board tail, roster states, worktree branches, stall detection). |

---

## 5. Key Catches & Mitigations (Gemini Web Reality Check)

| Challenge | Why it happens on Gemini Web | Mitigation |
| :--- | :--- | :--- |
| **Auto-opening new chats & selecting MCP/model** | Newly opened `gemini.google.com/u/1/app` tabs start on a blank chat; Gemini Web remembers the last selected model per account, and Connected Apps (`@Gembridge`) are invoked by mentioning `@Gembridge` in the prompt. | Auto-spawn opens `https://gemini.google.com/u/<slot>/app`, waits for composer ready, sends the initial `@gembridge-swarm @Gembridge` brief, and records the resulting `/u/<slot>/app/<chatId>` via `POST /swarm/spawn-ack`. |
| **Background tab throttling in Chrome** | Chrome throttles `setInterval` in background tabs to ~1/min. | Already solved in `v0.4.0`: `background.js` (MV3 service worker + `chrome.alarms`) polls `127.0.0.1:8799` and sends `TRIGGER_TICK` to each ready tab directly. |
| **Quota burn across parallel tabs** | 4 active tabs burn 4x quota on one account. | Spread workers round-robin across `accountSlots: ["u/0", "u/1"]` in the extension settings so Account 0 and Account 1 share the load! |
| **Merge conflicts between workers** | Two workers editing the same file simultaneously. | Default to isolated git worktrees (`.worktrees/<swarm>-<handle>`) via `wt.py`, plus explicit `owned_paths` in each worker brief; Coordinator merges verified branches sequentially. |
| **Stall / deadlock (everyone `WAITING`)** | Worker A waits on Worker B while Worker B waits on Worker A. | Bridge watchdog: if all non-killed workers are `WAITING` and swarm is still `ACTIVE` for >2 min, bridge posts a system `@coordinator` alert waking the coordinator. |

---

## 6. Phased Implementation Plan

- **Phase 1 (Backend + CLI + Tests):** Implement `loop/swarm_store.py`, expose `swarm__*` tools in `loop/server.py` (or a sibling `swarm_server.py` MCP entry), add `/swarm/*` routes to `bridge_server.py`, and write full E2E tests in `test_swarm.py`.
- **Phase 2 (Extension Auto-Spawn & Mention Wake):** Teach `background.js` + `content.js` to watch `GET /swarm/state`, auto-open tabs for `SPAWNING` members across configured `u/0`, `u/1` slots, wake `ACTIVE` members, and park `WAITING` ones.
- **Phase 3 (Live Swarm UI + Skill):** Serve a clean dark-mode **Board / Members / Mention Graph** dashboard at `http://127.0.0.1:8799/swarm` and add `loop/skill/SWARM_SKILL.md` (`@gembridge-swarm`).
