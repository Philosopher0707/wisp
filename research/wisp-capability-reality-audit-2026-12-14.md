# Wisp — Capability & Reality Audit (2026-12-14)

**Target:** `deb9dd8` (`global-main`, 2026-12-10) — the copy the `wisp` command runs
(`~/dev/wisp-global`). **Method:** read-only code-path tracing + live test execution; docs and
comments treated as claims, not evidence. The fix campaign for this report runs on branch
`fix/capability-audit-gaps` (worktree `~/dev/wisp-auditfix`) per `plan/workflow.json`.

**Baseline observed 2026-12-14:** `wisp doctor` → 6/8 ok, degraded (tool_profile=full warning;
audit chain historical break at entry 1848 — evidence, never rewrite). Suite: **11,424 tests
collected**; background run reached ~80% before the auditor stopped it (a terminal test drives a
real spinner loop); **99 failures** in the completed portion — clusters in §3.

Status key: **VERIFIED E2E** = a test drives the real path incl. the failure case ·
**UNIT-ONLY** = fakes/mocks only · **FRAGILE** = works, with a visible weakness ·
**MISSING** = no production code path reaches it.

---

## 1. Capability Matrix

### Pillar 1 — Core Agent Loop & Model Client

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| Streaming with stall deadlines | VERIFIED (unit) | `wisp/core/provider_stream.py:241-269`; wired `stateless.py:2486-2498` | 90 s first-token/chunk defaults (`stateless.py:2422,2428`), env-tunable; provider-declared healthy silence honoured (`provider_stream.py:116-120`). Mid-stream stall after partial output ends with an explicit truncation notice (`:380-391`) |
| Tool-call assembly from deltas | UNIT-ONLY | `wisp/providers/openai.py:319-320,370-401` | Per-index accumulation; unparseable accumulated args → `{"_raw": raw}` placeholder. No live-model proof in CI (live E2E opt-in only) |
| Malformed tool-JSON recovery | UNIT-ONLY (partial) | `providers/openai.py:387-389`; `stateless.py:258`, `_validate_tool_args:2513ff` | No JSON repair. Truncated args for non-`write_file` tools → honest host-failure (`CAPABILITY_MISSING`, ADR-0052), not schema blame. `write_file` salvages `_raw` as candidate, completion-gated |
| Retry/backoff on 429/5xx/timeout | VERIFIED (unit) | `provider_stream.py:183-495`; `providers/openai.py:224-227` (`retry_status=False`) | Bounded `max_attempts` (default 3, `WISP_STREAM_ATTEMPTS`); jittered backoff; 429 spaced 3 s×attempt; server `Retry-After` honoured ≤30 s then honest refusal (`:442-449`). No retry after meaningful output (would duplicate). Circuit breaker built when config present (`stateless.py:392-405`) |
| Mid-stream cancellation — history validity | **FRAGILE** | Cancellation propagates (`provider_stream.py:250-263`); graceful path synthesizes via `runtime.py:1024` finally → `_exchange_parts:80-260` | Graceful cancel: placeholder `TOOL_RESULT` journaled (`[no result recorded before turn ended]`), transcript valid. **SIGKILL: finally never runs** — journal can hold `TOOL_CALL` with no `TOOL_RESULT` (contiguous seq, no gap) → recovery accepts it → provider-invalid transcript. `Session.unresolved_actions()` (`session.py:455-470`) detects it; no recovery path calls it |
| Empty-stream handling | VERIFIED (unit) | `provider_stream.py:123-146,336-495` | Meaningfulness by payload (ADR-0043); bare terminal markers never bless an empty attempt; honest error after retries |

