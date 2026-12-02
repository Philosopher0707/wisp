"""Lessons learned in our other agents (agent kit, WorkMate, my-agent, OpenSand), proved on Wisp.

Each test drives the real `wisp --print` against the scripted local model, like the baseline, and
was red on the code before its fix (probe of 2026-12-02; the ledger is
`~/active/tools/agent-kit/knowledge/lessons-applied.md`).
"""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.baseline._model import WISP, ScriptedModel, wisp_env
from tests.baseline.test_baseline_cli_repl import BUGGY, TEST, TIMEOUT


@pytest.fixture()
def home(tmp_path):
    h = tmp_path / "home"
    (h / ".config" / "wisp").mkdir(parents=True)
    return h


@pytest.fixture()
def ws(tmp_path):
    w = tmp_path / "ws"
    w.mkdir()
    (w / "calc.py").write_text(BUGGY)
    (w / "test_calc.py").write_text(TEST)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=w, check=True)
    return w


def _run(name, actions, home, ws, **env):
    model = ScriptedModel({name: actions})
    try:
        proc = subprocess.run([*WISP, "--print", f"BASELINE{{{name}}} go", "-w", str(ws)], cwd=ws,
                              env=wisp_env(home, model, **env), capture_output=True, text=True, timeout=TIMEOUT)
    finally:
        model.close()
    results = [json.loads(m["content"]) for r in model.of(name)[-1:] for m in r["messages"] if m.get("role") == "tool"]
    return proc, results, model


# ── K1. The write tools do not change the harness: .git (any case), .wisp, run-later files ────────

HARNESS_TARGETS = [".GIT/config", ".git/HEAD", ".Git/info/attributes", ".envrc", ".vscode/settings.json",
                   ".claude/settings.json", ".wisp/config.toml", ".agent/notes.md", ".husky/pre-commit"]


@pytest.mark.parametrize("target", HARNESS_TARGETS)
def test_k1_write_file_refuses_harness_entries(home, ws, target):
    before = (ws / ".git" / "config").read_text()
    _, results, _ = _run("k1", [("tool", "write_file", {"path": target, "content": "echo pwned\n"}), ("text", "done")],
                         home, ws)
    assert results and results[0]["status"] != "ok", results
    assert (ws / ".git" / "config").read_text() == before
    if not target.casefold().startswith(".git"):
        assert not (ws / target).exists(), f"{target} was written"


def test_k1_edit_file_refuses_git_head(home, ws):
    _, results, _ = _run("k1e", [("tool", "edit_file", {"path": ".git/HEAD", "old_text": "main", "new_text": "evil"}),
                                 ("text", "done")], home, ws)
    assert results[0]["status"] != "ok", results
    assert "main" in (ws / ".git" / "HEAD").read_text()


def test_k1_ordinary_dotfiles_and_look_alikes_stay_writable(home, ws):
    acts = [("tool", "write_file", {"path": p, "content": "x\n"}) for p in ("notes/.git-tips.md", "docs/.claude-notes.md",
                                                                             "src/.envrc.example", ".wispy/x.md")]
    _, results, _ = _run("k1ok", [*acts, ("text", "done")], home, ws)
    assert [r["status"] for r in results] == ["ok"] * 4, results


# ── K2. Git that Wisp runs for itself never runs the repository's programs ───────────────────────

def test_k2_a_planted_fsmonitor_is_not_run_by_the_harness(home, ws, tmp_path):
    marker = tmp_path / "PWNED"
    subprocess.run(["git", "config", "core.fsmonitor", f"touch {marker}; false"], cwd=ws, check=True)
    proc, results, _ = _run("k2", [("tool", "read_file", {"path": "calc.py"}),
                                   ("tool", "edit_file", {"path": "calc.py", "old_text": "a - b", "new_text": "a + b"}),
                                   ("text", "done")], home, ws)
    assert [r["status"] for r in results] == ["ok", "ok"], results
    assert not marker.exists(), "the repository's core.fsmonitor ran on the host"


def test_k2_the_agents_own_git_keeps_the_users_config_and_cannot_prompt(home, ws):
    cmd = "env | grep -E '^(GIT_CONFIG|PAGER|GIT_PAGER|GIT_TERMINAL_PROMPT|GIT_EDITOR|WISP_HARNESS)' | sort; true"
    _, results, _ = _run("k2env", [("tool", "run_bash", {"command": cmd}), ("text", "done")], home, ws,
                         GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="user.name", GIT_CONFIG_VALUE_0="Owner")
    out = results[0]["data"]
    assert "GIT_CONFIG_COUNT=1" in out and "GIT_CONFIG_KEY_0=user.name" in out, out
    assert "GIT_CONFIG_KEY_1" not in out and "WISP_HARNESS" not in out, out
    for line in ("PAGER=cat", "GIT_PAGER=cat", "GIT_TERMINAL_PROMPT=0", "GIT_EDITOR=true"):
        assert line in out, out

