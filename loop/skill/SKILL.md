---
name: gembridge-loop
description: Run and resume persistent GemBridge loops (goal-based or goal-less open loops) across turns, browser auto-continuation, and Scheduled Tasks. Use when the user asks to start, continue, sleep/pause, check, or stop a GemBridge loop, or when a continuation prompt or Scheduled Task fires to advance an active loop.
---
# gembridge-loop

Drive persistent local loops exposed through GemBridge (`loop__start`, `loop__status`, `loop__checkpoint`, `loop__stop`, `loop__list`) so work survives Gemini turn limits via the `GemBridge Loop Driver` Chrome extension or staggered recurring Scheduled Tasks.

## When to Use

- The user asks to start a goal-based loop or a goal-less open loop in GemBridge.
- The `GemBridge Loop Driver` extension or a Scheduled Task fires to continue an active loop.
- The user asks to inspect, sleep/pause, or stop a running loop.

## Steps

1. **Starting a new loop (new chat or new user task with no `lp_xxxxxxxx` ID):** Call `loop__start` **directly**—do **NOT** call `loop__status()` first and do **NOT** adopt another chat's existing active/busy loop. Use `mode="goal"` (with `goal`, `criteria`, and optional `verify_cmd`) for a finish condition, or `mode="open"` (with optional `instructions`) for a goal-less loop that runs until stopped. **Always include the returned `loop_id` (`lp_xxxxxxxx`) in your reply** so the Chrome extension binds this exact chat to its new loop.
2. **Resuming an existing loop (extension continuation prompt or Scheduled Task tick):** Call `loop__status(loop_id=...)`—if the prompt names a specific `loop_id` like `lp_xxxxxxxx`, **always pass it** so concurrent loops never collide; omit `loop_id` only when checking a single active loop.
   - If `status` is `BUSY` (another tick holds the lease) or `SLEEPING` (waiting on `sleep_until`), do nothing and end your turn cleanly.
   - If `status` is `IDLE`, `DONE`, `STOPPED`, or `MAX_ITERATIONS`, report the final status and stop working.
3. If `status` is `ACTIVE`, resume from `goal`/`instructions`, `remaining_criteria`, `next_step`, and `scratchpad`, execute the next unit of work, and call `loop__checkpoint(loop_id=..., summary=..., completed_criteria=..., next_step=..., scratchpad=..., sleep_minutes=...)` — **always passing the same `loop_id`** when known or when multiple loops are active.
   - **Always pass `sleep_minutes` explicitly on every `loop__checkpoint` call:**
     - Pass `sleep_minutes=0` when ready to continue immediately on the next tick/turn.
     - Pass `sleep_minutes=<N>` whenever the user requests a delay, sleep, or cooldown (use their exact requested minutes) **or** whenever waiting on a long-running background process (training run, build, eval, download—typically `10` to `60` minutes).
4. If you pass `sleep_minutes > 0`, **stop iterating and end your turn immediately** after `loop__checkpoint` so the loop stays in `SLEEPING` until `sleep_until` expires and the browser extension / watchdogs skip cleanly. Explicitly tell the user the sleep duration (and `sleep_until` wake-up time) in your reply so they know right away.
5. Otherwise (`sleep_minutes=0`), keep repeating step 3 while `loop__checkpoint` returns `CONTINUE` and turn budget remains.
6. Before hitting the turn limit while still `CONTINUE`, save a clear `next_step` and `scratchpad` in a final `loop__checkpoint(..., sleep_minutes=...)` call to release the lease.
7. Do not try to create one-off schedules from inside an automated scheduled turn; rely on the `GemBridge Loop Driver` extension or staggered recurring watchdog schedules for multi-turn continuation.
8. When `loop__checkpoint` returns `DONE`, `STOPPED`, or `MAX_ITERATIONS`, summarize the final outcome to the user.

## Gotchas

- Never burn turn budget polling a slow background job in a tight loop (`shell_exec` sleep or repeated `job_status` polls); checkpoint with `sleep_minutes` instead and let the loop wake up automatically when `sleep_until` expires.
- Never declare a `goal` loop finished on your own; wait for `loop__checkpoint` to return `DONE`.
- Never stop an `open` loop on your own unless `loop__checkpoint` returns `STOPPED` or `MAX_ITERATIONS`.
- Always pass `loop_id` to `loop__status`, `loop__checkpoint`, and `loop__stop` whenever a `lp_...` ID is in the prompt or returned by `loop__start`—omitting it with 2+ active loops can hijack another loop.
- Always end with a `loop__checkpoint` call when pausing mid-loop so the 10-minute lease is released cleanly for the next tick.
