"""SubagentOrchestrator — thin coordinator for subagent execution.

Delegates all responsibilities to focused internal classes:
- ``SubagentRunner`` — direct async execution (no nested loops)
- ``BudgetTracker`` — token accounting
- ``ResultCache`` — result caching with TTL
- ``WorktreeManager`` — git worktree lifecycle
- ``OrchestratorMetrics`` — per-model run metrics (latency, success, tokens)
- ``Persistence`` — JSONL audit logging
- ``_patterns`` — map-reduce, vote, chain workflows
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import time
from pathlib import Path
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, AsyncIterator, Optional

from wisp.config import WispConfig
from wisp.core.contracts import ToolRisk, risk_for_tool
from wisp.core.recovery import is_systemic_text
from wisp.infra.store import UnifiedStore

from ._runner import SubagentRunner
from ._worktree_manager import WorktreeManager
from .child_context import ChildContext, build_child_context
from .roles import ROLE_CONFIGS
from wisp.runs import agents as agent_records
from wisp.tools import context as _exec_ctx
from .task import EventKind, OrchestratorEvent, SubagentContract, SubagentResult
from .task import MAX_SUBAGENT_RETRIES
from wisp.runtime.idempotency import (
    IdempotencyGuard,
    InMemoryStore,
    OnDuplicate,
    OutagePolicy,
    RecordState,
    SqliteStore,
    key_for,
)

#: Marks a child whose worktree changes never reached the workspace.
CHANGES_NOT_APPLIED = "[CHANGES NOT APPLIED]"

#: Marks a child that ran unisolated after isolation was requested (F5):
#: the degradation is designed, but it must be visible on the result and in
#: the output the parent reads — never INFO-log-only.
ISOLATION_DEGRADED = "[ISOLATION DEGRADED]"

#: Generic, path-free reason stamped on results when requested isolation was
#: unavailable (review-fix 10). The raw exception (which can embed absolute
#: workspace paths and git internals) stays in logs; the parent model and any
#: persisted result only get this stable surface.
ISOLATION_DEGRADED_NOTE = (
    "worktree isolation was requested but unavailable; this child ran in the "
    "shared workspace, so its changes are already in the parent tree "
    "(no patch to apply)"
)
from .telemetry import mask_text

logger = logging.getLogger(__name__)

# Fallback defaults — runtime values come from config
_MAX_SUBAGENT_DEPTH_DEFAULT = 2

# Cancellation-join deadline: when a turn is interrupted (Ctrl+C), live
# children get this long to wind down before the parent reclaims the REPL.
# asyncio has no CancellationToken primitive, so this bounded join is the
# cancellation scope: cooperative children settle, stubborn ones are left
# tracked (not awaited) and reported — teardown never stalls on them.
_CANCEL_JOIN_TIMEOUT_S = 2.0


async def _cancel_and_reap(tasks: list[asyncio.Task], *, owner: str) -> int:
    """Cancel *tasks* and wait for them up to the join deadline.

    Returns how many are still running afterwards (stubborn orphans stay
    tracked in _live_tasks; their done-callbacks log any late crash, so a
    late failure still surfaces instead of dying in threading excepthooks).

    Uses asyncio.wait — NOT wait_for(gather(...)): awaiting a gather future
    past the deadline hangs even with a timeout, because cancelling the
    waiter re-cancels the (uncooperative) children instead of waking the
    waiter. wait() returns its done/pending sets when the deadline lapses
    regardless of what the children do.
    """
    pending = [t for t in tasks if not t.done()]
    for t in pending:
        t.cancel()
    still: set[asyncio.Task] = set(pending)
    if pending:
        try:
            done, still = await asyncio.wait(pending, timeout=_CANCEL_JOIN_TIMEOUT_S)
        except Exception:
            logger.debug("%s: join wait failed", owner, exc_info=True)
            still = {t for t in pending if not t.done()}
            done = set()
        for d in done:
            # Retrieve outcomes so "exception was never retrieved" never
            # fires for children that died as we cancelled them.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                d.result()
    if still:
        logger.warning(
            "%s: %d subagent(s) ignored cancellation past %.1fs deadline — "
            "teardown continues, orphans stay tracked",
            owner, len(still), _CANCEL_JOIN_TIMEOUT_S,
        )
    return len(still)

# Below this much remaining budget, a new child cannot even warm up —
# admission refuses instead of admitting into certain overshoot.
_MIN_ADMISSION_HEADROOM_TOKENS = 1_000
_MAX_SUBAGENT_BRANCHING_DEFAULT = 3


def _forward_task_event(sink: Any, event: OrchestratorEvent) -> None:
    """Forward one runner TASK_* event into a telemetry ring (GH#10).

    The blocking fanout path has no manager entries, so the orchestrator
    authors started/settled itself keyed by contract name. Best-effort:
    telemetry must never break the run path. Per-tool runner progress is
    folded into concise progress entries; other TASK_* events record their
    kind so nothing silently disappears.
    """
    try:
        kind = getattr(event, "event_type", "")
        payload = getattr(event, "payload", {}) or {}
        worker = getattr(event, "task_id", "") or "subagent"
        if kind == EventKind.TASK_STARTED:
            role = str(payload.get("role", "") or "")
            try:
                sink.register(worker, label=worker, role=role)
            except Exception:
                pass
            text = str(payload.get("description", "") or "")[:200]
            sink.append(worker, "started", mask_text(f"{worker} claimed: {text}"))
        elif kind == EventKind.TASK_COMPLETED:
            out = str(payload.get("output", "") or "")[:160]
            sink.append(worker, "settled", mask_text(f"ok: {out}" if out else "ok"))
        elif kind == EventKind.TASK_FAILED:
            err = str(payload.get("error", "") or "")[:160]
            sink.append(worker, "settled", mask_text(f"failed: {err}"))
        elif kind == EventKind.TASK_PROGRESS:
            detail = str(payload.get("progress", "") or "")[:200]
            if detail:
                sink.append(worker, "progress", mask_text(detail))
        elif kind:
            detail = str(payload.get("error", "") or "")[:200]
            text = f"{kind}{(': ' + detail) if detail else ''}"
            sink.append(worker, "progress", mask_text(text))
    except Exception:
        logging.getLogger(__name__).debug("Task-event forward failed", exc_info=True)


class BudgetTracker:
    """Track token consumption across subagent runs."""

    def __init__(self):
        self._tokens_consumed: int = 0
        self._global_budget: int | None = None

    def set_budget(self, budget: int | None) -> None:
        self._global_budget = budget

    def get_consumed(self) -> int:
        return self._tokens_consumed

    def get_remaining(self) -> int | None:
        if self._global_budget is None:
            return None
        return max(0, self._global_budget - self._tokens_consumed)

    def get_ceiling(self) -> int:
        """Configured ceiling; 0 when unlimited."""
        return self._global_budget or 0

    def get_ratio(self) -> float | None:
        if self._global_budget is None or self._global_budget <= 0:
            return None
        return max(0.0, self.get_remaining() / self._global_budget)

    def check(self) -> str | None:
        remaining = self.get_remaining()
        if remaining is not None and remaining <= 0:
            return f"Global token budget exhausted ({self._global_budget} tokens)"
        return None

    def record(self, tokens: int) -> None:
        self._tokens_consumed += tokens

    def remove_budget(self) -> None:
        self._global_budget = None


class Persistence:
    """Persist subagent results to a JSONL file."""

    def __init__(self, path: Path):
        self._path = path

    def save(self, contract: SubagentContract, result: SubagentResult) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "timestamp": time.time(),
                "task_id": result.task_id,
                "role": contract.role,
                "task": contract.task[:200],
                "success": result.success,
                "elapsed_seconds": result.elapsed_seconds,
                "tokens_used": result.tokens_used,
                "iterations_used": result.iterations_used,
                "timed_out": result.timed_out,
                "error": result.error,
                "output_preview": result.output[:500] if result.output else "",
            }
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except Exception as exc:
            logger.debug("Failed to persist subagent result: %s", exc)

    def load(self, limit: int = 100) -> list[dict]:
        results = []
        try:
            if not self._path.exists():
                return results
            with open(self._path, "r", encoding="utf-8") as f:
                for line_num, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        results.append(json.loads(line))
                    except json.JSONDecodeError as exc:
                        logger.debug("Skipping corrupted JSONL line %d: %s", line_num, exc)
            return results[-limit:]
        except Exception as exc:
            logger.warning("Failed to read persisted results: %s", exc)
            return results

    def clear(self) -> None:
        try:
            if self._path.exists():
                self._path.unlink()
        except OSError as exc:
            logger.warning("Failed to clear persisted results: %s", exc)


class ResultCache:
    """Cache subagent results with time-based expiration."""

    def __init__(self):
        self._cache: dict[str, tuple[SubagentResult, float]] = {}
        self._hits = 0
        self._misses = 0

    def _key(self, contract: SubagentContract) -> str:
        # SECURITY: include isolation flags so results cached at one depth /
        # branch / worktree / approval mode are never reused in a context
        # with different isolation guarantees (audit P3 #47).
        return key_for("subagent-result", {
            "task": contract.task,
            "role": contract.role,
            "name": contract.name,  # identity: vote/patterns need independent executions
            "tools": sorted(str(t) for t in (contract.tools or ())),
            "model": str(contract.model or ""),
            "workspace": str(contract.workspace or ""),
            "output_format": contract.output_format,
            "output_schema": contract.output_schema,
            "system_prompt": contract.system_prompt,
            "cache_context": contract._cache_context,
            "depth": contract._subagent_depth,
            "branch": contract._subagent_branch_count,
            "worktree_isolated": contract.worktree_isolated,
            "auto_approve": contract.auto_approve,
        })

    def get(self, contract: SubagentContract) -> SubagentResult | None:
        key = self._key(contract)
        entry = self._cache.get(key)
        if entry is None:
            self._misses += 1
            return None
        result, ts = entry
        ttl = 300 if contract.output_format == "json" else 60
        if time.monotonic() - ts > ttl:
            del self._cache[key]
            self._misses += 1
            return None
        self._hits += 1
        return result

    def set(self, contract: SubagentContract, result: SubagentResult) -> None:
        key = self._key(contract)
        self._cache[key] = (result, time.monotonic())

    def stats(self) -> dict[str, int | float]:
        total = self._hits + self._misses
        return {
            "hits": self._hits,
            "misses": self._misses,
            "total": total,
            "hit_rate": self._hits / total if total else 0.0,
            "size": len(self._cache),
        }

    def clear(self) -> None:
        self._cache.clear()
        self._hits = 0
        self._misses = 0


class ResultAuthority:
    """One authority for subagent result reuse: contract cache + duplicate ledger.

    The contract cache is the TTL- and isolation-keyed ``ResultCache``. The
    duplicate ledger answers a spawn whose role and normalized task already
    *succeeded* in this session, recorded through ``IdempotencyGuard`` under
    ``key_for("subagent", ...)`` so both identities derive from the one canonical
    key: the workspace's durable store when the orchestrator has one, a bounded
    in-memory store otherwise. Failures are never recorded.
    """

    def __init__(self, store: Any = None) -> None:
        self.cache = ResultCache()
        self._memory_guard = IdempotencyGuard(
            InMemoryStore(max_records=1000),
            on_outage=OutagePolicy.FAIL_OPEN,
            on_duplicate=OnDuplicate.RUN,
        )
        # The durable ledger only answers a real session id: "" means no turn is
        # running, and persisting that would replay one process's result in another.
        self._durable_guard: IdempotencyGuard | None = None
        if isinstance(store, UnifiedStore):
            self._durable_guard = IdempotencyGuard(
                SqliteStore(store),
                on_outage=OutagePolicy.FAIL_OPEN,
                on_duplicate=OnDuplicate.RUN,
                # A durable store JSON-round-trips the result; the in-memory
                # ledger keeps the object reference, exactly as the cache does.
                redact=self._encode,
            )

    @staticmethod
    def _encode(result: SubagentResult) -> dict[str, Any]:
        return {f.name: getattr(result, f.name) for f in dataclasses.fields(result)}

    @staticmethod
    def _decode(raw: Any) -> SubagentResult | None:
        if isinstance(raw, SubagentResult):
            return raw
        if not isinstance(raw, dict):
            return None
        names = {f.name for f in dataclasses.fields(SubagentResult)}
        try:
            return SubagentResult(**{k: v for k, v in raw.items() if k in names})
        except Exception:
            return None

    @staticmethod
    def _task_key(contract: SubagentContract, session: str) -> str:
        task = " ".join(str(contract.task).lower().split())
        return key_for("subagent", {"session": session, "role": contract.role, "task": task})

    def _ledger(self, contract: SubagentContract) -> tuple[IdempotencyGuard, str]:
        session = _exec_ctx.root_session_id.get() or ""
        key = self._task_key(contract, session)
        if session and self._durable_guard is not None:
            return self._durable_guard, key
        return self._memory_guard, key

    def replay(self, contract: SubagentContract) -> SubagentResult | None:
        if contract.cache:
            cached = self.cache.get(contract)
            if cached is not None:
                return cached
        independent = (not contract.cache
                       or bool((getattr(contract, "metadata", None) or {}).get("_independent")))
        if independent:
            return None
        guard, key = self._ledger(contract)
        try:
            record = guard.find(key)
        except Exception:
            # The ledger is a memo; an unreadable store must not fail the spawn.
            logger.debug("Duplicate ledger read failed for %s", contract.name, exc_info=True)
            return None
        if (record is None or record.key != key
                or record.state is not RecordState.COMPLETED):
            return None
        done = self._decode(record.result)
        if done is None:
            return None
        return dataclasses.replace(done, output=(
            f"[ALREADY DONE] {done.agent_id or done.task_id} ran this task successfully earlier in "
            f"this session; its result follows. Use it instead of spawning the same task again.\n"
            f"{done.output}"))

    def remember(self, contract: SubagentContract, result: SubagentResult) -> None:
        """Cache a finished result under its full contract (successes only)."""
        if result.success and contract.cache:
            self.cache.set(contract, result)

    def record_success(self, contract: SubagentContract, result: SubagentResult) -> None:
        """Record a successful result in the session duplicate ledger."""
        if not (result.success and contract.cache):
            return
        guard, key = self._ledger(contract)
        try:
            guard.run(key, key, lambda _key: result)
        except Exception:
            logger.debug("Duplicate ledger write failed for %s", contract.name, exc_info=True)


class OrchestratorMetrics:
    """Collect per-model telemetry: latency, success rate, token usage."""

    def __init__(self):
        self._records: dict[str, list[dict]] = {}

    def record(self, model: str, result: SubagentResult) -> None:
        self._records.setdefault(model, []).append({
            "task_id": result.task_id,
            "success": result.success,
            "elapsed_seconds": result.elapsed_seconds,
            "tokens_used": result.tokens_used,
            "timestamp": time.time(),
        })

    def get(self) -> dict[str, list[dict]]:
        return {k: list(v) for k, v in self._records.items()}

    def summary(self) -> dict[str, dict[str, Any]]:
        summary = {}
        for model, records in self._records.items():
            if not records:
                continue
            latencies = [r["elapsed_seconds"] for r in records]
            successes = [r["success"] for r in records]
            tokens = [r["tokens_used"] for r in records]
            summary[model] = {
                "count": len(records),
                "success_rate": sum(successes) / len(successes),
                "avg_latency": sum(latencies) / len(latencies),
                "max_latency": max(latencies),
                "total_tokens": sum(tokens),
            }
        return summary

    def aggregate(self, results: list[SubagentResult]) -> dict[str, dict[str, Any]]:
        grouped: dict[str, list[SubagentResult]] = {}
        for result in results:
            model = result.model_used or "unknown"
            grouped.setdefault(model, []).append(result)
        summary = {}
        for model, runs in grouped.items():
            if not runs:
                continue
            latencies = [r.elapsed_seconds for r in runs]
            successes = [r.success for r in runs]
            tokens = [r.tokens_used for r in runs]
            summary[model] = {
                "count": len(runs),
                "success_rate": sum(successes) / len(successes),
                "avg_latency": sum(latencies) / len(latencies),
                "max_latency": max(latencies),
                "total_tokens": sum(tokens),
            }
        return summary

    def clear(self) -> None:
        self._records.clear()


class SubagentOrchestrator:
    """Unified orchestrator for single, parallel, and composable subagent execution.

    Thin coordinator that composes focused subsystems. All heavy logic
    has been extracted to internal modules.
    """

    def __init__(
        self,
        parent_agent: Optional[Any] = None,
        config: Optional[WispConfig] = None,
        workspace: Optional[Path] = None,
        tool_executor: Any = None,
        hook_manager: Any = None,
        agent_runtime: Any = None,
        store: Any = None,
        telemetry: Any = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.parent = parent_agent
        self.config = config or (getattr(parent_agent, "config", None) if parent_agent else WispConfig())
        # Backoff sleep seam (one retry engine below); production uses asyncio.sleep.
        self._sleep = sleep
        _explicit_ws = (
            workspace
            or (Path(self.config.workspace).resolve() if self.config.workspace else None)
        )
        _ws = _explicit_ws or Path.cwd().resolve()
        self.workspace = Path(_ws).resolve() if not isinstance(_ws, Path) else _ws.resolve()
        self._explicit_workspace = _explicit_ws is not None

        # Resolve workspace to git root so worktree creation always works.
        # Only resolve when workspace was not explicitly provided.
        # If cwd isn't a git repo, walk up to find one — covers the case
        # where REPL starts from home dir but project is in a subdirectory.
        self._resolve_git_root()
        self.hook_manager = hook_manager
        # Worker telemetry rings (GH#10): when set, the blocking fanout path
        # forwards TASK_* lifecycle events here so the monitor sees blocking
        # children too. Distinct from OrchestratorMetrics (aggregate run metrics below).
        self.worker_telemetry = telemetry

        # Unique cache namespace — prevents cross-session cache collisions
        import uuid
        self._cache_namespace = uuid.uuid4().hex[:12]

        # Composed subsystems
        self._budget = BudgetTracker()
        # Derive store from parent_agent if not explicitly provided
        _store = store or (getattr(parent_agent, "store", None) if parent_agent else None)
        self._reuse = ResultAuthority(_store)
        self._cache = self._reuse.cache
        self._telemetry = OrchestratorMetrics()
        self._persistence = Persistence(self.workspace / ".wisp" / "subagent_results.jsonl")
        self._worktree_mgr = WorktreeManager(self.workspace)
        # Worktree isolation degrades to a shared workspace when it cannot
        # work (e.g. non-git workspace). Remember that so a fanout of ten
        # children logs one warning instead of one per spawn attempt.
        self._worktree_unavailable_reason: str | None = None
        self._worktree_fallback_warned: bool = False
        # One-shot orphan sweep guard — crashed runs used to leak worktrees forever.
        self._orphans_reaped: bool = False
        self._runner = SubagentRunner(self.config, self.workspace, store=_store, tool_executor=tool_executor, agent_runtime=agent_runtime)

        # Config-driven limits
        self._max_depth = getattr(self.config, "max_subagent_depth", _MAX_SUBAGENT_DEPTH_DEFAULT)
        self._max_branching = getattr(self.config, "max_subagent_branching", _MAX_SUBAGENT_BRANCHING_DEFAULT)

        # Concurrency
        self._pool_size = getattr(self.config, "subagent_pool_size", 4)
        self._active = 0
        self._semaphore = asyncio.Semaphore(self._pool_size)
        self._patch_lock = asyncio.Lock()  # Serialize patch application to avoid conflicts

        # Live child tasks: strong references so results/exceptions are
        # always retrieved (asyncio only warns "exception was never
        # retrieved" for tasks nobody holds), and so an interrupted turn can
        # reap every child deterministically instead of leaking runners that
        # keep streaming into a dying REPL.
        self._live_tasks: set[asyncio.Task[Any]] = set()
        # One durable record per child (design S1); set by the composition root.
        self.agent_registry: agent_records.AgentRegistry | None = None
        # Design S2: spawns per top-level session, keyed by the root session id ("" outside a turn).
        # The duplicate ledger lives in `self._reuse` (ResultAuthority).
        configured = getattr(self.config, "max_spawns_per_session", None)
        self._max_spawns = configured if isinstance(configured, int) and not isinstance(configured, bool) \
            and configured > 0 else 64
        self._spawns: dict[str, int] = {}

    def _spawn_tracked(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self._live_tasks.add(task)
        task.add_done_callback(self._on_live_task_done)
        return task

    def _on_live_task_done(self, task: asyncio.Task[Any]) -> None:
        self._live_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Subagent task crashed: %s: %s", type(exc).__name__, exc)

    def request_cancel_live(self) -> int:
        """Cancel tracked children without awaiting (sync-safe teardown).

        Reaping belongs to whichever loop owns the tasks — pair this with a
        bounded drain (async_utils.drain_pending_tasks) when possible.
        """
        live = [t for t in self._live_tasks if not t.done()]
        for t in live:
            t.cancel()
        return len(live)

    async def cancel_live_tasks(self, timeout: float = 3.0) -> int:
        """Cancel and reap every live child; returns how many were running.

        The join is bounded by *timeout* (previously the parameter was
        accepted but ignored, so one stubborn child stalled teardown
        indefinitely). Orphans past the deadline stay tracked.
        """
        live = [t for t in self._live_tasks if not t.done()]
        for t in live:
            t.cancel()
        if live:
            # asyncio.wait, not wait_for(gather): see _cancel_and_reap —
            # a gather-based join hangs on children that swallow cancel.
            try:
                _done, _still = await asyncio.wait(live, timeout=timeout)
            except Exception:
                logger.debug("cancel_live_tasks join failed", exc_info=True)
                _still = {t for t in live if not t.done()}
            for d in _done:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    d.result()
            if _still:
                logger.warning(
                    "cancel_live_tasks: %d subagent(s) past %.1fs deadline",
                    len(_still), timeout,
                )
        return len(live)

    # ── Workspace resolution ────────────────────────────────────────────

    def _resolve_git_root(self) -> None:
        """Resolve workspace to git root.

        Tries in order:
        1. config.workspace (may have been updated by /cd)
        2. os.getcwd() (may have changed via bash cd)
        3. Walk up from cwd looking for .git

        Covers the case where REPL starts from ~ but user navigated
        to a project directory inside the session.
        """
        if self._explicit_workspace:
            return

        import subprocess

        for candidate in [self.workspace, Path.cwd().resolve()]:
            result = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, cwd=str(candidate),
            )
            if result.returncode == 0 and result.stdout.strip():
                git_root = Path(result.stdout.strip()).resolve()
                if git_root != self.workspace:
                    logger.debug("Workspace resolved from %s to git root %s", self.workspace, git_root)
                self.workspace = git_root
                return

        logger.info(
            "Workspace %s is not in a git repo (cwd=%s) — "
            "subagent worktree isolation will be disabled",
            self.workspace, Path.cwd().resolve(),
        )

    # ── Token budget API ───────────────────────────────────────────────

    def set_approval_handler(self, handler: Any, auto_verdict: Any = None) -> None:
        """Let this orchestrator's children ask the person at the keyboard (the CLI passes its transport's approver); None removes it."""
        self._runner.set_approval_handler(handler, auto_verdict=auto_verdict)

    def set_global_token_budget(self, budget: Optional[int]) -> None:
        self._budget.set_budget(budget)

    def get_tokens_consumed(self) -> int:
        return self._budget.get_consumed()

    def get_token_budget_remaining(self) -> Optional[int]:
        return self._budget.get_remaining()

    # ── Cost estimation API ────────────────────────────────────────────

    def estimate_cost(self, contract: SubagentContract) -> dict[str, Any]:
        """Estimate token usage and wall-clock time for a subagent before running.

        Uses heuristic estimates based on task length, configured iterations,
        and historical telemetry. Does NOT execute the subagent.

        Returns:
            {
                "estimated_input_tokens": int,
                "estimated_output_tokens": int,
                "estimated_total_tokens": int,
                "estimated_wall_time_seconds": float,
                "estimated_tool_calls": int,
                "confidence": "low" | "medium" | "high",
            }
        """
        from wisp.infra.token_counter import TokenCounter

        chars_per_token = getattr(self.config, "chars_per_token", 4)
        counter = TokenCounter(chars_per_token=chars_per_token)

        # Estimate input tokens from task + system prompt
        task_tokens = counter.estimate_chars(len(contract.task))
        system_prompt_len = len(contract.system_prompt or "") or 500  # default prompt ~500 chars
        system_tokens = counter.estimate_chars(system_prompt_len)
        context_tokens = 0
        if contract.context_files:
            # Estimate ~2000 chars per file (average for code files)
            context_tokens = counter.estimate_chars(len(contract.context_files) * 2000)

        estimated_input_tokens = task_tokens + system_tokens + context_tokens

        # Estimate output tokens: ~100 tokens per iteration (conservative)
        estimated_output_tokens = contract.max_iterations * 100

        # Account for tool call overhead (each tool call adds ~50 tokens to context)
        estimated_tool_calls = min(contract.max_iterations, 10)  # cap at 10
        tool_overhead = estimated_tool_calls * 50
        estimated_input_tokens += tool_overhead * contract.max_iterations // 2

        # Estimate wall time: ~5s per iteration (model inference + tool execution)
        estimated_wall_time = min(
            contract.max_iterations * 5.0,
            contract.timeout_seconds,
        )

        # Confidence based on telemetry history
        telemetry = self._telemetry.summary()
        model_key = contract.model or self.config.model or "unknown"
        confidence = "low"
        if model_key in telemetry and telemetry[model_key]["count"] >= 5:
            confidence = "high"
            # Use historical averages for better estimates
            hist = telemetry[model_key]
            estimated_wall_time = min(
                hist["avg_latency"] * contract.max_iterations / 10,  # scale by iterations
                contract.timeout_seconds,
            )
            avg_tokens = hist["total_tokens"] / hist["count"]
            estimated_output_tokens = int(avg_tokens * 0.3)  # output is ~30% of total
        elif model_key in telemetry:
            confidence = "medium"

        return {
            "estimated_input_tokens": int(estimated_input_tokens),
            "estimated_output_tokens": int(estimated_output_tokens),
            "estimated_total_tokens": int(estimated_input_tokens + estimated_output_tokens),
            "estimated_wall_time_seconds": round(estimated_wall_time, 1),
            "estimated_tool_calls": estimated_tool_calls,
            "confidence": confidence,
        }

    def estimate_parallel_cost(self, contracts: list[SubagentContract]) -> dict[str, Any]:
        """Estimate total cost for a parallel run of multiple contracts.

        Accounts for concurrency — total wall time is bounded by the slowest
        contract, not the sum of all contracts.
        """
        individual = [self.estimate_cost(c) for c in contracts]
        total_tokens = sum(e["estimated_total_tokens"] for e in individual)
        max_wall_time = max(e["estimated_wall_time_seconds"] for e in individual) if individual else 0
        total_tool_calls = sum(e["estimated_tool_calls"] for e in individual)

        return {
            "contracts": len(contracts),
            "total_estimated_tokens": total_tokens,
            "estimated_wall_time_seconds": round(max_wall_time, 1),
            "total_estimated_tool_calls": total_tool_calls,
            "per_contract": individual,
        }

    # ── Cache API ──────────────────────────────────────────────────────

    def get_cache_stats(self) -> dict[str, int | float]:
        return self._cache.stats()

    def clear_cache(self) -> None:
        self._cache.clear()

    # ── Run-metrics API ──────────────────────────────────────────────────

    def get_telemetry(self) -> dict[str, list[dict]]:
        return self._telemetry.get()

    def get_telemetry_summary(self) -> dict[str, dict]:
        return self._telemetry.summary()

    def aggregate_telemetry(self, results: list[SubagentResult]) -> dict[str, dict]:
        return self._telemetry.aggregate(results)

    # ── Pool API ───────────────────────────────────────────────────────

    def set_pool_size(self, size: int) -> None:
        if size < 1:
            raise ValueError("Pool size must be >= 1")
        self._pool_size = size
        self._semaphore = asyncio.Semaphore(size)
        logger.info("Subagent pool size set to %d", size)

    def get_pool_status(self) -> dict[str, int]:
        return {
            "pool_size": self._pool_size,
            "active_agents": self._active,
            "available_slots": max(0, self._pool_size - self._active),
        }

    # ── Persistence API ────────────────────────────────────────────────

    def get_persisted_results(self, limit: int = 100) -> list[dict]:
        return self._persistence.load(limit)

    def clear_persisted_results(self) -> None:
        self._persistence.clear()

    # ── Public API ─────────────────────────────────────────────────────

    async def _resolve_worktree(self, contract: SubagentContract) -> tuple[Path | None, str]:
        """Return ``(worktree_path, degraded_reason)``.

        ``degraded_reason`` is non-empty only when isolation was *requested*
        (``contract.worktree_isolated``) but unavailable, so the child runs
        in the shared workspace — the caller surfaces it on the result (F5).
        Deliberately-unisolated contracts (default, or a read-only role's
        verdict) return an empty reason: that is a choice, not a degradation.

        Isolation failing is designed degradation, not an error storm: the
        first failure logs once at INFO; a *permanent* cause (non-git
        workspace) is memoized so later children skip the attempt entirely.
        """
        if not contract.worktree_isolated:
            return None, ""

        # Role-aware isolation (grill Q1): read-only roles gain nothing
        # from a worktree — there is nothing to isolate. The role's verdict
        # wins even when the parent model explicitly asked for one.
        role_cfg = ROLE_CONFIGS.get(contract.role)
        if role_cfg is not None and not role_cfg.wants_isolation:
            logger.debug(
                "Role %s is read-only; %s skips worktree isolation",
                contract.role, contract.name,
            )
            return None, ""

        if self._worktree_unavailable_reason is not None:
            reason = self._worktree_unavailable_reason
            logger.debug(
                "Worktree isolation unavailable (%s); %s uses shared workspace",
                reason, contract.name,
            )
            return None, reason

        try:
            return await self._worktree_mgr.create(contract.name), ""
        except Exception as exc:
            if "not a git repository" in str(exc).lower():
                self._worktree_unavailable_reason = str(exc)
            if self._worktree_fallback_warned:
                logger.debug(
                    "Worktree creation failed for %s, falling back to shared workspace: %s",
                    contract.name, exc,
                )
            else:
                # INFO: running from a non-git workspace is normal, and the
                # shared-workspace fallback is designed behavior — not an
                # error the user must fix. (Still surfaced on the result, F5.)
                logger.info(
                    "Worktree isolation unavailable; %s runs in shared workspace (%s)",
                    contract.name, exc,
                )
                self._worktree_fallback_warned = True
            return None, str(exc)

    async def run(
        self,
        contract: SubagentContract,
    ) -> SubagentResult:
        """Run a single subagent and return its result.

        Never raises — failures are returned as ``SubagentResult(success=False)``.
        """
        record = self._new_agent_record(contract)

        # ── Fire spawn hook (before guards — always notify on attempt) ──
        await self._fire_subagent_hook("subagent_spawn", contract, None)

        # ── Depth guard ────────────────────────────────────────────────
        if contract._subagent_depth >= self._max_depth:
            result = SubagentResult(
                task_id=contract.name,
                success=False,
                output=(f"[DEPTH LIMIT EXCEEDED] Subagent nesting limit reached (depth "
                        f"{contract._subagent_depth} of {self._max_depth}). Do the work yourself with "
                        f"your own tools. Do not retry."),
                error=f"Subagent depth {contract._subagent_depth} exceeds max {self._max_depth}",
                elapsed_seconds=0.0,
            )
            return await self._refused(contract, record, "depth", result)

        # ── Role validation ────────────────────────────────────────────
        role_error = self._validate_role(contract)
        if role_error:
            logger.warning("Role validation failed for %s: %s", contract.name, role_error)
            result = SubagentResult(
                task_id=contract.name,
                success=False,
                output=f"[ROLE VALIDATION FAILED] {role_error}",
                error=role_error,
                elapsed_seconds=0.0,
            )
            return await self._refused(contract, record, "role", result)
        contract = self._with_role_tools(contract)
        wider = self._tools_outside_role(contract)
        if wider:
            message = (f"role {contract.role} does not allow {', '.join(wider)}; spawn with the role's "
                       f"tools, or pick a role that has them. Do not retry unchanged.")
            return await self._refused(contract, record, "tools", SubagentResult(
                task_id=contract.name, success=False, output=f"[TOOLS NOT ALLOWED] {message}",
                error=message, elapsed_seconds=0.0))

        # ── Contract validation ────────────────────────────────────────
        if contract.timeout_seconds <= 0:
            result = SubagentResult(
                task_id=contract.name,
                success=False,
                output="[CONTRACT INVALID] timeout_seconds must be > 0",
                error="timeout_seconds must be > 0",
                elapsed_seconds=0.0,
            )
            return await self._refused(contract, record, "contract", result)
        if contract.max_iterations <= 0:
            result = SubagentResult(
                task_id=contract.name,
                success=False,
                output="[CONTRACT INVALID] max_iterations must be > 0",
                error="max_iterations must be > 0",
                elapsed_seconds=0.0,
            )
            return await self._refused(contract, record, "contract", result)

        # ── One-shot orphan sweep ──────────────────────────────────────
        # First run in this process reclaims worktrees leaked by crashed
        # ancestors; without it the pile only ever grows (1.7 GB observed).
        if not self._orphans_reaped:
            self._orphans_reaped = True
            try:
                await self._worktree_mgr.reap_orphans()
            except Exception:
                logger.debug("Orphan worktree reap failed", exc_info=True)

        # ── Result reuse: contract cache, then the session duplicate ledger ──
        contract._cache_context = self._cache_namespace
        replayed = self._reuse.replay(contract)
        if replayed is not None:
            await self._fire_subagent_hook("subagent_complete", contract, replayed)
            return replayed

        # ── Token budget check (admission gate) ────────────────────────
        # Refuse when exhausted OR when the remaining headroom cannot
        # plausibly fund even a minimal child — overshoot-by-one-child
        # is still overshoot.
        budget_error = self._budget.check()
        if not budget_error:
            remaining = self._budget.get_remaining()
            if remaining is not None:
                # Headroom floor scales down for small ceilings so a
                # 10-token test budget doesn't trip a 1_000-token floor.
                floor = min(_MIN_ADMISSION_HEADROOM_TOKENS,
                            max(1, self._budget.get_ceiling() // 10))
                if remaining < floor:
                    budget_error = (
                        f"only {remaining} tokens of headroom left "
                        f"(minimum {floor} to admit a child)"
                    )
        if budget_error:
            logger.warning("Token budget check failed for %s: %s", contract.name, budget_error)
            result = SubagentResult(
                task_id=contract.name,
                success=False,
                output=f"[TOKEN BUDGET EXCEEDED] {budget_error}",
                error=budget_error,
                elapsed_seconds=0.0,
            )
            return await self._refused(contract, record, "budget", result)

        # ── Worktree ───────────────────────────────────────────────────
        worktree_path, isolation_degraded_reason = await self._resolve_worktree(contract)
        _worktree_cleaned = False

        async def _cleanup_worktree() -> None:
            """Idempotent cleanup — runs on success AND on any crash/cancel."""
            nonlocal _worktree_cleaned
            if worktree_path is None or _worktree_cleaned:
                return
            _worktree_cleaned = True
            if os.environ.get("WISP_KEEP_WORKTREES", "").lower() == "true":
                return
            try:
                await self._worktree_mgr.cleanup(worktree_path)
            except Exception as exc:
                logger.warning("Failed to clean up worktree %s: %s", worktree_path, exc)

        started = finished = False
        try:
            agent_workspace = str(worktree_path or self.workspace)

            # ── The child's context (design S3) ─────────────────────
            given = self._child_context(contract)
            system = given.system_prompt
            record = dataclasses.replace(record, links={
                **record.links, "context": json.dumps(given.summary, sort_keys=True)})
            child_contract = dataclasses.replace(contract, task=given.task)

            # ── Spawn limit and ancestor wait (design S2) ──────────
            # No await between these checks and the acquire below, so a slot seen free is taken.
            session = _exec_ctx.root_session_id.get() or ""
            spawned = self._spawns.get(session, 0)
            if spawned >= self._max_spawns:
                message = (f"spawn limit reached ({spawned} of {self._max_spawns} this session). Finish the "
                           f"work with your own tools or the results you have. Do not retry; the user can "
                           f"raise WISP_MAX_SPAWNS_PER_SESSION.")
                return await self._refused(contract, record, "spawn_limit", SubagentResult(
                    task_id=contract.name, success=False, output=f"[SPAWN LIMIT] {message}",
                    error=message, elapsed_seconds=0.0))
            if _exec_ctx.current_agent_id.get() is not None and self._semaphore.locked():
                # A child waiting for a slot can wait on its own ancestors, which hold the slots until
                # it returns: the deadlock seen in PR #146.
                message = (f"concurrent subagent limit reached ({self._pool_size} running, your own parents "
                           f"among them). Do the work yourself. Do not retry.")
                return await self._refused(contract, record, "concurrency", SubagentResult(
                    task_id=contract.name, success=False, output=f"[CONCURRENCY LIMIT] {message}",
                    error=message, elapsed_seconds=0.0))
            self._spawns[session] = spawned + 1
            self._bound(self._spawns)

            # ── Run with concurrency control ───────────────────────
            async with self._semaphore:
                self._active += 1
                if self.agent_registry is not None:
                    self.agent_registry.start(record)
                started = True
                lineage = _exec_ctx.current_agent_id.set(record.agent_id)
                try:
                    result = await self._runner.run(
                        contract=child_contract,
                        agent_workspace=agent_workspace,
                        system_prompt=system,
                        progress_callback=contract.progress_callback,
                    )
                finally:
                    _exec_ctx.current_agent_id.reset(lineage)
                    self._active -= 1
            own = result

            # ── Timeout retry: one extra round at ×1.5, bounded by the ──
            # parent turn's remaining clock. Slow reasoning models (nemotron
            # ultra) regularly need just a bit more than a role's base budget.
            # G1E: consumes shared logical budget AND requires side-effect
            # safety (re-executing post-mutation work on a shared workspace
            # would duplicate side effects).
            if (result.timed_out and self._budget_remaining(contract) > 0
                    and self._auto_retry_safe(
                        contract, result, worktree_path is not None)):
                from wisp.tools.context import get_turn_deadline

                budget = contract.timeout_seconds * 1.5
                deadline = get_turn_deadline()
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    budget = min(budget, remaining - 5.0)
                if budget >= 30.0:
                    logger.info(
                        "Subagent %s timed out after %.0fs; retrying once with %.0fs",
                        contract.name, contract.timeout_seconds, budget,
                    )
                    await self._emit_retry(contract, contract.retry_count + 1,
                                           0.0)
                    self._finish_agent_record(record, own, worktree_path is not None)
                    finished = True
                    return await self.run(self._consume_budget(
                        contract, timeout_seconds=budget))
            elif result.timed_out and contract.retry_count > 0:
                logger.info(
                    "Subagent %s timed out; retry budget exhausted (%d/%d) — "
                    "not retrying", contract.name, contract.retry_count,
                    contract.max_retries)

            # ── Schema validation ────────────────────────────────
            if contract.output_schema and result.success:
                result = await self._validate_output(
                    result, contract,
                    isolated_effective=worktree_path is not None)

            # ── Capture & apply worktree changes ────────────────────
            if worktree_path:
                try:
                    result.worktree_patch = await self._worktree_mgr.get_patch(worktree_path)
                except Exception as exc:
                    logger.warning("Failed to capture worktree patch for %s: %s", worktree_path, exc)

                # Git-based file detection (replaces regex heuristic when worktree available)
                if result.success:
                    try:
                        actual_files = await self._worktree_mgr.detect_files_changed(worktree_path)
                        if actual_files:
                            result.files_changed = actual_files
                    except Exception as exc:
                        logger.debug("Git file detection failed for %s: %s", worktree_path, exc)

                # Apply patch to parent workspace (serialized to avoid concurrent write conflicts)
                if result.worktree_patch and result.success:
                    async with self._patch_lock:
                        try:
                            result.patch_applied = await self._worktree_mgr.apply_patch(result.worktree_patch)
                        except Exception as exc:
                            logger.warning("Failed to apply worktree patch for %s: %s", worktree_path, exc)
                    if not result.patch_applied:
                        # The worktree is deleted below, so a success here would report work that
                        # exists nowhere. The patch stays on the result for whoever can recover it.
                        note = (f"{CHANGES_NOT_APPLIED} the changes made in the isolated worktree "
                                "could not be applied to the workspace (git apply failed); nothing was written")
                        result.success = False
                        result.error = note
                        result.output = f"{result.output}\n{note}" if result.output else note


            # ── Post-run bookkeeping ───────────────────────────────────
            # Only successes are cached: replaying a failure/timeout as a
            # short-circuited "complete" result defeats retries.
            self._reuse.remember(contract, result)
            self._persistence.save(contract, result)
            self._budget.record(result.tokens_used)
            self._telemetry.record(contract.model or self.config.model or "unknown", result)

            # ── Fire complete/fail hook ──────────────────────────
            hook_event = "subagent_complete" if result.success else "subagent_fail"
            await self._fire_subagent_hook(hook_event, contract, result)

            # G1E §25: stamp consumed logical budget on the result so callers
            # observe attempt_number/max without a parallel channel.
            result.retry_count = contract.retry_count
            self._finish_agent_record(record, own, worktree_path is not None,
                                      repaired_by_retry=result is not own)
            finished = True
            if isolation_degraded_reason:
                # F5: requested isolation was unavailable; the child ran in
                # the shared workspace. Surface it where the parent (model
                # and operator) actually reads — result fields + output —
                # not only in an INFO log line. Review-fix 10: stamp the
                # generic note, never the raw exception (local paths/git
                # internals); the detailed reason remains in the log above.
                note = f"{ISOLATION_DEGRADED} {ISOLATION_DEGRADED_NOTE}."
                result.isolation_degraded = True
                result.isolation_note = ISOLATION_DEGRADED_NOTE
                result.output = f"{result.output}\n{note}" if result.output else note
            if result is own:
                result.agent_id = record.agent_id
                if result.success:
                    used = self._spawns.get(session, 0)
                    if used * 4 >= self._max_spawns * 3:
                        result.output = (f"{result.output}\n[spawns: {used} of {self._max_spawns} used this "
                                         f"session]")
                    self._reuse.record_success(contract, result)
            return result
        except BaseException as exc:
            if started and not finished and self.agent_registry is not None:
                self.agent_registry.finish(
                    record.agent_id,
                    agent_records.CANCELLED if isinstance(exc, asyncio.CancelledError) else agent_records.FAILED,
                    error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            await _cleanup_worktree()

    #: Migration M12: the canonical set, aliased rather than re-listed. The
    #: retry loop and the failure taxonomy must agree about what is transient —
    #: two lists would drift, and this file has already been the site of one
    #: such defect: Phase 10 removed a prose-only denial marker list here
    #: because every entry in it matched nothing real.
    from wisp.core.recovery import TRANSIENT_MARKERS as _TRANSIENT_MARKERS

    @staticmethod
    def _is_transient(error: str | None) -> bool:
        """Provider throttling/connection blips are worth a bounded retry;
        path-not-found and budget errors are not.

        A different axis from outcome classification: an ERROR can be
        transient or permanent, so this keys on transport markers rather
        than on the status taxonomy.
        """
        if not error:
            return False
        lowered = error.lower()
        return any(m in lowered for m in SubagentOrchestrator._TRANSIENT_MARKERS)

    @staticmethod
    def _is_denial(error: str | None) -> bool:
        """Authorization denials are terminal for automatic retry (§26).

        Delegates to the canonical detector, which consults the status
        taxonomy *before* the prose markers. The markers that used to live
        here never matched a structured status such as "POLICY_DENIED", so a
        structured denial arriving as text was invisible to this check.
        """
        from wisp.core.events import is_denial_text
        return is_denial_text(error)

    @staticmethod
    def _budget_remaining(contract: SubagentContract) -> int:
        """Shared logical budget: extra executions still allowed (G1E §5)."""
        return max(0, contract.max_retries - contract.retry_count)

    @staticmethod
    def _consume_budget(contract: SubagentContract, **overrides) -> SubagentContract:
        """Reconstruct the contract with one unit of budget consumed (G1E §6).

        Monotonic: the count only grows; the cap is never raised. Children
        inherit the consumed count — they cannot mint fresh budget.
        """
        return SubagentOrchestrator._with_count(
            contract, contract.retry_count + 1, **overrides)

    @staticmethod
    def _with_count(contract: SubagentContract, count: int,
                    **overrides) -> SubagentContract:
        """Reconstruct the contract with an explicit consumed count."""
        fields = {k: v for k, v in contract.__dict__.items()
                  if k in SubagentContract.__dataclass_fields__}
        fields["retry_count"] = max(0, count)
        fields.update(overrides)
        return SubagentContract(**fields)

    def _effective_isolation(self, contract: SubagentContract) -> bool:
        """Post-hoc isolation verdict for outer retry layers (G1E §21).

        Exact only inside run() (worktree handle in scope); elsewhere the
        declared flag plus the creation-failure memo is the sound
        approximation (fallback-to-shared degrades to unsafe).
        """
        return bool(contract.worktree_isolated
                    and self._worktree_unavailable_reason is None)

    def _auto_retry_safe(self, contract: SubagentContract,
                         result: SubagentResult,
                         isolated_effective: bool) -> bool:
        """Whether automatically re-executing this task is side-effect safe.

        Allowed iff: the task's tools are all read-only (cannot mutate),
        or the attempt ran effectively isolated (fresh worktree per attempt;
        the patch applies once, on success only), or no mutating tool ran
        (evidence from the attempt's own tool-call log). Shared-workspace
        evidence is outcome-blind, so a mutating-capable task that ran a
        mutating tool there is refused. Unknown tools fail closed (EXEC).
        """
        tools = contract.tools or []
        if tools and all(risk_for_tool(t) == ToolRisk.READ for t in tools):
            return True
        if isolated_effective:
            return True
        ran = result.tool_calls or []
        names = [c.get("name", "") for c in ran if isinstance(c, dict)]
        return not any(risk_for_tool(n) != ToolRisk.READ for n in names)

    async def _emit_retry(self, contract: SubagentContract, attempt: int,
                          backoff_s: float) -> None:
        cb = contract.progress_callback
        if cb is None:
            return
        from .task import EventKind, OrchestratorEvent

        event = OrchestratorEvent(
            task_id=contract.name,
            event_type=EventKind.TASK_RETRY,
            payload={"role": contract.role, "retry": attempt,
                     "backoff_seconds": backoff_s},
        )
        try:
            await cb(event)
        except Exception:
            pass

    async def _run_attempts(
        self,
        contract: SubagentContract,
        *,
        max_retries: int,
        backoff: Callable[[int], float],
        stop: Callable[[SubagentResult, str, SubagentContract], SubagentResult | None],
        log_retry: Callable[[int, int, float, SubagentResult, str], None],
        emit_contract: Callable[[SubagentContract, SubagentContract], SubagentContract],
        on_exhausted: Callable[[SubagentResult, str], SubagentResult],
        on_crash_retry: Callable[[int, int, float, Exception], None] | None = None,
        on_crash_exhausted: Callable[[Exception], SubagentResult] | None = None,
    ) -> SubagentResult:
        """The one attempt loop: shared logical budget, stamping, backoff, logs.

        `count` is logical executions consumed so far (inherited from
        `contract.retry_count`); `n` counts retries already taken and picks the
        backoff. Each attempt runs with `count`, its result is stamped with what
        inner layers consumed, and the next count derives from the stamped result
        (G1E §5/§6). A site supplies only what differs: when to stop, the backoff
        curve, log text, which contract the retry event carries and what
        exhaustion returns. `on_crash_retry`/`on_crash_exhausted` opt the site into
        catching exceptions from an attempt (no retry event, same backoff curve).
        """
        count = contract.retry_count
        n = 0
        while True:
            attempt_contract = contract if n == 0 else self._with_count(contract, count)
            attempt_no = n
            exhausted_error: str | None = None
            try:
                result = await self.run(attempt_contract)
                result.retry_count = max(result.retry_count, attempt_contract.retry_count)
                last_error = result.error or "subagent failed"
                terminal = stop(result, last_error, attempt_contract)
                if terminal is not None:
                    return terminal
                count = max(count, result.retry_count) + 1
                if count > max_retries:
                    exhausted_error = last_error
                else:
                    backoff_s = backoff(attempt_no)
                    n += 1
                    log_retry(n, max_retries + 1, backoff_s, result, last_error)
                    await self._emit_retry(
                        emit_contract(contract, attempt_contract), n, backoff_s)
                    await self._sleep(backoff_s)
            except Exception as exc:
                if on_crash_retry is None or on_crash_exhausted is None:
                    raise
                last_error = str(exc)
                count = max(count, 0) + 1
                if count > max_retries:
                    return on_crash_exhausted(exc)
                backoff_s = backoff(attempt_no)
                n += 1
                on_crash_retry(n, max_retries + 1, backoff_s, exc)
                await self._sleep(backoff_s)
            if exhausted_error is not None:
                return on_exhausted(result, exhausted_error)

    async def run_parallel(
        self,
        contracts: list[SubagentContract],
        max_concurrent: int = 4,
        adaptive: bool = True,
        shared_context: bool = True,
    ) -> list[SubagentResult]:
        """Run multiple subagent contracts concurrently.

        When ``shared_context`` is True (default), a ``SharedContext`` is
        created and injected into each contract's system prompt so parallel
        subagents can share findings and avoid duplicate work.
        """
        from .shared_context import SharedContext

        ctx = SharedContext() if (shared_context and len(contracts) > 1) else None

        if ctx is not None:
            for contract in contracts:
                if not contract._shared_context:
                    contract._shared_context = ctx

        effective_max = max_concurrent
        if adaptive:
            effective_max = self._adaptive_max_concurrent(max_concurrent, len(contracts))
            if effective_max != max_concurrent:
                logger.info(
                    "Adaptive load balancing: max_concurrent %d → %d",
                    max_concurrent, effective_max,
                )

        semaphore = asyncio.Semaphore(effective_max)

        # The first systemic refusal (out of credit, rejected key) fails every agent identically, so agents still
        # queued behind the semaphore are not started: they would only wait their turn to be refused too.
        systemic: dict[str, str] = {}

        async def _attempt(contract: SubagentContract) -> SubagentResult:
            async with semaphore:
                if systemic:
                    return SubagentResult(
                        task_id=contract.name, success=False, output="", elapsed_seconds=0.0, session_id="",
                        error=f"Not started: another agent was refused by the provider in a way that fails every "
                              f"agent ({systemic['error'][:200]})")
                # Live evidence (2026-08-25): six concurrent children on a
                # rate-limited cloud endpoint all died on 429 in <3s with
                # zero retries — run() alone has no transient handling.
                # G1E: attempts consume the contract's shared logical budget
                # (no hidden multiplier); each re-execution requires
                # side-effect safety. Next count derives from the stamped
                # result so inner-layer consumption is observed (G1E §6).
                def _stop(result: SubagentResult, _last_error: str,
                          attempt_contract: SubagentContract) -> SubagentResult | None:
                    if result.success or not self._is_transient(result.error):
                        return result
                    if self._is_denial(result.error):
                        logger.warning(
                            "Subagent %s denied authorization — not retrying",
                            contract.name)
                        return result
                    if not self._auto_retry_safe(
                            attempt_contract, result,
                            self._effective_isolation(attempt_contract)):
                        logger.warning(
                            "Subagent %s transient failure but re-execution "
                            "unsafe (shared-workspace mutations); operator "
                            "retry required", contract.name)
                        return result
                    return None

                def _log_retry(n: int, total: int, backoff: float,
                               result: SubagentResult, _last_error: str) -> None:
                    logger.warning(
                        "Subagent %s transient failure (attempt %d/%d): %s — retrying in %ds",
                        contract.name, n, total, (result.error or "")[:120], backoff,
                    )

                return await self._run_attempts(
                    contract,
                    max_retries=min(contract.max_retries, MAX_SUBAGENT_RETRIES),
                    backoff=lambda prior: min(2 ** (prior + 1), 6),
                    stop=_stop,
                    log_retry=_log_retry,
                    emit_contract=lambda base, _attempt: base,
                    on_exhausted=lambda result, _last_error: result,
                )

        async def _guarded(contract: SubagentContract) -> SubagentResult:
            result = await _attempt(contract)
            if not result.success and is_systemic_text(result.error):
                systemic.setdefault("error", result.error or "")
            return result

        if not contracts:
            return []
        tasks = [self._spawn_tracked(_guarded(c)) for c in contracts]
        try:
            # asyncio.wait, NOT asyncio.gather: parking a task on a gather
            # future is a cancellation trap — cancelling the waiter only
            # cancels the gather, which only cancels the children, and if
            # one child swallows cancellation the gather never completes
            # so the waiter never wakes (wedged REPL on Ctrl+C, proven
            # live). wait() parks on a private plain future that cancel()
            # completes immediately, so delivery is guaranteed no matter
            # what the children do. Result semantics below mirror
            # gather(return_exceptions=True).
            await asyncio.wait(tasks)
        except asyncio.CancelledError:
            # Caller (the turn task) was interrupted: reap every child on
            # the join deadline so teardown never stalls on a stubborn
            # child streaming into a dying REPL.
            await _cancel_and_reap(tasks, owner="run_parallel")
            raise

        gathered: list = []
        for t in tasks:
            try:
                gathered.append(t.result())
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit):
                # Cancellation-first: a cancelled child is not a result.
                raise
            except BaseException as exc:
                gathered.append(exc)

        resolved: list[SubagentResult] = []
        for i, result in enumerate(gathered):
            if isinstance(result, BaseException):
                contract = contracts[i]
                resolved.append(
                    SubagentResult(
                        task_id=contract.name,
                        success=False,
                        output="",
                        elapsed_seconds=0.0,
                        error=f"Unhandled gather exception: {result}",
                        session_id="",
                    )
                )
                logger.error("Subagent %s crashed during gather: %s", contract.name, result)
            else:
                resolved.append(result)

        logger.info(
            "Parallel run complete: %d/%d succeeded",
            sum(1 for r in resolved if r.success),
            len(resolved),
        )
        # Report patch conflicts from concurrent subagents
        failed_patches = [r for r in resolved
                          if r.worktree_patch and not r.patch_applied and CHANGES_NOT_APPLIED in (r.error or "")]
        if failed_patches:
            logger.warning(
                "Patch conflicts in parallel run: %d/%d patches failed to apply (%s)",
                len(failed_patches),
                sum(1 for r in resolved if r.worktree_patch),
                ", ".join(r.task_id for r in failed_patches),
            )
        self.aggregate_telemetry(resolved)
        return resolved

    async def run_parallel_streaming(
        self,
        contracts: list[SubagentContract],
        max_concurrent: int = 4,
    ) -> AsyncIterator[SubagentResult]:
        """Run multiple subagent contracts concurrently, yielding results as they finish.

        Uses ``asyncio.as_completed()`` so the caller gets results incrementally
        instead of waiting for the slowest subagent.
        """
        semaphore = asyncio.Semaphore(max_concurrent)

        async def _guarded(contract: SubagentContract) -> SubagentResult:
            async with semaphore:
                return await self.run(contract)

        tasks = [self._spawn_tracked(_guarded(c)) for c in contracts]
        completed = 0
        try:
            for coro in asyncio.as_completed(tasks):
                try:
                    result = await coro
                    completed += 1
                    logger.debug(
                        "Streaming result %d/%d: %s success=%s",
                        completed, len(contracts), result.task_id, result.success,
                    )
                    yield result
                except Exception as exc:
                    logger.error("Subagent crashed during streaming: %s", exc)
        finally:
            # If the consumer abandons the generator (GeneratorExit) or the
            # loop unwinds early, cancel remaining children instead of letting
            # them run to timeout with nobody collecting results. Bounded:
            # a stubborn child must not stall the abandoning consumer.
            # (No yields here — this finally also runs on GeneratorExit.)
            pending = [t for t in tasks if not t.done()]
            if pending:
                await _cancel_and_reap(pending, owner="run_parallel_streaming")
                logger.warning("Cancelled %d abandoned streaming subagents", len(pending))

    def _adaptive_max_concurrent(self, requested: int, queue_size: int) -> int:
        """Adjust max_concurrent based on system load and token budget."""
        effective = requested

        budget_ratio = self._budget.get_ratio()
        if budget_ratio is not None:
            if budget_ratio < 0.1:
                effective = min(effective, 1)
            elif budget_ratio < 0.3:
                effective = min(effective, 2)

        try:
            import os
            cpu_count = os.cpu_count() or 4
            load_avg = os.getloadavg()[0]
            if load_avg > cpu_count * 1.5:
                effective = min(effective, 1)
            elif load_avg > cpu_count:
                effective = min(effective, max(1, effective // 2))
        except (AttributeError, OSError):
            pass

        effective = min(effective, queue_size)
        return max(1, effective)

    # ── Composable patterns ────────────────────────────────────────────

    async def run_map_reduce(
        self,
        task: str,
        items: list[str],
        mapper: Any,
        reducer: str,
        max_concurrent: int = 4,
        retry_failed: bool = True,
    ) -> SubagentResult:
        from ._patterns import run_map_reduce
        return await run_map_reduce(self, task, items, mapper, reducer, max_concurrent, retry_failed)

    async def run_vote(
        self,
        task: str,
        agents: list[SubagentContract],
        consensus_threshold: float = 0.6,
        max_concurrent: int = 4,
    ) -> SubagentResult:
        from ._patterns import run_vote
        return await run_vote(self, task, agents, consensus_threshold, max_concurrent)

    async def run_chain(
        self,
        contracts: list[SubagentContract],
        pass_context: bool = True,
        max_concurrent: int = 1,
        continue_on_error: bool = False,
    ) -> SubagentResult:
        from ._patterns import run_chain
        return await run_chain(self, contracts, pass_context, max_concurrent, continue_on_error)

    async def run_dag(
        self,
        dag: Any,  # TaskDAG
        max_parallelism: int = 4,
        timeout_per_node: float = 300.0,
    ) -> Any:  # DAGResult
        """Execute a TaskDAG with topological scheduling.

        Each level of the DAG runs in parallel (up to max_parallelism).
        Dependencies between levels are respected — a node only runs
        after all its dependencies complete.

        Args:
            dag: TaskDAG with nodes and edges.
            max_parallelism: Max concurrent nodes per level.
            timeout_per_node: Per-node timeout in seconds.

        Returns:
            DAGResult with per-node results and timing.
        """
        from .dag import DAGScheduler

        async def _executor(node):
            """Execute a single TaskNode via this orchestrator."""
            task = node.task
            # If it's already a SubagentContract, run it directly
            if isinstance(task, SubagentContract):
                # Apply resource budget from node metadata if present
                budget_dict = node.metadata.get("budget", {})
                if budget_dict:
                    from .resource_budget import ResourceBudget
                    budget = ResourceBudget.from_config(budget_dict)
                    budget.start()
                    # Pass budget to contract metadata for runner
                    if not task.metadata:
                        task.metadata = {}
                    task.metadata["_budget"] = budget
                # Upstream outputs travel as data, so DAG edges carry dataflow, not just ordering;
                # `child_context` shows them to the child as other agents' unverified reports.
                dep_results = node.metadata.get("_dep_results")
                if dep_results:
                    task = dataclasses.replace(task, metadata={
                        **(task.metadata or {}), "_upstream": {str(k): str(v) for k, v in dep_results.items()}})
                return await self.run(task)

            # If it's a callable, invoke it
            if callable(task):
                return await task()

            raise ValueError(f"Unsupported task type in DAG node '{node.name}': {type(task)}")

        scheduler = DAGScheduler(
            max_parallelism=max_parallelism,
            timeout_per_node=timeout_per_node,
        )
        return await scheduler.execute(dag, _executor)

    # ── Internal helpers ───────────────────────────────────────────────

    def _validate_role(self, contract: SubagentContract) -> Optional[str]:
        if not contract.role:
            return "Role is required"
        if contract.role not in ROLE_CONFIGS:
            valid_roles = ", ".join(sorted(ROLE_CONFIGS.keys()))
            return f"Unknown role '{contract.role}'. Valid roles: {valid_roles}"
        role_cfg = ROLE_CONFIGS[contract.role]
        if not role_cfg.system_prompt:
            return f"Role '{contract.role}' has no system prompt configured"
        return None

    def _new_agent_record(self, contract: SubagentContract) -> agent_records.AgentRecord:
        """This attempt's record, linked to the agent whose turn is running and its session."""
        metadata = getattr(contract, "metadata", None) or {}
        effective = self._effective_tools(contract)
        return agent_records.AgentRecord(
            agent_id=agent_records.new_agent_id(), status=agent_records.RUNNING,
            parent_agent_id=_exec_ctx.current_agent_id.get() or "",
            root_session_id=_exec_ctx.root_session_id.get() or "",
            origin=str(metadata.get("_origin", "spawn")), name=contract.name, role=contract.role,
            depth=int(contract._subagent_depth or 0), attempt=int(contract.retry_count or 0),
            tools=effective,
            model=str(contract.model or getattr(self.config, "model", "") or ""),
            task_preview=contract.task or "", started_at=time.time(),
            links={str(k): str(v) for k, v in dict(metadata.get("_links") or {}).items()})

    def _effective_tools(self, contract: SubagentContract) -> tuple[str, ...]:
        """The tools the child will be offered: its role's list, narrowed by the mode and the depth limit."""
        from ._runner import _effective_child_tools, _extension_tool_names, child_may_spawn

        tools = contract.tools
        if contract.role in ROLE_CONFIGS:
            tools = self._with_role_tools(contract).tools
        mode = str(getattr(self.config, "permission_mode", "auto_edit") or "auto_edit")
        try:
            return tuple(_effective_child_tools(
                tools, mode, _extension_tool_names(getattr(self._runner, "_agent_runtime", None)),
                can_spawn=child_may_spawn(int(contract._subagent_depth or 0), self._max_depth)))
        except Exception:
            # Recording and prompting must never stop a child; fall back to what was asked for.
            logger.debug("could not resolve %s's effective tools", contract.name, exc_info=True)
            return tuple(str(t) for t in tools or ())

    async def _refused(self, contract: SubagentContract, record: agent_records.AgentRecord, reason: str,
                       result: SubagentResult) -> SubagentResult:
        result.refusal_reason = reason
        result.agent_id = record.agent_id
        if self.agent_registry is not None:
            self.agent_registry.refuse(record, reason, result.error or "")
        await self._fire_subagent_hook("subagent_fail", contract, result)
        return result

    def _finish_agent_record(self, record: agent_records.AgentRecord, own: SubagentResult, isolated: bool,
                             repaired_by_retry: bool = False) -> None:
        if self.agent_registry is None:
            return
        error = own.error or ""
        if own.success and not repaired_by_retry:
            status = agent_records.SUCCEEDED
        elif "cancel" in error.lower():
            status = agent_records.CANCELLED
        else:
            status = agent_records.FAILED
            if repaired_by_retry and not error:
                error = "output failed its schema; a retry was run"
        self.agent_registry.finish(
            record.agent_id, status, error=error, tokens_used=own.tokens_used,
            iterations=own.iterations_used, files_changed=own.files_changed or (), worktree=isolated)

    @staticmethod
    def _bound(table: dict[Any, Any], cap: int = 1000) -> None:
        while len(table) > cap:
            table.pop(next(iter(table)))

    @staticmethod
    def _tools_outside_role(contract: SubagentContract) -> list[str]:
        """Requested tools the role does not allow (design S2: a spawn may narrow its role, never widen it)."""
        role_tools = {str(t) for t in ROLE_CONFIGS[contract.role].allowed_tools}
        if "all" in {t.lower() for t in role_tools}:
            return []
        return sorted({str(t) for t in contract.tools or []} - role_tools - {"all"})

    @staticmethod
    def _with_role_tools(contract: SubagentContract) -> SubagentContract:
        """A contract that names a role but no tools gets the role's tool list.

        The `spawn`, `delegate` and `fanout` tools applied it themselves, but `/spawn`, `/swarm` and
        `wisp swarm` passed only the role's name, so a researcher was offered write tools. An
        explicit list from the caller still wins.
        """
        role_tools = list(ROLE_CONFIGS[contract.role].allowed_tools)
        requested = [str(t).lower() for t in contract.tools or []]
        if "all" in [t.lower() for t in role_tools] or (requested and "all" not in requested):
            return contract
        return dataclasses.replace(contract, tools=role_tools)

    def _default_system_prompt(self, contract: SubagentContract) -> str:
        """The child's system prompt; `child_context.build_child_context` is the one builder."""
        return self._child_context(contract).system_prompt

    def _child_context(self, contract: SubagentContract) -> ChildContext:
        return build_child_context(contract, workspace=str(contract.workspace or self.workspace),
                                   effective_tools=self._effective_tools(contract))

    async def _validate_output(
        self, result: SubagentResult, contract: SubagentContract,
        isolated_effective: bool = False,
    ) -> SubagentResult:
        """Validate subagent output against a JSON schema.

        Parse repair consumes shared logical budget and requires
        side-effect safety (G1E §18/§21): re-running a task that already
        mutated a shared workspace would duplicate side effects.
        """
        if not contract.output_schema:
            return result

        from .schema_validator import validate_subagent_output, build_retry_prompt

        is_valid, validated_data, errors = validate_subagent_output(
            result.output, contract.output_schema, auto_retry=True
        )

        if is_valid and validated_data is not None:
            result.validated_output = validated_data
            logger.info("Subagent %s output validated against schema", contract.name)
            return result

        logger.warning(
            "Subagent %s output failed schema validation: %s",
            contract.name, "; ".join(errors)
        )

        if (contract.auto_retry_parse
                and self._budget_remaining(contract) > 0
                and self._auto_retry_safe(contract, result,
                                          isolated_effective)):
            logger.info("Retrying subagent %s with schema feedback", contract.name)
            await self._emit_retry(contract, contract.retry_count + 1, 0.0)
            return await self.run(self._consume_budget(
                contract,
                task=build_retry_prompt(
                    contract.task, contract.output_schema, result.output,
                    errors)))
        if contract.auto_retry_parse and self._budget_remaining(contract) > 0:
            logger.warning(
                "Subagent %s schema repair refused: re-execution unsafe "
                "(shared-workspace mutations); operator retry required",
                contract.name)

        result.error = f"Schema validation failed: {'; '.join(errors)}"
        # Whoever declared a schema asked for that structure; text without it is not the asked-for
        # result (design §4.3, owner's decision 2026-10-14). The text is kept on the result.
        result.success = False
        return result

    async def _fire_subagent_hook(
        self, event: str, contract: SubagentContract, result: SubagentResult | None
    ) -> None:
        """Fire a subagent lifecycle hook. Best-effort — failures are logged."""
        if not self.hook_manager:
            return
        try:
            from wisp.infra.hook_types import HookEvent
            ctx = {
                "event": event,
                "subagent_name": contract.name,
                "role": contract.role,
                "task": contract.task[:500],
                "timeout_seconds": contract.timeout_seconds,
                "max_iterations": contract.max_iterations,
                "worktree_isolated": contract.worktree_isolated,
                "workspace": str(self.workspace),
            }
            if result is not None:
                ctx["success"] = result.success
                ctx["elapsed_seconds"] = result.elapsed_seconds
                ctx["files_changed"] = result.files_changed or []
                ctx["tokens_used"] = result.tokens_used
                ctx["error"] = result.error or ""
                ctx["output_preview"] = result.output[:1000] if result.output else ""
            await self.hook_manager.arun_hooks(HookEvent(event), ctx)
        except Exception:
            logger.debug("Subagent hook %s failed", event, exc_info=True)

    # ── Spawn with guards (moved from WispAgentCore) ───────────────────

    async def _run_with_retry(self, contract: SubagentContract) -> SubagentResult:
        """Run a contract with retry on failure.

        Failed subagents retry with exponential backoff against the SHARED
        logical budget (G1E §5): each outer iteration consumes one unit, so
        nested run()-internal retries cannot multiply past max_retries.
        Timed-out subagents do NOT retry here — a timeout means the model
        is too slow or unreachable, and retrying would block the parent
        agent for far too long. (Timeout recovery lives in run(), once per
        budget.) Cancelled/denied results never retry. Re-execution
        requires side-effect safety (§21).
        """
        max_retries = min(contract.max_retries, MAX_SUBAGENT_RETRIES)

        def _stop(result: SubagentResult, last_error: str,
                  attempt_contract: SubagentContract) -> SubagentResult | None:
            if result.success:
                return result
            # A refusal (depth, role, contract, budget) is the same on every attempt.
            if result.refusal_reason:
                return result
            # Don't retry on timeouts — the model is too slow or unreachable
            if result.timed_out:
                logger.warning(
                    "Subagent %s timed out after %.1fs — not retrying (model too slow)",
                    contract.name, result.elapsed_seconds,
                )
                return result
            if "timeout" in last_error.lower():
                logger.warning("Subagent %s timed out — not retrying", contract.name)
                return result
            # Don't retry authorization denials or cancellations (§17).
            if self._is_denial(last_error) or "cancell" in last_error.lower():
                logger.warning(
                    "Subagent %s denied/cancelled — not retrying: %s",
                    contract.name, last_error[:120])
                return result
            # Don't retry on budget exhaustion
            if "BUDGET EXHAUSTED" in (result.output or "") or "BUDGET" in (last_error or ""):
                logger.warning("Subagent %s budget exhausted — not retrying", contract.name)
                return result
            if not self._auto_retry_safe(
                    attempt_contract, result,
                    self._effective_isolation(attempt_contract)):
                logger.warning(
                    "Subagent %s failed but re-execution unsafe "
                    "(shared-workspace mutations); operator retry "
                    "required: %s", contract.name, last_error[:120])
                return result
            return None

        def _log_retry(n: int, total: int, backoff: float,
                       _result: SubagentResult, last_error: str) -> None:
            logger.warning(
                "Subagent %s failed (attempt %d/%d), retrying in %ds: %s",
                contract.name, n, total, backoff, last_error,
            )

        def _log_crash(n: int, total: int, backoff: float, exc: Exception) -> None:
            logger.warning(
                "Subagent %s crashed (attempt %d/%d), retrying in %ds: %s",
                contract.name, n, total, backoff, str(exc),
            )

        def _crash_exhausted(exc: Exception) -> SubagentResult:
            logger.error("Subagent %s crashed: %s", contract.name, exc, exc_info=True)
            return SubagentResult(
                task_id=contract.name,
                success=False,
                output=f"[CRASHED after {max_retries + 1} attempts: {exc}]",
                error=str(exc),
                elapsed_seconds=0.0,
            )

        return await self._run_attempts(
            contract,
            max_retries=max_retries,
            backoff=lambda prior: 2 ** prior,
            stop=_stop,
            log_retry=_log_retry,
            emit_contract=lambda _base, attempt: attempt,
            on_exhausted=lambda _result, last_error: SubagentResult(
                task_id=contract.name,
                success=False,
                output=f"[FAILED after {max_retries + 1} attempts: {last_error}]",
                error=last_error,
                elapsed_seconds=0.0,
            ),
            on_crash_retry=_log_crash,
            on_crash_exhausted=_crash_exhausted,
        )

    async def spawn_with_guards(
        self,
        task: str,
        tools: Optional[list[str]] = None,
        max_iterations: int = 30,
        timeout_seconds: float = 300.0,
        output_format: str = "text",
        worktree_isolated: bool = False,
        max_tokens: Optional[int] = None,
        output_schema: Optional[dict] = None,
        auto_retry: bool = True,
        workspace: Optional[str] = None,
        auto_approve: bool = False,
        depth: int = 0,
        branch_count: int = 0,
    ) -> str:
        """Spawn a single subagent with full guard logic.

        Args:
            depth: Current subagent nesting depth (0 = top-level agent).
            branch_count: Current number of sibling subagents spawned.

        Returns the subagent output as a string, or an error message.
        """
        # ── Depth and branching limits ─────────────────────────────────
        if depth >= self._max_depth:
            return f"[Error: subagent depth {depth} exceeds max {self._max_depth}]"

        if branch_count >= self._max_branching:
            return f"[Error: subagent branching {branch_count} exceeds max {self._max_branching}]"

        # ── Build contract ─────────────────────────────────────────────
        contract = SubagentContract(
            task=task,
            tools=tools or ["all"],
            max_iterations=max_iterations,
            timeout_seconds=timeout_seconds,
            output_format=output_format,
            workspace=workspace or str(self.workspace),
            auto_approve=auto_approve,
            worktree_isolated=worktree_isolated,
            max_tokens=max_tokens,
            output_schema=output_schema,
            _subagent_depth=depth + 1,
            _subagent_branch_count=branch_count + 1,
        )

        # ── Local model fallback ───────────────────────────────────────
        local_model = await self._pick_local_model_for_subagent(contract.task)
        if local_model:
            contract.model = local_model
            logger.info("Using local model %s for subagent %s", local_model, contract.name)

        # ── Clamp timeout to operator-set SLA ────────────────────────
        contract.timeout_seconds = self._clamp_subagent_timeout(contract.timeout_seconds)

        # ── Progress callback ──────────────────────────────────────────
        telemetry_sink = self.worker_telemetry

        async def _progress(event: OrchestratorEvent) -> None:
            if event.event_type == EventKind.TASK_STARTED:
                logger.info("[sub] %s started", event.task_id)
            elif event.event_type == EventKind.TASK_COMPLETED:
                logger.info("[sub] %s completed", event.task_id)
            elif event.event_type == EventKind.TASK_FAILED:
                logger.warning("[sub] %s failed: %s", event.task_id, event.payload.get("error", ""))
            if telemetry_sink is not None:
                _forward_task_event(telemetry_sink, event)

        contract.progress_callback = _progress
        # auto_retry only retries on non-timeout failures (e.g. transient errors).
        # Timeouts are never retried — see _run_with_retry.
        contract.max_retries = int(auto_retry) * 1

        # ── Run with retry ───────────────────────────────────────────
        result = await self._run_with_retry(contract)

        # ── Return output (with size guard) ────────────────────────────
        output = result.output
        if len(output) > 12000:
            output = output[:12000] + f"\n... [truncated: {len(result.output)} total chars]"
        return output

    async def spawn_parallel_with_guards(
        self,
        specs: list[SubagentContract | dict],
        depth: int = 0,
        branch_count: int = 0,
    ) -> list[SubagentResult]:
        """Spawn parallel subagents with optimizations applied to each.

        Args:
            specs: A list of SubagentContract objects or dicts describing each subagent's task.
            depth: Current subagent nesting depth (0 = top-level agent).
            branch_count: Current number of sibling subagents spawned.

        Returns:
            A list of SubagentResult objects, one per spec.
        """
        # ── Depth and branching limits ─────────────────────────────────
        if depth >= self._max_depth:
            return [
                SubagentResult(
                    task_id=getattr(spec, "name", "unknown"),
                    success=False,
                    output=f"[Error: subagent depth {depth} exceeds max {self._max_depth}]",
                    elapsed_seconds=0.0,
                )
                for spec in specs
            ]

        if branch_count >= self._max_branching:
            return [
                SubagentResult(
                    task_id=getattr(spec, "name", "unknown"),
                    success=False,
                    output=f"[Error: subagent branching {branch_count} exceeds max {self._max_branching}]",
                    elapsed_seconds=0.0,
                )
                for spec in specs
            ]

        contracts: list[SubagentContract] = []
        for spec in specs:
            if isinstance(spec, dict):
                # SECURITY FIX: never trust depth/branch values from external dict input.
                # Always override with the orchestrator's computed values.
                spec = dict(spec)
                spec.pop("_subagent_depth", None)
                spec.pop("_subagent_branch_count", None)
                contract = SubagentContract(**spec)
            else:
                contract = spec
            # Enforce depth/branch counters regardless of what the caller passed
            contract._subagent_depth = depth + 1
            contract._subagent_branch_count = branch_count + 1

            # Clamp timeout to operator-set SLA
            contract.timeout_seconds = self._clamp_subagent_timeout(contract.timeout_seconds)
            local_model = await self._pick_local_model_for_subagent(contract.task)
            if local_model:
                contract.model = local_model
            contracts.append(contract)

        results = await self.run_parallel(contracts)
        for r in results:
            logger.info(
                "Subagent %s: success=%s, duration=%.1fs, files=%s, tokens=%d",
                r.task_id, r.success, r.elapsed_seconds, r.files_changed, r.tokens_used,
            )
        return results

    # ── Internal helpers (moved from WispAgentCore) ──────────────────

    async def _pick_local_model_for_subagent(self, task: str) -> Optional[str]:
        """Return a fast local model name if the task is simple enough.

        Uses config.subagent_models as priority list (env: WISP_SUBAGENT_MODELS).
        """
        parent_model = getattr(self.config, "model", "")
        if not parent_model or ":cloud" not in parent_model:
            return None
        fast_locals = getattr(self.config, "subagent_models", ["llama3.2", "llama3.1", "qwen2.5", "phi4", "gemma2"])
        available = await self._list_local_models()
        for candidate in fast_locals:
            for name in available:
                if candidate in name.lower():
                    return name
        return None

    async def _list_local_models(self) -> list[str]:
        """Query Ollama for locally available models. Cached for 60s."""
        now = time.monotonic()
        cache = getattr(self, "_local_model_cache", None)
        if cache and now - cache["ts"] < 60:
            return cache["models"]
        try:
            import aiohttp
            url = getattr(self.config, "ollama_url", "http://localhost:11434")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.get(f"{url}/api/tags") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        models = [m["name"] for m in data.get("models", [])]
                        self._local_model_cache = {"ts": now, "models": models}
                        return models
        except Exception:
            pass
        return []

    def _clamp_subagent_timeout(self, requested: float) -> float:
        """Clamp timeout to operator-set bounds. Caller's explicit value wins."""
        max_timeout = getattr(self.config, "max_subagent_timeout", 600)
        return max(30.0, min(requested, max_timeout))

    def _research_angles(self, prompt: str) -> list[str]:
        """Break a research prompt into parallel investigation angles."""
        prompt_lower = prompt.lower()
        config_angles = getattr(self.config, "research_angles", {})
        if isinstance(config_angles, dict):
            for keyword, angles in config_angles.items():
                if keyword.lower() in prompt_lower:
                    return [a.format(prompt=prompt) for a in angles]
        return [
            f"Research the core concepts and fundamentals: {prompt}",
            f"Research recent advances and state-of-the-art: {prompt}",
            f"Research practical implementations and tools: {prompt}",
            f"Research limitations, challenges, and future directions: {prompt}",
        ]

