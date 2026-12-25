"""A subagent started from the CLI can ask the person at the keyboard, instead of being refused for having no approver.

Before: a child's authority was its contract's `auto_approve` and nothing else. In `auto_edit` mode `edit_file`, `write_file` and `run_tests` need a yes, a child
had nobody to ask, so every one of them answered `NO_APPROVER` and graph workers, `/spawn` and `/swarm` children could only read. Observed with the real model:
"all attempts to fix it (via edit_file, write_file ...) were denied".

Now the CLI hands the orchestrator the transport's approver. These tests drive the production wiring (CompositionRoot -> orchestrator -> runner -> runtime -> core ->
ToolExecutor -> real `edit_file`), with only the model scripted.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from wisp.composition import CompositionRoot
from wisp.config import WispConfig
from wisp.multi_agent.task import SubagentContract
from wisp.providers.mock import MockProvider

BUG = "def total(xs):\n    return sum(xs) - 1\n"
FIXED = "def total(xs):\n    return sum(xs)\n"
EDIT = {"function": {"name": "edit_file", "arguments": {"path": "totals.py", "old_text": "sum(xs) - 1", "new_text": "sum(xs)"}}}


def _root(tmp_path, monkeypatch, rounds: int = 1):
    """A real CompositionRoot whose model is scripted: `rounds` edit calls, then a final answer."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "totals.py").write_text(BUG)
    provider = MockProvider(responses=[""] * rounds + ["done"], tool_calls=[[EDIT]] * rounds)
    import wisp.provider_catalog as pc
    monkeypatch.setattr(pc, "resolve_selection", lambda cfg: SimpleNamespace(status="ok", suggested=None, provider="mock", detail="", model="mock-model",
                                                                               alternatives=[]))
    from wisp.providers.factory import ProviderFactory
    monkeypatch.setattr(ProviderFactory, "from_config", lambda self, cfg: provider)
    config = WispConfig().replace(workspace=str(ws), provider="mock", model="mock-model", permission_mode="auto_edit", auto_approve=False)
    root = CompositionRoot(config)
    return root, ws


def _child(name: str = "fix") -> SubagentContract:
    return SubagentContract(name=name, task="fix totals.py", tools=["read_file", "edit_file"], max_iterations=6, timeout_seconds=60)


def _run(root, contract):
    return asyncio.run(root.subagent_orchestrator.run(contract))


def test_without_an_approver_the_child_is_refused_and_the_file_is_untouched(tmp_path, monkeypatch):
    root, ws = _root(tmp_path, monkeypatch)
    _run(root, _child())
    assert (ws / "totals.py").read_text() == BUG


def test_with_the_cli_approver_a_yes_lets_the_child_edit(tmp_path, monkeypatch):
    root, ws = _root(tmp_path, monkeypatch)
    asked: list[dict] = []

    async def approve(event):
        asked.append(event)
        return True

    root.subagent_orchestrator.set_approval_handler(approve)
    _run(root, _child())
    assert (ws / "totals.py").read_text() == FIXED
    assert [e.get("name") for e in asked] == ["edit_file"]
    assert asked[0].get("subagent") == "fix"  # the person sees which child is asking


def test_a_no_leaves_the_file_untouched(tmp_path, monkeypatch):
    root, ws = _root(tmp_path, monkeypatch)

    async def approve(event):
        return False

    root.subagent_orchestrator.set_approval_handler(approve)
    _run(root, _child())
    assert (ws / "totals.py").read_text() == BUG


def test_an_approver_that_raises_is_a_no_and_does_not_end_the_run(tmp_path, monkeypatch):
    root, ws = _root(tmp_path, monkeypatch)

    async def approve(event):
        raise RuntimeError("terminal went away")

    root.subagent_orchestrator.set_approval_handler(approve)
    result = _run(root, _child())
    assert (ws / "totals.py").read_text() == BUG
    assert result is not None


def test_a_synchronous_approver_works_too(tmp_path, monkeypatch):
    root, ws = _root(tmp_path, monkeypatch)
    root.subagent_orchestrator.set_approval_handler(lambda event: True)
    _run(root, _child())
    assert (ws / "totals.py").read_text() == FIXED


def test_removing_the_approver_restores_the_refusal(tmp_path, monkeypatch):
    root, ws = _root(tmp_path, monkeypatch)
    root.subagent_orchestrator.set_approval_handler(lambda event: True)
    root.subagent_orchestrator.set_approval_handler(None)
    _run(root, _child())
    assert (ws / "totals.py").read_text() == BUG


def test_a_background_child_never_prompts_the_person(tmp_path, monkeypatch):
    """A background agent runs while the REPL sits at its own prompt: asking then would fight the input line for the keyboard. It stays refused."""
    root, ws = _root(tmp_path, monkeypatch)
    asked: list[dict] = []

    async def approve(event):
        asked.append(event)
        return True

    root.subagent_orchestrator.set_approval_handler(approve)
    contract = _child()
    contract.background = True
    _run(root, contract)
    assert asked == [] and (ws / "totals.py").read_text() == BUG


