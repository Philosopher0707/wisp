"""F6 (capability-audit Risk 5b): configuration must tell the truth.

1. Compaction knobs were parsed but never consumed: ``auto_compact`` False
   changed nothing, ``compact_threshold_tokens`` never fired, keep-recent
   always came from the message threshold. Now: opt-out disables, the
   token trigger fires on estimated context usage, keep-recent is honoured
   within its bounds — and with defaults the behaviour is exactly the old
   one (50 messages, keep half).
2. ``tool_profile=full`` on the owner's machine came from
   ``~/.config/wisp/.env`` while doctor showed only the value. Doctor now
   names the effective source (environment / env file / config / default).
"""

from __future__ import annotations

import os

import pytest

from wisp.config import WISP_CONFIG_DIR, WispConfig
from wisp.core.runtime import AgentRuntime


def _session(n_user_msgs: int, *, reply_chars: int = 0) -> dict:
    msgs = []
    for i in range(n_user_msgs):
        msgs.append({"role": "user", "content": f"go {i}"})
        msgs.append({"role": "assistant", "content": "x" * reply_chars})
    return {"id": "s", "messages": msgs, "compaction_history": []}


def _runtime(tmp_path, **cfg_kwargs):
    from types import SimpleNamespace

    store = SimpleNamespace(save_session=lambda s: None)
    cfg = WispConfig().replace(workspace=str(tmp_path), **cfg_kwargs)
    return AgentRuntime(
        store=store, security=None, extensions=None, telemetry=None,
        core_factory=lambda: None, session_repo=None, compactor=None,
        config=cfg,
    )


async def _compacted(runtime, session, **kw) -> bool:
    return await runtime.maybe_compact(session, **kw) is not None


@pytest.mark.asyncio
async def test_auto_compact_false_disables_compaction(tmp_path):
    rt = _runtime(tmp_path, auto_compact=False)
    session = _session(40)  # 80 messages > 50 threshold
    assert not await _compacted(rt, session)
    assert len(session["messages"]) == 80


@pytest.mark.asyncio
async def test_auto_compact_true_keeps_default_behaviour(tmp_path):
    rt = _runtime(tmp_path)  # defaults: auto on, threshold 75
    session = _session(40)
    assert await _compacted(rt, session)
    assert len(session["messages"]) < 80


@pytest.mark.asyncio
async def test_token_threshold_fires_below_message_threshold(tmp_path):
    # 20 messages (under the 50 cap) but ~600k chars ≈ 150k tokens > 75%
    # of the 128k runtime context window → token trigger must fire.
    rt = _runtime(tmp_path, max_context_tokens=128_000)
    session = _session(10, reply_chars=60_000)
    assert len(session["messages"]) == 20
    assert await _compacted(rt, session), "token trigger did not fire"
    assert len(session["messages"]) < 20


@pytest.mark.asyncio
async def test_token_estimate_counts_tool_call_arguments(tmp_path):
    """Review-fix 8: a tool-heavy transcript must trip the token trigger even
    when ``content`` alone is small."""
    rt = _runtime(tmp_path, max_context_tokens=128_000)
    big_args = "y" * 600_000
    msgs = []
    for _ in range(10):
        msgs.append({"role": "user", "content": "go"})
        msgs.append({
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "write_file", "arguments": big_args},
            }],
        })
    session = {"id": "s-tools", "messages": msgs, "compaction_history": []}
    assert await _compacted(rt, session), "tool_calls payload did not count toward token trigger"


@pytest.mark.asyncio
async def test_compact_keep_recent_is_honoured(tmp_path):
    rt = _runtime(tmp_path, compact_keep_recent=6)
    session = _session(40)
    assert await _compacted(rt, session)
    # kept window (6) + summary system message; system copies preserved are
    # none here (no system msgs in fixture) → exactly 7.
    assert len(session["messages"]) == 7, session["messages"]


@pytest.mark.asyncio
async def test_forced_compact_ignores_auto_compact_off(tmp_path):
    rt = _runtime(tmp_path, auto_compact=False)
    session = _session(40)
    assert await _compacted(rt, session, force=True)


# ── doctor: effective setting source ────────────────────────────────────────


def test_setting_source_names_env_file(tmp_path, monkeypatch):
    from wisp.config import setting_source

    home = tmp_path / "home"
    cfg_dir = home / ".config" / "wisp"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text('{"tool_profile": "core"}')
    (cfg_dir / ".env").write_text("WISP_TOOL_PROFILE=full\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("WISP_TOOL_PROFILE", raising=False)
    monkeypatch.setattr(WISP_CONFIG_DIR, "_path", cfg_dir, raising=False) \
        if hasattr(WISP_CONFIG_DIR, "_path") else None
    # WISP_CONFIG_DIR is a Path computed at import; setting_source resolves
    # HOME at call time, so the HOME pin above is the operative one.
    assert setting_source("tool_profile") == "env file"


def test_setting_source_names_environment(monkeypatch):
    from wisp.config import setting_source

    monkeypatch.setenv("WISP_TOOL_PROFILE", "core")
    assert setting_source("tool_profile") == "environment"


def test_setting_source_names_env_file_after_console_load(tmp_path, monkeypatch):
    """Review-fix 12: once console entry has loaded ~/.config/wisp/.env into
    environ, the source is still the file — not generic environment."""
    import wisp.user_env as user_env
    from wisp.config import setting_source

    home = tmp_path / "home2"
    cfg_dir = home / ".config" / "wisp"
    cfg_dir.mkdir(parents=True)
    env_file = cfg_dir / ".env"
    env_file.write_text("WISP_TOOL_PROFILE=full\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("WISP_TOOL_PROFILE", raising=False)
    user_env.LOADED_ENV_FILE_KEYS.discard("WISP_TOOL_PROFILE")
    try:
        loaded = user_env.load_user_env(env_file)
        assert loaded == ["WISP_TOOL_PROFILE"]
        assert setting_source("tool_profile") == "env file"
    finally:
        os.environ.pop("WISP_TOOL_PROFILE", None)
        user_env.LOADED_ENV_FILE_KEYS.discard("WISP_TOOL_PROFILE")


def test_setting_source_defaults_when_unset(tmp_path, monkeypatch):
    from wisp.config import setting_source

    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("WISP_TOOL_PROFILE", raising=False)
    assert setting_source("tool_profile") == "default"


def test_doctor_tool_profile_names_source(monkeypatch):
    from wisp.cli.doctor_harness import _check_tool_profile

    monkeypatch.setenv("WISP_TOOL_PROFILE", "full")
    result = _check_tool_profile()
    assert result.details.get("profile_source") == "environment"
    assert "environment" in result.message
