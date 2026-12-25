import os

import pytest
import tempfile
import shutil
from pathlib import Path

# ── Deterministic ANSI palette for the whole test process ────────────────
# Rich's Console sniffs COLORTERM/TERM, and wisp.diff_renderer renders
# through module-level Style singletons whose ANSI codes Rich memoizes on
# FIRST render (Style._make_ansi_codes). If any test renders before the
# golden transcripts do, the ambient terminal's palette (e.g. truecolor)
# gets frozen and byte-compared goldens drift. Pin the canonical standard
# (8-color) palette before rich is ever imported, so the memoized codes
# match the checked-in goldens on every machine.
os.environ.pop("COLORTERM", None)
os.environ.pop("FORCE_COLOR", None)
os.environ.setdefault("TERM", "xterm")


@pytest.fixture
def isolated_wisp_env(monkeypatch, tmp_path):
    """Strip provider env vars and hide user config/home state.

    Machine setups (e.g. WISP_PROVIDER=nvidia plus
    ~/.config/wisp/config.json) leak into tests that assert *default*
    behavior, making them fail on one machine and pass on another. Provider
    API-key and endpoint variables are included because provider selection
    resolves them outside the WISP_* namespace.
    Opt in where hermeticity matters:

        def test_defaults_are_sane(self, isolated_wisp_env):
            cfg = WispConfig()   # pure defaults, no env/config influence
    """
    import os

    import wisp.config as cfg_mod

    provider_env = {
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "NVIDIA_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENROUTER_SITE_URL",
        "OPENROUTER_APP_TITLE",
    }
    for var in [k for k in os.environ
                if k.startswith("WISP_") or k in provider_env]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        cfg_mod, "get_config_path", lambda: tmp_path / "missing-config.json"
    )
    return monkeypatch


@pytest.fixture(autouse=True)
def _user_guidelines_off(monkeypatch):
    """Keep the developer's `~/.config/wisp/CLAUDE.md` out of every Turn-0 seed.

    The seed reads that file from the real HOME, so on a machine that has one, any test that
    expects no seed (or counts the first messages) saw an extra one. Tests of the file itself
    remove the switch. Live E2E runs keep the ambient file.
    """
    if os.environ.get("WISP_E2E_LIVE") != "1":
        monkeypatch.setenv("WISP_USER_GUIDELINES", "off")


@pytest.fixture(scope="session", autouse=True)
def _isolate_workspace_trust_file():
    """Point the workspace-trust file at a throwaway for the whole session.

    `WorkspaceTrustManager.TRUST_FILE` is computed from `Path.home()` at import
    time, so patching HOME later never redirected it. Every test that called
    `trust_workspace(tmp_path)` without `trust_file=` appended its temp dir to
    the developer's real `~/.config/wisp/trusted_workspaces.json` (about 1,500
    entries accumulated). Live E2E runs keep the ambient file.
    """
    if os.environ.get("WISP_E2E_LIVE") == "1":
        yield
        return
    from wisp.trust import WorkspaceTrustManager

    scratch = Path(tempfile.mkdtemp(prefix="wisp-trust-"))
    saved = WorkspaceTrustManager.TRUST_FILE
    WorkspaceTrustManager.TRUST_FILE = scratch / "trusted_workspaces.json"
    try:
        yield
    finally:
        WorkspaceTrustManager.TRUST_FILE = saved
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _isolate_memory_store():
    """Point the cross-session memory store at a throwaway for the whole session.

    `WISP_CONFIG_DIR` is `Path.home() / ".config" / "wisp"`, computed at import time and
    bound *by value* into every module that does `from wisp.config import WISP_CONFIG_DIR`
    (`memory`, `agent_memory`, `planner`). Patching it inside a single test is therefore too
    late: `test_importance_should_not_be_immortal` monkeypatches `wisp.memory.WISP_CONFIG_DIR`
    and still wrote into the developer's real `~/.config/wisp/memory.json` — 2 global facts
    ("stale important", "newest fact") and 20 pytest-tmp workspace keys had accumulated
    there. Same class as the trust-file leak above, fixed the same way. Live E2E runs keep
    the ambient store.
    """
    if os.environ.get("WISP_E2E_LIVE") == "1":
        yield
        return
    import wisp.agent_memory as am_mod
    import wisp.config as cfg_mod
    import wisp.memory as mem_mod

    try:
        import wisp.planner as plan_mod
    except Exception:  # optional module
        plan_mod = None

    scratch = Path(tempfile.mkdtemp(prefix="wisp-cfg-"))
    patched: list[tuple[object, str, object]] = []

    def _patch(module, attr, value):
        if module is not None and hasattr(module, attr):
            patched.append((module, attr, getattr(module, attr)))
            setattr(module, attr, value)

    for mod in (cfg_mod, mem_mod, am_mod, plan_mod):
        _patch(mod, "WISP_CONFIG_DIR", scratch)
    # `agent_memory` derives a second constant from it at import time.
    _patch(am_mod, "AGENT_MEMORY_DIR", scratch / "agent_memory")
    try:
        yield
    finally:
        for module, attr, value in patched:
            setattr(module, attr, value)
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.fixture(autouse=True)
def _dispose_sandbox_containers():
    """Remove the Docker containers a test's sandbox started.

    `get_router` and `get_sandbox` cache providers process-wide, keyed by
    workspace. Every test with a fresh `tmp_path` or `temp_workspace` that
    runs a shell command therefore started its own `sleep infinity`
    container, and nothing disposed of it: 185 `wisp-sandbox-*` containers
    had accumulated on one machine. Only modules the test already imported
    are touched, so tests that never reach a sandbox pay nothing.
    """
    yield
    import sys

    router_mod = sys.modules.get("wisp.sandbox.router")
    if router_mod is not None and router_mod._routers:
        router_mod.reset_router()
    sandbox_mod = sys.modules.get("wisp.sandbox")
    if sandbox_mod is not None and sandbox_mod._app_sandbox is not None:
        sandbox_mod.reset_sandbox()


