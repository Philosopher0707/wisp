"""F5 (capability-audit Risk 5a): isolation degradation must be visible.

Asking for a worktree and silently getting the shared workspace (non-git
workspace, or git failing) at INFO log level means a mutating child wrote
straight into the parent tree while every consumer believed it was
isolated. The degradation is designed — but it must be *surfaced* on the
result, machine-readably and in the output the parent model reads.

Contract:
* requested-but-degraded isolation sets ``result.isolation_degraded``
  (bool) and ``result.isolation_note`` (reason), and appends an
  ``[ISOLATION DEGRADED]`` note (via the module constant) to output;
* successful isolation leaves both unset and no note;
* deliberately unisolated contracts (default) are NOT flagged — only
  requested-and-lost isolation is a degradation.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from wisp.multi_agent.subagent_orchestrator import (
    ISOLATION_DEGRADED,
    ISOLATION_DEGRADED_NOTE,
    SubagentOrchestrator,
)
from wisp.multi_agent.task import SubagentContract, SubagentResult


def _orchestrator(tmp_path, *, worktree_error: str | None = None):
    from wisp.config import WispConfig

    config = WispConfig().replace(
        workspace=str(tmp_path), model="mock-model",
        subagent_pool_size=2, max_spawns_per_session=64,
        subagent_token_budget=10_000_000,
    )
    orch = SubagentOrchestrator(config=config, workspace=tmp_path)
    if worktree_error is not None:
        async def _boom(name):
            raise RuntimeError(worktree_error)

        orch._worktree_mgr.create = _boom  # type: ignore[method-assign]
    # The child run itself: fake a successful runner.
    async def _fake_run(**kwargs):
        return SubagentResult(task_id=kwargs["contract"].name, success=True,
                              output="child work done")

    orch._runner.run = _fake_run  # type: ignore[method-assign]
    orch._fire_subagent_hook = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return orch


def _contract(name: str = "worker", *, isolated: bool) -> SubagentContract:
    return SubagentContract(
        name=name, task="edit the widget", role="generalist",
        worktree_isolated=isolated, tools=["read_file", "write_file"],
    )


@pytest.mark.asyncio
async def test_requested_isolation_lost_in_nongit_workspace_is_surfaced(tmp_path):
    # tmp_path is not a git repo: real _resolve_worktree degrades.
    orch = _orchestrator(tmp_path)
    result = await orch.run(_contract(isolated=True))
    assert result.success is True
    assert result.isolation_degraded is True
    assert result.isolation_note, "reason must be recorded"
    assert ISOLATION_DEGRADED in result.output


@pytest.mark.asyncio
async def test_requested_isolation_lost_by_git_failure_is_surfaced(tmp_path):
    orch = _orchestrator(tmp_path, worktree_error="git worktree add exploded at /secret/path")
    result = await orch.run(_contract(isolated=True))
    assert result.success is True
    assert result.isolation_degraded is True
    assert result.isolation_note == ISOLATION_DEGRADED_NOTE
    assert "/secret/path" not in result.isolation_note
    assert "/secret/path" not in result.output
    assert ISOLATION_DEGRADED in result.output


@pytest.mark.asyncio
async def test_successful_isolation_leaves_result_clean(tmp_path, monkeypatch):
    orch = _orchestrator(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()

    async def _create(name):
        return wt

    async def _patch(path):
        return ""

    async def _cleanup(path):
        return None

    orch._worktree_mgr.create = _create  # type: ignore[method-assign]
    orch._worktree_mgr.get_patch = _patch  # type: ignore[method-assign]
    orch._worktree_mgr.cleanup = _cleanup  # type: ignore[method-assign]
    orch._worktree_mgr.detect_files_changed = AsyncMock(return_value=[])  # type: ignore[method-assign]
    result = await orch.run(_contract(isolated=True))
    assert result.success is True
    assert result.isolation_degraded is False
    assert not result.isolation_note
    assert ISOLATION_DEGRADED not in result.output


@pytest.mark.asyncio
async def test_unisolated_by_default_is_not_a_degradation(tmp_path):
    orch = _orchestrator(tmp_path)
    result = await orch.run(_contract(isolated=False))
    assert result.success is True
    assert result.isolation_degraded is False
    assert ISOLATION_DEGRADED not in result.output