### Pillar 2 — Context, Cache & Session Lifecycle

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| KV-prefix stability across turns | FRAGILE | `stateless.py:1541,1622-1738`; `environment.py:123-140` | Static prompt locally cached, but every turn appends a varying tail: query-specific relevant files, compaction count, **session id**, drained background notifications, live git branch/commit (subprocess per build). Stable within a turn; diverges across turns, capping provider KV reuse at the static block |
| Provider prompt-cache breakpoints | **MISSING** | grep `cache_control` in `wisp/providers/` = none | No Anthropic `cache_control`, no OpenAI cache hints, no Ollama `keep_alive`/`num_ctx` pinning; reuse is implicit server-side and defeated by the row above |
| Tool-schema ordering | FRAGILE | `tools/registry.py:58` literal list; `stateless.py:1430-1447` | Built-ins statically ordered; extension/MCP tools appended in discovery order, never sorted → provider `tools` array can reorder turn-to-turn. No order-pinning test found |
| Compaction trigger | **FRAGILE (dead config)** | `runtime.py:486,1891-1893`; `config.py:238-259,1058-1066` | **Verified:** `auto_compact` and `compact_threshold_tokens` parsed but have **zero consumers** in `wisp/`. Live trigger is purely `len(messages) > 50`, keep = 25. `WISP_AUTO_COMPACT=false` changes nothing |
| Compaction preserves task/plan | FRAGILE | `runtime.py:1902-1955`; `core/compaction.py`; `composition.py:238` | LLM summarization ON by default in production (session-model fallback). Structural preserve: system messages + harness record (last 5 asks ≤240 chars, ≤40 files, ≤12 verify runs). **Not** preserved: plan/todo state, acceptance criteria, goal state (flags OFF → no records exist). No test asserts a structured goal survives mid-task compaction |
| Session resume after crash/exit | **MISSING (journal-first unreachable)** | `session_repo.py:140-241` vs all consumers | **Verified by grep:** `SessionRepository.reconstruct()` / `reconstruction_source()` have **zero production callers**; every resume loads the blob (`runtime.py:510`, SDK, subagent resume). Journal-first logic (gap refusal, `_journal` salvage) is exercised only by tests |
| Crash-mid-turn recovery (live) | FRAGILE | `runtime.py:588-593,1849-1880` | At next `run_turn`, incomplete last turn → journal replay iff no `ReplayDivergence` and no gap; else keep blob + log. Does not salvage journal-only records; does not check dangling tool calls. Clean-exit resume never consults the journal |
| Mid-turn incremental journaling | VERIFIED E2E | `runtime.py:933-960`; `tests/reliability/test_killpoints.py` | Closed exchanges flushed as they close; real-SIGKILL harness (`test_kp_session_midtool_then_killed`) proves journal survives |
| Corrupt WAL/DB boot | UNIT-ONLY | `infra/store.py:30,42-196` | Quarantine ladder; boot never crashes on sqlite errors. No test for this path found in this pass |
| Durable flags default ON | VERIFIED (code) | `config.py:1181-1195` | `durable_runs`, `session_event_fidelity`, `turn_journal`, `turn_spans`, `proposal_boundary` default True; governance flags (`record_verdict`, `task_graph`, `recovery_ladder`, `goal_state`, `stagnation_gate`, `acceptance_gate`, `turn_criteria_source`) default **False** |
| Session listing UX | UNIT-ONLY | `session_cmds.py`; `store.py:564-597` | Blob-table only, limit 10, short id shown while hint wants full id; no `--resume` on REPL (`-S/--session`); journal-only sessions can be invisible |

