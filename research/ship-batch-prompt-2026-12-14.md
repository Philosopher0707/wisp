# Ship-batch prompt — wisp capability-audit fix campaign (2026-12-14)

**Paste the fenced block below into a fresh WorkMate/Claude session.** It is
self-contained: the next agent needs nothing from this conversation. The work
is already implemented and committed node-by-node on branch
`fix/capability-audit-gaps` (worktree `~/dev/wisp-auditfix`, 13 commits over
`deb9dd8`); this prompt verifies that claim and freezes it.

## What shipped (evidence, not claims)

| Node | Commit | Fix |
|---|---|---|
| kb-bootstrap | `72b4d90` | Audit report + session record + lessons + project graph |
| f0 | `cc85024`, `9e4edc0` | Cherry-picks: `DENIAL_NO_APPROVER` gate stamp; MCP test HOME isolation |
| F1 | `fb477bb` | Sandbox `TierUnavailable` failover (pty/docker cannot-start) |
| F2 | `32d2eff` | Secret scrub at persistence boundary (blob + journal) |
| F3 | `250a980` | Crash-resume dangling tool_call repair; journal-first `reconstruct()` in production |
| F4 | `ee8df64` | MCP stdio deadline (`timeout_seconds`), wedged server disconnected |
| F5 | `2bec299` | Subagent isolation degradation stamped on result + output |
| F6 | `7732a1b` | Compaction knobs wired; doctor names setting source |
| F7 | `156c1b6` | Binary refusal in text tools; atomic writes; CRLF pinned |
| F8 | `7abc083`, `7106c2b` | Full-gate reconciliation (99→65 failures, 46 fixed); registers regenerated; `derive_register` refuses under wrong interpreter |

Full-gate baseline facts: 11,424 collected; audit run 99 failures stopped at
~80%; F8 run 65 failures at same stop point; remaining 65 are pre-existing
env/pty clusters (pty table exhaustion in sandbox), not branch-introduced.
Direct-pty tests skip on allocation probe when the host table is exhausted.

## The prompt (copy verbatim)

```
Verify and freeze the wisp capability-audit fix campaign. Do not implement
anything new; do not merge; do not push. Report only what the commands show.

Workspace: ~/dev/wisp-auditfix (git worktree of ~/dev/wisp).
Branch: fix/capability-audit-gaps. Base: deb9dd8.
Interpreter: ~/.venvs/wisp/bin/python (Python 3.12). Never system python3
for code/tests — the tree needs >=3.11 (see pyproject.toml).

1. State check (must all hold, else STOP and report):
   - `git -C ~/dev/wisp-auditfix branch --show-current` → fix/capability-audit-gaps
   - `git -C ~/dev/wisp-auditfix status --porcelain` → empty (clean tree)
   - `git -C ~/dev/wisp-auditfix log --oneline deb9dd8..HEAD` → exactly the
     13 commits listed in research/ship-batch-prompt-2026-12-14.md
   - `python3 scripts/workflow.py next` (from the worktree) → nothing ready

2. Targeted verification (run exactly these; all must pass):
   ~/.venvs/wisp/bin/python -m pytest \
     tests/test_sandbox_failover_pty_unavailable.py \
     tests/test_secret_at_rest.py \
     tests/test_crash_resume_dangling_toolcall.py \
     tests/test_mcp_stdio_timeout.py \
     tests/test_subagent_isolation_degraded.py \
     tests/test_config_truth.py \
     tests/test_text_tools_binary_crlf_atomic.py \
     tests/test_tools.py tests/test_write_verify.py \
     tests/test_approval_loop.py -k no_approver \
     tests/test_mcp.py \
     -q -p no:cacheprovider
   ~/.venvs/wisp/bin/python -m pytest \
     tests/test_resume_recovery_and_billing_errors.py \
     tests/test_session_reconstruction.py \
     tests/reliability/test_killpoints.py \
     tests/reliability/test_register_pins.py \
     tests/security/ tests/gates/test_gate_seam.py \
     -q -p no:cacheprovider
   ~/.venvs/wisp/bin/python -m ruff check wisp tests/test_sandbox_failover_pty_unavailable.py tests/test_secret_at_rest.py tests/test_crash_resume_dangling_toolcall.py tests/test_mcp_stdio_timeout.py tests/test_subagent_isolation_degraded.py tests/test_config_truth.py tests/test_text_tools_binary_crlf_atomic.py
   ~/.venvs/wisp/bin/python scripts/derive_register.py --check
   env -u PYTHONPATH ~/.venvs/wisp/bin/python scripts/derive_current_flags.py --check
   env -u PYTHONPATH ~/.venvs/wisp/bin/python scripts/derive_current_authorities.py --check
   env -u PYTHONPATH ~/.venvs/wisp/bin/python scripts/derive_current_findings.py --check
   env -u PYTHONPATH ~/.venvs/wisp/bin/python scripts/derive_current_open_items.py --check

3. Wrong-interpreter refusal (the F8 lesson — must refuse, page untouched):
   python3 scripts/derive_register.py --write   (system python3, 3.9)
   → expect exit 2 and "unparseable file(s) skipped" naming
     wisp/approval_state.py and wisp/core/session.py; register.md unchanged
     (`git status --porcelain register.md` empty afterwards).

4. Freeze (only if 1–3 all pass):
   - Append one dated session record to
     knowledge/session-2026-12-14-capability-audit.md: the ship-batch
     verification ran, commands + results (pass counts, refusal transcript),
     final HEAD sha. Do NOT edit CONTEXT.md (another tool pins it by line).
   - Append any new hurdle to AGENTS_LEARNING.md in the same format
     (date · what · cause · rule now · [checked: <test>]).
   - Commit exactly those two files:
     git add knowledge/session-2026-12-14-capability-audit.md AGENTS_LEARNING.md
     git commit -m "docs(ship): capability-audit campaign ship-batch verification record"
   - Report: 13+1 commits on fix/capability-audit-gaps, verification results,
     and the two remaining owner decisions (merge/push gates; disposition of
     the other 14 feat/wisp-tui-unique commits). Nothing pushed, nothing merged.

Boundaries: no code edits, no test edits, no register regeneration beyond
--check, no merge, no push, no branch deletion. If any command in steps 1–3
fails, STOP, show the output, change nothing.
```

## After the freeze commit

Owner decisions still open (not part of the prompt):

1. **Merge gate:** merge `fix/capability-audit-gaps` into `global-main`
   (`~/dev/wisp-global`) — and only then update the live copy. `wisp-global`
   was deliberately untouched throughout.
2. **Push gate:** push the branch / open a PR (repo `Philosopher0707/wisp`? —
   confirm remote before pushing; `~/dev/wisp` origin is the reference).
3. **feat/wisp-tui residue:** 14 unique commits on `~/dev/wisp`
   (fleet-workers feature line, register regeneration, review docs) were
   *not* salvaged — only `6c0e302` and `0f54caf` were cherry-picked. Owner
   decides their disposition; nobody deletes them silently.
4. **Live config:** `WISP_TOOL_PROFILE=full` in `~/.config/wisp/.env:13` left
   as-is (now visible via doctor's `profile_source`). Changing it is the
   owner's call.