def test_the_background_manager_runs_its_children_without_the_prompt(tmp_path, monkeypatch):
    """Through the real manager (`spawn_background` and `/agents`), not by setting the flag by hand."""
    root, ws = _root(tmp_path, monkeypatch)
    asked: list[dict] = []

    async def approve(event):
        asked.append(event)
        return True

    root.subagent_orchestrator.set_approval_handler(approve)

    async def go():
        launched = await root.background_agents.launch(_child("bg"), label="bg")
        return await root.background_agents.result(launched["agent_id"], wait_seconds=30)

    asyncio.run(go())
    assert asked == [] and (ws / "totals.py").read_text() == BUG


def test_a_child_cannot_ask_without_limit(tmp_path, monkeypatch):
    """Everything that loops has a bound: after the cap every further request is a no, without bothering the person."""
    from wisp.multi_agent.approval_relay import ApprovalBroker, MAX_REQUESTS_PER_CHILD
    calls: list[int] = []

    async def host(event):
        calls.append(1)
        return True

    relay = ApprovalBroker(host).for_child("loud")
    results = asyncio.run(_ask_many(relay, MAX_REQUESTS_PER_CHILD + 5))
    assert results[:MAX_REQUESTS_PER_CHILD] == [True] * MAX_REQUESTS_PER_CHILD
    assert results[MAX_REQUESTS_PER_CHILD:] == [False] * 5
    assert len(calls) == MAX_REQUESTS_PER_CHILD


async def _ask_many(relay, n):
    return [await relay({"name": "edit_file", "arguments": {"path": f"f{i}.py"}}) for i in range(n)]


def test_a_host_handler_that_raises_is_a_no_at_the_relay_itself():
    """The approval gate also catches a failing handler, so only a call at the relay shows that the relay fails closed on its own."""
    from wisp.multi_agent.approval_relay import ApprovalBroker

    async def host(event):
        raise RuntimeError("terminal went away")

    assert asyncio.run(ApprovalBroker(host).for_child("x")({"name": "edit_file", "arguments": {}})) is False


def test_an_answer_that_is_not_a_plain_yes_is_a_no():
    from wisp.multi_agent.approval_relay import ApprovalBroker

    async def host(event):
        return "yes"  # truthy, but not the boolean the gate defines

    assert asyncio.run(ApprovalBroker(host).for_child("x")({"name": "edit_file", "arguments": {}})) is False


def test_two_children_never_prompt_at_the_same_time():
    """The terminal has one prompt: concurrent children are asked one after the other."""
    from wisp.multi_agent.approval_relay import ApprovalBroker
    active = {"now": 0, "max": 0}

    async def host(event):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.02)
        active["now"] -= 1
        return True

    broker = ApprovalBroker(host)

    async def go():
        a, b, c = broker.for_child("a"), broker.for_child("b"), broker.for_child("c")
        return await asyncio.gather(*(r({"name": "edit_file", "arguments": {}}) for r in (a, b, c)))

    assert asyncio.run(go()) == [True, True, True]
    assert active["max"] == 1


def test_the_prompt_is_not_shared_across_event_loops():
    """The graph runs on its own event loop, the REPL on another: a lock made in one must not break the other."""
    from wisp.multi_agent.approval_relay import ApprovalBroker

    async def host(event):
        return True

    broker = ApprovalBroker(host)
    for _ in range(2):
        assert asyncio.run(broker.for_child("x")({"name": "edit_file", "arguments": {}})) is True


def test_a_cancel_from_the_person_is_passed_on_as_a_verdict_not_swallowed():
    """`ApprovalCancelled` is how the person says "stop": the executor records it as a denial, so the relay must not turn it into a plain exception."""
    from wisp.exceptions import ApprovalCancelled
    from wisp.multi_agent.approval_relay import ApprovalBroker

    async def host(event):
        raise ApprovalCancelled()

    with pytest.raises(ApprovalCancelled):
        asyncio.run(ApprovalBroker(host).for_child("x")({"name": "edit_file", "arguments": {}}))


def test_the_cli_transport_stops_the_spinner_its_approval_started_for_a_subagent():
    """Unit seam of the pty test `test_nothing_keeps_drawing_after_a_child_was_approved`."""
    from wisp.transport.cli import CLITransport

    class Spinner:
        stopped = 0

        def stop(self):
            Spinner.stopped += 1

    transport = CLITransport.__new__(CLITransport)
    transport._spinner = Spinner()

    async def approved(tool_call):
        return True

    transport.approve = approved  # type: ignore[method-assign]
    assert asyncio.run(transport.approve_for_subagent({"name": "edit_file"})) is True
    assert Spinner.stopped == 1

    async def cancelled(tool_call):
        from wisp.exceptions import ApprovalCancelled
        raise ApprovalCancelled("edit_file")

    transport.approve = cancelled  # type: ignore[method-assign]
    with pytest.raises(Exception):
        asyncio.run(transport.approve_for_subagent({"name": "edit_file"}))
    assert Spinner.stopped == 2  # also when the person cancels


