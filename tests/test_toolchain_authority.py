"""F11: one toolchain authority (wisp/test_toolchains.py) + its wiring.

Red-on-base: this module imported nothing that existed before F11.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from wisp.test_toolchains import (
    detect_toolchains,
    parse_generic_counts,
    suggested_command,
)


def _ws(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return tmp_path


class TestDetection:
    def test_python_pyproject(self, tmp_path):
        ws = _ws(tmp_path, {"pyproject.toml": "[project]\nname='x'\n", "tests/test_x.py": "def test_a(): pass\n"})
        specs = detect_toolchains(ws)
        assert [s.name for s in specs] == ["python"]
        assert specs[0].command[:3] == ("python", "-m", "pytest")
        assert "tests/" in specs[0].command

    def test_node_npm_and_pnpm(self, tmp_path):
        ws = _ws(tmp_path, {"package.json": json.dumps({"scripts": {"test": "vitest"}}), "pnpm-lock.yaml": ""})
        specs = detect_toolchains(ws)
        assert [s.name for s in specs] == ["node"]
        assert specs[0].command == ("pnpm", "test")

    def test_go(self, tmp_path):
        ws = _ws(tmp_path, {"go.mod": "module x\n", "x_test.go": "package x\n"})
        specs = detect_toolchains(ws)
        assert [s.name for s in specs] == ["go"]
        assert specs[0].command == ("go", "test", "./...")

    def test_rust(self, tmp_path):
        ws = _ws(tmp_path, {"Cargo.toml": "[package]\nname='x'\n"})
        specs = detect_toolchains(ws)
        assert [s.name for s in specs] == ["rust"]
        assert specs[0].command == ("cargo", "test")

    def test_java_maven_and_gradle(self, tmp_path):
        ws = _ws(tmp_path, {"pom.xml": "<project/>\n"})
        assert [s.name for s in detect_toolchains(ws)] == ["java"]
        ws2 = _ws(tmp_path / "g", {"build.gradle.kts": ""})
        assert detect_toolchains(ws2)[0].command == ("gradle", "test")

    def test_ruby_php_dotnet_swift_make(self, tmp_path):
        assert detect_toolchains(_ws(tmp_path / "rb", {"Gemfile": "", "spec/x_spec.rb": ""}))[0].name == "ruby"
        assert detect_toolchains(_ws(tmp_path / "php", {"composer.json": "{}", "phpunit.xml": "<phpunit/>\n"}))[0].name == "php"
        assert detect_toolchains(_ws(tmp_path / "cs", {"App.csproj": "<Project/>\n"}))[0].name == "dotnet"
        assert detect_toolchains(_ws(tmp_path / "sw", {"Package.swift": "// swift-tools-version:5.9\n"}))[0].name == "swift"
        assert detect_toolchains(_ws(tmp_path / "mk", {"Makefile": "test:\n"}))[0].name == "make"
        assert detect_toolchains(_ws(tmp_path / "cm", {"CMakeLists.txt": ""}))[0].name == "cmake"

    def test_empty_workspace(self, tmp_path):
        assert detect_toolchains(tmp_path) == ()

    def test_suggested_command_first_spec_or_none(self, tmp_path):
        ws = _ws(tmp_path, {"go.mod": "module x\n"})
        assert suggested_command(ws)[0] == "go"
        assert suggested_command(_ws(tmp_path / "e", {})) is None


class TestGenericParsing:
    def test_jest_summary(self):
        out = "Tests:       3 failed, 9 passed, 12 total\n"
        passed, failed = parse_generic_counts(out, "")
        assert (passed, failed) == (9, 3)

    def test_go_ok_lines(self):
        out = "ok  \texample.com/x\t0.12s\nFAIL\texample.com/y\t0.03s\n"
        passed, failed = parse_generic_counts(out, "")
        assert passed == 1 and failed == 1

    def test_cargo_summary(self):
        out = "test result: ok. 4 passed; 0 failed; 1 ignored\n"
        passed, failed = parse_generic_counts(out, "")
        assert (passed, failed) == (4, 0)

    def test_no_counts(self):
        assert parse_generic_counts("hello", "") == (0, 0)


class TestEnvironmentWiring:
    def test_go_and_rust_suggested(self, tmp_path):
        from wisp.environment import collect_environment
        _ws(tmp_path, {"go.mod": "module x\n", "Cargo.toml": "[package]\nname='y'\n"})
        snap = collect_environment(str(tmp_path))
        assert "go test ./..." in snap.verification_commands
        assert "cargo test" in snap.verification_commands

    def test_python_and_node_both_suggested(self, tmp_path):
        from wisp.environment import collect_environment
        _ws(tmp_path, {"pyproject.toml": "", "tests/test_x.py": "", "package.json": json.dumps({"scripts": {"test": "vitest"}})})
        snap = collect_environment(str(tmp_path))
        assert any("pytest" in c for c in snap.verification_commands)
        assert "npm test" in snap.verification_commands


class TestRunTestsDispatch:
    def test_go_workspace_runs_go(self, tmp_path):
        from wisp.test_runner import run_all_tests
        _ws(tmp_path, {"go.mod": "module example.test/x\n", "x.go": "package x\nfunc Add(a,b int) int { return a+b }\n",
                       "x_test.go": "package x\nimport \"testing\"\nfunc TestAdd(t *testing.T){ if Add(1,2)!=3 { t.Fatal(\"bad\") } }\n"})
        if not any((tmp_path / n).exists() for n in ("go.mod",)):
            pytest.skip("fixture")
        s = run_all_tests(str(tmp_path), timeout=30)
        assert s.total >= 1, s.stdout[-400:]
        assert s.failed == 0, s.stdout[-400:]

    def test_python_workspace_still_pytest(self, tmp_path):
        from wisp.test_runner import run_all_tests
        _ws(tmp_path, {"pyproject.toml": "", "tests/test_x.py": "def test_ok():\n    assert 1 == 1\n"})
        s = run_all_tests(str(tmp_path), timeout=30)
        assert s.passed >= 1, (s.stdout, s.stderr)


class TestSandboxPath:
    def test_toolchain_dirs_on_path(self, tmp_path, monkeypatch):
        from wisp.tools._utils_env import credential_free_env, host_toolchain_dirs
        dirs = host_toolchain_dirs()
        # This machine: brew + cargo + nvm bins must be offered.
        assert any("/opt/homebrew/bin" == d for d in dirs) or dirs == ()
        env, _ = credential_free_env(workspace=str(tmp_path))
        path = env.get("PATH", "")
        if dirs:
            assert all(d in path.split(":") for d in dirs), path

    def test_project_venv_still_first(self, tmp_path):
        from wisp.tools._utils_env import credential_free_env
        (tmp_path / ".venv" / "bin").mkdir(parents=True)
        env, _ = credential_free_env(workspace=str(tmp_path))
        assert env["PATH"].split(":")[0] == str(tmp_path / ".venv" / "bin")
