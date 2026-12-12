#!/usr/bin/env python3
"""
Persistent SQLite WAL store and state machine for gembridge-loop.

Supports two loop modes designed to survive cloud AI client turn limits
(e.g., Gemini App Task Agents + Scheduled Tasks):
  - "goal": Loops until all criteria are marked done AND verify_cmd (if set) exits 0.
  - "open": Goal-less loop that keeps returning CONTINUE until manually stopped
            (or until max_iterations is reached, if max_iterations > 0).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from typing import Any

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "loops.db"
MAX_VERIFY_OUTPUT_CHARS = 4000
MAX_CONTINUE_PROMPT_CHARS = 4000
MAX_HISTORY_RETURNED = 8


def _utc_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _utc_after(seconds: int) -> str:
    return (datetime.now().astimezone() + timedelta(seconds=max(0, int(seconds)))).isoformat(timespec="seconds")


def _parse_iso(iso_ts: str | None) -> datetime | None:
    if not isinstance(iso_ts, str):
        return None
    raw = iso_ts.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _to_local_iso(iso_ts: str | None) -> str:
    if not isinstance(iso_ts, str):
        return ""
    raw = iso_ts.strip()
    if not raw:
        return ""
    dt = _parse_iso(raw)
    if dt is None:
        return raw
    try:
        return dt.astimezone().isoformat(timespec="seconds")
    except Exception:
        return raw


def _is_future(iso_ts: str | None) -> bool:
    dt = _parse_iso(iso_ts)
    return bool(dt and dt > datetime.now(timezone.utc))


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    if db_path:
        return Path(db_path).expanduser().resolve()
    env_path = os.environ.get("GEMBRIDGE_LOOP_DB", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    return DEFAULT_DB_PATH


class LoopStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = resolve_db_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self, *, immediate: bool = False):
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None if immediate else "",
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            if immediate:
                conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS loops (
                    id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL CHECK(mode IN ('goal', 'open')),
                    title TEXT NOT NULL DEFAULT '',
                    goal TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL DEFAULT '',
                    criteria_json TEXT NOT NULL DEFAULT '[]',
                    verify_cmd TEXT NOT NULL DEFAULT '',
                    verify_timeout_sec INTEGER NOT NULL DEFAULT 60,
                    cwd TEXT NOT NULL DEFAULT '.',
                    status TEXT NOT NULL CHECK(status IN ('ACTIVE', 'DONE', 'STOPPED', 'MAX_ITERATIONS')),
                    iteration INTEGER NOT NULL DEFAULT 0,
                    max_iterations INTEGER NOT NULL DEFAULT 20,
                    last_summary TEXT NOT NULL DEFAULT '',
                    next_step TEXT NOT NULL DEFAULT '',
                    scratchpad TEXT NOT NULL DEFAULT '',
                    last_verify_exit_code INTEGER,
                    last_verify_output TEXT NOT NULL DEFAULT '',
                    stop_reason TEXT NOT NULL DEFAULT '',
                    locked_until TEXT NOT NULL DEFAULT '',
                    sleep_until TEXT NOT NULL DEFAULT '',
                    continue_prompt TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS loop_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    loop_id TEXT NOT NULL REFERENCES loops(id) ON DELETE CASCADE,
                    iteration INTEGER NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    next_step TEXT NOT NULL DEFAULT '',
                    verify_exit_code INTEGER,
                    verify_output TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_loops_status_updated
                    ON loops(status, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_history_loop_iter
                    ON loop_history(loop_id, iteration DESC);
                """
            )
            for col in ("locked_until", "sleep_until", "continue_prompt"):
                try:
                    conn.execute(f"ALTER TABLE loops ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    pass

    @staticmethod
    def _normalize_criteria(criteria: list[Any] | str | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not criteria:
            return out
        if isinstance(criteria, str):
            criteria = [criteria]
        for item in criteria:
            if isinstance(item, str) and item.strip():
                out.append({"text": item.strip(), "done": False})
            elif isinstance(item, dict) and str(item.get("text", "")).strip():
                out.append(
                    {
                        "text": str(item["text"]).strip(),
                        "done": bool(item.get("done", False)),
                    }
                )
        return out

    @staticmethod
    def _run_verify(verify_cmd: str, cwd: str, timeout_sec: int) -> tuple[int, str]:
        if not verify_cmd.strip():
            return 0, ""
        work_dir = Path(cwd).expanduser() if cwd else Path.cwd()
        if not work_dir.exists():
            return 127, f"Verification cwd does not exist: {work_dir}"
        try:
            if sys.platform == "win32":
                cmd = ["powershell", "-NoProfile", "-Command", verify_cmd]
            else:
                cmd = ["sh", "-lc", verify_cmd]
            proc = subprocess.run(
                cmd,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=max(1, min(int(timeout_sec), 180)),
                errors="replace",
            )
            combined = (proc.stdout or "") + (
                ("\n" + proc.stderr) if proc.stderr else ""
            )
            combined = combined.strip()
            if len(combined) > MAX_VERIFY_OUTPUT_CHARS:
                combined = "...[truncated]...\n" + combined[-MAX_VERIFY_OUTPUT_CHARS:]
            return int(proc.returncode), combined
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            tail = (out + "\n" + err).strip()[-MAX_VERIFY_OUTPUT_CHARS:]
            return 124, f"Verification timed out after {timeout_sec}s.\n{tail}".strip()
        except Exception as exc:
            return 1, f"Verification failed to execute: {exc}"

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        criteria = json.loads(row["criteria_json"] or "[]")
        remaining = [c["text"] for c in criteria if not c.get("done")]
        completed = [c["text"] for c in criteria if c.get("done")]
        data: dict[str, Any] = {
            "loop_id": row["id"],
            "mode": row["mode"],
            "title": row["title"],
            "goal": row["goal"],
            "instructions": row["instructions"],
            "status": row["status"],
            "iteration": row["iteration"],
            "max_iterations": row["max_iterations"],
            "cwd": row["cwd"],
            "verify_cmd": row["verify_cmd"],
            "criteria": criteria,
            "completed_criteria": completed,
            "remaining_criteria": remaining,
            "last_summary": row["last_summary"],
            "next_step": row["next_step"],
            "scratchpad": row["scratchpad"],
            "last_verify_exit_code": row["last_verify_exit_code"],
            "last_verify_output": row["last_verify_output"],
            "stop_reason": row["stop_reason"],
            "locked_until": _to_local_iso(row["locked_until"]) if "locked_until" in row.keys() else "",
            "sleep_until": _to_local_iso(row["sleep_until"]) if "sleep_until" in row.keys() else "",
            "continue_prompt": row["continue_prompt"] if "continue_prompt" in row.keys() else "",
            "created_at": _to_local_iso(row["created_at"]),
            "updated_at": _to_local_iso(row["updated_at"]),
        }
        if history is not None:
            data["recent_history"] = history
        return data

    def _fetch_history(self, conn: sqlite3.Connection, loop_id: str, limit: int = MAX_HISTORY_RETURNED) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT iteration, summary, next_step, verify_exit_code, verify_output, created_at
            FROM loop_history
            WHERE loop_id = ?
            ORDER BY iteration DESC, id DESC
            LIMIT ?
            """,
            (loop_id, limit),
        ).fetchall()
        return [
            {
                "iteration": r["iteration"],
                "summary": r["summary"],
                "next_step": r["next_step"],
                "verify_exit_code": r["verify_exit_code"],
                "verify_output": r["verify_output"],
                "created_at": _to_local_iso(r["created_at"]),
            }
            for r in reversed(rows)
        ]

    def start_loop(
        self,
        *,
        mode: str = "goal",
        title: str = "",
        goal: str = "",
        instructions: str = "",
        criteria: list[str] | None = None,
        verify_cmd: str = "",
        verify_timeout_sec: int = 60,
        cwd: str = "",
        max_iterations: int | None = None,
        scratchpad: str = "",
        continue_prompt: str = "",
    ) -> dict[str, Any]:
        mode_clean = (mode or "goal").strip().lower()
        if mode_clean not in ("goal", "open"):
            raise ValueError("mode must be 'goal' or 'open'")

        goal_clean = (goal or "").strip()
        if mode_clean == "goal" and not goal_clean:
            raise ValueError("goal is required when mode='goal' (use mode='open' for a goal-less loop)")

        norm_criteria = self._normalize_criteria(criteria) if mode_clean == "goal" else []
        if max_iterations is None:
            max_iter = 20 if mode_clean == "goal" else 0
        else:
            max_iter = max(0, int(max_iterations))

        title_clean = (title or "").strip() or (
            goal_clean[:60] if goal_clean else (instructions.strip()[:60] or "Open Loop")
        )
        cwd_clean = (cwd or "").strip() or os.environ.get("GEMBRIDGE_LOOP_DEFAULT_CWD", "").strip() or str(Path.cwd())
        loop_id = f"lp_{secrets.token_hex(4)}"
        now = _utc_now()

        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO loops (
                    id, mode, title, goal, instructions, criteria_json,
                    verify_cmd, verify_timeout_sec, cwd, status, iteration,
                    max_iterations, last_summary, next_step, scratchpad,
                    continue_prompt, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 0, ?, '', '', ?, ?, ?, ?)
                """,
                (
                    loop_id,
                    mode_clean,
                    title_clean,
                    goal_clean,
                    (instructions or "").strip(),
                    json.dumps(norm_criteria),
                    (verify_cmd or "").strip(),
                    max(1, min(int(60 if verify_timeout_sec in (None, "") else verify_timeout_sec), 180)),
                    cwd_clean,
                    max_iter,
                    (scratchpad or "").strip(),
                    (continue_prompt or "").replace("\x00", "").strip()[:MAX_CONTINUE_PROMPT_CHARS],
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM loops WHERE id = ?", (loop_id,)).fetchone()

        result = self._row_to_dict(row, history=[])
        if mode_clean == "open":
            result["directive"] = (
                f"Open loop '{loop_id}' started (no goal; loops until stopped"
                + (f" or {max_iter} iterations" if max_iter > 0 else "")
                + "). Perform your first iteration of work, then call checkpoint with summary, next_step, and scratchpad."
            )
        else:
            result["directive"] = (
                f"Goal loop '{loop_id}' started. Work toward the goal and call checkpoint after each meaningful step. "
                "Do not declare completion until checkpoint returns status='DONE'."
            )
        return result

    def checkpoint_loop(
        self,
        *,
        loop_id: str | None = None,
        summary: str = "",
        completed_criteria: list[str] | None = None,
        next_step: str = "",
        scratchpad: str | None = None,
        run_verify: bool = True,
        mark_goal_done: bool = False,
        sleep_minutes: int = 0,
        continue_prompt: str | None = None,
    ) -> dict[str, Any]:
        # Phase 1: Read current loop row in a short transaction so we never hold a
        # SQLite read snapshot open across a slow verify_cmd subprocess (which would
        # trigger SQLITE_BUSY_SNAPSHOT when another loop writes concurrently).
        with self._connect() as conn:
            row = self._resolve_loop_row(conn, loop_id, active_only=False)
            if row is None:
                return {
                    "ok": False,
                    "status": "NOT_FOUND",
                    "directive": "No matching loop found. Call list or start a new loop first.",
                }
            if row["status"] != "ACTIVE":
                data = self._row_to_dict(row, history=self._fetch_history(conn, row["id"]))
                data["ok"] = True
                data["directive"] = (
                    f"Loop '{row['id']}' is already {row['status']}"
                    + (f" ({row['stop_reason']})" if row["stop_reason"] else "")
                    + ". Stop looping, report the current state to the user, and mark any recurring Scheduled Task completed."
                )
                return data
            resolved_id = row["id"]
            verify_cmd = row["verify_cmd"]
            verify_cwd = row["cwd"]
            verify_timeout = int(row["verify_timeout_sec"])

        ran_verify = bool(verify_cmd and run_verify)
        ran_verify_exit: int | None = None
        ran_verify_output: str = ""
        if ran_verify:
            ran_verify_exit, ran_verify_output = self._run_verify(
                verify_cmd, verify_cwd, verify_timeout
            )

        # Phase 2: Re-read fresh row and commit atomically
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM loops WHERE id = ?", (resolved_id,)).fetchone()
            if row is None:
                return {
                    "ok": False,
                    "status": "NOT_FOUND",
                    "directive": "No matching loop found. Call list or start a new loop first.",
                }

            current_status = row["status"]
            if current_status != "ACTIVE":
                data = self._row_to_dict(row, history=self._fetch_history(conn, row["id"]))
                data["ok"] = True
                data["directive"] = (
                    f"Loop '{row['id']}' is already {current_status}"
                    + (f" ({row['stop_reason']})" if row["stop_reason"] else "")
                    + ". Stop looping, report the current state to the user, and mark any recurring Scheduled Task completed."
                )
                return data

            criteria = json.loads(row["criteria_json"] or "[]")
            if isinstance(completed_criteria, str):
                completed_criteria = [completed_criteria]
            if completed_criteria and row["mode"] == "goal":
                done_set = {c.strip().lower() for c in completed_criteria if isinstance(c, str) and c.strip()}
                for item in criteria:
                    if item["text"].strip().lower() in done_set:
                        item["done"] = True

            new_iter = int(row["iteration"]) + 1
            verify_exit_code: int | None = ran_verify_exit if ran_verify else row["last_verify_exit_code"]
            verify_output: str = ran_verify_output if ran_verify else row["last_verify_output"]
            hist_verify_exit: int | None = ran_verify_exit if ran_verify else None
            hist_verify_output: str = ran_verify_output if ran_verify else ""

            new_scratchpad = row["scratchpad"] if scratchpad is None else scratchpad
            cur_prompt = row["continue_prompt"] if "continue_prompt" in row.keys() else ""
            new_continue_prompt = (
                cur_prompt
                if continue_prompt is None
                else str(continue_prompt).replace("\x00", "").strip()[:MAX_CONTINUE_PROMPT_CHARS]
            )
            summary_clean = (summary or "").strip()
            next_step_clean = (next_step or "").strip()
            now = _utc_now()

            # Determine next status
            mode = row["mode"]
            max_iter = int(row["max_iterations"])
            new_status = "ACTIVE"
            stop_reason = ""
            directive = ""

            if mode == "goal":
                remaining = [c["text"] for c in criteria if not c.get("done")]
                verify_ok = (not row["verify_cmd"]) or (ran_verify and verify_exit_code == 0)
                criteria_ok = len(remaining) == 0
                # If no criteria AND no verify_cmd were provided, require explicit mark_goal_done=True
                implicit_done = bool(criteria or row["verify_cmd"]) and criteria_ok and verify_ok
                explicit_done = mark_goal_done and criteria_ok and verify_ok

                if implicit_done or explicit_done:
                    new_status = "DONE"
                    stop_reason = "All goal criteria and verification checks passed."
                    directive = (
                        f"DONE! Goal loop '{row['id']}' completed on iteration {new_iter}. "
                        "Report the final results to the user and mark any associated recurring Scheduled Task as completed."
                    )
                elif max_iter > 0 and new_iter >= max_iter:
                    new_status = "MAX_ITERATIONS"
                    stop_reason = f"Reached max_iterations ({max_iter})."
                    directive = (
                        f"Loop '{row['id']}' hit max_iterations ({max_iter}) without finishing. "
                        "Stop looping, report progress and blockers to the user, and pause/complete any Scheduled Task."
                    )
                else:
                    reasons: list[str] = []
                    if remaining:
                        reasons.append(f"{len(remaining)} criteria remaining")
                    if row["verify_cmd"] and not ran_verify:
                        reasons.append("verify_cmd skipped (run_verify=false)")
                    elif row["verify_cmd"] and verify_exit_code != 0:
                        reasons.append(f"verify_cmd exited {verify_exit_code}")
                    if not criteria and not row["verify_cmd"] and not mark_goal_done:
                        reasons.append("mark_goal_done not yet set to true")
                    reason_str = "; ".join(reasons) or "goal still in progress"
                    directive = (
                        f"CONTINUE (iteration {new_iter}"
                        + (f"/{max_iter}" if max_iter > 0 else "")
                        + f" — {reason_str}). Do NOT stop yet if you still have turn budget: keep working and call checkpoint again. "
                        "If you are near your turn limit, end cleanly; your next_step and scratchpad are saved for the next Scheduled Task tick."
                    )
            else:
                # mode == "open" (goal-less loop: keeps looping until stopped or max_iterations reached)
                if max_iter > 0 and new_iter >= max_iter:
                    new_status = "MAX_ITERATIONS"
                    stop_reason = f"Reached max_iterations ({max_iter})."
                    directive = (
                        f"Open loop '{row['id']}' hit max_iterations ({max_iter}). "
                        "Stop looping, report progress to the user, and mark any Scheduled Task completed."
                    )
                else:
                    directive = (
                        f"CONTINUE (open loop iteration {new_iter}"
                        + (f"/{max_iter}" if max_iter > 0 else ", unlimited")
                        + "). Keep looping: do the next unit of work and call checkpoint again. "
                        "If you are near your turn limit, end cleanly; state is saved for the next Scheduled Task tick."
                    )

            sleep_min = max(0, min(int(sleep_minutes or 0), 720))
            sleep_until = _utc_after(sleep_min * 60) if (new_status == "ACTIVE" and sleep_min > 0) else ""
            if sleep_until:
                directive = (
                    f"SLEEPING until {sleep_until} (~{sleep_min} min). "
                    "Lease released and state saved. End your turn cleanly; scheduled ticks will skip until sleep_until."
                )

            conn.execute(
                """
                UPDATE loops
                SET criteria_json = ?,
                    status = ?,
                    iteration = ?,
                    last_summary = ?,
                    next_step = ?,
                    scratchpad = ?,
                    last_verify_exit_code = ?,
                    last_verify_output = ?,
                    stop_reason = ?,
                    locked_until = '',
                    sleep_until = ?,
                    continue_prompt = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(criteria),
                    new_status,
                    new_iter,
                    summary_clean,
                    next_step_clean,
                    new_scratchpad,
                    verify_exit_code,
                    verify_output,
                    stop_reason,
                    sleep_until,
                    new_continue_prompt,
                    now,
                    row["id"],
                ),
            )
            conn.execute(
                """
                INSERT INTO loop_history (
                    loop_id, iteration, summary, next_step,
                    verify_exit_code, verify_output, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    new_iter,
                    summary_clean,
                    next_step_clean,
                    hist_verify_exit,
                    hist_verify_output,
                    now,
                ),
            )
            updated = conn.execute("SELECT * FROM loops WHERE id = ?", (row["id"],)).fetchone()
            history = self._fetch_history(conn, row["id"])

        out = self._row_to_dict(updated, history=history)
        out["ok"] = True
        out["action_status"] = "CONTINUE" if new_status == "ACTIVE" else new_status
        out["directive"] = directive
        return out

    def get_status(self, *, loop_id: str | None = None, claim_lease_sec: int = 600) -> dict[str, Any]:
        lease_sec = max(0, min(int(claim_lease_sec or 0), 3600))
        with self._connect(immediate=(lease_sec > 0)) as conn:
            row = self._resolve_loop_row(conn, loop_id, active_only=(loop_id is None))
            active_rows = conn.execute(
                "SELECT id, mode, title, iteration, max_iterations, updated_at FROM loops WHERE status = 'ACTIVE' ORDER BY datetime(updated_at) DESC, rowid DESC"
            ).fetchall()
            active_list = [dict(r) for r in active_rows]

            if row is None:
                return {
                    "ok": True,
                    "status": "IDLE",
                    "active_loops": active_list,
                    "directive": (
                        "No active loop found. Nothing to do—if you were triggered by a recurring Scheduled Task, "
                        "you can mark that schedule completed."
                    ),
                }

            history = self._fetch_history(conn, row["id"])
            data = self._row_to_dict(row, history=history)
            data["ok"] = True
            data["active_loops"] = active_list

            if row["status"] == "ACTIVE":
                sleep_until = _to_local_iso(row["sleep_until"]) if "sleep_until" in row.keys() else ""
                locked_until = _to_local_iso(row["locked_until"]) if "locked_until" in row.keys() else ""
                if _is_future(sleep_until):
                    data["status"] = "SLEEPING"
                    data["loop_status"] = "ACTIVE"
                    data["directive"] = (
                        f"Loop '{row['id']}' is sleeping until {sleep_until}. "
                        "Do nothing and end your turn cleanly so background work is not disturbed."
                    )
                    return data
                if _is_future(locked_until):
                    data["status"] = "BUSY"
                    data["loop_status"] = "ACTIVE"
                    data["directive"] = (
                        f"Loop '{row['id']}' is currently leased by another active run until {locked_until}. "
                        "Do nothing and end your turn cleanly to avoid overlapping edits."
                    )
                    return data

                if lease_sec > 0:
                    now_ts = _utc_now()
                    new_lock = _utc_after(lease_sec)
                    cur = conn.execute(
                        """
                        UPDATE loops
                        SET locked_until = ?, sleep_until = ''
                        WHERE id = ?
                          AND status = 'ACTIVE'
                          AND (locked_until = '' OR datetime(locked_until) IS NULL OR datetime(locked_until) <= datetime(?))
                          AND (sleep_until = '' OR datetime(sleep_until) IS NULL OR datetime(sleep_until) <= datetime(?))
                        """,
                        (new_lock, row["id"], now_ts, now_ts),
                    )
                    if cur.rowcount == 0:
                        fresh = conn.execute("SELECT locked_until, sleep_until FROM loops WHERE id = ?", (row["id"],)).fetchone()
                        if fresh and _is_future(fresh["sleep_until"]):
                            data["status"] = "SLEEPING"
                            data["sleep_until"] = _to_local_iso(fresh["sleep_until"])
                            data["loop_status"] = "ACTIVE"
                            data["directive"] = (
                                f"Loop '{row['id']}' is sleeping until {_to_local_iso(fresh['sleep_until'])}. "
                                "Do nothing and end your turn cleanly."
                            )
                            return data
                        data["status"] = "BUSY"
                        data["locked_until"] = _to_local_iso(fresh["locked_until"]) if fresh else locked_until
                        data["loop_status"] = "ACTIVE"
                        data["directive"] = (
                            f"Loop '{row['id']}' is currently leased by another active run until {data['locked_until']}. "
                            "Do nothing and end your turn cleanly to avoid overlapping edits."
                        )
                        return data
                    data["locked_until"] = new_lock
                    data["sleep_until"] = ""

                if row["mode"] == "open":
                    data["directive"] = (
                        f"RESUME open loop '{row['id']}' (iteration {row['iteration']}). "
                        "Continue from next_step / scratchpad, perform the next chunk of work, and call checkpoint."
                    )
                else:
                    data["directive"] = (
                        f"RESUME goal loop '{row['id']}' (iteration {row['iteration']}). "
                        "Continue from next_step / remaining_criteria / scratchpad, perform work, and call checkpoint."
                    )
            else:
                data["directive"] = (
                    f"Loop '{row['id']}' is {row['status']}. Do not continue working on it."
                )
            return data

    def sleep_loop(
        self,
        *,
        loop_id: str | None = None,
        sleep_minutes: int = 15,
        reason: str = "",
    ) -> dict[str, Any]:
        mins = max(1, min(int(15 if sleep_minutes is None else sleep_minutes), 720))
        now = _utc_now()
        until = _utc_after(mins * 60)
        with self._connect(immediate=True) as conn:
            row = self._resolve_loop_row(conn, loop_id, active_only=(loop_id is None))
            if row is None or row["status"] != "ACTIVE":
                return {"ok": False, "status": row["status"] if row else "NOT_FOUND"}
            conn.execute(
                "UPDATE loops SET sleep_until = ?, locked_until = '', updated_at = ? WHERE id = ?",
                (until, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM loops WHERE id = ?", (row["id"],)).fetchone()
        data = self._row_to_dict(updated)
        data["ok"] = True
        data["status"] = "SLEEPING"
        data["sleep_minutes"] = mins
        data["sleep_reason"] = (reason or "").strip()
        return data

    def set_continue_prompt(self, *, loop_id: str | None = None, continue_prompt: str = "") -> dict[str, Any]:
        now = _utc_now()
        prompt_clean = str(continue_prompt or "").replace("\x00", "").strip()[:MAX_CONTINUE_PROMPT_CHARS]
        with self._connect(immediate=True) as conn:
            row = self._resolve_loop_row(conn, loop_id, active_only=(loop_id is None))
            if row is None:
                return {"ok": False, "status": "NOT_FOUND", "error": "No matching loop found."}
            conn.execute(
                "UPDATE loops SET continue_prompt = ?, updated_at = ? WHERE id = ?",
                (prompt_clean, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM loops WHERE id = ?", (row["id"],)).fetchone()
        data = self._row_to_dict(updated)
        data["ok"] = True
        return data

    def clear_sleep(self, *, loop_id: str | None = None) -> dict[str, Any]:
        now = _utc_now()
        with self._connect(immediate=True) as conn:
            row = self._resolve_loop_row(conn, loop_id, active_only=(loop_id is None))
            if row is None:
                return {"ok": False, "status": "NOT_FOUND"}
            conn.execute(
                "UPDATE loops SET sleep_until = '', locked_until = '', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM loops WHERE id = ?", (row["id"],)).fetchone()
        data = self._row_to_dict(updated)
        data["ok"] = True
        return data

    def stop_loop(self, *, loop_id: str | None = None, reason: str = "Stopped by user") -> dict[str, Any]:
        now = _utc_now()
        reason_clean = (reason or "Stopped by user").strip()
        with self._connect(immediate=True) as conn:
            row = self._resolve_loop_row(conn, loop_id, active_only=(loop_id is None))
            if row is None:
                return {"ok": False, "status": "NOT_FOUND", "directive": "No active or matching loop to stop."}
            conn.execute(
                "UPDATE loops SET status = 'STOPPED', stop_reason = ?, locked_until = '', sleep_until = '', updated_at = ? WHERE id = ?",
                (reason_clean, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM loops WHERE id = ?", (row["id"],)).fetchone()
        data = self._row_to_dict(updated)
        data["ok"] = True
        data["directive"] = f"Loop '{row['id']}' has been STOPPED ({reason_clean})."
        return data

    def stop_all(self, *, reason: str = "Stopped all loops by user") -> dict[str, Any]:
        now = _utc_now()
        reason_clean = (reason or "Stopped all loops by user").strip()
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE loops SET status = 'STOPPED', stop_reason = ?, locked_until = '', sleep_until = '', updated_at = ? WHERE status = 'ACTIVE'",
                (reason_clean, now),
            )
            count = cur.rowcount
        return {"ok": True, "stopped_count": count, "reason": reason_clean}

    def list_loops(self, *, status: str | None = None, limit: int = 20) -> dict[str, Any]:
        lim = max(1, min(int(limit), 100))
        with self._connect() as conn:
            if status and status.strip().upper() in ("ACTIVE", "DONE", "STOPPED", "MAX_ITERATIONS"):
                rows = conn.execute(
                    "SELECT * FROM loops WHERE status = ? ORDER BY datetime(updated_at) DESC, rowid DESC LIMIT ?",
                    (status.strip().upper(), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM loops ORDER BY datetime(updated_at) DESC, rowid DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return {
            "ok": True,
            "count": len(rows),
            "loops": [self._row_to_dict(r) for r in rows],
        }

    @staticmethod
    def _resolve_loop_row(
        conn: sqlite3.Connection, loop_id: str | None, *, active_only: bool
    ) -> sqlite3.Row | None:
        if loop_id and loop_id.strip():
            return conn.execute(
                "SELECT * FROM loops WHERE id = ?", (loop_id.strip(),)
            ).fetchone()
        if active_only:
            return conn.execute(
                "SELECT * FROM loops WHERE status = 'ACTIVE' ORDER BY datetime(updated_at) DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return conn.execute(
            "SELECT * FROM loops ORDER BY datetime(updated_at) DESC, rowid DESC LIMIT 1"
        ).fetchone()
