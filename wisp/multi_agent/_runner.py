"""SubagentRunner — execute a single subagent in the parent's event loop.

No nested event loops. No threads. Direct async execution with
``asyncio.timeout`` for cancellation.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import time
from pathlib import Path
from collections.abc import Iterable
from typing import Any

from wisp.config import WispConfig
from wisp.core.provider_stream import ProviderActivity, silence_deadline, watch_provider_activity
from wisp.core.session import Session
from wisp.infra.store import UnifiedStore

from .observations import note_call as _note_call, record as _record_observation, written_paths
from .task import EventKind, OrchestratorEvent, SubagentContract, SubagentResult


#: Tools that create (or re-run) a subagent. A child that may not nest deeper is not offered them
#: (design S2, layer 1); `SubagentOrchestrator.run` still refuses at spawn time (layer 2).
SPAWNING_TOOLS = frozenset({
    "spawn", "fanout", "spawn_background", "subagent_send",
    "orchestrate_vote", "orchestrate_map_reduce", "orchestrate_chain", "orchestrate_dag",
})

#: Where `run()` publishes its progress callback for the child tool loop. A
#: ContextVar keeps parallel children's callbacks apart without changing
#: `_run_agent`'s long-standing signature (tests and callers patch it).
_child_progress: contextvars.ContextVar[tuple[Any, str, str] | None] = contextvars.ContextVar(
    "wisp_child_progress", default=None,
)

_PROGRESS_ARG_KEYS = (
    "path", "filepath", "query", "command", "url", "pattern", "file",
    "task", "description", "role",
)
_PROGRESS_SIZE_KEYS = frozenset({
    "content", "text", "old_text", "new_text", "old", "new", "patch",
    "code", "edits", "arguments", "args",
})


def _progress_args(args: Any, limit: int = 80) -> str:
    """One compact, human-readable argument for live progress lines."""
    if not isinstance(args, dict) or not args:
        return ""
    key = next((k for k in _PROGRESS_ARG_KEYS if k in args), next(iter(args)))
    val = args[key]
    if key in _PROGRESS_SIZE_KEYS and isinstance(val, (str, list, dict)):
        shown = f"({len(val)} chars)" if isinstance(val, str) else f"({len(val)} items)"
    elif isinstance(val, str):
        shown = " ".join(val.split())
    elif isinstance(val, (list, tuple, dict)):
        shown = f"({len(val)} items)"
    else:
        shown = str(val)
    if len(shown) > limit:
        shown = shown[: limit - 1] + "…"
    return f"{key}={shown}"


def _progress_result(result: Any, limit: int = 140) -> tuple[bool, str]:
    """`(ok, short preview)` for a child's tool result, never raising."""
    try:
        from wisp.core.events import is_error_outcome
        ok = not is_error_outcome(result)
    except Exception:
        ok = True
    text = ""
    if isinstance(result, dict):
        data = result.get("data")
        text = str(data if data is not None else result.get("error", ""))
    elif isinstance(result, str):
        raw = result.strip()
        parsed: Any = None
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = None
        if isinstance(parsed, dict):
            data = parsed.get("data")
            text = str(data if data is not None else parsed.get("error", ""))
        else:
            text = raw
    elif result is not None:
        text = str(result)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return ok, text


async def _emit_child_progress(payload: dict[str, Any]) -> None:
    """Send one TASK_PROGRESS event to the parent's render loop, if any."""
    ctx = _child_progress.get()
    if ctx is None:
        return
    callback, task_id, role = ctx
    tool = str(payload.get("tool", "") or "")
    if payload.get("phase") == "result":
        progress = f"{tool} {'ok' if payload.get('ok', True) else 'failed'}".strip()
    else:
        progress = f"{tool} {payload.get('args', '')}".strip()
    event_payload = {"role": role, "progress": progress, **payload}
    try:
        await SubagentRunner._emit(callback, task_id, EventKind.TASK_PROGRESS, event_payload)
    except Exception:
        logger.debug("Subagent progress emit failed", exc_info=True)


def child_may_spawn(depth: int, max_depth: int) -> bool:
    """A child at ``depth`` spawns at ``depth + 1``, which the orchestrator refuses at ``max_depth``."""
    return depth + 1 < max_depth


def _effective_child_tools(
    contract_tools: list[str] | None, permission_mode: str, extension_tools: Iterable[str] = (),
    can_spawn: bool = True,
) -> list[str]:
    """Advertise only tools the child's inherited mode can execute.

    Children run under the parent's permission mode with no approval
    handler; a blocked tool in their schema just buys a wasted turn on a
    guaranteed '[Blocked: ...]' result (live fanout evidence, 2026-08-25).

    For an unrestricted role ("all", or no list) the list is the built-in registry plus the extension (MCP) tools a child may
    inherit (`wisp.core.tool_surface.inherited_extension_tools`): declared-read MCP tools in every mode, the other MCP tools in
    full mode, never the skill menu. ``extension_tools`` is the host's tool names (only full mode needs it). The list is also
    the child's authorization identity, so an inherited tool is permitted at the authority layer and not just offered.
    """
    from wisp.infra.policy_engine import filter_allowed_for_mode

    if contract_tools and "all" not in [t.lower() for t in contract_tools]:
        requested: list[str] = list(contract_tools)
    else:
        from wisp.core.tool_surface import inherited_extension_tools
        from wisp.tools.registry import TOOL_SCHEMAS

        requested = [
            s.get("function", {}).get("name", "") for s in TOOL_SCHEMAS
        ]
        requested += sorted(inherited_extension_tools(permission_mode, extension_tools) - set(requested))
    allowed = filter_allowed_for_mode(permission_mode, requested)
    return allowed if can_spawn else [t for t in allowed if t not in SPAWNING_TOOLS]


def _extension_tool_names(runtime: Any) -> list[str]:
    """Names of the tools the runtime's extension host offers, or [] when there is no host or it fails."""
    try:
        host = getattr(runtime, "extensions", None)
        return [str(t.get("function", {}).get("name", "")) for t in (host.tools() if host is not None else [])]
    except Exception:
        return []


def _stricter(a: int | float | None, b: int | float | None):
    """The tighter of two optional limits; None means unlimited."""
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _budget_from_contract(contract: Any, deadline: float):
    """Contract-derived resource budget, narrowed by a DAG node's declaration.

    The contract's own fields are the floor. A DAG node's `budget` metadata —
    built by the orchestrator and carried on the contract as
    `metadata["_budget"]` — may only **narrow** it: a graph author can bound a
    node, never widen it past the contract's limits.

    Until Phase 10 this function did not exist and both call sites built a
    bare `ResourceBudget()` from contract fields, so a node's declared budget
    was constructed, attached, and silently dropped. That is audit-2026-08-24
    item 11, *"honor metadata budget"* — the third of its three prescribed
    fixes (blocked descendants and dependency injection are already in; see
    `dag.py::_block_descendants` and `metadata["_dep_results"]`).
    """
    from .resource_budget import ResourceBudget

    budget = ResourceBudget()
    if contract.max_tokens:
        budget.max_tokens = contract.max_tokens
    if contract.max_input_tokens:
        budget.max_tokens = (budget.max_tokens or contract.max_input_tokens)
    budget.max_wall_time = deadline - time.monotonic()

    declared = (getattr(contract, "metadata", None) or {}).get("_budget")
    if declared is not None:
        budget = ResourceBudget(
            max_tokens=_stricter(budget.max_tokens, declared.max_tokens),
            max_wall_time=_stricter(budget.max_wall_time, declared.max_wall_time),
            max_tool_calls=_stricter(budget.max_tool_calls,
                                     declared.max_tool_calls),
        )

    budget.start()
    return budget


