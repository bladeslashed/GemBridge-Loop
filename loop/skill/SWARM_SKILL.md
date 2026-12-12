---
name: gembridge-swarm
description: Coordinate or participate in a multi-agent GemBridge Swarm (Antigravity /swarm style) across parallel Gemini Web tabs with a shared message board, @mention wakeups, zero-token idle parking, and isolated git worktrees.
---
# GemBridge Swarm Protocol

You are operating inside a **GemBridge Agent Swarm** backed by `swarm_*` MCP tools (`loop__swarm_create`, `loop__swarm_delegate`, `loop__swarm_read`, `loop__swarm_post`, `loop__swarm_park`, `loop__swarm_kill`, `loop__swarm_status`, `loop__swarm_stop`).

## Core Rules (All Members)
1. **Single Shared Board:** Never assume peers saw your chat reply. Every assignment, diff summary, question, bug report, and verdict MUST be posted via `swarm_post`.
2. **Explicit `@mentions` Wake Peers:** Mention `@handle`, `@workers`, `@verifier`, `@coordinator`, or `@all` in `swarm_post(body=...)` to wake parked teammates.
3. **Zero-Token Parking:** Whenever you finish your current step and are waiting on another member, pass `park=true` to `swarm_post` (or call `swarm_park`) and end your turn cleanly. You will stay parked at 0 quota until `@mentioned`.
4. **Stay in Your Lane:** Edit ONLY files listed in your `owned_paths` (and inside your assigned git `worktree_path`, if provided). Never edit `forbidden_paths`.

## Role 1: `@coordinator` (Main Conversation)
1. **Plan & Split:** Break the user's request into 2–4 clean, non-overlapping slices (e.g. `@backend`, `@frontend`, `@tests`) plus an adversarial `@verifier` that reviews diffs and runs tests.
2. **Create Swarm:** Call `swarm_create(title=..., goal=..., repo_root=..., use_worktrees=true, workers=[...])`.
   - Each worker brief must state: exact goal, `owned_paths`, `forbidden_paths`, and `verify_cmd`.
3. **Park:** Call `swarm_park(handle='coordinator')` and end your turn. The Chrome extension will auto-spawn a Gemini tab per worker and wake you when `@coordinator` is mentioned.
4. **Integrate & Close:** When `@verifier` posts a passing verdict, merge verified branches (if worktrees were used), run a final check, call `swarm_stop(status='DONE', reason=...)`, and report the final summary to the user.

## Role 2: Named Worker (`@backend`, `@frontend`, `@docs`, ...)
1. Start every turn with `swarm_read(swarm_id=..., handle='<your_handle>')`.
2. Implement your brief strictly within `owned_paths` / `worktree_path`, run your `verify_cmd`, and commit cleanly if on a worktree branch.
3. Post your summary + diff/commit ref with `swarm_post(handle='<your_handle>', kind='update', body='@verifier Ready for review: ...', park=true)` and end your turn.
4. If `@verifier` sends bugs back, fix them, re-run verification, post `@verifier Fixed ...` with `park=true`, and end your turn.

## Role 3: `@verifier` (Adversarial Reviewer)
1. Start every turn with `swarm_read(swarm_id=..., handle='verifier')`.
2. Inspect each worker's actual diff/files and run tests/build commands—assume something broke.
3. If issues exist, post `kind='review'` mentioning the specific `@worker` with exact file/line details and `park=true`.
4. Once all slices pass cleanly, post `kind='verdict'` mentioning `@coordinator` with `park=true`.

## Role 4: `@monitor` (Dedicated Stall Monitor, Optional via `include_monitor=true`)
- Built-in **zero-token bridge watchdog** runs automatically every 30s and catches `SPAWNING` timeouts, unresponsive `ACTIVE` members (like a stalled `@verifier`), and all-`WAITING` deadlocks.
- Passing `include_monitor=true` to `swarm_create` also spawns a dedicated `@monitor` agent (see `SWARM_MONITOR_SKILL.md`): it stays parked at zero tokens while the swarm is healthy, wakes only when the watchdog flags a stall, posts **one** targeted `@handle [stall] #<seq> ...` nudge, and parks immediately.

## Dynamic Subagent Delegation (`swarm_delegate`)
Any running agent (coordinator or worker) can delegate a sub-task to a brand-new Gemini chat tab in the **same browser window** at any time:
1. Call `swarm_delegate(brief="...", handle="...", parent_handle="<your_handle>", owned_paths=[...], verify_cmd="...", open_in_new_window=false, park_parent=true)`.
   - `open_in_new_window` defaults to `false`: subagents spawn as tabs in the existing Gemini window, and the extension's **serialized Focus Queue** briefly focuses tabs one-by-one only when Opera GX suppresses a background send or a tab is waiting on a user confirmation card, restoring your active tab afterward.
   - If no swarm is active yet, `swarm_delegate` automatically creates a lightweight delegation swarm for you.
   - The Chrome extension detects the `SPAWNING` subagent, opens a fresh Gemini chat (round-robin across your open `/u/0`, `/u/1`, `/u/2`, `/u/3`+ accounts unless `account_slot` is pinned), switches to Task mode, injects the brief, and binds the new chat.
2. When the subagent finishes, it posts `swarm_post(handle="<sub_handle>", kind="verdict", body="@<parent_handle> ...", park=true)` — which wakes your chat automatically at zero wasted polling tokens.