### Pillar 3 — Tool Surface & Editing Reliability

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| Large-file read | VERIFIED (unit) | `tools/filesystem.py:28-69`; `_utils.py:70` | 50 MB cap, offset/limit, header states total/showing. Default limit 1,000,000 lines = whole file into context |
| Binary files | FRAGILE | `tools/_utils.py:358-364` (`errors="replace"`) | No binary detection/refusal; binary decoded with replacement chars as "text"; editing such a file re-encodes and corrupts bytes silently |
| Non-ASCII/UTF-8 edits | VERIFIED (unit) | `wisp/diff.py:61-232,647-666` | NFKC fuzzy match with original-index mapping; uniqueness in normalized space (ambiguous refused); fuzzy replacements re-verified before apply |
| Line endings (CRLF) | FRAGILE | `diff.py:413` `normalize_to_lf` | Edits normalize to LF; CRLF restoration on write-back **not confirmed** in this pass — needs the round-trip drill |
| Edit ambiguity | VERIFIED (unit) | `diff.py:647-655` | Ambiguous match refused |
| Atomic writes | FRAGILE | `tools/_utils.py:365-397` | `O_NOFOLLOW` single-fd write loop; **no temp-file+rename** — crash mid-write truncates the target. Checkpoint is the only net |
| Checkpoint before mutation | VERIFIED (unit) | `tools/filesystem.py:120-146,224-271,317-368`; `tools/checkpoints.py` | Hooked in write/edit/edit_multi; checkpoint dropped when the mutation fails |
| Shell timeouts | VERIFIED | `sandbox/router.py:135-185`; `sandbox/__init__.py:411-477` | Default 60 s (max 3600); timeout **and** cancellation kill the process group (SIGKILL) and keep partial output |
| Huge stdout truncation | VERIFIED (unit) | `tools/_utils.py:77-97`; `tools/bash.py:_format_bash_output` | 50,000-char cap, head+tail, omission announced; exit code on top (truncation-proof); PTY tier keeps draining past cap so exit status is known |
| Pipeline exit masking | VERIFIED (unit) | `tools/bash.py:36-73` | `PIPESTATUS` epilogue surfaces masked stage failures; SIGPIPE excluded |
| Orphaned shell children | FRAGILE | `jobs/supervisor.py:27-110`; `jobs/procs.py:59`; `jobs/spawn.py:39` | Background-job path: descendant snapshot before cancel, group kill, on-disk pid registry, `reap_lost()` at next spawn. Plain `run_bash`: cleaned only on that call's timeout/cancel; SIGKILL of wisp orphans them (no startup sweep found) |
| MCP connectivity (stdio) | UNIT-ONLY + hang risk | `mcp/manager.py:575-607,639-668` | Credential-free env spawn; initialize/tools-list handshake. **No read timeout:** bare blocking `readline()` — a server that accepts and never replies hangs the calling thread forever. No reconnect after mid-call death |
| MCP in production turn | VERIFIED (wired) | `composition.py:173-189`; `extensions/mcp.py` | Shared manager (schemas + dispatch); EXEC-risk MCP tools always approval-gated. Note: `tests/mcp_echo_server.py` referenced by older docs **does not exist** in this tree |
| Tool profile default | **FRAGILE (live ≠ code)** | `tools/profile.py:15` (`DEFAULT_PROFILE="core"`); `config.py:1015-1019` | Code default is `core` (11 tools). **Live doctor reports `profile=full` (54 built-ins, ~8,319 tokens/call)** on this machine — traced after the audit to `WISP_TOOL_PROFILE=full` in `~/.config/wisp/.env:13` (operator-set, invisible in `config.json`) |
| read_only hides vs denies | VERIFIED | `capability_filter.py`; `tool_executor.py:1353-1371` | Visibility filter **and** execution denial; allowlist equality test-pinned |

### Pillar 4 — Subagents & Isolation

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| Spawn/send/wait/cancel tools | VERIFIED (wired) | `tools/subagent_tools.py:27-232`; `multi_agent/background.py` | Wait clamped to the parent-turn deadline |
| Concurrency limit | VERIFIED | `config.py:1090-1091` (default 4, 1–32); `subagent_orchestrator.py:420-422,1177` | Pool semaphore + per-call semaphore; adaptive adjustment under load |
| Session spawn cap | VERIFIED | `config.py:1103-1104` (default **64**, 1–1000); orchestrator `:890-891` | Default is 64/session (not 32), with a 75%-used warning notice on results |
| Background admission caps | VERIFIED | `background.py:29-30` (`MAX_RUNNING_AGENTS=8`, `MAX_FINISHED_ENTRIES=50`) | `prune()` enforced at launch + settle (previously documented-but-uncalled) |
| Worktree isolation | FRAGILE (opt-in, silent degrade) | `subagent_orchestrator.py:690-730`; `task.py:135` (default False) | **Off by default**; read-only roles skip by design. Creation failure (non-git workspace etc.) **falls back to shared workspace at INFO log** — a mutating child then writes directly into the parent tree with no user-visible signal; memoized after first failure |
| Diff/merge-back | VERIFIED (when isolated) | `subagent_orchestrator.py:969-998` | Git patch captured, applied under lock **only on success**; apply failure → result failed with `CHANGES_NOT_APPLIED` note (patch preserved on result). No human diff review before apply |
| Child principal narrowing | VERIFIED | `_runner.py:1014-1051`, stamped `:650,864` | Spawn site passes a narrowed principal derived from the parent's executor principal. (AGENTS.md's "spawn site does not pass one yet" is stale; code wins) |
| Orphan cleanup | FRAGILE | `subagent_orchestrator.py:862-875,1037` (`finally` cleanup); `background.py:628-660`; `composition.py:537` | Graceful cancel/shutdown ✓. **SIGKILL:** finally never runs → `.wisp/worktrees/` dirs leak; no startup sweep found |
| Retry safety | VERIFIED (unit) | `subagent_orchestrator.py:1104-1125` | Auto-retry refused for mutating-capable unisolated tasks; denials never retried via canonical classifier |

