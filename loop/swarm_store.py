#!/usr/bin/env python3
"""
Persistent SQLite WAL store for GemBridge Agent Swarms (Antigravity /swarm style).

Architecture:
- One coordinator + named workers (@backend, @frontend, @verifier, etc.).
- Single shared append-only message board (`swarm_posts`) with @handle / @workers / @all mentions.
- Zero-token idle parking: workers call park_member() -> status='WAITING'.
  The Chrome extension sends ZERO nudges to WAITING tabs.
  The instant any member posts a message mentioning @handle (or @all / @workers),
  mentioned WAITING members flip atomically back to ACTIVE and wake up.
- Optional per-worker isolated git worktrees (.worktrees/<swarm_id>-<handle>).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time
from typing import Any

from loop_store import resolve_db_path

_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9][A-Za-z0-9_-]{0,31})")
VALID_ROLES = frozenset({"coordinator", "worker", "verifier", "monitor"})
VALID_KINDS = frozenset({"brief", "update", "question", "review", "verdict", "system"})
VALID_COORDINATOR_KINDS = frozenset({"web", "antigravity", "external"})
DEFAULT_STALL_SEC = 180


def _normalize_coordinator_kind(raw: str | None) -> str:
    val = (raw or "web").strip().lower()
    if val not in VALID_COORDINATOR_KINDS:
        raise ValueError(
            f"Invalid coordinator_kind: {raw!r} (expected one of: web, antigravity, external)"
        )
    return val


def _utc_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _utc_after(seconds: int) -> str:
    return (datetime.now().astimezone() + timedelta(seconds=max(0, int(seconds)))).isoformat(timespec="seconds")


def _to_local_iso(iso_ts: str | None) -> str:
    raw = (iso_ts or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().isoformat(timespec="seconds")
    except Exception:
        return raw


def _parse_iso(iso_ts: str | None) -> datetime | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _is_future(iso_ts: str | None) -> bool:
    dt = _parse_iso(iso_ts)
    return bool(dt and dt > datetime.now(timezone.utc))


def normalize_handle(raw: str) -> str:
    h = (raw or "").strip().lstrip("@").lower()
    h = re.sub(r"[^a-z0-9_-]+", "-", h).strip("-_")
    if not h or not _HANDLE_RE.match(h):
        raise ValueError(f"Invalid member handle: {raw!r} (use letters, digits, '-' or '_')")
    return h


def extract_mentions(text: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in _MENTION_RE.finditer(text or ""):
        h = m.group(1).lower()
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def _try_create_worktree(repo_root: str, swarm_id: str, handle: str, base_branch: str) -> tuple[str, str, str]:
    """Create an isolated git worktree under <repo_root>/.worktrees/<swarm_id>-<handle>."""
    if not repo_root:
        return "", "", "repo_root not provided"
    root = Path(repo_root).expanduser().resolve()
    if not (root / ".git").exists():
        return "", "", f"{root} is not a git repository"

    wt_dir = root / ".worktrees" / f"{swarm_id}-{handle}"
    branch = f"swarm/{swarm_id}/{handle}"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    if wt_dir.exists():
        return str(wt_dir), branch, ""

    cmd = ["git", "worktree", "add", "-b", branch, str(wt_dir)]
    if base_branch:
        cmd.append(base_branch)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=25,
            errors="replace",
        )
        if proc.returncode == 0:
            return str(wt_dir), branch, ""
        # Fallback if branch already exists
        cmd_retry = ["git", "worktree", "add", str(wt_dir), branch]
        proc2 = subprocess.run(
            cmd_retry,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=25,
            errors="replace",
        )
        if proc2.returncode == 0:
            return str(wt_dir), branch, ""
        err = (proc.stderr or proc.stdout or proc2.stderr or "").strip()[:300]
        return "", "", err or f"git worktree add exited {proc.returncode}"
    except Exception as exc:
        return "", "", str(exc)


class SwarmStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = resolve_db_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def _connect_readonly(self):
        """Short read-only SQLite connection (no write transaction or WAL pragma lock)."""
        uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA query_only=ON;")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS swarms (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    goal TEXT NOT NULL DEFAULT '',
                    repo_root TEXT NOT NULL DEFAULT '',
                    base_branch TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK(status IN ('ACTIVE', 'DONE', 'STOPPED')),
                    stop_reason TEXT NOT NULL DEFAULT '',
                    account_slots_json TEXT NOT NULL DEFAULT '["u/0"]',
                    coordinator_kind TEXT NOT NULL DEFAULT 'web',
                    stall_notified_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS swarm_members (
                    id TEXT PRIMARY KEY,
                    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
                    handle TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('coordinator', 'worker', 'verifier', 'monitor')),
                    status TEXT NOT NULL CHECK(status IN ('SPAWNING', 'ACTIVE', 'WAITING', 'KILLED')),
                    brief TEXT NOT NULL DEFAULT '',
                    owned_paths_json TEXT NOT NULL DEFAULT '[]',
                    forbidden_paths_json TEXT NOT NULL DEFAULT '[]',
                    verify_cmd TEXT NOT NULL DEFAULT '',
                    worktree_path TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT '',
                    account_slot TEXT NOT NULL DEFAULT 'u/0',
                    chat_path TEXT NOT NULL DEFAULT '',
                    parent_handle TEXT NOT NULL DEFAULT '',
                    open_in_new_window INTEGER NOT NULL DEFAULT 1,
                    last_read_post_id INTEGER NOT NULL DEFAULT 0,
                    locked_until TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(swarm_id, handle)
                );

                CREATE TABLE IF NOT EXISTS swarm_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    swarm_id TEXT NOT NULL REFERENCES swarms(id) ON DELETE CASCADE,
                    author_handle TEXT NOT NULL,
                    mentions_json TEXT NOT NULL DEFAULT '[]',
                    kind TEXT NOT NULL DEFAULT 'update',
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_swarms_status_updated
                    ON swarms(status, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_swarm_members_swarm
                    ON swarm_members(swarm_id, handle);
                CREATE INDEX IF NOT EXISTS idx_swarm_posts_swarm_id
                    ON swarm_posts(swarm_id, id DESC);
                """
            )
            for col_def in (
                "coordinator_kind TEXT NOT NULL DEFAULT 'web'",
            ):
                try:
                    conn.execute(f"ALTER TABLE swarms ADD COLUMN {col_def}")
                except sqlite3.OperationalError:
                    pass
            for col_def in (
                "parent_handle TEXT NOT NULL DEFAULT ''",
                "open_in_new_window INTEGER NOT NULL DEFAULT 1",
            ):
                try:
                    conn.execute(f"ALTER TABLE swarm_members ADD COLUMN {col_def}")
                except sqlite3.OperationalError:
                    pass

    @staticmethod
    def _swarm_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        coord_kind = (row["coordinator_kind"] if "coordinator_kind" in keys and row["coordinator_kind"] else "web")
        return {
            "swarm_id": row["id"],
            "title": row["title"],
            "goal": row["goal"],
            "repo_root": row["repo_root"],
            "base_branch": row["base_branch"],
            "status": row["status"],
            "stop_reason": row["stop_reason"],
            "account_slots": json.loads(row["account_slots_json"] or '["u/0"]'),
            "coordinator_kind": coord_kind,
            "created_at": _to_local_iso(row["created_at"]),
            "updated_at": _to_local_iso(row["updated_at"]),
        }

    @staticmethod
    def _member_to_dict(row: sqlite3.Row, max_post_id: int = 0) -> dict[str, Any]:
        raw_status = row["status"]
        locked_until = row["locked_until"] or ""
        effective_status = "BUSY" if (raw_status == "ACTIVE" and _is_future(locked_until)) else raw_status
        return {
            "member_id": row["id"],
            "swarm_id": row["swarm_id"],
            "handle": row["handle"],
            "role": row["role"],
            "status": effective_status,
            "raw_status": raw_status,
            "brief": row["brief"],
            "owned_paths": json.loads(row["owned_paths_json"] or "[]"),
            "forbidden_paths": json.loads(row["forbidden_paths_json"] or "[]"),
            "verify_cmd": row["verify_cmd"],
            "worktree_path": row["worktree_path"],
            "branch": row["branch"],
            "account_slot": row["account_slot"],
            "chat_path": row["chat_path"],
            "parent_handle": row["parent_handle"] if "parent_handle" in row.keys() else "",
            "open_in_new_window": bool(row["open_in_new_window"]) if "open_in_new_window" in row.keys() else True,
            "last_read_post_id": int(row["last_read_post_id"] or 0),
            "unread_hint": max(0, int(max_post_id) - int(row["last_read_post_id"] or 0)),
            "locked_until": locked_until,
            "created_at": _to_local_iso(row["created_at"]),
            "updated_at": _to_local_iso(row["updated_at"]),
        }

    @staticmethod
    def _post_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "swarm_id": row["swarm_id"],
            "author": row["author_handle"],
            "mentions": json.loads(row["mentions_json"] or "[]"),
            "kind": row["kind"],
            "body": row["body"],
            "created_at": _to_local_iso(row["created_at"]),
        }

    @staticmethod
    def _resolve_swarm_row(conn: sqlite3.Connection, swarm_id: str | None, *, active_only: bool) -> sqlite3.Row | None:
        if swarm_id and swarm_id.strip():
            return conn.execute("SELECT * FROM swarms WHERE id = ?", (swarm_id.strip(),)).fetchone()
        if active_only:
            return conn.execute("SELECT * FROM swarms WHERE status = 'ACTIVE' ORDER BY datetime(updated_at) DESC LIMIT 1").fetchone()
        return conn.execute("SELECT * FROM swarms ORDER BY datetime(updated_at) DESC LIMIT 1").fetchone()

    def create_swarm(
        self,
        *,
        title: str = "",
        goal: str,
        workers: list[dict[str, Any]],
        repo_root: str = "",
        base_branch: str = "",
        account_slots: list[str] | None = None,
        use_worktrees: bool = False,
        coordinator_chat_path: str = "",
        coordinator_kind: str = "web",
    ) -> dict[str, Any]:
        goal_clean = (goal or "").strip()
        if not goal_clean:
            raise ValueError("goal is required to create a swarm")
        if not workers or not isinstance(workers, list):
            raise ValueError("workers must be a non-empty list of worker specs")
        coord_kind = _normalize_coordinator_kind(coordinator_kind)

        slots = [s.strip().strip("/") for s in (account_slots or ["u/0"]) if str(s).strip()]
        if not slots:
            slots = ["u/0"]

        swarm_id = f"sw_{secrets.token_hex(4)}"
        title_clean = (title or "").strip() or goal_clean[:60]
        repo_clean = (repo_root or "").strip() or os.environ.get("GEMBRIDGE_LOOP_DEFAULT_CWD", "").strip()
        base_clean = (base_branch or "").strip()
        now = _utc_now()

        worktree_notes: list[str] = []
        prepared_workers: list[dict[str, Any]] = []
        seen_handles: set[str] = {"coordinator"}

        for idx, spec in enumerate(workers):
            if not isinstance(spec, dict):
                raise ValueError("Each worker spec must be an object")
            handle = normalize_handle(str(spec.get("handle") or f"worker-{idx + 1}"))
            if handle in seen_handles:
                raise ValueError(f"Duplicate worker handle: @{handle}")
            seen_handles.add(handle)

            role = str(spec.get("role") or ("verifier" if "verif" in handle else "worker")).strip().lower()
            if role not in VALID_ROLES or role == "coordinator":
                role = "worker"

            brief = str(spec.get("brief") or "").strip()
            owned = [str(p).strip() for p in (spec.get("owned_paths") or []) if str(p).strip()]
            forbidden = [str(p).strip() for p in (spec.get("forbidden_paths") or []) if str(p).strip()]
            verify_cmd = str(spec.get("verify_cmd") or "").strip()
            slot = str(spec.get("account_slot") or slots[idx % len(slots)]).strip().strip("/") or "u/0"

            want_wt = bool(spec.get("use_worktree", use_worktrees)) and role != "monitor"
            wt_path = ""
            wt_branch = ""
            if want_wt and repo_clean:
                wt_path, wt_branch, wt_err = _try_create_worktree(repo_clean, swarm_id, handle, base_clean)
                if wt_err:
                    worktree_notes.append(f"@{handle}: worktree skipped ({wt_err})")

            prepared_workers.append(
                {
                    "id": f"sm_{secrets.token_hex(4)}",
                    "handle": handle,
                    "role": role,
                    "brief": brief,
                    "owned_paths": owned,
                    "forbidden_paths": forbidden,
                    "verify_cmd": verify_cmd,
                    "worktree_path": wt_path,
                    "branch": wt_branch,
                    "account_slot": slot,
                    "open_in_new_window": bool(spec.get("open_in_new_window", True)),
                }
            )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO swarms (
                    id, title, goal, repo_root, base_branch, status, stop_reason,
                    account_slots_json, coordinator_kind, stall_notified_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', '', ?, ?, '', ?, ?)
                """,
                (swarm_id, title_clean, goal_clean, repo_clean, base_clean, json.dumps(slots), coord_kind, now, now),
            )
            # Register @coordinator
            conn.execute(
                """
                INSERT INTO swarm_members (
                    id, swarm_id, handle, role, status, brief, owned_paths_json,
                    forbidden_paths_json, verify_cmd, worktree_path, branch,
                    account_slot, chat_path, last_read_post_id, locked_until,
                    created_at, updated_at
                ) VALUES (?, ?, 'coordinator', 'coordinator', 'ACTIVE', ?, '[]', '[]', '', ?, ?, ?, ?, 0, '', ?, ?)
                """,
                (
                    f"sm_{secrets.token_hex(4)}",
                    swarm_id,
                    f"Coordinate swarm '{title_clean}' toward goal: {goal_clean}",
                    repo_clean,
                    base_clean,
                    slots[0],
                    (coordinator_chat_path or "").strip(),
                    now,
                    now,
                ),
            )

            # Register workers & post initial briefs to the shared board
            for w in prepared_workers:
                conn.execute(
                    """
                    INSERT INTO swarm_members (
                        id, swarm_id, handle, role, status, brief, owned_paths_json,
                        forbidden_paths_json, verify_cmd, worktree_path, branch,
                        account_slot, chat_path, open_in_new_window, last_read_post_id, locked_until,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'SPAWNING', ?, ?, ?, ?, ?, ?, ?, '', ?, 0, '', ?, ?)
                    """,
                    (
                        w["id"],
                        swarm_id,
                        w["handle"],
                        w["role"],
                        w["brief"],
                        json.dumps(w["owned_paths"]),
                        json.dumps(w["forbidden_paths"]),
                        w["verify_cmd"],
                        w["worktree_path"],
                        w["branch"],
                        w["account_slot"],
                        1 if w["open_in_new_window"] else 0,
                        now,
                        now,
                    ),
                )
                brief_lines = [f"@{w['handle']} ({w['role']}) — Brief: {w['brief'] or goal_clean}"]
                if w["owned_paths"]:
                    brief_lines.append(f"Owned: {', '.join(w['owned_paths'])}")
                if w["forbidden_paths"]:
                    brief_lines.append(f"Do not touch: {', '.join(w['forbidden_paths'])}")
                if w["worktree_path"]:
                    brief_lines.append(f"Worktree: {w['worktree_path']} (branch `{w['branch']}`)")
                if w["verify_cmd"]:
                    brief_lines.append(f"Verify: `{w['verify_cmd']}`")
                conn.execute(
                    """
                    INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                    VALUES (?, 'coordinator', ?, 'brief', ?, ?)
                    """,
                    (swarm_id, json.dumps([w["handle"]]), "\n".join(brief_lines), now),
                )

            if worktree_notes:
                conn.execute(
                    """
                    INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                    VALUES (?, 'system', '["coordinator"]', 'system', ?, ?)
                    """,
                    (swarm_id, "Worktree notes:\n" + "\n".join(worktree_notes), now),
                )

        state = self.get_swarm_state(swarm_id=swarm_id)
        if coord_kind == "web":
            wait_hint = "Call swarm_park(handle='coordinator') to wait at zero token cost until a worker mentions @coordinator."
        else:
            wait_hint = f"Call swarm_wait(swarm_id='{swarm_id}', handle='coordinator') to block until workers report back."
        state["directive"] = (
            f"Swarm '{swarm_id}' created with {len(prepared_workers)} worker(s) (coordinator_kind={coord_kind}). "
            "The Chrome extension will auto-spawn a Gemini tab for each SPAWNING worker and deliver its brief. "
            + wait_hint
        )
        return state

    def delegate_subagent(
        self,
        *,
        brief: str,
        swarm_id: str | None = None,
        handle: str = "",
        parent_handle: str = "coordinator",
        role: str = "worker",
        owned_paths: list[str] | None = None,
        forbidden_paths: list[str] | None = None,
        verify_cmd: str = "",
        use_worktree: bool = False,
        repo_root: str = "",
        base_branch: str = "",
        account_slot: str = "",
        open_in_new_window: bool = True,
        park_parent: bool = False,
        coordinator_kind: str | None = None,
    ) -> dict[str, Any]:
        """Dynamically delegate a subagent that the extension spawns by opening a new Gemini chat."""
        brief_clean = (brief or "").strip()
        if not brief_clean:
            raise ValueError("brief is required to delegate a subagent")

        explicit_coord_kind = (
            _normalize_coordinator_kind(coordinator_kind)
            if coordinator_kind is not None and str(coordinator_kind).strip()
            else None
        )

        parent = normalize_handle(parent_handle or "coordinator")
        role_clean = (role or "worker").strip().lower()
        if role_clean not in VALID_ROLES or role_clean == "coordinator":
            role_clean = "worker"

        owned = [str(p).strip() for p in (owned_paths or []) if str(p).strip()]
        forbidden = [str(p).strip() for p in (forbidden_paths or []) if str(p).strip()]
        verify_clean = (verify_cmd or "").strip()
        now = _utc_now()

        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is not None and srow["status"] != "ACTIVE":
                raise ValueError(f"Swarm '{srow['id']}' is {srow['status']}, cannot delegate new subagents.")

            if srow is None:
                # Auto-create a lightweight delegation swarm so any agent can delegate in 1 call
                sid = f"sw_{secrets.token_hex(4)}"
                repo_clean = (repo_root or "").strip() or os.environ.get("GEMBRIDGE_LOOP_DEFAULT_CWD", "").strip()
                base_clean = (base_branch or "").strip()
                slots = [account_slot.strip().strip("/")] if (account_slot or "").strip() else ["u/0"]
                title_clean = f"Delegation: {brief_clean[:48]}"
                effective_coord_kind = explicit_coord_kind or "web"
                conn.execute(
                    """
                    INSERT INTO swarms (
                        id, title, goal, repo_root, base_branch, status, stop_reason,
                        account_slots_json, coordinator_kind, stall_notified_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', '', ?, ?, '', ?, ?)
                    """,
                    (sid, title_clean, brief_clean, repo_clean, base_clean, json.dumps(slots), effective_coord_kind, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO swarm_members (
                        id, swarm_id, handle, role, status, brief, owned_paths_json,
                        forbidden_paths_json, verify_cmd, worktree_path, branch,
                        account_slot, chat_path, parent_handle, open_in_new_window,
                        last_read_post_id, locked_until, created_at, updated_at
                    ) VALUES (?, ?, ?, 'coordinator', 'ACTIVE', ?, '[]', '[]', '', ?, ?, ?, '', '', 0, 0, '', ?, ?)
                    """,
                    (
                        f"sm_{secrets.token_hex(4)}",
                        sid,
                        parent,
                        f"Parent coordinator for delegated subagents: {brief_clean[:120]}",
                        repo_clean,
                        base_clean,
                        slots[0],
                        now,
                        now,
                    ),
                )
                srow = conn.execute("SELECT * FROM swarms WHERE id = ?", (sid,)).fetchone()
            else:
                sid = srow["id"]
                repo_clean = (repo_root or "").strip() or srow["repo_root"]
                base_clean = (base_branch or "").strip() or srow["base_branch"]
                if explicit_coord_kind is not None:
                    effective_coord_kind = explicit_coord_kind
                    conn.execute(
                        "UPDATE swarms SET coordinator_kind = ?, updated_at = ? WHERE id = ?",
                        (effective_coord_kind, now, sid),
                    )
                else:
                    effective_coord_kind = (
                        srow["coordinator_kind"]
                        if "coordinator_kind" in srow.keys() and srow["coordinator_kind"]
                        else "web"
                    )
                # Ensure parent exists in roster so @parent wakeups work
                prow = conn.execute(
                    "SELECT id FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                    (sid, parent),
                ).fetchone()
                if prow is None:
                    conn.execute(
                        """
                        INSERT INTO swarm_members (
                            id, swarm_id, handle, role, status, brief, owned_paths_json,
                            forbidden_paths_json, verify_cmd, worktree_path, branch,
                            account_slot, chat_path, parent_handle, open_in_new_window,
                            last_read_post_id, locked_until, created_at, updated_at
                        ) VALUES (?, ?, ?, 'worker', 'ACTIVE', 'Delegating agent', '[]', '[]', '', ?, ?, 'u/0', '', '', 0, 0, '', ?, ?)
                        """,
                        (f"sm_{secrets.token_hex(4)}", sid, parent, repo_clean, base_clean, now, now),
                    )

            existing_handles = {
                r["handle"]
                for r in conn.execute("SELECT handle FROM swarm_members WHERE swarm_id = ?", (sid,)).fetchall()
            }
            if (handle or "").strip():
                sub_handle = normalize_handle(handle)
                if sub_handle in existing_handles:
                    raise ValueError(f"Member @{sub_handle} already exists in swarm {sid}")
            else:
                sub_handle = f"sub-{role_clean}-{secrets.token_hex(2)}"
                while sub_handle in existing_handles:
                    sub_handle = f"sub-{role_clean}-{secrets.token_hex(2)}"

            # Leave account_slot empty if not specified so extension can round-robin across all detected >2 accounts
            slot_clean = (account_slot or "").strip().strip("/")
            wt_path = ""
            wt_branch = ""
            wt_note = ""
            if use_worktree and role_clean != "monitor" and repo_clean:
                wt_path, wt_branch, wt_err = _try_create_worktree(repo_clean, sid, sub_handle, base_clean)
                if wt_err:
                    wt_note = f"Worktree skipped ({wt_err})"

            member_id = f"sm_{secrets.token_hex(4)}"
            conn.execute(
                """
                INSERT INTO swarm_members (
                    id, swarm_id, handle, role, status, brief, owned_paths_json,
                    forbidden_paths_json, verify_cmd, worktree_path, branch,
                    account_slot, chat_path, parent_handle, open_in_new_window,
                    last_read_post_id, locked_until, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'SPAWNING', ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 0, '', ?, ?)
                """,
                (
                    member_id,
                    sid,
                    sub_handle,
                    role_clean,
                    brief_clean,
                    json.dumps(owned),
                    json.dumps(forbidden),
                    verify_clean,
                    wt_path,
                    wt_branch,
                    slot_clean,
                    parent,
                    1 if open_in_new_window else 0,
                    now,
                    now,
                ),
            )

            brief_lines = [f"@{sub_handle} (delegated by @{parent}, role={role_clean}) — Brief: {brief_clean}"]
            if owned:
                brief_lines.append(f"Owned: {', '.join(owned)}")
            if forbidden:
                brief_lines.append(f"Do not touch: {', '.join(forbidden)}")
            if wt_path:
                brief_lines.append(f"Worktree: {wt_path} (branch `{wt_branch}`)")
            if verify_clean:
                brief_lines.append(f"Verify: `{verify_clean}`")
            if wt_note:
                brief_lines.append(wt_note)
            brief_lines.append(f"When finished, report results with @{parent} and park=true.")

            cur = conn.execute(
                """
                INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                VALUES (?, ?, ?, 'brief', ?, ?)
                """,
                (sid, parent, json.dumps([sub_handle]), "\n".join(brief_lines), now),
            )
            post_id = int(cur.lastrowid)

            if park_parent:
                conn.execute(
                    """
                    UPDATE swarm_members
                    SET status = 'WAITING', last_read_post_id = ?, locked_until = '', updated_at = ?
                    WHERE swarm_id = ? AND handle = ? AND status != 'KILLED'
                    """,
                    (post_id, now, sid, parent),
                )

            conn.execute("UPDATE swarms SET updated_at = ?, stall_notified_at = '' WHERE id = ?", (now, sid))
            sub_row = conn.execute("SELECT * FROM swarm_members WHERE id = ?", (member_id,)).fetchone()

        sub_dict = self._member_to_dict(sub_row)
        return {
            "ok": True,
            "swarm_id": sid,
            "coordinator_kind": effective_coord_kind,
            "parent_handle": parent,
            "subagent": sub_dict,
            "post_id": post_id,
            "parent_parked": bool(park_parent),
            "directive": (
                f"Delegated subagent @{sub_handle} in swarm '{sid}' (status=SPAWNING). "
                "The Chrome extension will automatically open a new Gemini chat and deliver its brief. "
                + (
                    f"@{parent} is now parked (WAITING) until @{sub_handle} posts back mentioning @{parent}."
                    if park_parent
                    else (
                        f"Call swarm_wait(swarm_id='{sid}', handle='{parent}', wait_for=['{sub_handle}']) to wait for @{sub_handle}."
                        if effective_coord_kind != "web"
                        else f"Call swarm_park(swarm_id='{sid}', handle='{parent}') when ready to wait for @{sub_handle}."
                    )
                )
            ),
        }

    def ack_spawn(
        self,
        *,
        swarm_id: str,
        handle: str,
        chat_path: str,
        account_slot: str = "",
    ) -> dict[str, Any]:
        h = normalize_handle(handle)
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                (swarm_id, h),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": f"Member @{h} not found in swarm {swarm_id}"}
            new_status = "ACTIVE" if row["status"] == "SPAWNING" else row["status"]
            slot = (account_slot or "").strip().strip("/") or row["account_slot"]
            conn.execute(
                """
                UPDATE swarm_members
                SET status = ?, chat_path = ?, account_slot = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, (chat_path or "").strip(), slot, now, row["id"]),
            )
            conn.execute("UPDATE swarms SET updated_at = ? WHERE id = ?", (now, swarm_id))
            updated = conn.execute("SELECT * FROM swarm_members WHERE id = ?", (row["id"],)).fetchone()
        return {"ok": True, "member": self._member_to_dict(updated)}

    def read_board(
        self,
        *,
        swarm_id: str | None = None,
        handle: str,
        claim_lease_sec: int = 600,
        limit: int = 30,
    ) -> dict[str, Any]:
        h = normalize_handle(handle)
        lim = max(1, min(int(limit), 100))
        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return {"ok": False, "status": "IDLE", "error": "No matching swarm found."}
            sid = srow["id"]
            mrow = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                (sid, h),
            ).fetchone()
            if mrow is None:
                return {"ok": False, "error": f"Member @{h} not found in swarm {sid}."}

            last_read = int(mrow["last_read_post_id"] or 0)
            unread_rows = conn.execute(
                "SELECT * FROM swarm_posts WHERE swarm_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (sid, last_read, lim),
            ).fetchall()
            recent_rows = conn.execute(
                "SELECT * FROM swarm_posts WHERE swarm_id = ? ORDER BY id DESC LIMIT ?",
                (sid, min(lim, 20)),
            ).fetchall()
            max_post_id = int(recent_rows[0]["id"]) if recent_rows else last_read

            now = _utc_now()
            lease_sec = max(0, min(int(claim_lease_sec or 0), 3600))
            if lease_sec > 0 and srow["status"] == "ACTIVE" and mrow["status"] != "KILLED":
                new_lock = _utc_after(lease_sec)
                new_status = "ACTIVE" if mrow["status"] == "SPAWNING" else mrow["status"]
                conn.execute(
                    """
                    UPDATE swarm_members
                    SET status = ?, last_read_post_id = ?, locked_until = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_status, max_post_id, new_lock, now, mrow["id"]),
                )
                mrow = conn.execute("SELECT * FROM swarm_members WHERE id = ?", (mrow["id"],)).fetchone()

            roster_rows = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? ORDER BY datetime(created_at) ASC",
                (sid,),
            ).fetchall()

        return {
            "ok": True,
            "swarm_id": sid,
            "swarm_status": srow["status"],
            "coordinator_kind": (
                srow["coordinator_kind"]
                if "coordinator_kind" in srow.keys() and srow["coordinator_kind"]
                else "web"
            ),
            "title": srow["title"],
            "goal": srow["goal"],
            "repo_root": srow["repo_root"],
            "me": self._member_to_dict(mrow, max_post_id),
            "unread_posts": [self._post_to_dict(r) for r in unread_rows],
            "recent_posts": [self._post_to_dict(r) for r in reversed(recent_rows)],
            "roster": [
                {
                    "handle": r["handle"],
                    "role": r["role"],
                    "status": self._member_to_dict(r, max_post_id)["status"],
                    "branch": r["branch"],
                }
                for r in roster_rows
            ],
        }

    def post_message(
        self,
        *,
        swarm_id: str | None = None,
        author_handle: str,
        body: str,
        kind: str = "update",
        park: bool = False,
        mentions: list[str] | None = None,
    ) -> dict[str, Any]:
        author = normalize_handle(author_handle)
        body_clean = (body or "").strip()
        if not body_clean:
            raise ValueError("body is required")
        kind_clean = (kind or "update").strip().lower()
        if kind_clean not in VALID_KINDS:
            kind_clean = "update"

        parsed_mentions = extract_mentions(body_clean)
        if mentions:
            for m in mentions:
                try:
                    nh = normalize_handle(m)
                    if nh not in parsed_mentions:
                        parsed_mentions.append(nh)
                except ValueError:
                    pass

        now = _utc_now()
        woken: list[str] = []
        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return {"ok": False, "error": "No active or matching swarm found."}
            sid = srow["id"]

            cur = conn.execute(
                """
                INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sid, author, json.dumps(parsed_mentions), kind_clean, body_clean, now),
            )
            post_id = int(cur.lastrowid)

            # Release author's lease, advance their read cursor, and optionally park them
            author_row = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                (sid, author),
            ).fetchone()
            if author_row is not None and author_row["status"] != "KILLED":
                next_author_status = "WAITING" if park else author_row["status"]
                if next_author_status == "SPAWNING":
                    next_author_status = "WAITING" if park else "ACTIVE"
                conn.execute(
                    """
                    UPDATE swarm_members
                    SET status = ?, last_read_post_id = ?, locked_until = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (next_author_status, post_id, now, author_row["id"]),
                )

            # Wake mentioned WAITING members -> ACTIVE
            if srow["status"] == "ACTIVE" and parsed_mentions:
                member_rows = conn.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND status = 'WAITING'",
                    (sid,),
                ).fetchall()
                mention_set = set(parsed_mentions)
                wake_all = "all" in mention_set
                wake_workers = "workers" in mention_set
                for mr in member_rows:
                    mh = mr["handle"]
                    if mh == author:
                        continue
                    should_wake = (
                        wake_all
                        or (wake_workers and mr["role"] != "coordinator")
                        or (mh in mention_set)
                    )
                    if should_wake:
                        conn.execute(
                            "UPDATE swarm_members SET status = 'ACTIVE', locked_until = '', updated_at = ? WHERE id = ?",
                            (now, mr["id"]),
                        )
                        woken.append(mh)

            conn.execute(
                "UPDATE swarms SET updated_at = ?, stall_notified_at = '' WHERE id = ?",
                (now, sid),
            )
            post_row = conn.execute("SELECT * FROM swarm_posts WHERE id = ?", (post_id,)).fetchone()

        return {
            "ok": True,
            "swarm_id": sid,
            "post": self._post_to_dict(post_row),
            "woken_members": woken,
            "author_parked": bool(park),
            "directive": (
                f"Posted #{post_id} to swarm '{sid}'"
                + (f" and woke {', '.join('@' + h for h in woken)}." if woken else ".")
                + (" You are now parked (WAITING) at zero token cost—end your turn cleanly." if park else "")
            ),
        }

    def park_member(
        self,
        *,
        swarm_id: str | None = None,
        handle: str,
        note: str = "",
    ) -> dict[str, Any]:
        h = normalize_handle(handle)
        now = _utc_now()
        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return {"ok": False, "error": "No active or matching swarm found."}
            sid = srow["id"]
            mrow = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                (sid, h),
            ).fetchone()
            if mrow is None:
                return {"ok": False, "error": f"Member @{h} not found in swarm {sid}."}
            if mrow["status"] == "KILLED":
                return {"ok": True, "status": "KILLED", "directive": f"@{h} is KILLED. Stop working."}

            if note and note.strip():
                note_clean = note.strip()
                note_mentions = extract_mentions(note_clean)
                cur = conn.execute(
                    """
                    INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                    VALUES (?, ?, ?, 'update', ?, ?)
                    """,
                    (sid, h, json.dumps(note_mentions), note_clean, now),
                )
                last_id = int(cur.lastrowid)
                if srow["status"] == "ACTIVE" and note_mentions:
                    mention_set = set(note_mentions)
                    wake_all = "all" in mention_set
                    wake_workers = "workers" in mention_set
                    waiting_rows = conn.execute(
                        "SELECT * FROM swarm_members WHERE swarm_id = ? AND status = 'WAITING'",
                        (sid,),
                    ).fetchall()
                    for mr in waiting_rows:
                        mh = mr["handle"]
                        if mh == h:
                            continue
                        if wake_all or (wake_workers and mr["role"] != "coordinator") or (mh in mention_set):
                            conn.execute(
                                "UPDATE swarm_members SET status = 'ACTIVE', locked_until = '', updated_at = ? WHERE id = ?",
                                (now, mr["id"]),
                            )
            else:
                last_id = int(mrow["last_read_post_id"] or 0)

            conn.execute(
                """
                UPDATE swarm_members
                SET status = 'WAITING', last_read_post_id = ?, locked_until = '', updated_at = ?
                WHERE id = ?
                """,
                (last_id, now, mrow["id"]),
            )
            conn.execute("UPDATE swarms SET updated_at = ? WHERE id = ?", (now, sid))
        return {
            "ok": True,
            "swarm_id": sid,
            "handle": h,
            "status": "WAITING",
            "directive": f"@{h} is parked (WAITING). End your turn cleanly; you will wake when @mentioned.",
        }

    def kill_member(
        self,
        *,
        swarm_id: str | None = None,
        handle: str,
        reason: str = "Killed by coordinator",
    ) -> dict[str, Any]:
        h = normalize_handle(handle)
        now = _utc_now()
        reason_clean = (reason or "Killed by coordinator").strip()
        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return {"ok": False, "error": "No matching swarm found."}
            sid = srow["id"]
            mrow = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                (sid, h),
            ).fetchone()
            if mrow is None:
                return {"ok": False, "error": f"Member @{h} not found in swarm {sid}."}
            conn.execute(
                "UPDATE swarm_members SET status = 'KILLED', locked_until = '', updated_at = ? WHERE id = ?",
                (now, mrow["id"]),
            )
            conn.execute(
                """
                INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                VALUES (?, 'system', ?, 'system', ?, ?)
                """,
                (sid, json.dumps([h]), f"@{h} was shut down ({reason_clean}).", now),
            )
            conn.execute("UPDATE swarms SET updated_at = ? WHERE id = ?", (now, sid))
        return {"ok": True, "swarm_id": sid, "handle": h, "status": "KILLED", "reason": reason_clean}

    def stop_swarm(
        self,
        *,
        swarm_id: str | None = None,
        status: str = "STOPPED",
        reason: str = "Stopped by user",
    ) -> dict[str, Any]:
        st = (status or "STOPPED").strip().upper()
        if st not in ("DONE", "STOPPED"):
            st = "STOPPED"
        now = _utc_now()
        reason_clean = (reason or "Stopped by user").strip()
        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return {"ok": False, "error": "No active or matching swarm found."}
            sid = srow["id"]
            conn.execute(
                "UPDATE swarms SET status = ?, stop_reason = ?, updated_at = ? WHERE id = ?",
                (st, reason_clean, now, sid),
            )
            conn.execute(
                "UPDATE swarm_members SET status = 'KILLED', locked_until = '', updated_at = ? WHERE swarm_id = ? AND status != 'KILLED'",
                (now, sid),
            )
            conn.execute(
                """
                INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                VALUES (?, 'system', '["all"]', 'system', ?, ?)
                """,
                (sid, f"Swarm marked {st}: {reason_clean}", now),
            )
        return {"ok": True, "swarm_id": sid, "status": st, "reason": reason_clean}

    def check_stall(self, swarm_id: str, stall_sec: int = DEFAULT_STALL_SEC) -> bool:
        """If every living member is WAITING past stall_sec, wake @coordinator once."""
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        with self._connect() as conn:
            srow = conn.execute("SELECT * FROM swarms WHERE id = ?", (swarm_id,)).fetchone()
            if srow is None or srow["status"] != "ACTIVE":
                return False
            members = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND status != 'KILLED'",
                (swarm_id,),
            ).fetchall()
            if not members or any(m["status"] != "WAITING" for m in members):
                return False
            last_upd = _parse_iso(srow["updated_at"])
            if not last_upd or (now_dt - last_upd).total_seconds() < stall_sec:
                return False
            if srow["stall_notified_at"]:
                return False
            coord = next((m for m in members if m["role"] == "coordinator"), None) or next(
                (m for m in members if m["handle"] == "coordinator"), members[0]
            )
            coord_handle = coord["handle"]
            conn.execute(
                """
                INSERT INTO swarm_posts (swarm_id, author_handle, mentions_json, kind, body, created_at)
                VALUES (?, 'monitor', ?, 'system', ?, ?)
                """,
                (
                    swarm_id,
                    json.dumps([coord_handle]),
                    f"@{coord_handle} All swarm members have been WAITING for >{stall_sec}s with no progress. "
                    "Inspect the board, unblock stalled workers, or close the swarm if complete.",
                    now,
                ),
            )
            conn.execute(
                "UPDATE swarm_members SET status = 'ACTIVE', locked_until = '', updated_at = ? WHERE id = ?",
                (now, coord["id"]),
            )
            conn.execute(
                "UPDATE swarms SET stall_notified_at = ?, updated_at = ? WHERE id = ?",
                (now, now, swarm_id),
            )
            return True

    def get_swarm_state(self, *, swarm_id: str | None = None, post_limit: int = 100) -> dict[str, Any]:
        with self._connect() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return {"ok": True, "status": "IDLE", "swarm": None, "members": [], "posts": [], "edges": []}
            sid = srow["id"]
            member_rows = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? ORDER BY datetime(created_at) ASC",
                (sid,),
            ).fetchall()
            post_rows = conn.execute(
                "SELECT * FROM swarm_posts WHERE swarm_id = ? ORDER BY id DESC LIMIT ?",
                (sid, max(1, min(int(post_limit), 300))),
            ).fetchall()

        posts = [self._post_to_dict(r) for r in reversed(post_rows)]
        max_post_id = posts[-1]["id"] if posts else 0
        members = [self._member_to_dict(r, max_post_id) for r in member_rows]

        # Build mention graph edges: (author -> mentioned) with counts
        edge_counts: dict[tuple[str, str], int] = {}
        for p in posts:
            src = p["author"]
            for dst in p["mentions"]:
                if dst and dst != src:
                    key = (src, dst)
                    edge_counts[key] = edge_counts.get(key, 0) + 1
        edges = [{"from": k[0], "to": k[1], "count": v} for k, v in edge_counts.items()]

        return {
            "ok": True,
            "status": srow["status"],
            "swarm": self._swarm_to_dict(srow),
            "members": members,
            "posts": posts,
            "edges": edges,
        }

    def _poll_wait_snapshot(
        self,
        *,
        swarm_id: str | None,
        handle: str,
        wait_targets: list[str],
    ) -> tuple[str | None, dict[str, Any]]:
        """Read-only single-poll snapshot for wait_for_updates()."""
        with self._connect_readonly() as conn:
            srow = self._resolve_swarm_row(conn, swarm_id, active_only=(swarm_id is None))
            if srow is None:
                return (
                    "not_found",
                    {
                        "ok": False,
                        "reason": "not_found",
                        "swarm_id": swarm_id or "",
                        "unread_posts": [],
                        "members": [],
                        "swarm": None,
                        "error": "No matching swarm found.",
                    },
                )
            sid = srow["id"]
            member_rows = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? ORDER BY datetime(created_at) ASC",
                (sid,),
            ).fetchall()
            mrow = next((r for r in member_rows if r["handle"] == handle), None)
            last_read = int(mrow["last_read_post_id"] or 0) if mrow is not None else 0
            unread_rows = conn.execute(
                "SELECT * FROM swarm_posts WHERE swarm_id = ? AND id > ? ORDER BY id ASC",
                (sid, last_read),
            ).fetchall()
            max_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS mx FROM swarm_posts WHERE swarm_id = ?",
                (sid,),
            ).fetchone()
            max_post_id = int(max_row["mx"] if max_row else 0)

        swarm_dict = self._swarm_to_dict(srow)
        unread_posts = [self._post_to_dict(r) for r in unread_rows]
        members = [self._member_to_dict(r, max_post_id) for r in member_rows]
        members_by_handle = {m["handle"]: m for m in members}

        reason: str | None = None
        # (c) Swarm is DONE or STOPPED
        if srow["status"] in ("DONE", "STOPPED"):
            reason = f"swarm_{srow['status'].lower()}"
        else:
            # (a) Unread posts mention @<handle> or @all (or @workers for non-coordinator members)
            is_worker = mrow is not None and mrow["role"] != "coordinator"
            for p in unread_posts:
                if p["author"] == handle:
                    continue
                mentions = set(p["mentions"])
                if (
                    handle in mentions
                    or "all" in mentions
                    or (is_worker and "workers" in mentions)
                ):
                    reason = "mention"
                    break

            # (b) All handles in wait_for have posted an update/verdict or entered WAITING/KILLED
            if reason is None and wait_targets:
                all_done = True
                for target in wait_targets:
                    tm = members_by_handle.get(target)
                    in_terminal_wait = tm is not None and tm["raw_status"] in ("WAITING", "KILLED")
                    has_update = any(
                        p["author"] == target and p["kind"] in ("update", "verdict")
                        for p in unread_posts
                    )
                    if not (in_terminal_wait or has_update):
                        all_done = False
                        break
                if all_done:
                    reason = "wait_for_complete"

        payload = {
            "ok": True,
            "reason": reason or "timeout",
            "swarm_id": sid,
            "unread_posts": unread_posts,
            "members": members,
            "swarm": swarm_dict,
        }
        return reason, payload

    def wait_for_updates(
        self,
        swarm_id: str | None = None,
        handle: str = "coordinator",
        wait_for: list[str] | None = None,
        timeout_sec: float = 300.0,
        poll_interval_sec: float = 1.5,
    ) -> dict[str, Any]:
        """Block and poll SQLite (read-only short connections) until an update wakes @handle."""
        h = normalize_handle(handle or "coordinator")
        timeout = max(0.0, float(300.0 if timeout_sec is None else timeout_sec))
        interval = max(0.02, min(float(1.5 if poll_interval_sec is None else poll_interval_sec), 30.0))

        raw_targets: list[str] = []
        if isinstance(wait_for, str):
            raw_targets = [part.strip() for part in wait_for.split(",") if part.strip()]
        elif wait_for is not None:
            raw_targets = [str(x).strip() for x in wait_for if str(x).strip()]

        wait_targets: list[str] = []
        seen_targets: set[str] = set()
        for item in raw_targets:
            nh = normalize_handle(item)
            if nh not in seen_targets:
                seen_targets.add(nh)
                wait_targets.append(nh)

        deadline = time.monotonic() + timeout
        while True:
            reason, payload = self._poll_wait_snapshot(
                swarm_id=swarm_id,
                handle=h,
                wait_targets=wait_targets,
            )
            if reason is not None:
                return payload
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                payload["reason"] = "timeout"
                return payload
            time.sleep(min(interval, remaining))

    def get_member_next(self, *, swarm_id: str, handle: str) -> dict[str, Any]:
        h = normalize_handle(handle)
        with self._connect() as conn:
            srow = conn.execute("SELECT * FROM swarms WHERE id = ?", (swarm_id,)).fetchone()
            if srow is None:
                return {"ok": True, "should_send": False, "status": "IDLE", "swarm_id": swarm_id, "handle": h}
            mrow = conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND handle = ?",
                (swarm_id, h),
            ).fetchone()
            if mrow is None:
                return {"ok": True, "should_send": False, "status": "KILLED", "swarm_id": swarm_id, "handle": h}
            max_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS mx FROM swarm_posts WHERE swarm_id = ?",
                (swarm_id,),
            ).fetchone()
            max_post_id = int(max_row["mx"] if max_row else 0)

        m = self._member_to_dict(mrow, max_post_id)
        if srow["status"] != "ACTIVE":
            return {
                "ok": True,
                "should_send": False,
                "status": srow["status"],
                "swarm_id": swarm_id,
                "handle": h,
            }
        if m["status"] == "ACTIVE":
            prompt = (
                f"Use @gembridge-swarm and @Gembridge as @{h} in swarm {swarm_id}: "
                f"call swarm_read(swarm_id='{swarm_id}', handle='{h}'), act on unread board posts, "
                "post your update with @mentions, and park when waiting."
            )
            return {
                "ok": True,
                "should_send": True,
                "status": "ACTIVE",
                "swarm_id": swarm_id,
                "handle": h,
                "role": m["role"],
                "unread_hint": m["unread_hint"],
                "prompt": prompt,
            }
        return {
            "ok": True,
            "should_send": False,
            "status": m["status"],
            "swarm_id": swarm_id,
            "handle": h,
            "role": m["role"],
        }

    def list_swarms(self, *, status: str | None = None, limit: int = 20) -> dict[str, Any]:
        lim = max(1, min(int(limit), 100))
        with self._connect() as conn:
            if status and status.strip().upper() in ("ACTIVE", "DONE", "STOPPED"):
                rows = conn.execute(
                    "SELECT * FROM swarms WHERE status = ? ORDER BY datetime(updated_at) DESC LIMIT ?",
                    (status.strip().upper(), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM swarms ORDER BY datetime(updated_at) DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM swarm_members WHERE swarm_id = ?", (r["id"],)
                ).fetchone()["c"]
                out.append(
                    {
                        "swarm_id": r["id"],
                        "title": r["title"],
                        "goal": r["goal"],
                        "status": r["status"],
                        "coordinator_kind": (
                            r["coordinator_kind"]
                            if "coordinator_kind" in r.keys() and r["coordinator_kind"]
                            else "web"
                        ),
                        "member_count": int(cnt),
                        "created_at": _to_local_iso(r["created_at"]),
                        "updated_at": _to_local_iso(r["updated_at"]),
                    }
                )
        return {"ok": True, "count": len(out), "swarms": out}
