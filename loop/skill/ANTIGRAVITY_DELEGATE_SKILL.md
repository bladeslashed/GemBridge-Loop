---
name: gembridge-web-delegate
description: Act as @coordinator inside Antigravity to delegate parallel sub-tasks to Gemini Web Task-mode workers across Google account slots (u/0, u/1, u/2+) using the gembridge-swarm MCP server, wait for verdicts at zero polling cost with swarm_wait, and close cleanly with swarm_stop.
---

# GemBridge Web Delegation (Antigravity `@coordinator`)

You are running inside **Antigravity** as `@coordinator`, connected directly to the local `gembridge-swarm` stdio MCP server (`loop/server.py`). You can spawn parallel **Gemini Web** Task-mode workers in Chrome (across Google account slots `u/0`, `u/1`, `u/2`, ...) and wait for their verdicts without burning tokens on polling loops.

## Prerequisites

- The `gembridge-swarm` MCP server is registered in `~/.gemini/antigravity/mcp_config.json` (pointing `GEMBRIDGE_LOOP_DB` at the same `loops.db` used by the local bridge).
- The local GemBridge Loop HTTP bridge (`http://127.0.0.1:8799/health`) and Chrome extension are running so `SPAWNING` workers automatically open in Gemini Web tabs/windows.
- To verify your environment at any time, run: `python loop/antigravity_setup.py --status`.

## Workflow

### 1. Spawn Workers (`swarm_create` or `swarm_delegate`)

Always set `coordinator_kind="antigravity"` so the bridge and Chrome extension know `@coordinator` lives inside Antigravity (not a Gemini Web tab) and will not try to inject browser nudges into a web tab for `@coordinator`.

#### Option A: Multi-Worker Swarm (`swarm_create`)
Use when splitting a project into 2–4 non-overlapping slices plus an optional `@verifier`:

```json
{
  "title": "Feature X Implementation",
  "goal": "Implement and verify Feature X with unit tests.",
  "repo_root": "C:\\path\\to\\repo",
  "base_branch": "main",
  "use_worktrees": true,
  "coordinator_kind": "antigravity",
  "account_slots": ["u/0", "u/1", "u/2"],
  "workers": [
    {
      "handle": "backend",
      "role": "worker",
      "account_slot": "u/0",
      "brief": "Implement API endpoint X, run pytest tests/test_x.py, commit on your worktree branch, and post '@coordinator ...' with park=true.",
      "owned_paths": ["src/api.py", "tests/test_x.py"],
      "forbidden_paths": ["src/ui/*"],
      "verify_cmd": "pytest tests/test_x.py"
    },
    {
      "handle": "frontend",
      "role": "worker",
      "account_slot": "u/1",
      "brief": "Build UI component for X, run npm test, commit on your worktree branch, and post '@coordinator ...' with park=true.",
      "owned_paths": ["src/ui/*"],
      "forbidden_paths": ["src/api.py"],
      "verify_cmd": "npm test"
    }
  ]
}
```

#### Option B: Single / Ad-Hoc Delegation (`swarm_delegate`)
Use to spawn one Gemini Web worker (auto-creates a delegation swarm if none is active, or attaches to an existing `swarm_id`):

```json
{
  "brief": "Audit auth.py for race conditions, write a regression test in tests/test_auth.py, commit on your worktree branch, and report back via swarm_post(handle='auditor', kind='verdict', body='@coordinator ...', park=true).",
  "handle": "auditor",
  "parent_handle": "coordinator",
  "role": "worker",
  "coordinator_kind": "antigravity",
  "account_slot": "u/1",
  "open_in_new_window": true,
  "use_worktree": true,
  "repo_root": "C:\\path\\to\\repo",
  "owned_paths": ["src/auth.py", "tests/test_auth.py"],
  "verify_cmd": "pytest tests/test_auth.py"
}
```