### Pillar 5 — Safety, Sandbox & Secret Hygiene

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| Sandbox tier on this host | **BROKEN under pty exhaustion (live-proven)** | `sandbox/router.py:120-122,263-277`; `tools/bash.py:150-207` | Docker absent → PTY tier. `pty.openpty()` failure returns an error **tuple**; router failover triggers only on **exceptions** → no failover, every command returns exit −1. Live on this machine 2026-12-14: `tool_run_bash("echo hello")` → `[exit code: -1] pty unavailable: out of pty devices` (all 16 `/dev/ptyp*` leaked by test runs). 6 `TestToolRunBash` tests fail with the identical signature |
| Explicit-off semantics | VERIFIED | `sandbox/__init__.py:197-211` | `WISP_SANDBOX=off` → host, `reason="explicit"` (no warning spam); unknown values fail closed to auto |
| PTY/Noop filesystem reach | FRAGILE (honest) | `tools/bash.py:188-196` | PTY bounds resources/credentials, **not** filesystem reach; warned per call. No filesystem confinement without Docker |
| Deny rules in full/yolo | VERIFIED | `tool_executor.py:699-880`; `auth/decision.py` | Even in `full`: dangerous-command heuristic first; layered `authorize()` (principal → trust → risk → protected-path L4); invariant gates (default enforce) refuse irreversible command spellings before approval; no-approver ⇒ `DENIAL_NO_APPROVER`, distinguishable from a human "no" |
| Protected paths | VERIFIED | `pathsec.py:33-75`; `auth/decision.py:96-104` | `.wisp/hooks`, `.git/hooks`, `.git/config` refused for mutation on agent + REST + fs-tool paths; boundary-aware matching. `~/.ssh` / `.env` are **not** fragments — protected only by workspace containment |
| Containment / symlink escape | VERIFIED | `pathsec.py:106ff`; `tools/_utils.py:304-397` | realpath containment + `O_NOFOLLOW` TOCTOU-safe opens |
| Secret scrub → model | VERIFIED E2E | `core/tool_result_guard.py:130-180`; seam `stateless.py:1052-1057`; default enforce (`config.py:125-129,1023`) | Real-turn test: a command that *assembles* an `AKIA…` secret never shows it to the model (`tests/gates/test_gate_seam.py:139-147`); scrubber exception → result withheld (fail-closed). Skipped only under `WISP_INVARIANT_GATES=off` |
| Secret scrub → **at rest** | **MISSING** | `infra/store.py:517-545`; `core/session_repo.py:32-76` | **Confirmed gap:** `save_session` dumps `messages` verbatim; journal payloads verbatim. Scrubbing exists at audit (`infra/audit.py:84`), trace (`trace/store.py:28`), telemetry (`mask_text`), diagnostics — **not** at the two transcript stores. Any secret arriving via user paste, assistant text, injected context, or COMPACTED payloads persists raw in `~/.config/wisp/wisp.db`. No test asserts a secret-free session DB |
| Keys in argv/logs | VERIFIED | `tools/bash.py:143,191-245`; `tools/_utils_env.py` | Commands logged via `redact()`; child env credential-stripped on all tiers |