class TestAnAutoAnsweredSessionDoesNotConsumeTheRelay:
    """A session policy that already answers (auto, block, tool allowed/denied) never reaches the person.

    Live failure: a child in an `a`-approve-all session asked 25 times, each
    auto-answer printed `↳ subagent 'x' is asking` with no prompt, then the
    relay refused every later call as "User denied" — a silent hang.
    """

    @staticmethod
    def _transport(policy="prompt", allowed=(), denied=(), force=False, autonomous=False):
        from types import SimpleNamespace

        from wisp.approval_state import ApprovalSessionState, SessionPolicy
        from wisp.transport.cli import CLITransport

        t = CLITransport.__new__(CLITransport)
        t.config = SimpleNamespace(autonomous=autonomous)
        t._approval_state = ApprovalSessionState(
            session_policy=SessionPolicy(policy),
            allowed_tools=set(allowed),
            denied_tools=set(denied),
        )
        t._force_approval_mode = force
        return t

    def test_verdicts_match_approve_without_prompting(self):
        call = {"name": "edit_file", "arguments": {}}
        assert self._transport(autonomous=True).auto_approval_verdict(call) is True
        assert self._transport(policy="auto", force=True).auto_approval_verdict(call) is True
        assert self._transport(policy="prompt", force=True).auto_approval_verdict(call) is False
        assert self._transport(policy="block").auto_approval_verdict(call) is False
        assert self._transport(allowed={"edit_file"}).auto_approval_verdict(call) is True
        assert self._transport(denied={"edit_file"}).auto_approval_verdict(call) is False
        assert self._transport().auto_approval_verdict(call) is None

    def test_auto_verdict_skips_host_announce_and_cap(self, capsys):
        from wisp.multi_agent.approval_relay import ApprovalBroker, MAX_REQUESTS_PER_CHILD

        asked: list = []

        async def host(event):
            asked.append(event)
            return True

        broker = ApprovalBroker(host, auto_verdict=lambda event: True)
        child = broker.for_child("kid")

        async def go():
            return [await child({"name": "write_file", "arguments": {"path": f"f{i}"}})
                    for i in range(MAX_REQUESTS_PER_CHILD + 5)]

        assert asyncio.run(go()) == [True] * (MAX_REQUESTS_PER_CHILD + 5)
        assert asked == []
        assert capsys.readouterr().err == ""

    def test_auto_deny_also_skips_host_and_announce(self, capsys):
        from wisp.multi_agent.approval_relay import ApprovalBroker

        async def host(event):
            raise AssertionError("host must not be asked when session policy denies")

        broker = ApprovalBroker(host, announce=True, auto_verdict=lambda event: False)
        assert asyncio.run(broker.for_child("kid")({"name": "edit_file", "arguments": {}})) is False
        assert capsys.readouterr().err == ""

    def test_an_auto_session_child_writes_more_than_the_prompt_cap(self, tmp_path, monkeypatch, capsys):
        """Through the real CLI wiring: an `a`-approve-all session lets a child make 27 distinct gated calls, silently."""
        from wisp.composition import CompositionRoot
        from wisp.config import WispConfig
        from wisp.multi_agent.approval_relay import MAX_REQUESTS_PER_CHILD
        from wisp.multi_agent.task import SubagentContract
        from wisp.providers.factory import ProviderFactory
        from wisp.providers.mock import MockProvider
        from wisp.transport.cli import CLITransport
        import wisp.provider_catalog as pc

        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        ws = tmp_path / "ws"
        ws.mkdir()
        monkeypatch.setattr(pc, "resolve_selection", lambda cfg: SimpleNamespace(
            status="ok", suggested=None, provider="mock", detail="", model="mock-model", alternatives=[]))
        calls = [{"function": {"name": "write_file",
                               "arguments": {"path": f"out{i}.py", "content": "x = 1\n"}}}
                 for i in range(MAX_REQUESTS_PER_CHILD + 2)]
        provider = MockProvider(responses=[""] * len(calls) + ["done"], tool_calls=[[c] for c in calls])
        monkeypatch.setattr(ProviderFactory, "from_config", lambda self, cfg: provider)
        config = WispConfig().replace(workspace=str(ws), provider="mock", model="mock-model",
                                      permission_mode="auto_edit", auto_approve=False)
        root = CompositionRoot(config)
        transport = CLITransport(root.runtime, config)
        transport._approval_state.set_auto()
        root.subagent_orchestrator.set_approval_handler(
            transport.approve_for_subagent, transport.auto_approval_verdict)
        contract = SubagentContract(name="writer", task="write 27 files", tools=["write_file"],
                                    max_iterations=40, timeout_seconds=60)
        result = asyncio.run(root.subagent_orchestrator.run(contract))
        assert result.success, result.error
        assert all((ws / f"out{i}.py").exists() for i in range(len(calls))), \
            "relay cap silently denied an auto-answered call"
        assert "is asking" not in capsys.readouterr().err
