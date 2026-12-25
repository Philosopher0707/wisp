"""Tests for live subagent event streaming into the REPL.

Covers the OrchestratorEvent → AgentEvent conversion, mode-aware
rendering, the executor's queue-interleaved spawn stream, and /spawn's
wired progress + composition-preferred orchestrator.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from wisp.config import WispConfig
from wisp.core.events import EventType, subagent
from wisp.multi_agent.task import EventKind, OrchestratorEvent
from wisp.tool_executor import ToolExecutor, orchestrator_event_to_agent_event
from wisp.transport.renderer import render_subagent_status
from wisp.terminal_width import OutputMode, display_width, get_output_mode, set_output_mode
from wisp.colors import strip_ansi


# ═══════════════════════════════════════════════════════════════════
# Event factory
# ═══════════════════════════════════════════════════════════════════


class TestSubagentFactory:
    def test_basic_fields(self):
        ev = subagent(kind="task_started", name="spawn-coder", role="coder", detail="fix tests")
        assert ev.type == EventType.SUBAGENT
        assert ev.data["kind"] == "task_started"
        assert ev.data["name"] == "spawn-coder"
        assert ev.data["role"] == "coder"
        assert ev.data["detail"] == "fix tests"

    def test_extra_keys_ride_along(self):
        ev = subagent(kind="task_completed", elapsed=3.2)
        assert ev.data["elapsed"] == 3.2

    def test_describe_event_type(self):
        from wisp.core.events import describe_event_type
        assert describe_event_type(EventType.SUBAGENT) == "Subagent lifecycle update"


# ═══════════════════════════════════════════════════════════════════
# OrchestratorEvent conversion
# ═══════════════════════════════════════════════════════════════════


class TestConversion:
    def test_started_carries_role_and_task(self):
        orch = OrchestratorEvent(
            task_id="spawn-coder",
            event_type=EventKind.TASK_STARTED,
            payload={"role": "coder", "description": "fix failing tests"},
        )
        ev = orchestrator_event_to_agent_event(orch)
        assert ev.type == EventType.SUBAGENT
        assert ev.data["kind"] == "task_started"
        assert ev.data["name"] == "spawn-coder"
        assert ev.data["role"] == "coder"
        assert ev.data["detail"] == "fix failing tests"

    def test_completed_formats_elapsed_and_files(self):
        orch = OrchestratorEvent(
            task_id="t",
            event_type=EventKind.TASK_COMPLETED,
            payload={"elapsed": 4.25, "files_changed": ["a.py", "b.py"], "output": "done"},
        )
        ev = orchestrator_event_to_agent_event(orch)
        assert "4.2s" in ev.data["detail"]
        assert "2 files" in ev.data["detail"]
        assert ev.data["elapsed"] == 4.25

    def test_failed_maps_error(self):
        orch = OrchestratorEvent(
            task_id="t",
            event_type=EventKind.TASK_FAILED,
            payload={"error": "model unreachable"},
        )
        ev = orchestrator_event_to_agent_event(orch)
        assert ev.data["kind"] == "task_failed"
        assert ev.data["detail"] == "model unreachable"
        assert ev.data["error"] == "model unreachable"

    def test_retry_formats_attempt_and_backoff(self):
        orch = OrchestratorEvent(
            task_id="t",
            event_type=EventKind.TASK_RETRY,
            payload={"retry": 2, "backoff_seconds": 4.0},
        )
        ev = orchestrator_event_to_agent_event(orch)
        assert "retry #2" in ev.data["detail"]
        assert "4s" in ev.data["detail"]

    def test_survives_missing_payload(self):
        orch = OrchestratorEvent(task_id="t", event_type=EventKind.TASK_PROGRESS)
        ev = orchestrator_event_to_agent_event(orch)
        assert ev.type == EventType.SUBAGENT
        assert ev.data["detail"] == ""

    def test_non_dict_payload_does_not_crash(self):
        orch = OrchestratorEvent(task_id="t")
        orch.payload = None
        ev = orchestrator_event_to_agent_event(orch)
        assert ev.type == EventType.SUBAGENT

    def test_started_carries_stripped_prompt_and_budget_meta(self):
        orch = OrchestratorEvent(
            task_id="fanout-0-coder",
            event_type=EventKind.TASK_STARTED,
            payload={
                "role": "coder",
                "description": "[Workspace root: /w] Paths are relative...\n\nFix it",
                "prompt": "[Workspace root: /w] Paths are relative...\n\nFix the bug in a.py",
                "max_iterations": 12,
                "timeout_seconds": 120.0,
            },
        )
        ev = orchestrator_event_to_agent_event(orch)
        assert ev.data["prompt"] == "Fix the bug in a.py"
        assert ev.data["max_iterations"] == 12
        assert ev.data["timeout_seconds"] == 120.0
        assert ev.data["detail"] == "Fix it"

    def test_progress_carries_tool_phase_and_preview(self):
        call = orchestrator_event_to_agent_event(OrchestratorEvent(
            task_id="t", event_type=EventKind.TASK_PROGRESS,
            payload={"role": "coder", "phase": "call", "tool": "read_file",
                     "args": "filepath=a.py", "progress": "read_file filepath=a.py"},
        ))
        assert call.data["kind"] == "task_progress"
        assert call.data["detail"] == "read_file filepath=a.py"
        assert call.data["phase"] == "call" and call.data["tool"] == "read_file"
        assert call.data["args"] == "filepath=a.py"

        res = orchestrator_event_to_agent_event(OrchestratorEvent(
            task_id="t", event_type=EventKind.TASK_PROGRESS,
            payload={"role": "coder", "phase": "result", "tool": "read_file",
                     "ok": True, "preview": "hello", "duration_ms": 12},
        ))
        assert res.data["phase"] == "result" and res.data["ok"] is True
        assert res.data["preview"] == "hello" and res.data["duration_ms"] == 12

    def test_completed_carries_files_output_and_iterations(self):
        ev = orchestrator_event_to_agent_event(OrchestratorEvent(
            task_id="t", event_type=EventKind.TASK_COMPLETED,
            payload={"role": "coder", "elapsed": 4.25, "files_changed": ["a.py", "b.py"],
                     "output": "done", "iterations_used": 3},
        ))
        assert ev.data["detail"] == "4.2s · 2 files"
        assert ev.data["files_changed"] == ["a.py", "b.py"]
        assert ev.data["output"] == "done"
        assert ev.data["iterations_used"] == 3


# ═══════════════════════════════════════════════════════════════════
# Mode-aware rendering
# ═══════════════════════════════════════════════════════════════════


class TestRendering:
    @pytest.fixture
    def started(self):
        return subagent(kind="task_started", name="s", role="coder", detail="fix tests")

    @pytest.fixture
    def completed(self):
        return subagent(kind="task_completed", role="coder", detail="1.0s")

    @pytest.fixture
    def restore_mode(self):
        old = get_output_mode()
        yield
        set_output_mode(old)

    def test_minimal_silent(self, started, restore_mode):
        set_output_mode(OutputMode.MINIMAL)
        assert render_subagent_status(started) == ""

    def test_accessible_prefixed(self, started, restore_mode):
        set_output_mode(OutputMode.ACCESSIBLE)
        out = render_subagent_status(started)
        assert "[SUBAGENT]" in out and "Started" in out

    def test_unicode_symbols(self, started, completed, restore_mode):
        set_output_mode(OutputMode.UNICODE)
        assert "🧬" in render_subagent_status(started)
        assert "✓" in render_subagent_status(completed)

    def test_ascii_symbols(self, started, completed, restore_mode):
        set_output_mode(OutputMode.ASCII)
        assert ">" in render_subagent_status(started)
        assert "+" in render_subagent_status(completed)

    def test_unknown_kind_returns_none(self):
        assert render_subagent_status(subagent(kind="mystery")) is None


class TestRichSubagentRendering:
    """Prompt, live tool activity and result preview render readably."""

    @pytest.fixture(autouse=True)
    def restore_mode(self):
        old = get_output_mode()
        yield
        set_output_mode(old)

    @staticmethod
    def _plain(text: str) -> str:
        return strip_ansi(text or "")

    def test_started_wraps_full_prompt_with_budget_meta(self):
        set_output_mode(OutputMode.UNICODE)
        prompt = "Fix the failing test in src/foo.py and explain the root cause clearly"
        ev = subagent(kind="task_started", name="fanout-0-coder", role="coder",
                      detail=prompt[:40], prompt=prompt,
                      max_iterations=12, timeout_seconds=120)
        out = self._plain(render_subagent_status(ev, width=52))
        assert out.startswith("\n  🧬")
        assert "fanout-0-coder" in out and "120s" in out and "max 12 iters" in out
        assert "prompt:" in out
        prompt_lines = [line.replace("  │ ", "").strip() for line in out.splitlines()[2:]]
        joined = " ".join(prompt_lines).replace("prompt: ", "", 1)
        assert "root cause clearly" in joined
        for line in out.splitlines():
            assert display_width(line) <= 52, line

    def test_started_prompt_ascii_and_accessible(self):
        prompt = "Research the caching strategies used by modern HTTP clients"
        ev = subagent(kind="task_started", name="n", role="researcher",
                      detail="Research", prompt=prompt, max_iterations=8,
                      timeout_seconds=90)
        set_output_mode(OutputMode.ASCII)
        ascii_out = self._plain(render_subagent_status(ev, width=48))
        assert ">" in ascii_out and " | prompt:" in ascii_out
        assert "max 8 iters" in ascii_out and "90s" in ascii_out
        for line in ascii_out.splitlines():
            assert display_width(line) <= 48, line

        set_output_mode(OutputMode.ACCESSIBLE)
        acc_out = self._plain(render_subagent_status(ev, width=48))
        assert "[SUBAGENT] Started." in acc_out
        assert "[SUBAGENT] Prompt:" in acc_out
        for line in acc_out.splitlines():
            assert display_width(line) <= 48, line

    def test_progress_call_and_result_lines(self):
        set_output_mode(OutputMode.UNICODE)
        call = subagent(kind="task_progress", name="fanout-0-coder", role="coder",
                        detail="read_file filepath=wisp/colors.py", phase="call",
                        tool="read_file", args="filepath=wisp/colors.py")
        out = self._plain(render_subagent_status(call, width=80))
        assert not out.startswith("\n"), "progress lines stack compactly"
        assert "→" in out and "read_file" in out and "wisp/colors.py" in out
        assert display_width(out) <= 80

        narrow = self._plain(render_subagent_status(call, width=50))
        assert display_width(narrow) <= 50 and "…" in narrow

        ok = subagent(kind="task_progress", name="fanout-0-coder", role="coder",
                      detail="read_file ok", phase="result", tool="read_file",
                      ok=True, preview="hello world", duration_ms=12)
        out = self._plain(render_subagent_status(ok, width=60))
        assert "✓" in out and "12ms" in out and "hello world" in out
        assert display_width(out) <= 60

        fail = subagent(kind="task_progress", role="coder", phase="result",
                        tool="run_bash", ok=False, preview="exit code 1",
                        duration_ms=250)
        out = self._plain(render_subagent_status(fail, width=60))
        assert "✗" in out and "run_bash" in out and "exit code 1" in out

    def test_progress_ascii_accessible_and_clipped(self):
        set_output_mode(OutputMode.ASCII)
        ev = subagent(kind="task_progress", role="coder", name="c",
                      phase="call", tool="read_file",
                      args="filepath=" + "x" * 100)
        out = self._plain(render_subagent_status(ev, width=50))
        assert "->" in out and "..." in out
        assert display_width(out) <= 50

        set_output_mode(OutputMode.ACCESSIBLE)
        ev = subagent(kind="task_progress", role="coder", name="c",
                      phase="result", tool="read_file", ok=True,
                      preview="content", duration_ms=12)
        out = self._plain(render_subagent_status(ev, width=50))
        assert "[SUBAGENT]" in out and "Tool read_file" in out
        assert display_width(out) <= 50

    def test_progress_preview_collapses_newlines_to_one_line(self):
        for mode in (OutputMode.UNICODE, OutputMode.ACCESSIBLE):
            set_output_mode(mode)
            ev = subagent(kind="task_progress", name="fanout-0-coder", role="coder",
                          phase="result", tool="read_file", ok=True,
                          preview="import pytest\nfrom wisp.parser import parse\n",
                          duration_ms=12)
            out = self._plain(render_subagent_status(ev, width=120))
            assert len(out.splitlines()) == 1, out
            assert "import pytest from wisp.parser" in out
            assert display_width(out) <= 120

    def test_completed_shows_files_result_and_iterations(self):
        set_output_mode(OutputMode.UNICODE)
        ev = subagent(kind="task_completed", name="fanout-0-coder", role="coder",
                      detail="4.2s · 2 files",
                      files_changed=["wisp/a.py", "tests/test_a.py"],
                      output="Added the guard and a regression test covering empty input",
                      iterations_used=3)
        out = self._plain(render_subagent_status(ev, width=60))
        assert "✓" in out and "3 iters" in out
        assert "files:" in out and "wisp/a.py" in out and "tests/test_a.py" in out
        assert "result:" in out and "empty input" in out
        for line in out.splitlines():
            assert display_width(line) <= 60, line

        set_output_mode(OutputMode.ACCESSIBLE)
        acc_out = self._plain(render_subagent_status(ev, width=60))
        assert "[SUBAGENT] Done." in acc_out and "[SUBAGENT] Files:" in acc_out
        assert "[SUBAGENT] Result:" in acc_out

    def test_enriched_events_still_silent_in_minimal(self):
        set_output_mode(OutputMode.MINIMAL)
        ev = subagent(kind="task_started", role="coder", detail="x",
                      prompt="the full prompt", max_iterations=4)
        assert render_subagent_status(ev) == ""
        prog = subagent(kind="task_progress", role="coder", phase="call",
                        tool="read_file", args="filepath=a.py")
        assert render_subagent_status(prog) == ""

    def test_legacy_detail_only_lines_unchanged(self):
        set_output_mode(OutputMode.UNICODE)
        assert self._plain(render_subagent_status(
            subagent(kind="task_started", role="coder", detail="fix tests"))) \
            == "\n  🧬 [coder] fix tests"
        assert self._plain(render_subagent_status(
            subagent(kind="task_completed", role="coder", detail="1.0s"))) \
            == "\n  ✓ [coder] 1.0s"
        assert self._plain(render_subagent_status(
            subagent(kind="task_progress", role="coder", detail="step 1"))) \
            == "\n  · [coder] step 1"

    def test_failed_long_error_wraps_to_width(self):
        set_output_mode(OutputMode.UNICODE)
        ev = subagent(kind="task_failed", role="coder", detail="x" * 90)
        out = self._plain(render_subagent_status(ev, width=50))
        assert "✗" in out
        for line in out.splitlines():
            assert display_width(line) <= 50, line


# ═══════════════════════════════════════════════════════════════════
# Executor streams subagent events during spawn
# ═══════════════════════════════════════════════════════════════════


class _StubOrchestrator:
    """Replays scripted progress events, then returns a canned result."""

    def __init__(self, events=None, delay: float = 0.0, result: dict | None = None):
        self._events = events or []
        self._delay = delay
        self._result = result

    async def _run_with_retry(self, contract):
        for ev in self._events:
            if contract.progress_callback is not None:
                await asyncio.sleep(self._delay)
                contract.progress_callback(ev)
        r = dict(self._result or {})
        return SimpleNamespace(**r)


def _fake_result() -> dict:
    return {
        "task_id": "spawn-coder",
        "success": True,
        "output": "did the thing",
        "tool_calls": [],
        "files_changed": ["x.py"],
        "elapsed_seconds": 1.5,
        "tokens_used": 10,
        "timed_out": False,
        "iterations_used": 2,
        "error": None,
    }


class TestExecutorStreaming:
    @staticmethod
    async def _collect(executor, name, args):
        events = []
        async for ev in executor.execute(name, args, "/tmp"):
            etype = getattr(ev, "type", None)
            if etype is None and isinstance(ev, dict):
                etype = ev.get("type", "")
            elif not isinstance(etype, str):
                etype = str(getattr(etype, "value", etype))
            events.append((str(etype), ev))
        return events

    @pytest.mark.asyncio
    async def test_spawn_stream_yields_lifecycle_then_result(self):
        orch = _StubOrchestrator(
            events=[
                OrchestratorEvent("spawn-coder", EventKind.TASK_STARTED, {"role": "coder"}),
                OrchestratorEvent("spawn-coder", EventKind.TASK_COMPLETED,
                                  {"elapsed": 1.5, "files_changed": ["x.py"]}),
            ],
            result=_fake_result(),
        )
        executor = ToolExecutor(config=WispConfig().replace(permission_mode="full"), subagent_orchestrator=orch)

        stream = await self._collect(executor, "spawn", {"task": "do it"})
        kinds = [etype for etype, _ in stream]

        assert sum(1 for k in kinds if k == EventType.SUBAGENT.value) == 2
        assert EventType.TOOL_RESULT.value in kinds
        first_sub = kinds.index(EventType.SUBAGENT.value)
        tool_res = kinds.index(EventType.TOOL_RESULT.value)
        assert first_sub < tool_res, "lifecycle events must precede the final result"

    @pytest.mark.asyncio
    async def test_result_payload_survives_streaming(self):
        orch = _StubOrchestrator(result=_fake_result())
        executor = ToolExecutor(config=WispConfig().replace(permission_mode="full"), subagent_orchestrator=orch)

        stream = await self._collect(executor, "spawn", {"task": "x"})
        tool_results = [ev for etype, ev in stream if etype == EventType.TOOL_RESULT.value]
        assert len(tool_results) == 1
        data = getattr(tool_results[0], "data", {})
        payload = data.get("result") or data
        text = json.dumps(payload) if not isinstance(payload, str) else payload
        assert "did the thing" in text

    @pytest.mark.asyncio
    async def test_fanout_wires_callbacks_to_all_contracts(self):
        captured: list[list] = []

        class _ParallelOrch:
            async def run_parallel(self, contracts, max_concurrent=4):
                captured.append([c.progress_callback for c in contracts])
                return [SimpleNamespace(**_fake_result()) for _ in contracts]

        executor = ToolExecutor(config=WispConfig().replace(permission_mode="full"), subagent_orchestrator=_ParallelOrch())
        args = {"tasks": [{"task": "a", "role": "coder"}, {"task": "b", "role": "tester"}],
                "mode": "blocking"}
        stream = await self._collect(executor, "fanout", args)

        assert captured and all(cb is not None for cb in captured[0]), (
            "every fanout contract must carry a progress callback"
        )
        assert any(etype == EventType.TOOL_RESULT.value for etype, _ in stream)


# ═══════════════════════════════════════════════════════════════════
# /spawn command wiring
# ═══════════════════════════════════════════════════════════════════


class TestSpawnCommandWiring:
    def test_prefers_runtime_orchestrator(self):
        import wisp.commands as commands_module

        wired = MagicMock()
        agent = MagicMock()
        agent.runtime.orchestrator = wired

        assert commands_module._get_orchestrator(agent) is wired

    @pytest.mark.asyncio
    async def test_falls_back_to_fresh_orchestrator(self, tmp_path):
        from wisp.commands import _get_orchestrator
        from wisp.multi_agent.subagent_orchestrator import SubagentOrchestrator

        agent = MagicMock(spec=["config"])
        agent.config.workspace = str(tmp_path)
        agent.config.subagent_pool_size = 4

        orch = _get_orchestrator(agent)
        assert isinstance(orch, SubagentOrchestrator)

    def test_spawn_prints_rendered_progress(self, monkeypatch, capsys, tmp_path):
        from wisp.commands import cmd_spawn
        from wisp.multi_agent.task import SubagentContract

        received: list[SubagentContract] = []

        class _CmdOrch:
            async def run(self, contract):
                received.append(contract)
                if contract.progress_callback is not None:
                    contract.progress_callback(
                        OrchestratorEvent("spawn", EventKind.TASK_STARTED, {
                            "role": "generalist",
                            "description": "write a haiku about queues",
                            "prompt": "write a haiku about queues",
                            "max_iterations": 15,
                            "timeout_seconds": 120,
                        })
                    )
                return SimpleNamespace(
                    success=True, timed_out=False, elapsed_seconds=0.4,
                    iterations_used=1, output="all done",
                )

        agent = MagicMock(spec=["runtime", "messages", "session", "config"])
        agent.runtime.orchestrator = _CmdOrch()

        cmd_spawn(agent, "write a haiku about queues")

        out = capsys.readouterr().out
        assert received and received[0].progress_callback is not None, (
            "/spawn must wire a progress callback onto the contract"
        )
        assert "🧬" in out or "[SUBAGENT]" in out or "Started" in out, out
        assert "prompt:" in out and "write a haiku about queues" in out, out
        assert "all done" in out
