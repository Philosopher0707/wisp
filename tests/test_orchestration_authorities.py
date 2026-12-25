"""One retry engine and one result-reuse authority for subagent orchestration.

The retry engine is the only place an attempt contract is built, `retry_count`
is stamped, the shared budget is consumed and backoff is slept. Both
`run_parallel` and `_run_with_retry` hand it their site policy; `sleep` is
injected through the constructor (the `GraphExecutor` pattern), so tests can
observe the exact backoff sequence without waiting for it.

The reuse authority owns both halves of result reuse: the contract cache
(`ResultCache`, TTL) and the session duplicate ledger, which is recorded
through `IdempotencyGuard` + `key_for` — in a process-local in-memory store
capped at 1000.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

from wisp.config import WispConfig
from wisp.infra.store import UnifiedStore
from wisp.multi_agent.subagent_orchestrator import SubagentOrchestrator
from wisp.multi_agent.task import SubagentContract, SubagentResult
from wisp.runtime.idempotency import (
    IdempotencyError,
    IdempotencyGuard,
    InMemoryStore,
    OnDuplicate,
    OutagePolicy,
    RecordState,
    key_for,
)


async def _no_sleep(_seconds: float) -> None:
    return None


def _orch(tmp_path, **kw):
    kw.setdefault("sleep", _no_sleep)
    return SubagentOrchestrator(config=WispConfig(), workspace=tmp_path, **kw)


def _contract(name="c", task="t", **kw):
    kw.setdefault("role", "coder")
    kw.setdefault("timeout_seconds", 60)
    return SubagentContract(name=name, task=task, **kw)


def _ok(name="c", output="ok"):
    return SubagentResult(task_id=name, success=True, output=output, elapsed_seconds=0.1)


def _fail(name="c", error="429 rate limit"):
    return SubagentResult(task_id=name, success=False, error=error, elapsed_seconds=0.1)


# ── Retry authority ─────────────────────────────────────────────────────


class TestRetryAuthority:
    @pytest.mark.asyncio
    async def test_both_paths_use_the_one_engine(self):
        """Neither site may carry its own attempt/sleep loop."""
        src = inspect.getsource(SubagentOrchestrator)
        assert "asyncio.sleep(" not in src
        for site in ("run_parallel", "_run_with_retry"):
            body = inspect.getsource(getattr(SubagentOrchestrator, site))
            assert "_run_attempts(" in body, f"{site} does not use the retry engine"
            assert "sleep(" not in body, f"{site} sleeps outside the engine"

    @pytest.mark.asyncio
    async def test_fanout_backoff_and_events(self, tmp_path):
        o = _orch(tmp_path)
        sleeps: list[float] = []
        events = []

        async def no_sleep(seconds):
            sleeps.append(seconds)

        o._sleep = no_sleep
        c = _contract(name="fan", task="retry me", max_retries=3)
        c.progress_callback = events.append
        seen_counts = []

        async def always_429(attempt):
            seen_counts.append(attempt.retry_count)
            return _fail(attempt.name)

        o.run = always_429  # type: ignore[method-assign]
        r = await o.run_parallel([c], max_concurrent=1, adaptive=False, shared_context=False)

        assert seen_counts == [0, 1, 2, 3]
        assert sleeps == [2, 4, 6]
        assert r[0].retry_count == 3
        assert [(e.payload["retry"], e.payload["backoff_seconds"]) for e in events] == [
            (1, 2.0), (2, 4.0), (3, 6.0)]
        assert all(e.payload["role"] == "coder" for e in events)

    @pytest.mark.asyncio
    async def test_single_retry_backoff_and_events(self, tmp_path):
        o = _orch(tmp_path)
        sleeps: list[float] = []
        events = []
        seen_counts = []

        async def no_sleep(seconds):
            sleeps.append(seconds)

        o._sleep = no_sleep
        c = _contract(task="fail me", max_retries=2, tools=["read_file"])
        c.progress_callback = events.append

        async def always_boom(attempt):
            seen_counts.append(attempt.retry_count)
            return _fail(attempt.name, "boom")

        o.run = always_boom  # type: ignore[method-assign]
        r = await o._run_with_retry(c)

        assert seen_counts == [0, 1, 2]
        assert sleeps == [1, 2]
        assert r.output == "[FAILED after 3 attempts: boom]"
        assert [(e.payload["retry"], e.payload["backoff_seconds"]) for e in events] == [
            (1, 1.0), (2, 2.0)]

    @pytest.mark.asyncio
    async def test_crash_path_retries_without_an_event(self, tmp_path):
        o = _orch(tmp_path)
        sleeps: list[float] = []
        events = []
        calls = {"n": 0}

        async def no_sleep(seconds):
            sleeps.append(seconds)

        o._sleep = no_sleep
        c = _contract(task="crash", max_retries=2, tools=["read_file"])
        c.progress_callback = events.append

        async def kaboom(_contract):
            calls["n"] += 1
            raise RuntimeError("kaboom")

        o.run = kaboom  # type: ignore[method-assign]
        r = await o._run_with_retry(c)
        assert calls["n"] == 3
        assert sleeps == [1, 2]
        assert events == []
        assert r.output == "[CRASHED after 3 attempts: kaboom]"
        assert r.error == "kaboom"

    @pytest.mark.asyncio
    async def test_zero_budget_crash_returns_immediately(self, tmp_path):
        o = _orch(tmp_path)
        sleeps: list[float] = []

        async def no_sleep(seconds):
            sleeps.append(seconds)

        o._sleep = no_sleep

        async def kaboom(_contract):
            raise RuntimeError("boom")

        o.run = kaboom  # type: ignore[method-assign]
        r = await o._run_with_retry(_contract(task="crash", max_retries=0))
        assert sleeps == []
        assert r.output == "[CRASHED after 1 attempts: boom]"

    @pytest.mark.asyncio
    async def test_timeout_is_terminal_without_sleep(self, tmp_path):
        o = _orch(tmp_path)
        sleeps: list[float] = []

        async def no_sleep(seconds):
            sleeps.append(seconds)

        o._sleep = no_sleep
        calls = {"n": 0}

        async def timed_out(attempt):
            calls["n"] += 1
            return SubagentResult(task_id=attempt.name, success=False, timed_out=True,
                                  error="Timeout after 60s", elapsed_seconds=60)

        o.run = timed_out  # type: ignore[method-assign]
        r = await o._run_with_retry(_contract(task="slow", max_retries=2))
        assert calls["n"] == 1
        assert sleeps == []
        assert r.timed_out is True


# ── Result reuse authority ─────────────────────────────────────────────


class TestResultReuseAuthority:
    def _runner(self, results):
        """A fake `_runner.run` popping from `results` (callables raise/pop)."""
        calls = []

        async def fake(contract, **kw):
            calls.append(contract.task)
            nxt = results.pop(0)
            return nxt(contract) if callable(nxt) else nxt

        return fake, calls

    @pytest.mark.asyncio
    async def test_duplicate_ledger_replays_outside_the_contract_cache(self, tmp_path):
        o = _orch(tmp_path)
        first = _contract(name="a", task="Do  The Thing", cache=True)
        second = _contract(name="b", task="do the thing", cache=True)
        fake, calls = self._runner([lambda c: _ok(c.name, "ANSWER")])
        o._runner.run = fake  # type: ignore[method-assign]

        r1 = await o.run(first)
        r2 = await o.run(second)

        assert calls == ["Do  The Thing"]
        assert r1.success and r2.success
        assert "ALREADY DONE" in r2.output and "ANSWER" in r2.output
        assert r2.agent_id == r1.agent_id
        assert o.get_cache_stats()["size"] == 1

    @pytest.mark.asyncio
    async def test_contract_cache_still_hits_before_the_ledger(self, tmp_path):
        o = _orch(tmp_path)
        c = _contract(name="same", task="cache me")
        fake, calls = self._runner([lambda c: _ok(c.name, "CACHED")])
        o._runner.run = fake  # type: ignore[method-assign]

        r1 = await o.run(c)
        r2 = await o.run(c)
        assert calls == ["cache me"]
        assert r2 is r1
        assert "ALREADY DONE" not in r2.output
        assert o.get_cache_stats()["hits"] >= 1

    @pytest.mark.asyncio
    async def test_failed_runs_are_not_recorded(self, tmp_path):
        o = _orch(tmp_path)
        fake, calls = self._runner([
            lambda c: _fail(c.name, "boom"),
            lambda c: _ok(c.name, "SECOND"),
        ])
        o._runner.run = fake  # type: ignore[method-assign]

        r1 = await o.run(_contract(name="a", task="fail then run", cache=True))
        assert not r1.success and o.get_cache_stats()["size"] == 0
        r2 = await o.run(_contract(name="b", task="fail then run", cache=True))

        assert r2.success and r2.output == "SECOND"
        assert calls == ["fail then run", "fail then run"]
        assert o.get_cache_stats()["size"] == 1

    @pytest.mark.asyncio
    async def test_session_role_task_cache_off_and_independent_bypass(self, tmp_path):
        from wisp.tools.context import root_session_id

        o = _orch(tmp_path)
        fake, calls = self._runner([
            lambda c: _ok(c.name, "1"),
            lambda c: _ok(c.name, "2"),
            lambda c: _ok(c.name, "3"),
            lambda c: _ok(c.name, "4"),
            lambda c: _ok(c.name, "5"),
            lambda c: _ok(c.name, "6"),
        ])
        o._runner.run = fake  # type: ignore[method-assign]

        tok = root_session_id.set("s1")
        try:
            await o.run(_contract(name="a", task="same", role="coder", cache=True))
            await o.run(_contract(name="b", task="same", role="coder", cache=True))       # replay
            await o.run(_contract(name="c", task="same", role="researcher", cache=True))  # role
            await o.run(_contract(name="d", task="same", role="coder", cache=False))      # opt out
            await o.run(_contract(name="e", task="same", role="coder", cache=True,
                                  metadata={"_independent": True}))                       # independent
        finally:
            root_session_id.reset(tok)
        tok = root_session_id.set("s2")
        try:
            await o.run(_contract(name="f", task="same", role="coder", cache=True))       # session
        finally:
            root_session_id.reset(tok)

        assert len(calls) == 5  # the second call was the only replay

    @pytest.mark.asyncio
    async def test_clear_cache_leaves_the_duplicate_ledger(self, tmp_path):
        o = _orch(tmp_path)
        fake, calls = self._runner([lambda c: _ok(c.name, "ONCE")])
        o._runner.run = fake  # type: ignore[method-assign]

        await o.run(_contract(name="a", task="dup", cache=True))
        o.clear_cache()
        r = await o.run(_contract(name="b", task="dup", cache=True))
        assert len(calls) == 1
        assert "ALREADY DONE" in r.output
        assert o.get_cache_stats()["size"] == 0

    @pytest.mark.asyncio
    async def test_shared_store_does_not_carry_the_ledger_across_orchestrators(self, tmp_path):
        from wisp.tools.context import root_session_id

        store = UnifiedStore(tmp_path / "wisp.db")
        o1 = _orch(tmp_path, store=store)
        fake1, calls1 = self._runner([lambda c: _ok(c.name, "ONE")])
        o1._runner.run = fake1  # type: ignore[method-assign]

        tok = root_session_id.set("s-shared")
        try:
            r1 = await o1.run(_contract(name="a", task="shared store dup", cache=True))
            o2 = _orch(tmp_path, store=store)
            fake2, calls2 = self._runner([lambda c: _ok(c.name, "TWO")])
            o2._runner.run = fake2  # type: ignore[method-assign]
            r2 = await o2.run(_contract(name="b", task="shared store dup", cache=True))
        finally:
            root_session_id.reset(tok)

        assert calls1 == ["shared store dup"] and calls2 == ["shared store dup"]
        assert r1.output == "ONE" and r2.output == "TWO"
        assert "ALREADY DONE" not in r2.output

    @pytest.mark.asyncio
    async def test_independent_samples_do_not_enter_the_ledger(self, tmp_path):
        o = _orch(tmp_path)
        fake, calls = self._runner([
            lambda c: _ok(c.name, "FIRST"),
            lambda c: _ok(c.name, "VOTE"),
        ])
        o._runner.run = fake  # type: ignore[method-assign]

        r1 = await o.run(_contract(name="a", task="vote task", cache=True))
        rv = await o.run(_contract(name="b", task="vote task", cache=True,
                                   metadata={"_independent": True}))
        r3 = await o.run(_contract(name="c", task="vote task", cache=True))

        assert len(calls) == 2
        assert r1.output == "FIRST" and rv.output == "VOTE"
        assert "ALREADY DONE" in r3.output and "FIRST" in r3.output

        o2 = _orch(tmp_path)
        fake2, calls2 = self._runner([
            lambda c: _ok(c.name, "SAMPLE"),
            lambda c: _ok(c.name, "CANONICAL"),
        ])
        o2._runner.run = fake2  # type: ignore[method-assign]
        sample = await o2.run(_contract(name="v", task="vote only", cache=True,
                                        metadata={"_independent": True}))
        canonical = await o2.run(_contract(name="n", task="vote only", cache=True))
        assert len(calls2) == 2
        assert sample.output == "SAMPLE" and canonical.output == "CANONICAL"
        assert "ALREADY DONE" not in canonical.output

    @pytest.mark.asyncio
    async def test_broken_ledger_fails_open(self, tmp_path):
        class _BrokenGuard:
            def find(self, fingerprint):
                raise RuntimeError("store down")

            def run(self, key, fingerprint, effect):
                raise RuntimeError("store down")

        o = _orch(tmp_path)
        o._reuse._memory_guard = _BrokenGuard()  # type: ignore[assignment]
        fake, calls = self._runner([lambda c: _ok(c.name, "OK")])
        o._runner.run = fake  # type: ignore[method-assign]

        r = await o.run(_contract(name="a", task="broken ledger", cache=True))
        assert r.success and r.output == "OK" and calls == ["broken ledger"]

    @pytest.mark.asyncio
    async def test_concurrent_duplicates_both_run(self, tmp_path):
        o = _orch(tmp_path)
        both_started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def slow(contract, **kw):
            calls.append(contract.name)
            if len(calls) == 2:
                both_started.set()
            await release.wait()
            return _ok(contract.name, f"RAN {contract.name}")

        o._runner.run = slow  # type: ignore[method-assign]
        tasks = [asyncio.create_task(o.run(_contract(name=n, task="concurrent", cache=True)))
                 for n in ("a", "b")]
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        release.set()
        r1, r2 = await asyncio.gather(*tasks)
        assert sorted(calls) == ["a", "b"]
        assert r1.success and r2.success
        assert "ALREADY DONE" not in r1.output and "ALREADY DONE" not in r2.output


# ── Idempotency guard opt-ins used by the authority ─────────────────────


class TestGuardOptIns:
    def test_duplicate_run_policy_executes_and_finishes_a_crashed_record(self):
        store = InMemoryStore()
        store.begin("k", "fp")  # a previous holder crashed mid-effect
        guard = IdempotencyGuard(store, on_outage=OutagePolicy.FAIL_CLOSED,
                                 on_duplicate=OnDuplicate.RUN)
        calls = []
        out = guard.run("k", "fp", lambda key: calls.append(key) or "done")
        assert calls == ["k"]
        assert out.record.state is RecordState.COMPLETED
        assert out.record.result == "done"
        again = guard.run("k", "fp", lambda key: calls.append(key) or "second")
        assert calls == ["k"]
        assert again.record.state is RecordState.COMPLETED
        assert again.record.result == "done"

    def test_default_duplicate_policy_is_still_conflict(self):
        store = InMemoryStore()
        store.begin("k", "fp")
        guard = IdempotencyGuard(store, on_outage=OutagePolicy.FAIL_CLOSED)
        calls = []
        out = guard.run("k", "fp", lambda key: calls.append(key) or "done")
        assert calls == []
        assert out.outcome.value == "conflict"

    def test_invalid_duplicate_policy_is_refused(self):
        with pytest.raises(IdempotencyError):
            IdempotencyGuard(InMemoryStore(), on_outage=OutagePolicy.FAIL_CLOSED,
                             on_duplicate="run")  # type: ignore[arg-type]

    def test_find_reads_without_running_or_writing(self):
        store = InMemoryStore()
        guard = IdempotencyGuard(store, on_outage=OutagePolicy.FAIL_CLOSED)
        assert guard.find("fp") is None
        guard.run("k", "fp", lambda key: "result")
        rec = guard.find("fp")
        assert rec is not None and rec.key == "k" and rec.state is RecordState.COMPLETED
        assert rec.result == "result"

    def test_memory_store_cap_evicts_oldest_record_and_fingerprint(self):
        store = InMemoryStore(max_records=2)
        store.begin("k1", "fp1")
        store.begin("k2", "fp2")
        store.begin("k3", "fp3")
        assert store.find_by_fingerprint("fp1") is None
        assert store.find_by_fingerprint("fp2").key == "k2"
        assert store.find_by_fingerprint("fp3").key == "k3"
        # The evicted key is free again, not a stale conflict.
        rec, created = store.begin("k1", "fp1")
        assert created and rec.key == "k1"

    def test_memory_store_rejects_non_positive_cap(self):
        for bad in (0, -1):
            with pytest.raises(ValueError, match="max_records"):
                InMemoryStore(max_records=bad)

    def test_key_for_is_stable_and_distinguishes_identity(self):
        k1 = key_for("subagent", {"session": "s1", "role": "coder", "task": "same task"})
        k2 = key_for("subagent", {"task": "same task", "role": "coder", "session": "s1"})
        k3 = key_for("subagent", {"session": "s2", "role": "coder", "task": "same task"})
        assert k1 == k2 and k1 != k3
