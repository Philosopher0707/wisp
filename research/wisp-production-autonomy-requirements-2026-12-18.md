# Wisp production autonomy — requirements and verified state (2026-12-18)

**Mission (operator words):** Wisp ko production-grade autonomous agent banao: sandbox ke andar
agent wahi sab kar sake jo bahar kar sakta hai, aur phir bhi confined rahe. "do whatever you
need to do… if needed design your own architecture… get all the requirement and start the
workflow".

Worktree: `~/dev/wisp-production`, branch `feat/autonomous-production`, base `17bc7dd`
(`origin/main`). The copy the `wisp` command runs (`~/dev/wisp-global`, `global-main`) is
untouched until the merge gate is approved.

## What the requirement means (R1–R8)

| # | Requirement | Acceptance (measurable) |
|---|---|---|
| **R1** | **Sandbox toolchain parity** | Inside the Docker sandbox the workspace's real commands run: `python3 -m pytest`, `git`, `node`/`npm`, `curl`, `rg`, `gcc`. Image is built from `docker/wisp-sandbox.Dockerfile`; when `wisp-sandbox:latest` exists locally `sandbox_image()` prefers it, with `python:3.12-slim` as the fail-safe and `WISP_SANDBOX_IMAGE` as explicit override. |
| **R2** | **Doctor tells the truth about the sandbox** | `check_sandbox_image_deep` probes Python, pytest, **git**, and the workspace's primary toolchain executable (`wisp/test_toolchains.py`); a missing tool fails the check naming the tool and the build remedy. |
| **R3** | **Worktree git works inside the sandbox** | A workspace whose `.git` is a *file* (linked worktree/submodule) can run `git status`, `git log`, `git commit` inside the container. The dotgit file, gitdir and commondir are mounted at their host paths. |
| **R4** | **Confinement is not weakened by R3** | Sandboxed bash cannot rewrite `.git/hooks`, `.git/config`, `<gitdir>/config`, `<gitdir>/config.worktree`, `<gitdir>/commondir`, `<gitdir>/gitdir`, cannot move/recreate the gitdir directory, and cannot escape the workspace. If `extensions.worktreeConfig` is on and `config.worktree` is absent, the mount fails closed (no git mount; `.git` read-only for a normal repo) because creating that file would let host git run an attacker `core.hooksPath`. |
| **R5** | **Criteria-flag routing parity** | `autonomous_repl.assess()` reads `WISP_CRITERIA_STRICT_DERIVATION` / `WISP_CRITERIA_STRUCTURED_DECLARATION` exactly as `converge_on_objective` does, and accepts an objective whose acceptance comes from a declared `--- criteria ---` block. The REPL gate cannot refuse an objective the loop would measure. |
| **R6** | **Derived pages are green and reproducible** | `scripts/derive_current_flags.py` writes `CURRENT_FLAGS.md` and `tests/reliability/test_current_flags_pins.py` passes (pins point at the real read sites `wisp/core/stateless.py:556` and `:1492`). |
| **R7** | **Autonomous convergence and resume stay wired** | Scripted and real-controller tests prove: bounded attempts, harness measurement (not model self-report), keep-or-revert, journal resume without rerunning attempts, declared criteria flags, unattended approval policy. |
| **R8** | **Live proof through the production path** | `scripts/verify_sandbox_parity.py` drives `DockerSandbox` against a real linked git worktree with `--network none`: toolchain present, git status/log/commit work, all protected metadata writes/renames refused, egress blocked. |

Non-goals / boundaries that stay intact: network default stays `none` (operator opts in with
`WISP_SANDBOX_NETWORK=bridge`); credentials stay stripped from sandbox env; merge, push, paid
model runs, downloads and deletions remain operator gates.

## Architecture decisions

1. **Toolchain image, not a fatter base.** One reproducible image (`wisp-sandbox:latest`) built
   from `pyproject.toml` dependencies + apt toolchain; code prefers it only when present, so a
   machine that never built it keeps the pinned `python:3.12-slim` behaviour.
2. **Worktree git mounts are explicit and ordered.** For a `.git` file: dotgit file `:ro`, common
   dir RW at its host path, every ancestor directory of the worktree gitdir inside the common dir
   overlaid `:ro` (so the gitdir entry cannot be replaced), gitdir RW on top, then read-only
   overlays for `hooks`, `config`, `config.worktree`, `commondir`, `gitdir`. Normal `.git`
   directories keep the per-file overlays; the `config.worktree` guard is shared.
3. **Fail closed on the unoverlayable.** When `extensions.worktreeConfig` is enabled and no
   `config.worktree` exists, there is no file to bind read-only and the sandbox could create one;
   the mount builder grants no writable git metadata (worktree: no git mounts; normal repo:
   whole `.git` read-only) instead of guessing.
4. **One criteria-flag read path.** `assess()` calls the same `_strict_derivation_enabled()` /
   `_structured_declaration_enabled()` helpers as `converge_on_objective`; no second spelling.

## Evidence recorded in this worktree