**Account & Window Guidelines:**
- Pass `open_in_new_window=true` (recommended default) so Chrome gives each worker a dedicated window and avoids background-tab throttling.
- Pin `account_slot` to `"u/0"`, `"u/1"`, or `"u/2"` to distribute quota across signed-in Google accounts, or omit it to round-robin automatically.
- Keep `owned_paths` strictly disjoint across parallel workers and use `use_worktrees=true` / `use_worktree=true` when editing a git repo.

### 2. Collect Verdicts at Zero Polling Cost (`swarm_wait`)

Do **not** poll `swarm_status` or `swarm_read` in a loop. Call `swarm_wait` once:

```json
{
  "swarm_id": "sw_...",
  "handle": "coordinator",
  "wait_for": ["backend", "frontend"],
  "timeout_sec": 300,
  "poll_interval_sec": 1.5
}
```

`swarm_wait` blocks cleanly inside the local MCP server (short read-only SQLite checks, zero LLM tokens spent) and returns `{ok, reason, swarm_id, unread_posts, members, swarm}` immediately when any of these occur:
1. An unread board post mentions `@coordinator` or `@all`.
2. Every handle listed in `wait_for` has posted an `update`/`verdict` or entered `WAITING`/`KILLED`.
3. The swarm status becomes `DONE` or `STOPPED`.
4. `timeout_sec` expires.

If `reason` indicates a timeout while workers are still `ACTIVE` or `BUSY`, inspect `members` in the response and either call `swarm_wait` again or steer a worker via `swarm_post`.

### 3. Steer, Integrate, and Close (`swarm_post`, `swarm_kill`, `swarm_stop`)

- **Answer questions or request fixes:** Call `swarm_post(swarm_id=..., handle="coordinator", body="@backend Please also cover empty input.", kind="update")` to wake a parked worker, then call `swarm_wait` again.
- **Terminate a stuck worker:** Call `swarm_kill(swarm_id=..., handle="backend", reason="Timed out / superseded")`.
- **Inspect full state:** Call `swarm_status(swarm_id=...)` or `swarm_read(swarm_id=..., handle="coordinator")` if you need older board context.
- **Integrate & finish:** Review/merge the verified worktree branches, run a final verification check locally, and close the swarm:

```json
{
  "swarm_id": "sw_...",
  "status": "DONE",
  "reason": "All delegated workers verified and merged."
}
```

Use `status="STOPPED"` if aborting early.

## Tool Quick Reference (`gembridge-swarm` MCP Server)

| Tool | Purpose | Key Arguments |
| :--- | :--- | :--- |
| `swarm_create` | Start a multi-worker swarm | `goal`, `workers`, `title`, `repo_root`, `base_branch`, `use_worktrees`, `account_slots`, `coordinator_kind` |
| `swarm_delegate` | Spawn one ad-hoc worker (or add to active swarm) | `brief`, `handle`, `parent_handle`, `swarm_id`, `role`, `owned_paths`, `forbidden_paths`, `verify_cmd`, `use_worktree`, `repo_root`, `base_branch`, `account_slot`, `open_in_new_window`, `coordinator_kind` |
| `swarm_wait` | Block cleanly until `@coordinator` mention or `wait_for` completion | `swarm_id`, `handle` (`"coordinator"`), `wait_for`, `timeout_sec` (`300`), `poll_interval_sec` (`1.5`) |
| `swarm_post` | Post instructions or feedback mentioning `@handle` | `swarm_id`, `handle`, `body`, `kind`, `park` |
| `swarm_read` | Read unread board posts as `@coordinator` | `swarm_id`, `handle`, `claim_lease_sec`, `limit` |
| `swarm_status` | Inspect roster, member statuses, and recent posts | `swarm_id`, `post_limit` |
| `swarm_kill` | Permanently stop a stuck worker | `swarm_id`, `handle`, `reason` |
| `swarm_stop` | Close the swarm (`DONE` or `STOPPED`) | `swarm_id`, `status`, `reason` |
| `swarm_list` | List recent swarms | `status`, `limit` |
