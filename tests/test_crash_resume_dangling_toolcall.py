"""F3 (capability-audit Risk 3): a crash between TOOL_CALL and TOOL_RESULT
must never leave a dangling tool_call in the resumed transcript.

Shape (the live kill point, cf. tests/reliability/test_killpoints.py):
USER_MESSAGE, ASSISTANT_MESSAGE(tool_calls=[c1 write_file]), TOOL_CALL
(action_key=…) — then SIGKILL. The sequence is contiguous (no gap), so the
old recovery accepted the replay verbatim: an assistant tool_calls block with
no tool reply, which strict providers reject on the next request.

Contract pinned here:
* recovery surfaces the unresolved action (log + synthesised placeholder),
* the transcript sent to the provider is valid (every call answered),
* the placeholder is marked synthesised in the journal so a later replay
  still reports the action unresolved (outcome genuinely unknown),
* the blob saved for the session carries the repaired transcript.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from wisp.core.action_key import action_key
from wisp.core.session import SessionEvent


def _root(tmp_path, monkeypatch):
    from wisp.providers.mock import MockProvider

    class Recording(MockProvider):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.seen: list[list[dict]] = []

        def generate_stream_events(self, system_prompt, messages, tools=None, **kw):
            self.seen.append(json.loads(json.dumps(messages, default=str)))
            return super().generate_stream_events(system_prompt, messages, tools, **kw)

    provider = Recording(responses=["Resumed."])
    import wisp.provider_catalog as pc
    from wisp.providers.factory import ProviderFactory
    monkeypatch.setattr(pc, "resolve_selection", lambda cfg: SimpleNamespace(
        status="ok", suggested=None, provider="mock", detail="", model="mock-model",
        alternatives=[]))
    monkeypatch.setattr(ProviderFactory, "from_config", lambda self, cfg: provider)
    from wisp.composition import CompositionRoot
    from wisp.config import WispConfig
    ws = tmp_path / "ws"
    ws.mkdir()
    root = CompositionRoot(WispConfig().replace(workspace=str(ws), provider="mock",
                                                model="mock-model", auto_approve=True))
    assert root.runtime.session_repo is not None, "floor: the journal must be wired"
    return root, provider, str(ws)


def _tool_call_journal(akey: str, with_result: bool = False):
    events = [
        SessionEvent.user_message(0, "build the gallery"),
        SessionEvent.assistant_message(1, "", [
            {"id": "c1", "type": "function",
             "function": {"name": "write_file", "arguments": "{\"path\": \"a.txt\"}"}},
        ]),
        SessionEvent.tool_call_event(2, "write_file", {"path": "a.txt"},
                                     action_key=akey),
    ]
    if with_result:
        events.append(SessionEvent.tool_result_event(
            3, "write_file", "✓ Wrote a.txt", tool_call_id="c1", action_key=akey))
    return events


def _assert_transcript_valid(messages: list[dict]) -> None:
    """Every assistant tool_calls id is answered by exactly one tool reply."""
    answered: set[str] = set()
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            for call in msg["tool_calls"]:
                cid = call.get("id") or (call.get("function") or {}).get("id")
                assert cid, f"tool call without id in {call!r}"
                assert cid in answered or True  # reply may follow; checked below
        if msg.get("role") == "tool":
            answered.add(str(msg.get("tool_call_id", "")))
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            for call in msg["tool_calls"]:
                cid = call.get("id")
                assert cid in answered, (
                    f"dangling tool_call {cid!r}: no tool reply in transcript")


@pytest.mark.asyncio
async def test_crash_mid_tool_resume_repairs_transcript_and_surfaces_action(
        tmp_path, monkeypatch, caplog):
    root, provider, ws = _root(tmp_path, monkeypatch)
    caplog.set_level(logging.INFO, logger="wisp.core.runtime")
    repo = root.runtime.session_repo
    sid = "s-crash"
    akey = action_key("write_file", {"path": "a.txt"})
    for ev in _tool_call_journal(akey):
        repo.append_event(sid, ev)
    assert not repo.was_last_turn_complete(sid), "floor: turn must be unfinished"

    session = await root.runtime.get_or_create_session(sid, model="mock-model", workspace=ws)
    # Blob deliberately lags the journal (crash before turn-end save), as live.
    session["messages"] = [{"role": "user", "content": "build the gallery"}]
    session["id"] = sid
    [ev async for ev in root.runtime.run_turn(session, "continue")]

    assert provider.seen, "floor: provider must have been called"
    sent = provider.seen[0]
    _assert_transcript_valid(sent)

    # Surfaced: the recovery log names the unresolved action.
    logs = " | ".join(r.getMessage() for r in caplog.records
                      if r.name == "wisp.core.runtime")
    assert "unresolved" in logs.lower(), logs

    # Journalled honestly: a synthesised TOOL_RESULT now exists, and replay
    # still reports the action unresolved (outcome genuinely unknown).
    events = repo.load_events(sid)
    synth = [e for e in events
             if str(e.event_type) == "tool_result" and e.payload.get("synthesized")]
    assert len(synth) == 1, [str(e.event_type) for e in events]
    replayed = repo.load_session(sid)
    assert replayed is not None
    assert [u["action_key"] for u in replayed.unresolved_actions()] == [akey]
    _assert_transcript_valid(replayed.messages)


@pytest.mark.asyncio
async def test_completed_tool_exchange_is_not_repaired(tmp_path, monkeypatch):
    """A journal whose tool call DID resolve must pass through untouched."""
    root, provider, ws = _root(tmp_path, monkeypatch)
    repo = root.runtime.session_repo
    sid = "s-ok-tool"
    akey = action_key("write_file", {"path": "a.txt"})
    for ev in _tool_call_journal(akey, with_result=True):
        repo.append_event(sid, ev)
    assert not repo.was_last_turn_complete(sid)

    session = await root.runtime.get_or_create_session(sid, model="mock-model", workspace=ws)
    session["messages"] = [{"role": "user", "content": "build the gallery"}]
    session["id"] = sid
    [ev async for ev in root.runtime.run_turn(session, "continue")]

    sent = provider.seen[0]
    _assert_transcript_valid(sent)
    tool_msgs = [m for m in sent if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and "Wrote a.txt" in str(tool_msgs[0].get("content"))
    assert "no result recorded" not in json.dumps(sent)


@pytest.mark.asyncio
async def test_blob_alone_with_dangling_call_is_repaired_on_recovery(
        tmp_path, monkeypatch):
    """Journal is gapped (unusable) but the BLOB itself carries a dangling
    tool_call (saved mid-turn by an older build): recovery keeping the blob
    must still not send an invalid transcript to the provider."""
    root, provider, ws = _root(tmp_path, monkeypatch)
    repo = root.runtime.session_repo
    sid = "s-gapped"
    # Gapped journal → recovery keeps the blob (existing M4 behaviour).
    repo.append_event(sid, SessionEvent.user_message(0, "build"))
    repo.append_event(sid, SessionEvent.user_message(2, "continue"))  # seq 1 lost
    assert not repo.was_last_turn_complete(sid)

    session = await root.runtime.get_or_create_session(sid, model="mock-model", workspace=ws)
    session["id"] = sid
    session["messages"] = [
        {"role": "user", "content": "build"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c9", "type": "function",
             "function": {"name": "write_file", "arguments": "{\"path\": \"b.txt\"}"}},
        ]},
    ]
    [ev async for ev in root.runtime.run_turn(session, "continue")]

    assert provider.seen, "floor: provider must have been called"
    _assert_transcript_valid(provider.seen[0])
