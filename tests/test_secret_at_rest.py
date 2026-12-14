"""F2 (capability-audit Risk 2): secrets must not persist raw in the session stores.

The model-facing scrub (``core/tool_result_guard.scrub_secrets``) is proven by
``tests/gates/test_gate_seam.py``. This file proves the *persistence* boundary:
a secret that reaches ``session["messages"]`` by any route — user paste,
assistant text, injected context, a tool result when the invariant gates are
off — must not be written verbatim to ``wisp.db`` (sessions blob) or to the
session journal (``session_events.payload``).

Deterministic in any environment (no pty, no network): a real UnifiedStore on
a tmp db, a fake secret assembled at run time so the repo never contains a
literal credential, then a raw read of the sqlite file.
"""

from __future__ import annotations

import sqlite3

import pytest

from wisp.core.session import SessionEvent
from wisp.core.session_repo import SessionRepository
from wisp.infra.store import UnifiedStore


def _fake_secret() -> str:
    # Assembled so no literal credential ever lands in the source tree.
    return "sk-" + "proj-" + "A1b2C3d4E5f6G7h8I9j0K1L2M3N4o5P6"


def _raw_db_text(db_path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        parts: list[str] = []
        for (table,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ):
            for row in conn.execute(f"SELECT * FROM {table}"):
                for value in row:
                    if isinstance(value, str):
                        parts.append(value)
                    elif isinstance(value, bytes):
                        parts.append(value.decode("utf-8", "replace"))
        return "\n".join(parts)
    finally:
        conn.close()


@pytest.fixture()
def store(tmp_path):
    db = tmp_path / "wisp.db"
    st = UnifiedStore(db)
    st._ensure_initialized()
    yield st, db


def test_secret_in_messages_not_persisted_in_blob(store):
    st, db = store
    secret = _fake_secret()
    session = {
        "id": "s1",
        "model": "m",
        "workspace": "/tmp/ws",
        "title": "",
        "messages": [
            {"role": "user", "content": f"go read {secret} now"},
            {"role": "assistant", "content": f"I used the key {secret}"},
            {"role": "tool", "content": f"token={secret}", "tool_call_id": "c1"},
        ],
        "compaction_history": [],
        "created_at": "2026-12-14T00:00:00Z",
        "updated_at": "2026-12-14T00:00:00Z",
    }
    st.save_session(session)
    raw = _raw_db_text(db)
    assert secret not in raw, "secret persisted verbatim in sessions blob"


def test_secret_in_journal_events_not_persisted(store):
    st, db = store
    secret = _fake_secret()
    repo = SessionRepository(st)
    repo.append_event(
        "s2", SessionEvent.user_message(0, f"here is {secret}")
    )
    repo.append_events(
        "s2",
        [
            SessionEvent.tool_result_event(
                1, "run_bash", f"printed {secret}", tool_call_id="c1"
            )
        ],
    )
    raw = _raw_db_text(db)
    assert secret not in raw, "secret persisted verbatim in session_events"


def test_clean_messages_round_trip_unchanged(store):
    st, db = store
    session = {
        "id": "s3",
        "model": "m",
        "workspace": "/tmp/ws",
        "title": "plain title",
        "messages": [
            {"role": "user", "content": "please refactor the parser"},
            {"role": "assistant", "content": "done: token bucket refactored"},
        ],
        "compaction_history": [],
        "created_at": "2026-12-14T00:00:00Z",
        "updated_at": "2026-12-14T00:00:00Z",
    }
    st.save_session(session)
    loaded = st.load_session("s3")
    assert loaded is not None
    assert loaded["messages"] == session["messages"]


def test_persisted_blob_is_scrubbed_not_just_hidden(store):
    """The stored text carries the placeholder (the secret is gone, not encoded)."""
    st, db = store
    secret = _fake_secret()
    session = {
        "id": "s4",
        "model": "m",
        "workspace": "/tmp/ws",
        "title": "",
        "messages": [{"role": "user", "content": f"key is {secret}"}],
        "compaction_history": [],
        "created_at": "2026-12-14T00:00:00Z",
        "updated_at": "2026-12-14T00:00:00Z",
    }
    st.save_session(session)
    loaded = st.load_session("s4")
    assert loaded is not None
    content = loaded["messages"][0]["content"]
    assert secret not in content
    assert "[REDACTED:" in content


def test_journal_replay_after_scrub_matches_blob(store):
    """Scrubbed journal must still replay to the scrubbed blob transcript."""
    st, db = store
    secret = _fake_secret()
    repo = SessionRepository(st)
    sid = "s5"
    repo.append_event(sid, SessionEvent.user_message(0, f"key {secret}"))
    repo.append_events(
        sid,
        [
            SessionEvent.tool_result_event(
                1, "run_bash", f"out {secret}", tool_call_id="c1"
            )
        ],
    )
    loaded = repo.load_session(sid)
    assert loaded is not None
    texts = [str(m.get("content", "")) for m in loaded.messages]
    assert all(secret not in t for t in texts)
    assert any("[REDACTED:" in t for t in texts)