### Pillar 6 — TUI & Terminal Resilience

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| Ctrl+C during stalled turn | VERIFIED E2E (real pty) | `cli/repl.py:640-653` (`core/turn_control.py:20` loop-waking cancel); `tests/test_turn_cancel_pty.py` | Real-pty test: stalled HTTP stub, cancel <1 s, prompt restored, `/exit` prompt (not re-run in this audit — pty exhaustion in the sandbox) |
| SIGTERM | VERIFIED (unit) | `wisp/__main__.py:1085-1099` | Converted to KeyboardInterrupt; reuses the exercised path |
| Crash → terminal restore | FRAGILE | `cli/repl.py:882-891`; `transport/cli.py:1103-1133` | REPL is inline-rendered (takes no raw mode / alt-screen itself — prompt_toolkit owns input), so there is little to corrupt. Monitor bridge restores in `finally` ✓. SIGKILL while the Textual monitor owns the terminal depends on Textual's own handlers; no wisp-level atexit repair found |
| Resize | VERIFIED | `cli/repl.py:618-619,656-662` | SIGWINCH updates cached width |
| Stray stdout/stderr in TUI | VERIFIED | `wisp/__main__.py:66-116` (`_SpinnerAwareHandler`); grep: no `print(` in `core/*.py`/`tool_executor.py` | Spinner line cleared before records; mid-turn logs compacted to one-liners |

### Pillar 7 — Verification & Self-Check Coverage

| Feature | Status | Code Path | Evidence / Exact Gap |
|---|---|---|---|
| Suite + CI | VERIFIED | `.github/workflows/ci.yml`; `pyproject.toml:58-68` | **11,424 tests collected**; CI runs `pytest -m "not live"` + ruff (pyflakes) + strict mypy on spine files |
| Live-model E2E | UNIT-ONLY by construction | `tests/e2e_live*.py` (5 files) | Skip unless `WISP_E2E_LIVE=1` + key; **never in CI** — real provider quirks verified only on manual runs |
| Kill-point harness | VERIFIED E2E | `tests/reliability/test_killpoints.py` | Real SIGKILL at journal/graph/workspace/store boundaries |
| Pty E2E | VERIFIED (exists) | `tests/test_turn_cancel_pty.py`, `test_graph_cancel_pty.py`, `tests/baseline/test_baseline_cli_repl.py` | Real pty drives exist and burn pty devices; baseline carries 4 `xfail(strict)` known defects |
| Mutation testing | **MISSING** | grep `mutmut`/`mutation` in tree = none | No in-repo mutation harness. `reconstruct()` is the standing example: its tests pass while production never calls it |
| Hermeticity | FRAGILE | `tests/conftest.py` fixtures | This audit's run logged repeated writes to the real `~/.config/wisp/agent_memory/sessions.jsonl` from tests (sandbox-denied here with Errno 1; on the owner's machine they succeed and pollute real memory). `test_mcp.py` ×5 fail from the same leak class — a fixed version exists unmerged on `feat/wisp-tui` (`0f54caf`) |
| Skips/xfails | FRAGILE | 37 markers tree-wide | 5 live-E2E files + 4 baseline strict xfails (known defects shipped as expected-failures) + contracts-phase1 debt xfails |

---

## 2. Top 5 Real Risks (blast radius in a real 30-minute session)

1. **`run_bash` silently dead when ptys exhaust; router never fails over.**
   PTY tier returns an error *tuple* on `pty.openpty()` failure; router failover triggers only on
   *exceptions* (`sandbox/router.py:263-277` vs `:120-122`). Every shell command then returns
   exit −1 unexecuted — a total tool outage presenting as "your commands keep failing".
   **Live-proven on this machine 2026-12-14.**
2. **Secrets persist raw in the session DB and journal.**
   Model-facing scrubbing is real and tested, but persistence (`store.py:525`,
   `session_repo.py:42`) writes messages/payloads verbatim. The store the owner definitely
   keeps is the one store with no scrub.
3. **Journal-first resume is dead code; crash recovery accepts dangling tool calls.**
   `reconstruct()` (M2/M4 machinery) has zero production callers. Live recovery
   (`_recover_unfinished_turn`) replays without consulting `unresolved_actions()`. SIGKILL
   between `TOOL_CALL` and `TOOL_RESULT` → provider-invalid transcript → every later request
   400s until the session is discarded. One bad kill poisons the session permanently
   (incremental journaling makes the dangling call *more* likely to be on disk).
4. **MCP stdio call can hang forever.**
   `_send_stdio_request` (`mcp/manager.py:639-668`) blocks on `readline()` with no timeout.
   A wedged MCP server freezes the calling thread indefinitely; no watchdog on that path.
