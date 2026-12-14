"""UnifiedStore — single SQLite persistence layer for all Wisp state.

Replaces: session.py, session_store.py, JSON file sessions, and ad-hoc
persistence scattered across the codebase.

Design:
  - ONE database per workspace (or global ~/.config/wisp/wisp.db)
  - SQLite with WAL mode for concurrent reads
  - All writes go through transaction() context manager
  - Sessions, runs, events, and memory are all in one schema
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _scrub_for_store(value: Any) -> Any:
    """Persistence-boundary secret scrub (F2): same authority as the
    model-facing scrub, applied to what is about to be written to disk so a
    secret that reached ``messages`` by any route (user paste, assistant
    text, injected context, tool result with gates off) never lands raw in
    ``wisp.db``. Imported lazily: ``infra`` must not import ``core`` at
    module load (layering), and the scrubber is pure/stdlib anyway.
    """
    from wisp.core.tool_result_guard import scrub_record

    return scrub_record(value)

# Substrings of sqlite3 error messages that mean the file itself is damaged
# (as opposed to a SQL bug). "database disk image is malformed" is raised as
# sqlite3.DatabaseError — NOT OperationalError — so a handler that only
# catches OperationalError lets a corrupt workspace DB crash boot.
_CORRUPTION_MARKERS = ("malformed", "corrupt", "not a database")


class UnifiedStore:
    """Single SQLite store for sessions, runs, events, and memory."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.name = "store"
        self._initialized = False

    @staticmethod
    def _is_corruption_error(exc: BaseException) -> bool:
        """True when *exc* signals a damaged DB file rather than a SQL bug."""
        return isinstance(exc, sqlite3.DatabaseError) and any(
            marker in str(exc).lower() for marker in _CORRUPTION_MARKERS
        )

    def _close_thread_conns(self) -> None:
        """Close any cached thread-local connection (stale handle on a renamed file)."""
        local = getattr(self, "_local", None)
        conn = getattr(local, "conn", None) if local is not None else None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            try:
                self._local.conn = None
            except Exception:
                pass

    def _drop_sidecars(self) -> None:
        """Set the WAL/SHM/journal sidecars aside so the main file can be reopened without them.

        They are moved to ``<name>.corrupt-<epoch>``, not deleted: a WAL holds committed transactions that
        have not been checkpointed into the main file, so deleting it can silently lose recent sessions.
        Moved aside, the frames stay available to `sqlite3 <db> ".recover"`.
        """
        import time as _time

        self._close_thread_conns()
        stamp = int(_time.time())
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            try:
                if sidecar.exists():
                    sidecar.rename(sidecar.with_name(f"{sidecar.name}.corrupt-{stamp}"))
            except (PermissionError, OSError):
                pass

    def _quarantine_corrupt_db(self) -> Path | None:
        """Move the damaged DB aside (preserved for manual salvage) + drop WAL sidecars.

        Returns the backup path, or None when there was no file to move.
        """
        import time as _time

        self._drop_sidecars()
        if not self.db_path.exists():
            return None
        backup = self.db_path.with_name(
            f"{self.db_path.name}.corrupt-{int(_time.time())}"
        )
        try:
            self.db_path.rename(backup)
            logger.warning(
                "UnifiedStore: quarantined corrupt database %s to %s — "
                "starting fresh; recover sessions with `sqlite3 <backup> \".recover\"`",
                self.db_path, backup,
            )
            return backup
        except (PermissionError, OSError) as e:
            logger.warning(
                "UnifiedStore: cannot quarantine corrupt database %s (%s)",
                self.db_path, e,
            )
            return None

    def _ensure_initialized(self) -> None:
        """Lazy init: create parent dirs and schema on first connection."""
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            try:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            except (PermissionError, OSError):
                pass
            try:
                self._init_schema()
                self._initialized = True
                return
            except sqlite3.DatabaseError as e:
                if self._is_corruption_error(e):
                    # WAL-only corruption is the common case (crash/iCloud
                    # sync mid-checkpoint): reopening without the sidecars
                    # often heals it. They are set aside, not deleted, so
                    # frames the main file lacks stay recoverable.
                    self._drop_sidecars()
                    try:
                        self._init_schema()
                        self._initialized = True
                        logger.warning(
                            "UnifiedStore: recovered %s by setting its WAL sidecars aside",
                            self.db_path,
                        )
                        return
                    except sqlite3.Error as retry_e:
                        # Boot must never crash on a sqlite error: a retry
                        # that still fails falls through to the temp
                        # fallback below. Quarantine first when the retry
                        # still reports file corruption.
                        if self._is_corruption_error(retry_e):
                            self._quarantine_corrupt_db()
                            try:
                                self._init_schema()
                                self._initialized = True
                                return
                            except sqlite3.Error as retry_e2:
                                logger.warning(
                                    "UnifiedStore: fresh init after quarantine "
                                    "failed (%s) — falling back",
                                    retry_e2,
                                )
                        else:
                            logger.warning(
                                "UnifiedStore: init retry on %s failed (%s) — "
                                "falling back",
                                self.db_path, retry_e,
                            )
                    except (PermissionError, OSError):
                        pass
                elif not isinstance(e, sqlite3.OperationalError):
                    raise
                # sqlite3.OperationalError (non-corruption) falls through to
                # the temp fallback below — the pre-existing behaviour.
            except (PermissionError, OSError):
                pass
            import tempfile
            fallback = Path(tempfile.gettempdir()) / "wisp_fallback.db"
            logger.warning(
                "UnifiedStore: cannot open %s — falling back to %s",
                self.db_path, fallback
            )
            self._close_thread_conns()
            self.db_path = fallback
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._init_schema()
            self._initialized = True

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=5.0,
            isolation_level=None,  # autocommit — each statement is its own transaction
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL: commits don't fsync per-statement (Linux win).
        # Durability against process crash is preserved; only an OS/power
        # crash may lose the last commits. Measured neutral-to-positive on
        # macOS, significantly faster commit throughput on ext4.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        """Get a connection for the current thread."""
        self._ensure_initialized()
        if not hasattr(self, "_local"):
            self._local = threading.local()
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = self._connect()
        return self._local.conn

    def start(self) -> None:
        """Lifecycle start — connections are lazily opened."""
        logger.debug("UnifiedStore started")

    def stop(self) -> None:
        """Lifecycle stop — close all thread-local connections."""
        if hasattr(self, "_local"):
            if hasattr(self._local, "conn") and self._local.conn is not None:
                self._local.conn.close()
                self._local.conn = None
        logger.debug("UnifiedStore stopped")

    def close(self) -> None:
        """Alias for stop() — backward compatibility."""
        self.stop()

    def healthy(self) -> bool:
        """Health check — ping the database."""
        try:
            conn = self._get_conn()
            conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    # ── Schema ──────────────────────────────────────────────────────

    def _init_schema(self) -> None:
        # Called from _ensure_initialized which already holds the lock
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    messages TEXT NOT NULL DEFAULT '[]',
                    compaction_history TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    type TEXT NOT NULL,
                    data TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    importance INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
                CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id);
                CREATE INDEX IF NOT EXISTS idx_memory_created ON memory(created_at);
                CREATE INDEX IF NOT EXISTS idx_sessions_updated
                    ON sessions(updated_at DESC);

                CREATE TABLE IF NOT EXISTS background_runs (
                    id TEXT PRIMARY KEY,
                    prompt TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT 'unknown',
                    workspace TEXT NOT NULL DEFAULT '.',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL DEFAULT 0,
                    started_at REAL,
                    finished_at REAL,
                    content TEXT NOT NULL DEFAULT '',
                    tool_calls TEXT NOT NULL DEFAULT '[]',
                    files_changed TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    iterations INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_bg_runs_status ON background_runs(status);

                CREATE TABLE IF NOT EXISTS session_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    sequence_num INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_session_events_session
                    ON session_events(session_id, sequence_num);

                CREATE TABLE IF NOT EXISTS idempotency (
                    key TEXT PRIMARY KEY,
                    result TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_idempotency_created
                    ON idempotency(created_at);
                """
            )
            # Schema migration: the idempotency table gains STATE and FINGERPRINT.
            #
            # The existing table is a result MEMO (`key, result, created_at`) with
            # first-write-wins, and it cannot express the two things the guard
            # needs: that a key is IN_PROGRESS (so a crash mid-effect is visible
            # rather than invisible), and WHICH body the key was first used for (so
            # reuse with a different body is rejected instead of silently returning
            # the wrong result).
            for _col, _ddl in (
                ("state", "ALTER TABLE idempotency ADD COLUMN state TEXT NOT NULL DEFAULT ''"),
                ("fingerprint", "ALTER TABLE idempotency ADD COLUMN fingerprint TEXT NOT NULL DEFAULT ''"),
            ):
                try:
                    conn.execute(f"SELECT {_col} FROM idempotency LIMIT 1")
                except sqlite3.OperationalError:
                    conn.execute(_ddl)

            # Schema migration: add title column if missing
            try:
                conn.execute("SELECT title FROM sessions LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute("ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''")

            # Schema migration (perf): cached message count so list_sessions
            # never has to fetch+parse the messages blobs just to render a
            # count column.
            try:
                conn.execute("SELECT msg_count FROM sessions LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute("ALTER TABLE sessions ADD COLUMN msg_count INTEGER")
            try:
                conn.execute(
                    "UPDATE sessions SET msg_count = json_array_length(messages) "
                    "WHERE msg_count IS NULL"
                )
            except sqlite3.OperationalError:
                pass  # JSON1 unavailable — Python-side self-heal covers it

            # Schema migration: add background_runs table if missing (older dbs)
            try:
                conn.execute("SELECT 1 FROM background_runs LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute("""
                    CREATE TABLE background_runs (
                        id TEXT PRIMARY KEY,
                        prompt TEXT NOT NULL,
                        model TEXT NOT NULL DEFAULT 'unknown',
                        workspace TEXT NOT NULL DEFAULT '.',
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at REAL NOT NULL DEFAULT 0,
                        started_at REAL,
                        finished_at REAL,
                        content TEXT NOT NULL DEFAULT '',
                        tool_calls TEXT NOT NULL DEFAULT '[]',
                        files_changed TEXT NOT NULL DEFAULT '[]',
                        error TEXT,
                        iterations INTEGER NOT NULL DEFAULT 0
                    )
                """)
                conn.execute("CREATE INDEX idx_bg_runs_status ON background_runs(status)")

            # Schema migration (M3): run transition history + lease columns.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS run_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES background_runs(id) ON DELETE CASCADE,
                    seq INTEGER NOT NULL,
                    from_state TEXT NOT NULL,
                    to_state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_run_transitions_run
                ON run_transitions(run_id, seq)
            """)
            for _ddl in (
                "ALTER TABLE background_runs ADD COLUMN lease_owner TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE background_runs ADD COLUMN lease_expires REAL NOT NULL DEFAULT 0",
                "ALTER TABLE background_runs ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    conn.execute(_ddl)
                except sqlite3.OperationalError:
                    pass  # column already present

            # Design S1 (docs/harness/subagent-orchestration-design.md): one row per subagent,
            # refusals included, linked to its parent and the top-level session. Additive only.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS agent_records (
                    agent_id TEXT PRIMARY KEY,
                    parent_agent_id TEXT NOT NULL DEFAULT '',
                    root_session_id TEXT NOT NULL DEFAULT '',
                    origin TEXT NOT NULL DEFAULT 'spawn',
                    name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT '',
                    depth INTEGER NOT NULL DEFAULT 0,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    tools TEXT NOT NULL DEFAULT '[]',
                    model TEXT NOT NULL DEFAULT '',
                    task_preview TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    refusal_reason TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL DEFAULT 0,
                    ended_at REAL NOT NULL DEFAULT 0,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    iterations INTEGER NOT NULL DEFAULT 0,
                    files_changed TEXT NOT NULL DEFAULT '[]',
                    worktree INTEGER NOT NULL DEFAULT 0,
                    links TEXT NOT NULL DEFAULT '{}'
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_records_session "
                         "ON agent_records(root_session_id, started_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_records_parent "
                         "ON agent_records(parent_agent_id)")

            # Schema migration (M5): trace span store. span_id is the
            # primary key so retried appends are idempotent; run_id is a
            # real column (not JSON extraction) for indexability.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS trace_spans (
                    span_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    parent_span_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    run_id TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL DEFAULT 0,
                    finished_at REAL NOT NULL DEFAULT 0,
                    attrs TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'ok',
                    version INTEGER NOT NULL DEFAULT 1
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_trace_spans_trace
                ON trace_spans(trace_id, started_at)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_trace_spans_run
                ON trace_spans(run_id, started_at)
            """)

            # Schema migration (M6): task plan sidecar (lifecycle stays on
            # the run row; intent lives here).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS task_plans (
                    run_id TEXT PRIMARY KEY REFERENCES background_runs(id)
                        ON DELETE CASCADE,
                    plan TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL DEFAULT 0
                )
            """)
        finally:
            conn.close()

    def _list_tables(self) -> list[str]:
        cursor = self._get_conn().execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        return [row["name"] for row in cursor.fetchall()]

    # ── Transactions ────────────────────────────────────────────────

    @contextmanager
    def transaction(self):
        """Atomic transaction context."""
        conn = self._get_conn()
        try:
            conn.execute("BEGIN")
            yield self
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # ── Session CRUD ────────────────────────────────────────────────

    def create_session(self, session_id: str, model: str, workspace: str, title: str = "") -> dict:
        """Backward-compatible session creation."""
        now = datetime.now(timezone.utc).isoformat()
        session = {
            "id": session_id,
            "model": model,
            "workspace": workspace,
            "messages": [],
            "compaction_history": [],
            "created_at": now,
            "updated_at": now,
            "title": title,
        }
        self.save_session(session)
        return session

    def save_session(self, session: dict) -> None:
        self._ensure_initialized()
        with self._lock:
            data = {
                "id": session["id"],
                "model": session.get("model", ""),
                "workspace": session.get("workspace", ""),
                "title": session.get("title", ""),
                "messages": json.dumps(_scrub_for_store(session.get("messages", []))),
                "compaction_history": json.dumps(_scrub_for_store(session.get("compaction_history", []))),
                "created_at": session.get("created_at", ""),
                "updated_at": session.get("updated_at", ""),
                "msg_count": len(session.get("messages", [])),
            }
            self._get_conn().execute(
                """
                INSERT INTO sessions (id, model, workspace, title, messages, compaction_history, created_at, updated_at, msg_count)
                VALUES (:id, :model, :workspace, :title, :messages, :compaction_history, :created_at, :updated_at, :msg_count)
                ON CONFLICT(id) DO UPDATE SET
                    model=excluded.model,
                    workspace=excluded.workspace,
                    title=excluded.title,
                    messages=excluded.messages,
                    compaction_history=excluded.compaction_history,
                    updated_at=excluded.updated_at,
                    msg_count=excluded.msg_count
                """,
                data,
            )

    def load_session(self, session_id: str) -> Optional[dict]:
        row = self._get_conn().execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "model": row["model"],
            "workspace": row["workspace"],
            "title": row["title"],
            "messages": json.loads(row["messages"]),
            "compaction_history": json.loads(row["compaction_history"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_sessions(self, limit: int = 50) -> list[dict]:
        # PERF: never fetch the messages blobs here — msg_count column
        # answers the only question callers ask. Rows written before the
        # msg_count migration (NULL) are healed lazily below.
        rows = self._get_conn().execute(
            "SELECT id, model, workspace, title, created_at, updated_at, msg_count "
            "FROM sessions ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out: list[dict] = []
        for r in rows:
            count = r["msg_count"]
            if count is None:
                row = self._get_conn().execute(
                    "SELECT messages FROM sessions WHERE id = ?", (r["id"],)
                ).fetchone()
                try:
                    count = len(json.loads(row["messages"])) if row else 0
                except (json.JSONDecodeError, TypeError):
                    count = 0
                self._get_conn().execute(
                    "UPDATE sessions SET msg_count = ? WHERE id = ?",
                    (count, r["id"]),
                )
            out.append({
                "id": r["id"],
                "model": r["model"],
                "workspace": r["workspace"],
                "title": r["title"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "msg_count": count,
            })
        return out

    def delete_session(self, session_id: str) -> None:
        self._get_conn().execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def get_session_id_from_fragment(self, fragment: str) -> str | None:
        """Find session ID matching a fragment."""
        sessions = self.list_sessions()
        for s in sessions:
            if fragment.lower() in s.get("id", "").lower():
                return s["id"]
        return None

    def update_run_status(self, run_id: str, status: str) -> None:
        """Update a run's status.

        PERF: direct UPDATE — the old load→save round-trip re-read AND
        re-inserted every inline event row on each status transition.
        """
        self._get_conn().execute(
            "UPDATE runs SET status = ? WHERE id = ?", (status, run_id)
        )

    # ── Run CRUD ────────────────────────────────────────────────────

    def create_run(self, session_id: str, prompt: str, model: str = "unknown") -> str:
        """Backward-compatible run creation."""
        import uuid
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        now = datetime.now(timezone.utc).isoformat()
        run = {
            "id": run_id,
            "session_id": session_id,
            "prompt": prompt,
            "model": model,
            "status": "pending",
            "events": [],
            "created_at": now,
        }
        self.save_run(run)
        return run_id

    def save_run(self, run: dict) -> None:
        data = {
            "id": run["id"],
            "session_id": run["session_id"],
            "prompt": run.get("prompt", ""),
            "status": run.get("status", "pending"),
            "created_at": run.get("created_at", ""),
        }
        self._get_conn().execute(
            """
            INSERT INTO runs (id, session_id, prompt, status, created_at)
            VALUES (:id, :session_id, :prompt, :status, :created_at)
            ON CONFLICT(id) DO UPDATE SET
                session_id=excluded.session_id,
                prompt=excluded.prompt,
                status=excluded.status
            """,
            data,
        )
        # Inline events: delete old, insert new — one transaction, batched
        # INSERTs instead of N separate autocommit commits.
        events = run.get("events", [])
        if not events:
            return
        with self.transaction():
            self._get_conn().execute(
                "DELETE FROM events WHERE run_id = ?", (run["id"],)
            )
            self._get_conn().executemany(
                "INSERT INTO events (run_id, type, data) VALUES (?, ?, ?)",
                [
                    (run["id"], ev.get("type", ""), json.dumps(ev))
                    for ev in events
                ],
            )

    def load_run(self, run_id: str) -> Optional[dict]:
        row = self._get_conn().execute(
            "SELECT * FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        events = self._get_conn().execute(
            "SELECT data FROM events WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "prompt": row["prompt"],
            "status": row["status"],
            "created_at": row["created_at"],
            "events": [json.loads(e["data"]) for e in events],
        }

    def list_runs(self, session_id: str | None = None) -> list[dict]:
        if session_id:
            rows = self._get_conn().execute(
                "SELECT * FROM runs WHERE session_id = ? ORDER BY created_at DESC",
                (session_id,),
            ).fetchall()
        else:
            rows = self._get_conn().execute(
                "SELECT * FROM runs ORDER BY created_at DESC"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "prompt": r["prompt"],
                "status": r["status"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ── Memory ──────────────────────────────────────────────────────

    def save_memory(self, content: str, importance: int = 1) -> None:
        from datetime import datetime, timezone
        self._get_conn().execute(
            "INSERT INTO memory (content, importance, created_at) VALUES (?, ?, ?)",
            (content, importance, datetime.now(timezone.utc).isoformat()),
        )

    def recall_memory(self, query: str, limit: int = 5) -> list[dict]:
        # Simple substring search for now; can be upgraded to FTS
        rows = self._get_conn().execute(
            "SELECT * FROM memory WHERE content LIKE ? ORDER BY importance DESC, created_at DESC LIMIT ?",
            (f"%{query}%", limit),
        ).fetchall()
        return [
            {"id": r["id"], "content": r["content"], "importance": r["importance"], "created_at": r["created_at"]}
            for r in rows
        ]

    def list_memory(self) -> list[dict]:
        rows = self._get_conn().execute(
            "SELECT * FROM memory ORDER BY created_at DESC"
        ).fetchall()
        return [
            {"id": r["id"], "content": r["content"], "importance": r["importance"], "created_at": r["created_at"]}
            for r in rows
        ]

    def evict_memory(self, keep: int = 100) -> None:
        self._get_conn().execute(
            """
            DELETE FROM memory WHERE id NOT IN (
                SELECT id FROM memory ORDER BY importance DESC, created_at DESC LIMIT ?
            )
            """,
            (keep,),
        )

    # ── Background runs ─────────────────────────────────────────────

    _AGENT_COLUMNS = ("agent_id", "parent_agent_id", "root_session_id", "origin", "name", "role", "depth",
                      "attempt", "tools", "model", "task_preview", "status", "refusal_reason", "error",
                      "started_at", "ended_at", "tokens_used", "iterations", "files_changed", "worktree", "links")

    def agent_insert(self, row: dict) -> None:
        """Insert one subagent record (see `wisp.runs.agents`)."""
        cols = [c for c in self._AGENT_COLUMNS if c in row]
        self._get_conn().execute(
            f"INSERT INTO agent_records ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})",
            {c: row[c] for c in cols})

    def agent_update(self, agent_id: str, **fields: Any) -> None:
        """Update named columns of one subagent record."""
        cols = [c for c in fields if c in self._AGENT_COLUMNS and c != "agent_id"]
        if not cols:
            return
        self._get_conn().execute(
            f"UPDATE agent_records SET {', '.join(f'{c} = :{c}' for c in cols)} WHERE agent_id = :agent_id",
            {**{c: fields[c] for c in cols}, "agent_id": agent_id})

    def agent_rows(self, *, root_session_id: str | None = None, parent_agent_id: str | None = None) -> list[dict]:
        """Subagent records, oldest first, optionally narrowed to one session or one parent."""
        where, params = [], {}
        if root_session_id is not None:
            where.append("root_session_id = :root")
            params["root"] = root_session_id
        if parent_agent_id is not None:
            where.append("parent_agent_id = :parent")
            params["parent"] = parent_agent_id
        sql = "SELECT * FROM agent_records" + (" WHERE " + " AND ".join(where) if where else "")
        rows = self._get_conn().execute(sql + " ORDER BY started_at, rowid", params).fetchall()
        return [dict(r) for r in rows]

    def bg_create(self, run: dict) -> None:
        """Create a background run record."""
        self._get_conn().execute(
            """
            INSERT INTO background_runs (id, prompt, model, workspace, status, created_at)
            VALUES (:id, :prompt, :model, :workspace, :status, :created_at)
            """,
            {
                "id": run["id"],
                "prompt": run.get("prompt", ""),
                "model": run.get("model", "unknown"),
                "workspace": run.get("workspace", "."),
                "status": run.get("status", "pending"),
                "created_at": run.get("created_at", 0),
            },
        )

    def bg_get(self, run_id: str) -> dict | None:
        """Get a background run by ID."""
        row = self._get_conn().execute(
            "SELECT * FROM background_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["id"],
            "prompt": row["prompt"],
            "model": row["model"],
            "workspace": row["workspace"],
            "status": row["status"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "content": row["content"],
            "tool_calls": json.loads(row["tool_calls"]),
            "files_changed": json.loads(row["files_changed"]),
            "error": row["error"],
            "iterations": row["iterations"],
            # M3 lease columns (absent on pre-migration rows in theory;
            # the migration backfills defaults, keys() guard is belt-and-braces).
            "lease_owner": row["lease_owner"] if "lease_owner" in row.keys() else "",
            "lease_expires": row["lease_expires"] if "lease_expires" in row.keys() else 0.0,
            "idempotency_key": row["idempotency_key"] if "idempotency_key" in row.keys() else "",
        }

    def bg_update(self, run_id: str, **kwargs) -> None:
        """Update fields of a background run."""
        allowed = {"status", "started_at", "finished_at", "content", "error", "iterations", "tool_calls", "files_changed",
                   "lease_owner", "lease_expires", "idempotency_key"}
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return
        # Serialize JSON fields
        if "tool_calls" in fields:
            fields["tool_calls"] = json.dumps(fields["tool_calls"])
        if "files_changed" in fields:
            fields["files_changed"] = json.dumps(fields["files_changed"])
        sets = ", ".join(f"{k} = :{k}" for k in fields)
        fields["id"] = run_id
        self._get_conn().execute(
            f"UPDATE background_runs SET {sets} WHERE id = :id",
            fields,
        )

    def bg_delete(self, run_id: str) -> None:
        """Delete a background run by ID."""
        self._get_conn().execute(
            "DELETE FROM background_runs WHERE id = ?",
            (run_id,),
        )

    # ── Run transitions + leases + idempotency (M3) ──────────────────

    def bg_append_transition(self, run_id: str, seq: int, from_state: str,
                             to_state: str, reason: str = "",
                             created_at: float = 0.0) -> None:
        """Append one transition record (append-only; never updated)."""
        self._get_conn().execute(
            """
            INSERT INTO run_transitions (run_id, seq, from_state, to_state, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, seq, from_state, to_state, reason, created_at),
        )

    def bg_list_transitions(self, run_id: str) -> list[dict]:
        """List transition records for a run, oldest first."""
        rows = self._get_conn().execute(
            "SELECT * FROM run_transitions WHERE run_id = ? ORDER BY seq ASC",
            (run_id,),
        ).fetchall()
        return [
            {"run_id": r["run_id"], "seq": r["seq"],
             "from_state": r["from_state"], "to_state": r["to_state"],
             "reason": r["reason"], "timestamp": r["created_at"]}
            for r in rows
        ]

    def bg_claim_lease(self, run_id: str, owner: str, expires_at: float) -> bool:
        """Claim/renew a run lease iff free, expired, or owned by caller."""
        import time as _time
        cur = self._get_conn().execute(
            """
            UPDATE background_runs
            SET lease_owner = ?, lease_expires = ?
            WHERE id = ? AND (lease_expires < ? OR lease_owner = ? OR lease_owner = '')
            """,
            (owner, expires_at, run_id, _time.time(), owner),
        )
        return cur.rowcount == 1

    def idem_get(self, key: str) -> str | None:
        """Fetch a memoized idempotent result, or None."""
        row = self._get_conn().execute(
            "SELECT result FROM idempotency WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else row["result"]

    def idem_put(self, key: str, result: str) -> None:
        """Memoize an idempotent result (first write wins)."""
        import time as _time
        self._get_conn().execute(
            """
            INSERT INTO idempotency (key, result, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (key, result, _time.time()),
        )

    def idem_begin(self, key: str, fingerprint: str) -> tuple[dict | None, bool]:
        """The CONDITIONAL WRITE. Returns `(existing_row_or_None, created)`.

        `ON CONFLICT DO NOTHING` + `rowcount` is what makes exactly one racer win:
        a read-then-write pair would let two callers both see nothing and both
        proceed, which is the race the guard exists to stop.
        """
        import time as _time
        cur = self._get_conn().execute(
            """
            INSERT INTO idempotency (key, result, created_at, state, fingerprint)
            VALUES (?, '', ?, 'in_progress', ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (key, _time.time(), fingerprint),
        )
        if cur.rowcount == 1:
            return None, True
        row = self._get_conn().execute(
            "SELECT key, result, created_at, state, fingerprint FROM idempotency WHERE key = ?",
            (key,),
        ).fetchone()
        return (dict(row) if row is not None else None), False

    def idem_finish(self, key: str, state: str, result: str = "") -> None:
        """Record the outcome. Unlike `idem_put` this UPDATES, because a record
        that started `in_progress` must be able to become `completed`."""
        self._get_conn().execute(
            "UPDATE idempotency SET state = ?, result = ? WHERE key = ?",
            (state, result, key),
        )

    def idem_find_by_fingerprint(self, fingerprint: str) -> dict | None:
        """The row this body was first seen under, whatever key carried it.

        This is what makes an unstable key (a fresh key per retry) DETECTABLE: the
        same body arriving under a second key is visible as one fingerprint with
        two keys.
        """
        row = self._get_conn().execute(
            "SELECT key, result, created_at, state, fingerprint FROM idempotency "
            "WHERE fingerprint = ? ORDER BY created_at LIMIT 1",
            (fingerprint,),
        ).fetchone()
        return dict(row) if row is not None else None

    # ── Trace spans (M5) ─────────────────────────────────────────────

    def trace_append(self, span: dict) -> None:
        """Append a span (idempotent on span_id — retries are safe)."""
        import json as _json
        self._get_conn().execute(
            """
            INSERT INTO trace_spans (span_id, trace_id, parent_span_id, kind,
                name, run_id, started_at, finished_at, attrs, status, version)
            VALUES (:span_id, :trace_id, :parent_span_id, :kind, :name,
                :run_id, :started_at, :finished_at, :attrs, :status, :version)
            ON CONFLICT(span_id) DO NOTHING
            """,
            {
                "span_id": span["span_id"], "trace_id": span["trace_id"],
                "parent_span_id": span.get("parent_span_id", ""),
                "kind": span["kind"], "name": span.get("name", ""),
                "run_id": span.get("run_id", ""),
                "started_at": span.get("started_at", 0.0),
                "finished_at": span.get("finished_at", 0.0),
                "attrs": _json.dumps(span.get("attrs") or {}),
                "status": span.get("status", "ok"),
                "version": span.get("version", 1),
            },
        )

    @staticmethod
    def _span_row(r: Any) -> dict:
        import json as _json
        return {"trace_id": r["trace_id"], "span_id": r["span_id"],
                "parent_span_id": r["parent_span_id"], "kind": r["kind"],
                "name": r["name"], "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "attrs": _json.loads(r["attrs"]),
                "status": r["status"], "version": r["version"]}

    def trace_list(self, trace_id: str) -> list[dict]:
        """Spans for one trace, oldest first."""
        rows = self._get_conn().execute(
            "SELECT * FROM trace_spans WHERE trace_id = ? ORDER BY started_at ASC",
            (trace_id,),
        ).fetchall()
        return [self._span_row(r) for r in rows]

    def trace_list_run(self, run_id: str) -> list[dict]:
        """Spans for one run, oldest first."""
        rows = self._get_conn().execute(
            "SELECT * FROM trace_spans WHERE run_id = ? ORDER BY started_at ASC",
            (run_id,),
        ).fetchall()
        return [self._span_row(r) for r in rows]

    # ── Task plans (M6) ──────────────────────────────────────────────

    def task_plan_put(self, run_id: str, plan: dict) -> None:
        """Attach/replace a task plan (upsert)."""
        import time as _time
        self._get_conn().execute(
            """
            INSERT INTO task_plans (run_id, plan, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET plan = excluded.plan,
                updated_at = excluded.updated_at
            """,
            (run_id, json.dumps(plan), _time.time()),
        )

    def task_plan_get(self, run_id: str) -> dict | None:
        """Fetch a task plan, or None when absent."""
        row = self._get_conn().execute(
            "SELECT plan FROM task_plans WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else json.loads(row["plan"])

    def bg_list(self) -> list[dict]:
        """List all background runs."""
        rows = self._get_conn().execute(
            "SELECT * FROM background_runs ORDER BY created_at DESC"
        ).fetchall()
        return [
            {
                "run_id": r["id"],
                "prompt": r["prompt"],
                "model": r["model"],
                "workspace": r["workspace"],
                "status": r["status"],
                "created_at": r["created_at"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "content": r["content"],
                "tool_calls": json.loads(r["tool_calls"]),
                "files_changed": json.loads(r["files_changed"]),
                "error": r["error"],
                "iterations": r["iterations"],
            }
            for r in rows
        ]


# ── format_session_preview (migrated from adapters.py) ──────────────


def format_session_preview(session) -> str:
    """Format a session for display in a list. Accepts both dict and SessionDTO."""
    if hasattr(session, "to_dict"):
        session = session.to_dict()
    sid = session.get("id", "unknown")
    title = session.get("title", "")
    updated = session.get("updated_at", "")
    model = session.get("model", "")
    msg_count = len(session.get("messages", []))

    parts = [sid]
    if title:
        parts.append(f"'{title}'")
    if updated:
        parts.append(f"updated {updated[:19]}")
    if model:
        parts.append(f"model={model}")
    parts.append(f"{msg_count} messages")

    return " | ".join(parts)


# ── get_store (migrated from adapters.py) ───────────────────────────

_store_cache: dict[str, UnifiedStore] = {}


def get_store(db_path: str | None = None) -> UnifiedStore:
    """Get or create a UnifiedStore instance."""
    if db_path is None:
        db_path = str(Path.home() / ".config" / "wisp" / "wisp.db")

    if db_path not in _store_cache:
        _store_cache[db_path] = UnifiedStore(db_path)
    return _store_cache[db_path]