def _event_field(event: dict, key: str, default: Any = None) -> Any:
    """Read an event field across flat and canonical ({type, data}) shapes."""
    if key in event:
        return event[key]
    data = event.get("data")
    if isinstance(data, dict) and key in data:
        return data[key]
    return default


def _spend(budget: Any, text: str) -> str:
    """Charge ``text`` to the child's budget; return the exhaustion message, or ``""`` while it has room.

    Everything the child produces or reads is charged, not only tool results: a child that streams without ever
    calling a tool used to be unmetered.
    """
    if text:
        budget.record_text(text)
    return budget.check() or ""


def _child_verdict(*, saw_done: bool, saw_fatal_error: bool, error_message: str,
                   budget_error: str, output_text: str,
                   last_nonempty_round: str) -> tuple[bool, str, str | None]:
    """``(success, output, error)`` for a child's turn, from the turn's own terminal evidence.

    The runner used to report success whenever the stream ended without an ``error`` event, so a
    stream that stopped without ``done`` returned the narration written before its last tool call
    ("Let me check the …") as a finished report, with ``ok: true``. ADR-0044's
    ``terminal_outcome_from_evidence`` is the one authority for whether a turn succeeded;
    exhausting the child's resource budget is a failure in its own right.
    """
    from wisp.core.goal import TerminalOutcome, terminal_outcome_from_evidence

    if budget_error:
        # The tokens were spent, so the text they bought is kept: the CURRENT round only. `output_text` resets at
        # every tool call, so narration from an earlier round ("Let me check the ...") is never returned as if it
        # were the report.
        partial = output_text.strip()
        marker = f"[BUDGET EXHAUSTED] {budget_error}"
        return False, f"{partial}\n{marker}" if partial else marker, budget_error
    outcome = terminal_outcome_from_evidence(saw_done=saw_done, saw_fatal_error=saw_fatal_error)
    if outcome is TerminalOutcome.SUCCEEDED:
        # A child whose LAST action was a tool call (remember/save) never
        # narrates afterwards — fall back to its last words.
        return True, output_text if output_text.strip() else last_nonempty_round, None
    if outcome is TerminalOutcome.FAILED:
        error = error_message or "turn failed"
        return False, error, error
    error = error_message or "the turn ended without completing"
    return False, f"[INCOMPLETE] {error}", error


logger = logging.getLogger(__name__)


#: How much later the outer backstop deadline is than the mid-turn deadline (see `SubagentRunner.run`).
_OUTER_DEADLINE_GRACE_S = 2.0


class FirstTokenTimeout(asyncio.TimeoutError):
    """Provider accepted the request but streamed nothing within budget.

    Distinct from a wall-clock timeout so callers can message it honestly
    while still treating it as retryable (timed_out=True).
    """

    def __init__(self, deadline_s: float):
        super().__init__(f"no stream events within {deadline_s:.0f}s")
        self.deadline_s = deadline_s