| Check | Result |
|---|---|
| Combined changed-surface gate (workflow node `p6-live-proof`) | **415 passed** (34.8s) + live parity script PASS on committed tree |
| `pytest tests/test_sandbox.py tests/test_sandbox_git_metadata_readonly.py tests/test_sandbox_network.py tests/test_preflight_doctor.py tests/test_repl_converge.py tests/test_converge_revert.py tests/test_unattended_auto_approve.py tests/reliability/{test_next_autonomous_wiring,test_criteria_derivation_authority,test_structured_criteria,test_objective_flag_composition,test_current_flags_pins}.py` | **368 passed** (31.7s) |
| `python scripts/derive_current_flags.py` + `tests/reliability/test_current_flags_pins.py` | page regenerated (2-line pin change); **31 passed** |
| `python scripts/verify_sandbox_parity.py` (real Docker, linked worktree, `--network none`) | **PASS** — 10/10 probes, including refused commondir/gitdir/hooks/config writes and refused gitdir rename |
| `ruff check` on changed Python files | clean |
| Live escape probe BEFORE the R4 fix (temp worktree, real container) | reproduced: sandbox rewrote `commondir`; host `git commit` executed a workspace `core.hooksPath` script — closed by R4 and re-probed refused |
| `pytest tests/reliability/test_current_flags_pins.py` before fix | 2 failed with stale pins 546/1468; fixed to 556/1492 |

## Not verified / limits (honest)

- Full 11k-test suite was **not rerun** after this change (baseline 2026-12-15: 11815 passed /
  17 failed, 8 order-dependent and 7 pre-existing). Targeted suites covering every changed file
  are green; a full-suite run is still owed before release.
- No paid-model live session was run (paid-model gate closed). The operator's interactive REPL
  session must be restarted to pick up the merged code; `~/.config/wisp/.env` sets
  `WISP_TOOL_PROFILE=full` (54 tools, ~8.3k schema tokens) — operator-owned, left as-is.
- Default image bundles Python/pytest/git/Node/npm/curl/rg/gcc; Go/Rust/Java/etc. workspaces
  still need `WISP_SANDBOX_IMAGE` with those toolchains (doctor now reports the missing one).
- PTY-tier E2E tests were not rerun in this pass (previous audit: `/dev/pty*` exhaustion on this
  host is environmental; avoid running pty suites repeatedly).
- The Docker container still runs as root and can write normal git object/ref/index data under
  the writable gitdir/common dir (needed for commits). That is the intended parity surface; only
  host-executable metadata and redirection files are locked read-only.

## Workflow nodes

`plan/workflow.json`: `p0-requirements` → `p1-sandbox-toolchain` → `p2-worktree-git-parity` →
`p3-criteria-routing` / `p4-flags-pins` → `p5-unattended-resume` → `p6-live-proof` → `p7-ci-green`.
Every node carries runnable `checks`; `plan/WORKFLOW.md` is generated from the graph.

## Follow-up 2026-12-18 — merged, pushed, main CI fixes

Owner approved merge and push (`merge it and push...`). `feat/autonomous-production` was
fast-forwarded into `origin/main` (`e87811a`), the pre-merge state was tagged and pushed as
`checkpoint/2026-12-18/pre-merge-autonomous-production`, and `~/dev/wisp-global` was pulled to
`e87811a`.

The CI run on `e87811a` exposed failures outside the earlier local gate, fixed in node
`p7-ci-green`:

- `tests/test_config_truth.py` loaded a temp `.env` via `load_user_env` and left
  `WISP_TOOL_PROFILE=full` in `os.environ`; now popped in `finally`. This was the root cause of
  5 order-dependent `tests/test_tool_profile.py` failures in the full suite.
- `register.md` was stale (line-number drift) and the `TierUnavailable` definition pin moved to
  `wisp/sandbox/__init__.py:54`; regenerated with `scripts/derive_register.py`.
- `tests/test_sandbox_loop.py` expected `RuntimeError` on a failed container start (now
  `TierUnavailable`) and assumed the container name at exec index 4 (exec now carries git `-e`
  options first); assertions updated.
- `tests/test_sandbox_network.py::test_loopback_posture_builds_a_denying_profile` now skips when
  macOS `sandbox-exec` is unavailable (Linux CI).
- `tests/test_toolchain_authority.py::test_toolchain_dirs_on_path` is platform-neutral and checks
  returned host toolchain dirs are on the sandbox `PATH`.
- `tests/reliability/test_multi_turn_productive_recovery.py` probe disables unrelated
  `pytest-asyncio` autoload (`-p no:asyncio`), keeping deprecation warnings from crowding
  `output_tail`.
- `wisp/core/runtime.py` recovery `_action_for` is strict-typed (`dict[str, Any] | None` with a
  dict guard), satisfying the mypy gate.

Evidence (`workflow.py check p7-ci-green`, all exit 0): `ruff check wisp/ wisp_net/ tests/`;
`mypy` (8 source files); `derive_register.py` + register/flags pins (41 passed); combined
changed-surface pytest (540 passed, ~59s).
