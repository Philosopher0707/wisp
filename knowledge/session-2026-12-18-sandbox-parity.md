# Session 2026-12-17/18 — Wisp production autonomy: sandbox parity + worktree git confinement

Search: sandbox parity, wisp-sandbox:latest, worktree .git file, commondir escape, config.worktree,
extensions.worktreeConfig, criteria flags, assess declared, CURRENT_FLAGS pins, verify_sandbox_parity.

## What this session did (observed)

1. **Requirements written** (`research/wisp-production-autonomy-requirements-2026-12-18.md`):
   R1–R8 for "inside the sandbox do everything it could do outside, while staying confined".
2. **Sandbox toolchain image** (`docker/wisp-sandbox.Dockerfile`): installed git, curl, nodejs,
   npm, ripgrep, build-essential with Python deps from `pyproject.toml`; built
   `wisp-sandbox:latest`. `wisp/sandbox/__init__.py` prefers it when present
   (`_docker_image_present`, cached; `WISP_SANDBOX_IMAGE` still wins; `python:3.12-slim`
   fail-safe). `wisp/core/doctor.py::check_sandbox_image_deep` now requires git and the
   workspace's primary toolchain executable and reports the container build remedy.
3. **Worktree git parity + escape closure** (`wisp/sandbox/__init__.py`): `.git` *file* targets
   (linked worktrees/submodules) are mounted; live probe reproduced a container→host code
   execution hole via writable `commondir` redirecting host git to an attacker `core.hooksPath`.
   Closed by mounting dotgit `:ro`, gitdir ancestors inside common `:ro`, gitdir RW, and
   `commondir`/`gitdir`/`hooks`/`config`/`config.worktree` read-only; `extensions.worktreeConfig`
   with missing `config.worktree` fails closed (no writable git metadata).
4. **Criteria routing** (`wisp/autonomous_repl.py::assess`): now reads the same strict /
   structured-declaration flags as `converge_on_objective` and accepts a declared criteria block
   (`reason == "declared"`), with a red-then-green REPL test in `tests/test_repl_converge.py`.
5. **Flags pins** (`scripts/derive_current_flags.py`): corrected read-site pins from
   `stateless.py:546,1468` to `:556,:1492`, regenerated `CURRENT_FLAGS.md`; pin suite green.
6. **Live proof script** (`scripts/verify_sandbox_parity.py`): drives `DockerSandbox` on a real
   linked worktree, `--network none`: tools, git status/log/commit, refused metadata writes and
   gitdir rename, blocked egress. PASS (10/10).

## State at handoff

- Branch `feat/autonomous-production` in `~/dev/wisp-production` (base `17bc7dd`).
- Targeted suites: 368 passed (sandbox, doctor, converge, criteria wiring, unattended, flags
  pins); ruff clean on changed files.
- Full 11k suite and pty suites not rerun; paid-model live run not done (gate closed).
- Merge into `origin/main` / updating `~/dev/wisp-global` and push remain operator gates.

## Follow-up (2026-12-18, same session)

- Operator approved merge/push; `origin/main` fast-forwarded to `e87811a` and `~/dev/wisp-global`
  pulled to `e87811a` (pre-merge tag `checkpoint/2026-12-18/pre-merge-autonomous-production`).
- CI on `e87811a` exposed failures fixed in workflow node `p7-ci-green`: leaked
  `WISP_TOOL_PROFILE` in `test_config_truth.py`, stale `register.md` + `TierUnavailable` pin,
  stale sandbox exec/TierUnavailable assertions, Linux-unsafe seatbelt/toolchain tests, warning
  crowding recovery `output_tail`, and a strict mypy annotation in `runtime._action_for`.
- Local checks after fixes: ruff clean, mypy clean (8 files), register/flags pins 41 passed,
  combined changed-surface 540 passed. Full suite remains verified by GitHub CI on `main`.
- Paid-model live session still deferred to the end, per operator.