class SubagentRunner:
    """Execute a single subagent contract and return a ``SubagentResult``.

    Responsibilities:
    - Build child config from parent config + contract overrides
    - Create a Session for the subagent
    - Build system prompt (role-based or default)
    - Run ``WispAgentCore.run_task()`` directly in the same event loop
    - Collect tool calls, files changed, token estimates
    - Return a fully populated ``SubagentResult``

    This class does **not** handle:
    - Caching (see ``ResultCache``)
    - Token budgets (see ``BudgetTracker``)
    - Worktrees (see ``WorktreeManager``)
    - Persistence (see ``Persistence``)
    - Patterns (map-reduce, vote, chain)
    """

    # Silent-stall guard: a healthy provider streams reasoning deltas
    # within seconds. No first event inside this window means the request
    # is dead (observed: NVIDIA early-session holds with zero bytes) —
    # abort so the orchestrator's retry lands on a live socket instead of
    # burning the whole budget. Env: WISP_FIRST_TOKEN_DEADLINE.
    FIRST_TOKEN_DEADLINE_S = float(os.environ.get("WISP_FIRST_TOKEN_DEADLINE", "90"))

    @staticmethod
    async def _first_event(stream: Any, deadline_s: float, activity: ProviderActivity) -> Any:
        """The child's first event; FirstTokenTimeout after *deadline_s* without one or any
        sign of life from its provider. The contract's overall timeout bounds the wait."""
        pending = asyncio.ensure_future(stream.__anext__())
        try:
            while True:
                quiet_s = time.monotonic() - activity.last
                done, _ = await asyncio.wait({pending}, timeout=max(0.0, deadline_s - quiet_s))
                if done:
                    return pending.result()
                if time.monotonic() - activity.last >= deadline_s:
                    break
        except BaseException:
            pending.cancel()
            raise
        # Cancel the pending step, then close the generator so the provider bridge thread
        # stops with it.
        pending.cancel()
        with contextlib.suppress(BaseException):
            await pending
        await stream.aclose()
        raise FirstTokenTimeout(deadline_s)

    def __init__(
        self,
        parent_config: WispConfig,
        workspace: Path,
        store: UnifiedStore | None = None,
        tool_executor: Any | None = None,
        agent_runtime: Any | None = None,
    ):
        self.parent_config = parent_config
        self.workspace = workspace
        default_db = Path(workspace) / ".wisp" / "wisp.db"
        self._store = store or UnifiedStore(default_db)
        self._tool_executor = tool_executor
        self._agent_runtime = agent_runtime
        self._approvals: Any = None  # ApprovalBroker when the host has a person to ask (the CLI); None = a child has nobody to ask
        # Warm cache: reuse provider/security/extensions across subagent runs
        # to avoid re-creating HTTP connections and re-loading config on every spawn.
        self._provider_cache: dict[str, Any] = {}
        self._security_cache: Any | None = None
        self._extensions_cache: Any | None = None

    async def run(
        self,
        contract: SubagentContract,
        agent_workspace: str,
        system_prompt: str,
        progress_callback: Any = None,
    ) -> SubagentResult:
        """Run a single subagent and return its result.

        Uses a single wall-clock deadline — the contract timeout is the hard
        upper bound regardless of iteration count. Per-iteration timeouts are
        derived from remaining budget so a 300s contract with 30 iterations
        cannot run 9000s.
        """
        start = time.monotonic()
        deadline = start + contract.timeout_seconds
        tool_calls_log: list[dict] = []

        # Build child config
        child_cfg = self._build_child_config(contract, agent_workspace)

        # Soft provider health hint — informational only. We do NOT hard-fail
        # here: ollama reports "model not found" the same as "server down", and
        # a missing model may auto-pull on first request, while tests and
        # mocked cores don't need a live provider at all. The actual run +
        # contract timeout bound any genuinely unreachable provider.
        provider_name = getattr(child_cfg, "provider", "ollama")
        cache_key = f"{provider_name}:{child_cfg.model}"
        cached_provider = self._provider_cache.get(cache_key)
        if cached_provider is not None:
            try:
                health = cached_provider.health_check()
                if hasattr(health, "get") and health.get("status") == "unhealthy":
                    logger.debug(
                        "Subagent %s provider reported unhealthy (%s); proceeding — run will time out if truly unreachable.",
                        contract.name, health.get("error", "unknown"),
                    )
            except Exception as exc:
                logger.debug("Provider health check error for %s: %s", contract.name, exc)

        # Create session dict — fresh, or resumed from a prior stored session
        # when this contract continues an earlier conversation (background
        # agent follow-ups). A resume keeps the same session id and history.
        import uuid
        from datetime import datetime, timezone
        resume_id = str(getattr(contract, "_resume_session_id", "") or "")
        if resume_id:
            loaded = self._store.load_session(resume_id)
            if not isinstance(loaded, dict) or "messages" not in loaded:
                logger.warning(
                    "Subagent %s: cannot resume missing session %s",
                    contract.name, resume_id,
                )
                return SubagentResult(
                    task_id=contract.name,
                    success=False,
                    output=f"[RESUME FAILED] Stored session '{resume_id}' not found.",
                    error=f"session {resume_id} not found",
                    elapsed_seconds=0.0,
                )
            session = loaded
            session.setdefault("title", f"[sub] {contract.name}")
        else:
            session_id = f"sess-{uuid.uuid4().hex[:12]}"
            now = datetime.now(timezone.utc).isoformat()
            if self._agent_runtime is not None:
                session = {
                    "id": session_id,
                    "model": child_cfg.model,
                    "workspace": agent_workspace,
                    "messages": [],
                    "compaction_history": [],
                    "created_at": now,
                    "updated_at": now,
                    "title": f"[sub] {contract.name}",
                }
            else:
                session = {
                    "id": session_id,
                    "model": child_cfg.model,
                    "workspace": agent_workspace,
                    "messages": [{"role": "user", "content": contract.task}],
                    "compaction_history": [],
                    "created_at": now,
                    "updated_at": now,
                    "title": f"[sub] {contract.name}",
                }
            self._store.create_session(session_id, child_cfg.model, agent_workspace, title=f"[sub] {contract.name}")

        # Emit start event
        if progress_callback:
            # A renderer shows each subagent's real authority surface (the
            # desktop SubagentPanel was its reader until M0; the REPL does not
            # show it yet). Derive it with the *same* helper
            # that populates `session_dict["allowed_tools"]` further down, so
            # what the UI displays is the enforcement input itself and cannot
            # drift from what the child's executor is governed by.
            #
            # `unbounded` is NOT derived from the length of this list. A child
            # inherits the parent's permission mode and has no approval handler
            # of its own, so it is never unbounded in the `Principal.capabilities
            # is None` sense -- the truthful claim is that its surface equals
            # the full registry only when the mode does not narrow it.
            _start_mode = str(
                getattr(child_cfg, "permission_mode", "auto_edit") or "auto_edit"
            )
            _start_capabilities = _effective_child_tools(
                contract.tools, _start_mode, _extension_tool_names(self._agent_runtime),
                can_spawn=self._may_spawn(contract))
            _start_unbounded = _start_mode.strip().lower() == "full"
            await self._emit(
                progress_callback,
                contract.name,
                EventKind.TASK_STARTED,
                {
                    "role": contract.role,
                    "description": contract.task,
                    "prompt": contract.task[:4000],
                    "max_iterations": int(contract.max_iterations),
                    "timeout_seconds": float(contract.timeout_seconds),
                    "capabilities": _start_capabilities,
                    "unbounded": _start_unbounded,
                },
            )

        try:
            # The mid-turn deadline inside the execution loop is the one that keeps the partial round; this outer
            # one is the backstop. It must sit measurably later: set equal, a busy loop expires both in the same
            # tick, both cancel the task, and the backstop wins with an empty round.
            async with asyncio.timeout(contract.timeout_seconds + _OUTER_DEADLINE_GRACE_S):
                token = (
                    _child_progress.set((progress_callback, contract.name, contract.role))
                    if progress_callback else None
                )
                try:
                    result_dict = await self._run_agent(
                        contract,
                        child_cfg,
                        session,
                        system_prompt,
                        agent_workspace,
                        tool_calls_log,
                        deadline,
                    )
                finally:
                    if token is not None:
                        _child_progress.reset(token)

            from datetime import datetime, timezone
            session["updated_at"] = datetime.now(timezone.utc).isoformat()
            # Sync messages back from the working copy that core.turn() modified
            session["messages"] = result_dict.get("messages", session.get("messages", []))
            self._store.save_session(session)

            duration = time.monotonic() - start
            subagent_result = SubagentResult(
                task_id=contract.name,
                success=result_dict["success"],
                output=result_dict["output"],
                tool_calls=list(tool_calls_log),
                elapsed_seconds=duration,
                error=result_dict.get("error"),
                session_id=session["id"],
                files_changed=result_dict.get("files_changed", []),
                iterations_used=result_dict.get("iterations_used", 0),
                observations=list(result_dict.get("observations", []) or []),
                model_used=str(getattr(child_cfg, "model", "") or ""),
                provider=str(getattr(child_cfg, "provider", "") or ""),
                # A mid-run deadline keeps its retryable meaning even though
                # the partial round now survives inside output.
                timed_out=result_dict.get("timed_out", False),
            )

            # Token estimation
            messages = result_dict.get("messages", [])
            if messages:
                # What the child SPENT, not the size of its final transcript: every provider call re-sends the
                # system prompt, the tool schemas and the history so far (the global session ceiling counts this).
                in_tok, out_tok = self._estimate_spend(messages, int(result_dict.get("overhead_chars", 0) or 0))
                total_tok = in_tok + out_tok
                subagent_result.input_tokens = in_tok
                subagent_result.output_tokens = out_tok
                subagent_result.tokens_used = total_tok

                # Enforce per-contract output token limit
                if contract.max_output_tokens and out_tok > contract.max_output_tokens:
                    logger.warning(
                        "Subagent %s output tokens %d exceed limit %d",
                        contract.name, out_tok, contract.max_output_tokens,
                    )
                    subagent_result.output = self._compress_output(
                        subagent_result.output, contract.max_output_chars,
                        reason=f"exceeded {contract.max_output_tokens} output tokens",
                    )

            # Enforce per-contract output char limit
            if len(subagent_result.output) > contract.max_output_chars:
                subagent_result.output = self._compress_output(
                    subagent_result.output, contract.max_output_chars,
                    reason=f"exceeded {contract.max_output_chars} characters",
                )

            # Emit completion event. A child whose turn ended ok:false is
            # a FAILED child — announcing ✓ here rendered dishonest
            # lifecycle lines in the live fanout run (2026-08-25).
            if progress_callback:
                payload: dict[str, Any] = {
                    "role": contract.role,
                    "elapsed": duration,
                    "iterations_used": subagent_result.iterations_used,
                }
                if subagent_result.success:
                    payload["files_changed"] = subagent_result.files_changed
                    payload["output"] = subagent_result.output[:200]
                    kind = EventKind.TASK_COMPLETED
                else:
                    payload["error"] = (
                        subagent_result.error or "subagent reported failure"
                    )[:120]
                    kind = EventKind.TASK_FAILED
                await self._emit(progress_callback, contract.name, kind, payload)

            return subagent_result

        except FirstTokenTimeout as e:
            duration = time.monotonic() - start
            logger.warning(
                "Subagent %s: %s — failing fast for retry",
                contract.name, e,
            )
            session["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._store.save_session(session)
            return SubagentResult(
                task_id=contract.name,
                success=False,
                output=(
                    f"[FIRST TOKEN TIMEOUT] No stream events within "
                    f"{e.deadline_s:.0f}s. The provider accepted the request "
                    f"but streamed nothing."
                ),
                tool_calls=list(tool_calls_log),
                elapsed_seconds=duration,
                error=str(e),
                session_id=session["id"],
                timed_out=True,  # retryable via the orchestrator's ×1.5 path
            )

        except asyncio.TimeoutError:
            duration = time.monotonic() - start
            logger.warning("Subagent %s timed out after %.1fs", contract.name, duration)
            session["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._store.save_session(session)
            if progress_callback:
                await self._emit(
                    progress_callback,
                    contract.name,
                    EventKind.TASK_FAILED,
                    {"error": f"Timeout after {contract.timeout_seconds}s"},
                )
            # Build a helpful diagnostic message
            diag_parts = [f"Timed out after {duration:.1f}s"]
            if tool_calls_log:
                diag_parts.append(f"made {len(tool_calls_log)} tool calls")
                last_tool = tool_calls_log[-1]["name"] if tool_calls_log else "none"
                diag_parts.append(f"last tool: {last_tool}")
            else:
                diag_parts.append("no tool calls were made")
                diag_parts.append("(model may be unreachable or too slow — check `ollama ps`)")
            return SubagentResult(
                task_id=contract.name,
                success=False,
                output=f"[TIMED OUT] {' — '.join(diag_parts)}",
                tool_calls=list(tool_calls_log),
                elapsed_seconds=duration,
                error=f"Timeout after {contract.timeout_seconds}s",
                session_id=session["id"],
                timed_out=True,
            )

        except Exception as exc:
            duration = time.monotonic() - start
            logger.error("Subagent %s crashed: %s", contract.name, exc, exc_info=True)
            if progress_callback:
                await self._emit(
                    progress_callback,
                    contract.name,
                    EventKind.TASK_FAILED,
                    {"error": str(exc)},
                )
            return SubagentResult(
                task_id=contract.name,
                success=False,
                output="",
                tool_calls=list(tool_calls_log),
                elapsed_seconds=duration,
                error=str(exc),
                session_id=session["id"],
            )

    async def _run_agent(
        self,
        contract: SubagentContract,
        config: WispConfig,
        session: Session,
        system_prompt: str,
        workspace_path: str,
        tool_calls_log: list[dict],
        deadline: float,
    ) -> dict:
        """Run a stateless WispAgentCore instance and return its result dict.

        Uses the new engine (wisp.core.engine) instead of the deprecated
        stateful core (wisp.core.agent).
        """
        # Route through AgentRuntime when available (Issue 2)
        if self._agent_runtime is not None:
            return await self._run_via_runtime(
                contract, config, session, system_prompt, workspace_path, tool_calls_log, deadline
            )
        from wisp.core.engine import WispAgentCore as StatelessCore
        from wisp.providers.factory import ProviderFactory
        from wisp.infra.security import SecurityPolicy
        from wisp.infra.extensions import ExtensionHost

        # Propagate subagent depth/branch from contract to config so the core
        # can access them (and tests can verify propagation).
        config = config.replace(
            _subagent_depth=getattr(contract, "_subagent_depth", 0),
            _subagent_branch_count=getattr(contract, "_subagent_branch_count", 0),
        )

        provider_name = getattr(config, "provider", None)
        if not isinstance(provider_name, str):
            provider_name = "ollama"

        # Reuse cached provider when model + provider match (warm pool optimization).
        # Provider creation may establish HTTP connections; caching avoids this overhead.
        cache_key = f"{provider_name}:{config.model}"
        provider = self._provider_cache.get(cache_key)
        if provider is None:
            factory = ProviderFactory()
            provider = factory.from_config(config)
            self._provider_cache[cache_key] = provider

        # Reuse security policy and extensions (stateless, safe to share)
        if self._security_cache is None:
            self._security_cache = SecurityPolicy(
                permission_mode=getattr(config, "permission_mode", "full"),
            )
        if self._extensions_cache is None:
            self._extensions_cache = ExtensionHost()

        security = self._security_cache
        extensions = self._extensions_cache

        try:
            # Register share_finding tool when shared context is active
            if contract._shared_context is not None:
                from .shared_context import build_shared_context_tool_schema, build_shared_context_tool_impl
                share_schema = build_shared_context_tool_schema()
                share_impl = build_shared_context_tool_impl(contract.name, contract._shared_context)
                # Add as a temporary extension tool
                if not hasattr(extensions, '_shared_context_tools'):
                    extensions._shared_context_tools = {}
                extensions._shared_context_tools[share_schema["function"]["name"]] = (share_schema, share_impl)

            core = StatelessCore(
                provider=provider,
                security=security,
                extensions=extensions,
                config=config,
                tool_executor=self._tool_executor,
            )

            session_dict = dict(session)
            # Don't inject system prompt into messages — core.turn() builds its own
            # via _build_system_prompt(). Passing it as a message would create
            # duplicate system prompts and confuse the LLM.
            # Instead, store it in session metadata for the context assembler.
            if system_prompt:
                session_dict["subagent_system_prompt"] = system_prompt
            # Role tool restrictions become enforced (not just prompt text):
            # core filters the tool schemas AND rejects disallowed calls.
            _effective = _effective_child_tools(
                contract.tools,
                str(getattr(config, "permission_mode", "auto_edit") or "auto_edit"),
                can_spawn=self._may_spawn(contract),
            )
            session_dict["allowed_tools"] = _effective
            # The child's authorization identity (migration M15). `allowed_tools`
            # is enforced by the core as a schema filter; this is the identity the
            # authorization layer consults, so a child is denied at L1 rather
            # than only being offered fewer schemas.
            session_dict["principal"] = self._child_principal(contract, _effective)

            # Partition context — only pass relevant history to subagent
            raw_messages = list(session_dict.get("messages", []))
            if len(raw_messages) > 10:
                from .context_partition import ContextPartitioner
                partitioner = ContextPartitioner(max_messages=10, max_tokens=4000)
                filtered = partitioner.partition(raw_messages, contract.task, include_system=True)
                # Always ensure the task message is present
                task_msg = {"role": "user", "content": contract.task}
                has_task = any(
                    m.get("role") == "user" and m.get("content") == contract.task
                    for m in filtered
                )
                if not has_task:
                    filtered.append(task_msg)
                session_dict["messages"] = filtered
                logger.debug(
                    "Context partitioned for %s: %d → %d messages",
                    contract.name, len(raw_messages), len(filtered),
                )

            output_text = ""
            observations: list[dict] = []
            pending_writes: dict[str, list[str]] = {}
            engine_iterations = 0
            last_nonempty_round = ""
            saw_done = saw_fatal_error = False
            error_message = budget_error = ""

            budget = _budget_from_contract(contract, deadline)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError("contract deadline reached")

            # A deadline that fires mid-turn must NOT discard the analysis
            # the child already produced (same rule as _run_via_runtime).
            # Only TimeoutError is caught — turn-unwind cancellation is
            # CancelledError and still propagates.
            timed_out_mid_run = False
            try:
                async with asyncio.timeout(remaining):
                    child_start = time.monotonic()
                    last_event_at = child_start
                    first_event_seen = False
                    # The confirmation gate is structural now: a mutating tool with no
                    # approver is DENIED rather than executed. A subagent's
                    # authorisation is its contract's `auto_approve`, which
                    # `_build_child_config` already sets — so the child states its
                    # authorisation explicitly instead of inheriting a fall-through.
                    # A contract with `auto_approve=False` now gets DENIED for a
                    # write, which is the correct reading: it was never authorised.
                    # First-token deadline, raised to the provider's healthy silence (one
                    # that sends a tool call whole is silent while the model writes it), and
                    # extended while the child's provider stream shows it is alive.
                    first_deadline_s = silence_deadline(
                        self.FIRST_TOKEN_DEADLINE_S, provider, "WISP_FIRST_TOKEN_DEADLINE")
                    with watch_provider_activity() as activity:
                        stream = core.turn(session_dict, contract.task, **self._approval_kwargs(contract))
                        first_event = await self._first_event(stream, first_deadline_s, activity)

                    async def _with_first(first, rest):
                        yield first
                        async for ev in rest:
                            yield ev

                    async for event in _with_first(first_event, stream):
                        now = time.monotonic()
                        etype = event.get("type")
                        if not first_event_seen:
                            first_event_seen = True
                            # Where a dying child's budget goes: latency to
                            # first token vs time lost mid-turn.
                            logger.info(
                                "Subagent %s first event (%s) after %.1fs — task=%d chars, msgs=%d",
                                contract.name, etype, now - child_start,
                                len(contract.task or ""),
                                len(session_dict.get("messages", [])),
                            )
                        elif etype == "tool_call":
                            logger.info(
                                "Subagent %s tool %s at %.1fs (+%.1fs since prev)",
                                contract.name, event.get("name", "?"),
                                now - child_start, now - last_event_at,
                            )
                        last_event_at = now
                        if etype == "content":
                            # Streaming providers emit many small deltas; the
                            # report is their concatenation, not the last chunk.
                            output_text += event.get("text", "")
                            if output_text.strip():
                                last_nonempty_round = output_text
                            budget_error = _spend(budget, event.get("text", ""))
                            if budget_error:
                                logger.warning(
                                    "Subagent %s budget exhausted: %s",
                                    contract.name, budget_error,
                                )
                                break
                        elif etype == "tool_call":
                            _note_call(pending_writes, event)
                            engine_iterations += 1
                            budget.record_tool_call()
                            name = event.get("name", "")
                            args = event.get("arguments", {})
                            arg_preview = self._compact_args(args)
                            tool_calls_log.append({"name": name, "args_preview": arg_preview})
                            budget_error = budget.check() or ""
                            if budget_error:
                                logger.warning(
                                    "Subagent %s budget exhausted: %s",
                                    contract.name, budget_error,
                                )
                                break
                            if name:
                                await _emit_child_progress({
                                    "phase": "call",
                                    "tool": str(name),
                                    "args": _progress_args(args),
                                })
                            # Content after a tool call belongs to the next
                            # round — pre-action narration is not the answer.
                            output_text = ""
                        elif etype == "tool_result":
                            _record_observation(observations, event, pending_writes)
                            result_data = event.get("result", "")
                            result_name = str(_event_field(event, "name", "") or "")
                            if result_name:
                                ok, preview = _progress_result(result_data)
                                payload_out: dict[str, Any] = {
                                    "phase": "result",
                                    "tool": result_name,
                                    "ok": ok,
                                    "preview": preview,
                                }
                                _dur = _event_field(event, "duration_ms")
                                if isinstance(_dur, (int, float)):
                                    payload_out["duration_ms"] = _dur
                                await _emit_child_progress(payload_out)
                            budget_error = _spend(budget, result_data if isinstance(result_data, str) else "")
                            if budget_error:
                                logger.warning(
                                    "Subagent %s budget exhausted: %s",
                                    contract.name, budget_error,
                                )
                                break
                        elif etype == "done":
                            saw_done = True
                        elif etype == "error":
                            # Only a fatal error fails the turn (ADR-0044); a
                            # recoverable one must not abandon the child mid-turn.
                            error_message = str(_event_field(event, "message") or "turn failed")
                            if not _event_field(event, "recoverable", True):
                                saw_fatal_error = True
            except FirstTokenTimeout:
                # A stalled first token is its own failure, handled (and worded) by the caller;
                # it subclasses TimeoutError, so without this it would read as a contract deadline.
                raise
            except asyncio.TimeoutError:
                timed_out_mid_run = True
                error_message = error_message or (
                    f"contract deadline reached after {contract.timeout_seconds:.0f}s")

            success, output_text, error = _child_verdict(
                saw_done=saw_done, saw_fatal_error=saw_fatal_error,
                error_message=error_message, budget_error=budget_error,
                output_text=output_text, last_nonempty_round=last_nonempty_round)
            if timed_out_mid_run and not budget_error:
                # Keep the partial round: the parent synthesizes from
                # findings, and a bare "[INCOMPLETE]" throws the attempt away.
                note = (f"[TIMED OUT] contract deadline reached after "
                        f"{contract.timeout_seconds:.0f}s")
                if tool_calls_log:
                    last_tool = tool_calls_log[-1].get("name", "none") \
                        if isinstance(tool_calls_log[-1], dict) else "none"
                    note += (f" — made {len(tool_calls_log)} tool calls"
                             f" — last tool: {last_tool}")
                partial = last_nonempty_round.strip()
                output_text = f"{partial}\n{note}" if partial else note
                error = error or note
            return {
                "success": success,
                "output": output_text,
                "error": error,
                "files_changed": written_paths(observations),
                "iterations_used": engine_iterations,
                "observations": observations,
                "messages": session_dict.get("messages", []),
                "overhead_chars": self._overhead_chars(core, session_dict),
                "timed_out": timed_out_mid_run,
            }
        finally:
            pass  # Provider is cached for reuse — do not close


    async def _run_via_runtime(
        self,
        contract: SubagentContract,
        config: WispConfig,
        session: Session,
        system_prompt: str,
        workspace_path: str,
        tool_calls_log: list[dict],
        deadline: float,
    ) -> dict:
        """Route subagent execution through AgentRuntime instead of bypassing.

        The runtime's run_turn() will:
        - Add the user message (contract.task) itself
        - Call core.turn() which builds its own system prompt
        - Handle compaction, session persistence, etc.

        We pass the contract's system prompt via session metadata so
        core._build_system_prompt() can use it as role_extra, avoiding
        double system prompts.
        """
        session_dict = dict(session)
        # Don't inject system prompt into messages — core.turn() builds its own.
        # Instead, pass it via session metadata for the context assembler.
        # A resumed conversation keeps its stored history; a fresh run starts
        # empty (get_or_create_session would otherwise replay the old thread).
        if not getattr(contract, "_resume_session_id", None):
            session_dict["messages"] = []
        if system_prompt:
            session_dict["subagent_system_prompt"] = system_prompt
        _effective = _effective_child_tools(
            contract.tools,
            str(getattr(config, "permission_mode", "auto_edit") or "auto_edit"),
            _extension_tool_names(self._agent_runtime),
            can_spawn=self._may_spawn(contract),
        )
        session_dict["allowed_tools"] = _effective
        session_dict["principal"] = self._child_principal(contract, _effective)

        # Ensure session exists in runtime store
        sid = session_dict.get("id", "")
        model = session_dict.get("model", "")
        ws = session_dict.get("workspace", "")
        runtime_session = await self._agent_runtime.get_or_create_session(sid, model, ws)
        runtime_session["messages"] = list(session_dict["messages"])
        if system_prompt:
            runtime_session["subagent_system_prompt"] = system_prompt
            runtime_session["workspace"] = ws
        if "allowed_tools" in session_dict:
            runtime_session["allowed_tools"] = session_dict["allowed_tools"]
        # `config` (built from the contract) never reaches `run_turn`: the runtime's core has the
        # parent's config, so without this a child ran up to the parent's 200 rounds.
        runtime_session["max_iterations"] = contract.max_iterations
        # Same for the nesting position: the parent core's config says depth 0, so every
        # descendant spawned at depth 1 and the depth limit never fired.
        runtime_session["_subagent_depth"] = int(getattr(contract, "_subagent_depth", 0) or 0)
        runtime_session["_subagent_branch_count"] = int(getattr(contract, "_subagent_branch_count", 0) or 0)
        # The runtime path builds a SECOND session dict; the principal has to be
        # stamped into it too, or this path authorizes as the local human while
        # the other one does not — the half-fix this migration keeps finding.
        if "principal" in session_dict:
            runtime_session["principal"] = session_dict["principal"]
        # `contract.task` is written by the parent MODEL, so it may not drive a host-run
        # criteria probe (ADR-0050 R6's premise is a caller-written objective).
        from wisp.core.turn_criteria import MODEL_AUTHORED_PROMPT_KEY
        runtime_session[MODEL_AUTHORED_PROMPT_KEY] = True

        output_text = ""
        observations: list[dict] = []
        pending_writes: dict[str, list[str]] = {}
        engine_iterations = 0
        last_nonempty_round = ""
        saw_done = saw_fatal_error = False
        error_message = budget_error = ""

        budget = _budget_from_contract(contract, deadline)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("contract deadline reached")

        # A deadline that fires mid-turn must NOT discard the analysis the
        # child already produced: fall through to the verdict with the
        # partial round intact. Only TimeoutError is caught — turn-unwind
        # cancellation is CancelledError and still propagates.
        timed_out_mid_run = False
        try:
            async with asyncio.timeout(remaining):
                async for event in self._agent_runtime.run_turn(runtime_session, contract.task, **self._approval_kwargs(contract)):
                    etype = event.get("type")
                    if etype == "content":
                        # Streaming providers emit many small deltas; the
                        # report is their concatenation, not the last chunk.
                        output_text += event.get("text", "")
                        if output_text.strip():
                            last_nonempty_round = output_text
                        budget_error = _spend(budget, event.get("text", ""))
                        if budget_error:
                            logger.warning(
                                "Subagent %s budget exhausted: %s",
                                contract.name, budget_error,
                            )
                            break
                    elif etype == "tool_call":
                        _note_call(pending_writes, event)
                        engine_iterations += 1
                        budget.record_tool_call()
                        name = event.get("name", "")
                        args = event.get("arguments", {})
                        arg_preview = self._compact_args(args)
                        tool_calls_log.append({"name": name, "args_preview": arg_preview})
                        budget_error = budget.check() or ""
                        if budget_error:
                            logger.warning(
                                "Subagent %s budget exhausted: %s",
                                contract.name, budget_error,
                            )
                            break
                        if name:
                            await _emit_child_progress({
                                "phase": "call",
                                "tool": str(name),
                                "args": _progress_args(args),
                            })
                        # Content after a tool call belongs to the next
                        # round — pre-action narration is not the answer.
                        output_text = ""
                    elif etype == "tool_result":
                        _record_observation(observations, event, pending_writes)
                        result_data = event.get("result", "")
                        result_name = str(_event_field(event, "name", "") or "")
                        if result_name:
                            ok, preview = _progress_result(result_data)
                            payload_out: dict[str, Any] = {
                                "phase": "result",
                                "tool": result_name,
                                "ok": ok,
                                "preview": preview,
                            }
                            _dur = _event_field(event, "duration_ms")
                            if isinstance(_dur, (int, float)):
                                payload_out["duration_ms"] = _dur
                            await _emit_child_progress(payload_out)
                        budget_error = _spend(budget, result_data if isinstance(result_data, str) else "")
                        if budget_error:
                            logger.warning(
                                "Subagent %s budget exhausted: %s",
                                contract.name, budget_error,
                            )
                            break
                    elif etype == "done":
                        saw_done = True
                    elif etype == "error":
                        # Only a fatal error fails the turn (ADR-0044); a
                        # recoverable one must not abandon the child mid-turn.
                        error_message = str(_event_field(event, "message") or "turn failed")
                        if not _event_field(event, "recoverable", True):
                            saw_fatal_error = True
        except FirstTokenTimeout:
            # A stalled first token is its own failure, handled (and worded) by the caller;
            # it subclasses TimeoutError, so without this it would read as a contract deadline.
            raise
        except asyncio.TimeoutError:
            timed_out_mid_run = True
            error_message = error_message or (
                f"contract deadline reached after {contract.timeout_seconds:.0f}s")

        success, output_text, error = _child_verdict(
            saw_done=saw_done, saw_fatal_error=saw_fatal_error,
            error_message=error_message, budget_error=budget_error,
            output_text=output_text, last_nonempty_round=last_nonempty_round)
        if timed_out_mid_run and not budget_error:
            # Keep the partial round: the parent synthesizes from findings,
            # and a bare "[INCOMPLETE]" throws the whole attempt away.
            note = (f"[TIMED OUT] contract deadline reached after "
                    f"{contract.timeout_seconds:.0f}s")
            if tool_calls_log:
                last_tool = tool_calls_log[-1].get("name", "none") \
                    if isinstance(tool_calls_log[-1], dict) else "none"
                note += (f" — made {len(tool_calls_log)} tool calls"
                         f" — last tool: {last_tool}")
            partial = last_nonempty_round.strip()
            output_text = f"{partial}\n{note}" if partial else note
            error = error or note
        return {
            "success": success,
            "output": output_text,
            "error": error,
            "files_changed": written_paths(observations),
            "iterations_used": engine_iterations,
            "observations": observations,
            "messages": runtime_session.get("messages", []),
            "overhead_chars": self._overhead_chars(self._agent_runtime, runtime_session),
            "timed_out": timed_out_mid_run,
        }

    def close(self) -> None:
        """Close cached providers and release resources."""
        for provider in self._provider_cache.values():
            if hasattr(provider, "close"):
                try:
                    provider.close()
                except Exception:
                    pass
        self._provider_cache.clear()

    def _child_principal(self, contract: SubagentContract,
                         effective_tools: list[str]):
        """The narrowed principal this child authorizes as (migration M15).

        P9 built `child_principal` and `ToolExecutor.principal`; this is the
        spawn site they were waiting for. Until now the child core was handed
        the **parent's** executor, whose `principal` is `None`, so every child
        call was authorized as the unbounded local human.

        The parent is resolved by `auth.principal.executor_principal` — the same
        rule the executor uses for its own calls — so a child can never be
        derived from a different principal than its parent's own calls
        authorize as.

        `effective_tools` is passed explicitly rather than left to
        `child_principal` reading `contract.tools`, because by this point
        `_effective_child_tools` has resolved `"all"` (and the permission mode)
        into a concrete list. `child_principal` correctly refuses to *guess* at
        `"all"`; here there is nothing to guess.

        Returns `None` when there is no executor to derive from — a runner
        without one has no authorization layer at all, and the core's own
        no-executor fallback already denies anything but safe reads.
        """
        if self._tool_executor is None:
            return None
        from wisp.auth.principal import child_principal, executor_principal

        workspace = str(getattr(self, "workspace", "") or "")
        parent = executor_principal(
            self._tool_executor, workspace=workspace,
            # `parent_config`, not `_parent_config`. The attribute is set as `self.parent_config`
            # at :140 and read that way at :814, :815, :818, :836 and :837 — this one line was the
            # only underscore, so EVERY subagent run via the runtime raised AttributeError and was
            # retried three times before failing. One character, on the one path no test covers.
            profile=str(getattr(self.parent_config, "profile", None)
                        or "default"))
        return child_principal(parent, contract, capabilities=effective_tools)

    def set_approval_handler(self, handler: Any, auto_verdict: Any = None) -> None:
        """Give children somebody to ask (the CLI's approver), or take it away with None. See `approval_relay`."""
        from wisp.multi_agent.approval_relay import ApprovalBroker

        self._approvals = ApprovalBroker(handler, auto_verdict=auto_verdict) if handler is not None else None

    def _approval_kwargs(self, contract: SubagentContract) -> dict[str, Any]:
        """`approval_handler=` for this child's turn, or nothing: a child with no approver is refused, which is also what its contract's `auto_approve` is for.

        Whom it asks: the orchestrator's own approver (the CLI) if there is one, else the approver of the turn that started it (the server, the TUI)."""
        from wisp.multi_agent.approval_relay import current_turn_broker

        broker = self._approvals or current_turn_broker()
        if broker is None or getattr(contract, "background", False):
            return {}
        return {"approval_handler": broker.for_child(contract.name)}

    def _served_model(self) -> str:
        """The model the parent turn serves when its setting is empty ("the first model the provider serves"): `_create_core` resolves it for the parent
        only, so a child that inherited the empty string made the provider answer 400 "model field is required". Same authority, same answer; "" when it
        cannot be resolved, which is the behaviour before this."""
        try:
            from wisp.provider_catalog import resolve_selection
            return str(resolve_selection(self.parent_config).suggested or "")
        except Exception:
            logger.debug("could not resolve the parent's unset model for a child", exc_info=True)
            return ""

    def _may_spawn(self, contract: SubagentContract) -> bool:
        max_depth = getattr(getattr(self, "parent_config", None), "max_subagent_depth", 2)
        return child_may_spawn(int(getattr(contract, "_subagent_depth", 0) or 0),
                               max_depth if isinstance(max_depth, int) else 2)

    def _build_child_config(self, contract: SubagentContract, workspace: str) -> WispConfig:
        """Clone the parent config with optional per-subagent overrides."""
        child = self.parent_config.replace(
            model=contract.model or self.parent_config.model or self._served_model(),
            workspace=workspace,
            auto_approve=contract.auto_approve,
            max_context_tokens=contract.max_tokens or self.parent_config.max_context_tokens,
            max_iterations=contract.max_iterations,
        )
        # Stamp nesting position so a subagent's own spawn/fanout calls inherit
        # its depth instead of resetting to 0 (unbounded recursion guard).
        object.__setattr__(child, "_subagent_depth", int(getattr(contract, "_subagent_depth", 0) or 0))
        object.__setattr__(child, "_subagent_branch_count", int(getattr(contract, "_subagent_branch_count", 0) or 0))
        return child

    @staticmethod
    def _overhead_chars(source: Any, session: Any) -> int:
        """The fixed per-call overhead (system prompt + tool schemas) in characters, or 0 when ``source`` cannot say.

        Spend accounting must never fail a run that already succeeded, so any error here degrades to 0.
        """
        probe = getattr(source, "prompt_overhead_chars", None)
        if probe is None:
            return 0
        try:
            return max(0, int(probe(session)))
        except Exception:
            logger.debug("prompt overhead probe failed", exc_info=True)
            return 0

    def _estimate_spend(self, messages: list[dict], overhead_chars: int = 0) -> tuple[int, int]:
        """Estimate ``(input_tokens, output_tokens)`` the provider was actually sent and returned.

        The reconstruction is `wisp.core.spend.estimate_spend` (one function, shared with the parent's telemetry); this
        method only supplies the ruler from the parent config.
        """
        from wisp.core.spend import estimate_spend

        return estimate_spend(messages, overhead_chars,
                              chars_per_token=getattr(self.parent_config, "chars_per_token", 4))

    def _estimate_tokens(self, messages: list[dict]) -> tuple[int, int, int]:
        """Estimate token count from message history.

        Returns (input_tokens, output_tokens, total_tokens).
        Uses tiktoken for accurate counting when available, falls back to
        model-specific char ratios (claude=3.5, gpt=4, gemini=3, default=4).
        """
        from wisp.infra.token_counter import TokenCounter

        model = getattr(self.parent_config, "model", "") or ""
        chars_per_token = getattr(self.parent_config, "chars_per_token", 4)
        counter = TokenCounter(chars_per_token=chars_per_token)

        input_chars = 0
        output_chars = 0

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "") or ""
            text = content if isinstance(content, str) else str(content)

            if role in ("user", "system", "tool"):
                input_chars += len(text)
            elif role == "assistant":
                output_chars += len(text)
                for tc in msg.get("tool_calls", []) or []:
                    func = tc.get("function", {})
                    args = func.get("arguments", "")
                    output_chars += len(args) if isinstance(args, str) else len(str(args))

        # Use tiktoken if model is known for total count, char ratio for split.
        # Tool call args already accounted in char computation above.
        input_tokens = counter.estimate_chars(input_chars)
        output_tokens = counter.estimate_chars(output_chars)
        if model:
            parts: list[str] = []
            for m in messages:
                content = m.get("content", "") or ""
                if isinstance(content, str):
                    parts.append(content)
                for tc in m.get("tool_calls", []) or []:
                    func = tc.get("function", {})
                    args = func.get("arguments", "")
                    if isinstance(args, str):
                        parts.append(args)
            full_text = "".join(parts)
            tiktoken_total = counter.count(full_text, model=model)
            if tiktoken_total > 0:
                # Sanity check: tiktoken total should be in same ballpark
                char_total = input_tokens + output_tokens
                if char_total > 0 and abs(tiktoken_total - char_total) / char_total > 0.5:
                    # Large discrepancy — tiktoken disagrees with char ratio.
                    # Use tiktoken total, split proportionally.
                    total_chars = input_chars + output_chars
                    if total_chars > 0:
                        input_tokens = max(0, int(tiktoken_total * input_chars / total_chars))
                        output_tokens = max(0, tiktoken_total - input_tokens)

        return input_tokens, output_tokens, input_tokens + output_tokens

    @staticmethod
    async def _emit(
        callback: Any,
        task_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        """Emit a progress event via the callback."""
        event = OrchestratorEvent(
            task_id=task_id,
            event_type=event_type,
            payload=payload,
        )
        try:
            if asyncio.iscoroutinefunction(callback):
                await callback(event)
            else:
                callback(event)
        except Exception as e:
            logger.warning("Progress callback failed for %s: %s", task_id, e)

    @staticmethod
    def _compress_output(text: str, max_chars: int, reason: str) -> str:
        """Compress output to fit within max_chars while preserving key content.

        Strategy (preserves the most useful information for the parent agent):
        1. Keep the first section (problem statement / summary)
        2. Keep all code blocks (truncated if individually too long)
        3. Keep headings and bullet points
        4. Keep the last section (final conclusions / file list)
        5. Fill remaining budget with prose from the middle
        """
        if len(text) <= max_chars:
            return text

        import re

        # Reserve space for the truncation notice
        notice = f"\n\n[OUTPUT COMPRESSED: {reason}. Original: {len(text)} chars.]"
        budget = max_chars - len(notice)
        if budget < 200:
            # Small budget (can be negative when the notice itself exceeds
            # max_chars): keep as much original text as fits alongside the
            # notice, then hard-cap so output never exceeds max_chars.
            keep = max(0, budget)
            return (text[:keep] + notice)[:max_chars]

        # Split into sections by markdown headers
        sections = re.split(r'(\n#{1,4}\s+.+)', text)
        # Reassemble sections with their headers
        chunks: list[tuple[str, str]] = []  # (header, body)
        current_header = ""
        current_body = ""
        for part in sections:
            if re.match(r'\n#{1,4}\s+', part):
                if current_body or current_header:
                    chunks.append((current_header, current_body))
                current_header = part.strip()
                current_body = ""
            else:
                current_body += part
        if current_body or current_header:
            chunks.append((current_header, current_body))

        # If no sections found, fall back to beginning + end
        if len(chunks) <= 1:
            keep_start = int(budget * 0.6)
            keep_end = int(budget * 0.3)
            return text[:keep_start] + "\n...\n" + text[-keep_end:] + notice

        # Prioritize: first section, last section, code blocks, headings
        result_parts: list[str] = []
        used = 0

        # Always keep first section (context/summary)
        first_header, first_body = chunks[0]
        first_text = (first_header + "\n" + first_body).strip()
        if len(first_text) > budget * 0.4:
            first_text = first_text[:int(budget * 0.4)] + "..."
        result_parts.append(first_text)
        used += len(first_text)

        # Always keep last section (conclusions/files)
        if len(chunks) > 1:
            last_header, last_body = chunks[-1]
            last_text = (last_header + "\n" + last_body).strip()
            if len(last_text) > budget * 0.3:
                last_text = last_text[:int(budget * 0.3)] + "..."
            if used + len(last_text) < budget:
                result_parts.append("...\n" + last_text)
                used += len(last_text) + 4

        # Fill remaining budget with middle sections, prioritizing code blocks
        remaining = budget - used - 10  # 10 for separators
        if remaining > 100 and len(chunks) > 2:
            middle_chunks = chunks[1:-1]
            # Sort by code block presence (code-heavy sections first)
            def _has_code(chunk):
                return "```" in chunk[1]
            middle_chunks.sort(key=_has_code, reverse=True)

            middle_parts: list[str] = []
            for header, body in middle_chunks:
                chunk_text = (header + "\n" + body).strip()
                if used + len(chunk_text) < budget:
                    middle_parts.append(chunk_text)
                    used += len(chunk_text) + 4
                else:
                    # Truncate this chunk
                    fits = budget - used - 10
                    if fits > 50:
                        middle_parts.append(chunk_text[:fits] + "...")
                        used += fits + 4
                    break

            if middle_parts:
                # Re-sort middle parts by original order
                result_parts.insert(1, "\n...\n".join(middle_parts))

        return "\n...\n".join(result_parts) + notice

    @staticmethod
    def _compact_args(args: dict) -> str:
        """One-line preview of tool arguments."""
        key = next(iter(args), None)
        if key is None:
            return "..."
        val = args[key]
        s = str(val)
        if len(s) > 60:
            s = s[:60] + "..."
        return f"{key}={s}"

    @staticmethod
    def _extract_files_changed(text: str) -> list[str]:
        """Paths a child's text names (a claim, not evidence; see `wisp.multi_agent.handback.claimed_files`)."""
        from wisp.multi_agent.handback import claimed_files

        return claimed_files(text)
