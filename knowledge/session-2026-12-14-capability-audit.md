# Session 2026-12-14 — Wisp Capability & Reality Audit + fix campaign start

Search: capability audit, reality audit, deb9dd8, wisp-global divergence, feat/wisp-tui,
fix/capability-audit-gaps, wisp-auditfix, pty exhaustion, NO_APPROVER, secret at rest.

## What this session did (observed)

1. **Owner redirected the audit target** from `my-agent` to **Wisp** mid-session
   ("ye wisp codebase k liya karna hai"). Evidence standard set by owner: docs/comments are
   claims; only code paths, existing E2E tests, and live verification count. No code edits
   during the audit; fixes only after explicit approval ("start the workflow nodes and start
   executing and fix all the gaps").
2. **Audit executed** on `~/dev/wisp-global` @ `deb9dd8` (branch `global-main`): doctor 6/8
   degraded; 11,424 tests collected; background run stopped at ~80% with 99 failures logged;
   two clusters solo-re-verified (pty exhaustion, MCP HOME leak). Full report:
   `research/wisp-capability-reality-audit-2026-12-14.md` (this worktree).
3. **Divergence audit:** `~/dev/wisp` sits on `feat/wisp-tui` @ `6c0e302` (2026-11-28), which is
   **not an ancestor** of `deb9dd8` (384 commits of global-main not in it; 16 unique commits in
   it). Two of those 16 apply cleanly to `deb9dd8` (`git apply --check` rc=0 both) and are
   salvaged, not merged wholesale:
   - `6c0e302` — core: gate stamps `DENIAL_NO_APPROVER` when no handler is available (+ regression test).
   - `0f54caf` — test(mcp): isolate HOME in the five empty-config tests (fixes 5 live failures).
   The other 14 (fleet workers feature line, register regeneration, review docs) are **owner's
   call** — not salvaged silently, not deleted. `wisp-global` itself stays untouched (it is what
   the `wisp` command runs).
4. **Live-config facts established:** `~/.config/wisp/.env:13` sets `WISP_TOOL_PROFILE=full`
   (hence doctor's 54-tools warning vs code default `core`/11). `WISP_SANDBOX` unset → auto
   (Docker absent → PTY tier). Provider = nvidia `nemotron-3-ultra-550b-a55b`.
5. **Fix campaign started:** worktree `~/dev/wisp-auditfix`, branch `fix/capability-audit-gaps`,
   base `deb9dd8`; project graph via `init_project_graph.py`; plan in `plan/workflow.json`
   (nodes: kb-bootstrap → f0-cherry-picks → f1-sandbox-failover / f2-secret-at-rest /
   f3-crash-resume / f4-mcp-timeout / f5-isolation-signal / f6-config-truth →
   f7-binary-crlf-atomic → f8-full-gate). `commit` gate approved by owner 2026-12-14;
   merge/push remain gated. Other live session: `my-agent` fixes in
   `~/active/my-version-merge` — unrelated, untouched.

## State / next

- **Next node:** `f0-cherry-picks` (after kb-bootstrap commits).
- **Baseline failure set:** 99 failures in the stopped run
  (`/tmp/wisp-audit-pytest.log` on the audit host; env clusters dominate — pty exhaustion,
  MCP HOME leak). Node `f8-full-gate` diffs against this set.
- **Owner decisions pending (board):** merge/push gates; whether the remaining 14
  `feat/wisp-tui`-unique commits (incl. the fleet-workers line) get a disposition;
  `WISP_TOOL_PROFILE=full` is operator-set in `.env` — left as-is (owner's choice, now visible).

## Hurdles hit today (full entries in AGENTS_LEARNING.md)

- Sandbox pty exhaustion made an entire test cluster fail with a production-identical signature
  (`pty unavailable`) — env cause, code-shaped failure; the router's exception-only failover is
  the real bug (Risk 1).
- Test hermeticity leaks into the real `~/.config/wisp` (MCP config discovery; agent_memory
  summaries) — tests pass on clean machines, fail/pollute on the owner's.
- `rtk` differences: bare `pytest` prints misleading summaries in this environment; raw
  invocation (`~/.venvs/wisp/bin/python -m pytest`) used for baseline evidence.

## Ship-batch (2026-12-14, F8 close)

- **Source of truth for the freeze step:** `research/ship-batch-prompt-2026-12-14.md`
  (fenced prompt + the 13-commit table). Paste it into a fresh session to
  verify-then-freeze; it needs nothing from this conversation.
- **State at handoff:** branch `fix/capability-audit-gaps`, clean tree,
  13 commits over `deb9dd8`, `workflow.py next` → nothing ready. All nodes
  done: kb-bootstrap, f0, F1–F8.
- **F8 tail-fix after the gate commit:** `7106c2b` — `derive_register.py`
  refuses under an interpreter that cannot parse the tree (system 3.9
  silently skipped `session.py`/`approval_state.py` → 314 vs correct 315
  raise sites; `_unparse()` structural names; refusal names the files).
- **Still gated (owner):** merge into `global-main`, push/PR, disposition of
  the 14 non-salvaged `feat/wisp-tui` commits, `WISP_TOOL_PROFILE=full`
  left as-is (now doctor-visible).