@pytest.fixture(autouse=True)
def _default_output_mode():
    """Run each test under UNICODE mode and drop any override it leaves behind.

    Tests in several modules call set_output_mode() directly; a module that
    leaves MINIMAL behind silently strips diff boxes and markers from later
    tests in the same xdist worker. Others (e.g. fanout digest tests) expect
    the unicode default without setting it, which previously depended on a
    leak from an earlier test in the worker.
    """
    import wisp.terminal_width as tw

    saved = tw.OUTPUT_MODE
    tw.OUTPUT_MODE = tw.OutputMode.UNICODE
    try:
        yield
    finally:
        tw.OUTPUT_MODE = saved


@pytest.fixture(autouse=True)
def _restore_composition_globals():
    """Uninstall the process-wide patches a CompositionRoot installs.

    Some tests construct a root without calling shutdown(); its sink wrapper
    and BadgeFilter otherwise leak into later tests in the same worker,
    changing run_bash output and hiding retry warnings from caplog.
    """
    yield
    import sys

    runner_mod = sys.modules.get("agent.tools.runner")
    if runner_mod is not None and hasattr(runner_mod, "uninstall_sink"):
        runner_mod.uninstall_sink()
    logger_mod = sys.modules.get("agent.logger")
    if logger_mod is not None and hasattr(logger_mod, "uninstall"):
        logger_mod.uninstall()


@pytest.fixture
def auto_edit_hard_deny_witness(monkeypatch):
    """Re-impose an AUTO_EDIT hard deny on the four git/gh writes, as a test witness.

    The 13F.1 guarantee — *a hard DENY is never prompted, and no approval can run it* — is a
    property of the mechanism, and `git_push` was its witness. On 2026-09-28 the default AUTO_EDIT
    deny set became empty (the git/gh writes ask the operator each time instead), so the mechanism
    has no default member to be observed through. This fixture restores the pre-change
    classification for the duration of one test, at every place that reads it:

    * `policy_engine._AUTO_EDIT_DENY_TOOLS` — read at call time by `auth/decision.py`;
    * `policy_engine._AUTO_EDIT_APPROVAL_TOOLS` — read when a policy engine is built;
    * `security._AUTO_EDIT_DENY_TOOLS` — the name `policy_hard_deny` (the executor's gate) reads.

    Build any `SecurityPolicy` / `ToolExecutor` inside the test, after this fixture applies.
    """
    import wisp.infra.policy_engine as pe
    import wisp.infra.security as sec

    deny = frozenset({"git_branch", "git_commit", "git_push", "gh_pr_create"})
    monkeypatch.setattr(pe, "_AUTO_EDIT_DENY_TOOLS", deny)
    monkeypatch.setattr(pe, "_AUTO_EDIT_APPROVAL_TOOLS",
                        frozenset({"run_bash", "spawn", "fanout"}))
    monkeypatch.setattr(sec, "_AUTO_EDIT_DENY_TOOLS", deny)
    return deny


@pytest.fixture
def temp_workspace():
    """Provide a temporary workspace directory for file operations."""
    tmp = Path(tempfile.mkdtemp())
    yield tmp
    shutil.rmtree(str(tmp), ignore_errors=True)


@pytest.fixture
def sample_file(temp_workspace):
    """Create a sample file in the workspace."""
    path = temp_workspace / "sample.txt"
    path.write_text("line 1\nline 2\nline 3\nline 4\nline 5\n")
    return path


@pytest.fixture
def nested_dir(temp_workspace):
    """Create nested directories inside workspace."""
    d = temp_workspace / "a" / "b"
    d.mkdir(parents=True)
    (d / "deep.txt").write_text("deep")
    return d