5. **Subagent isolation silently degrades; live tool profile contradicts the code default.**
   Worktree-creation failure → shared-workspace mutation at INFO level (one log line, invisible
   mid-session). Independently, live `tool_profile=full` (54 tools, ~8.3k schema tokens/call)
   vs code default `core` (11 tools) — traced to `WISP_TOOL_PROFILE=full` in
   `~/.config/wisp/.env:13`; every turn pays ~5× schema context and capability reasoning based
   on "core by default" is wrong on this machine.

Honourable mentions: dead compaction config (50-message trigger regardless of knobs); binary
reads decoded with `errors="replace"` (edit = silent corruption); writes not atomic; no
stale-worktree sweep after SIGKILL; extension/MCP schemas unsorted (prefix churn).

---

## 3. Baseline test run (this machine, 2026-12-14)

- `wisp doctor`: 6/8 ok, degraded — `tool_profile` warning (full vs core tokens) and audit-chain
  warning (writers chain correctly; live log has a historical break at entry 1848 — evidence,
  do not rewrite).
- Full suite (`pytest tests`, minus `tests/net`, `tests/jobs`, `tests/baseline`,
  `test_turn_cancel_pty`, `test_toolchain_e2e`): **11,424 collected**; background run stopped by
  the auditor at ~80% (a terminal-rendering test drives a real spinner loop); **99 failures**
  in the completed portion. Clusters re-run individually:
  - **`pty unavailable: out of pty devices`** — environment exhaustion (16 `/dev/ptyp*` leaked
    by hours of pty tests in the sandbox; `pty.openpty()` itself raises). Causes `test_tools.py`
    ×6 (re-run solo: identical signature), gate-seam ×6, pty-sandbox ×6, repl-converge-pty ×6,
    graph-pty ×8, terminal-guard ×2, baseline pty tests. **Not code regressions** — but the
    production failure mode is identical (Risk 1).
  - **`test_mcp.py` ×5** — hermeticity leak: `discover_mcp_configs(tmp_path)` returns the
    owner's real servers from `~/.config/wisp/mcp.json` (re-run solo: still fails). Fixed
    version exists on `feat/wisp-tui` as `0f54caf`; both it and `6c0e302` (NO_APPROVER gate
    stamp) apply cleanly to this base (`git apply --check` rc=0) and are salvaged as graph node
    `f0-cherry-picks`.
  - Remainder (`test_tool_profile` ×5 — passes solo, order/state-dependent; terminal-bench ×5;
    reasoning personas/seam ×6; harness scaffolding ×4; repl-audit-pindown ×4; others) — **not
    individually re-verified** in this pass. Treat "99" as today's host-local red count with
    env-caused clusters dominating; CI may be greener — **unverified**.

---

## 4. Recommended verification plan (run these to prove fixes; see graph nodes f1–f8)

1. **Pty-exhaustion failover drill** — exhaust ptys in a scratch env, headless `wisp` →
   `run_bash echo hello`. Pass = executes via next tier or an actionable error, never a dead −1;
   PTY tier recovers when ptys free up, without restart.
2. **SIGKILL-mid-tool resume drill** — mock provider emits a tool call then stalls; `kill -9`;
   relaunch `wisp repl -S <id>`; next prompt. Pass = provider receives a valid transcript, the
   unresolved action is surfaced, the turn completes.
3. **Secret-at-rest drill** — scratch HOME: paste a fake key, have the model print another;
   persist; grep DB + journal. Pass = neither literal at rest.
4. **CRLF + binary round-trip** — CRLF edit byte-compare; binary read/edit byte-compare or refusal.
5. **MCP hang drill** — server replies to initialize/tools-list, never to tools/call. Pass =
   bounded timeout, turn survives, server marked disconnected, later calls fail fast.

---

## 5. What was not covered

- Live-model behaviour (no key spent): NVIDIA/OpenRouter/Ollama dialects — fake-provider tests only.
- `wisp-graph`, VS Code extension, REST server, benchmark/swebench paths (outside the 7 pillars).
- The final ~20% of the suite run and the non-pty failure clusters (not re-run individually).
- Provider prompt-cache *measurement* (prefix-stable fraction is code-derived, not captured live).

*No code was edited to produce this report. The fix campaign runs under `plan/workflow.json`.*
