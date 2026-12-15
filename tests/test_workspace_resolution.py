"""Workspace resolution: launched from any directory, wisp works on the
right project.

Observed failure (2026-12-15): the REPL was started in ``~/active`` (not a
git repo) while the work was in ``~/active/Being``. The workspace became
``~/active`` itself -- repo_map scanned 64,940 files, test collection
pulled in unrelated projects, and the agent looped re-reading files
without ever running Being's tests. Launching from a *subdirectory* of a
repo had the mirror problem: the subdir became the workspace, so files
outside it were unreachable.

Contract now: with no explicit workspace (env/config/flag), resolution
promotes a launch directory inside a git repository to the repository
root; outside any repository it stays the launch directory. An explicit
workspace always wins verbatim and is never promoted.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from wisp.config import WispConfig, resolve_workspace


def _git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "--allow-empty", "-q", "-m", "init"],
        cwd=path, check=True,
    )
    return path


def _config_in(isolated_wisp_env, monkeypatch, cwd: Path):
    monkeypatch.chdir(cwd)
    return WispConfig()


class TestResolveWorkspaceHelper:
    def test_inside_repo_promotes_to_root(self, tmp_path):
        root = _git_init(tmp_path / "proj")
        deep = root / "a" / "b"
        deep.mkdir(parents=True)
        assert resolve_workspace(str(deep)) == str(root)

    def test_repo_root_is_unchanged(self, tmp_path):
        root = _git_init(tmp_path / "proj")
        assert resolve_workspace(str(root)) == str(root)

    def test_outside_any_repo_stays(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        assert resolve_workspace(str(plain)) == str(plain)

    def test_missing_path_stays(self, tmp_path):
        missing = tmp_path / "does-not-exist"
        assert resolve_workspace(str(missing)) == str(missing)


class TestWispConfigWorkspaceFromSubdir:
    def test_subdir_launch_resolves_repo_root(self, isolated_wisp_env,
                                              monkeypatch, tmp_path):
        root = _git_init(tmp_path / "proj")
        deep = root / "backend" / "layers"
        deep.mkdir(parents=True)
        cfg = _config_in(isolated_wisp_env, monkeypatch, deep)
        assert cfg.workspace == str(root)

    def test_non_repo_launch_stays(self, isolated_wisp_env, monkeypatch,
                                   tmp_path):
        plain = tmp_path / "scratch"
        plain.mkdir()
        cfg = _config_in(isolated_wisp_env, monkeypatch, plain)
        assert cfg.workspace == str(plain)

    def test_explicit_workspace_is_never_promoted(self, isolated_wisp_env,
                                                  monkeypatch, tmp_path):
        root = _git_init(tmp_path / "proj")
        deep = root / "sub"
        deep.mkdir()
        monkeypatch.setenv("WISP_WORKSPACE", str(deep))
        cfg = _config_in(isolated_wisp_env, monkeypatch, root)
        assert cfg.workspace == str(deep)
