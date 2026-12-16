"""One authority for "what test command runs this workspace" (F11).

Before F11 three places answered the question three ways, all Python-shaped:
``environment._detect_verification_commands`` suggested pytest/npm only,
``test_runner.run_tests`` always exec'd ``python -m pytest`` with
``sys.executable``, and the verify gate already believed in every runner.
A Go/Rust workspace therefore got no suggestion, ``run_tests`` ran pytest
at a ``go.mod`` and failed, and the sandbox PATH (``/usr/bin:/bin:...``)
had no ``node``/``go``/``cargo`` at all.

This module is the single decision point: detect the ecosystems present
from their markers, name the one test command per ecosystem, and parse a
runner's stdout into pass/fail counts. ``environment.py`` asks it what to
suggest; ``test_runner`` asks it what to run. Detection is marker-based and
deterministic — no probing for binaries on PATH (existence of a marker is
the ground truth the prompt and the runner both answer to).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

__test__ = False  # module name starts with test_; never a test module

__all__ = [
    "ToolchainSpec",
    "detect_toolchains",
    "primary_toolchain",
    "suggested_command",
    "parse_generic_counts",
]


@dataclass(frozen=True, slots=True)
class ToolchainSpec:
    """One detected ecosystem: how its tests are run."""

    name: str
    markers: tuple[str, ...]
    command: tuple[str, ...]


def _node_command(ws: Path) -> tuple[str, ...]:
    lockfiles = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lockb", "bun"), ("bun.lock", "bun"))
    for lock, mgr in lockfiles:
        if (ws / lock).exists():
            return (mgr, "test")
    return ("npm", "test")


def _specs(ws: Path) -> tuple[ToolchainSpec, ...]:
    specs: list[ToolchainSpec] = []

    # Python: pytest markers (existing behaviour, kept identical).
    tests_dir = ws / "tests"
    test_markers = (
        (ws / "pytest.ini").exists()
        or (ws / "pyproject.toml").exists()
        or (ws / "setup.cfg").exists()
        or (tests_dir.is_dir() and any(tests_dir.glob("test_*.py")))
        or any(ws.glob("test_*.py"))
        or any(ws.glob("*_test.py"))
    )
    if test_markers:
        cmd = ("python", "-m", "pytest", "tests/", "-x", "-q") if (ws / "tests").is_dir() else ("python", "-m", "pytest", "-x", "-q")
        specs.append(ToolchainSpec("python", ("pyproject.toml", "pytest.ini", "setup.cfg"), cmd))

    if (ws / "package.json").exists():
        specs.append(ToolchainSpec("node", ("package.json",), _node_command(ws)))

    if (ws / "go.mod").exists():
        specs.append(ToolchainSpec("go", ("go.mod",), ("go", "test", "./...")))

    if (ws / "Cargo.toml").exists():
        specs.append(ToolchainSpec("rust", ("Cargo.toml",), ("cargo", "test")))

    if (ws / "pom.xml").exists():
        specs.append(ToolchainSpec("java", ("pom.xml",), ("mvn", "test")))
    elif (ws / "build.gradle").exists() or (ws / "build.gradle.kts").exists():
        specs.append(ToolchainSpec("java", ("build.gradle", "build.gradle.kts"), ("gradle", "test")))

    if (ws / "Gemfile").exists():
        specs.append(ToolchainSpec("ruby", ("Gemfile",), ("bundle", "exec", "rspec")))

    if (ws / "composer.json").exists() and ((ws / "phpunit.xml").exists() or (ws / "phpunit.xml.dist").exists()):
        specs.append(ToolchainSpec("php", ("composer.json", "phpunit.xml"), ("vendor/bin/phpunit",)))

    csproj = list(ws.glob("*.csproj")) + list(ws.glob("*.sln"))
    if csproj:
        specs.append(ToolchainSpec("dotnet", tuple(p.name for p in csproj[:1]), ("dotnet", "test")))

    if (ws / "Package.swift").exists():
        specs.append(ToolchainSpec("swift", ("Package.swift",), ("swift", "test")))

    if (ws / "Makefile").exists() or (ws / "makefile").exists():
        specs.append(ToolchainSpec("make", ("Makefile",), ("make", "test")))

    if (ws / "CMakeLists.txt").exists():
        specs.append(ToolchainSpec("cmake", ("CMakeLists.txt",), ("ctest", "--test-dir", "build")))

    return tuple(specs)


def detect_toolchains(workspace: str | Path) -> tuple[ToolchainSpec, ...]:
    """Every ecosystem this workspace declares, in priority order."""
    return _specs(Path(workspace))


def primary_toolchain(workspace: str | Path) -> ToolchainSpec | None:
    """The first (highest-priority) detected toolchain, or None."""
    specs = _specs(Path(workspace))
    return specs[0] if specs else None


def suggested_command(workspace: str | Path) -> tuple[str, ...] | None:
    """The test command for the primary toolchain, or None when unknown."""
    spec = primary_toolchain(workspace)
    return spec.command if spec else None


_JEST_SUMMARY = re.compile(r"Tests:\s+(?:(\d+) failed, )?(?:(\d+) passed, )?(\d+) total")
_CARGO_SUMMARY = re.compile(r"test result: \w+\.\s+(\d+) passed;\s+(\d+) failed")
_GO_OK = re.compile(r"^ok\s+\S+", re.M)
_GO_FAIL = re.compile(r"^FAIL\s+\S+", re.M)
_PYTEST_SUMMARY = re.compile(r"(\d+) passed(?:, (\d+) failed)?")
_GENERIC = re.compile(r"(\d+) passed(?:, (\d+) failed)?")


def parse_generic_counts(stdout: str, stderr: str = "") -> tuple[int, int]:
    """Best-effort (passed, failed) extraction from a test runner's output.

    Covers the shapes the non-Python runners print: jest/vitest/mochawesome
    ``Tests: N passed``, cargo ``test result: ok. N passed; M failed``,
    ``go test`` ``ok``/``FAIL`` package lines, and the generic
    ``N passed(, N failed)`` pytest-ish shape.
    """
    text = (stdout or "") + ("\n" + stderr if stderr else "")
    m = _JEST_SUMMARY.search(text)
    if m:
        failed = int(m.group(1) or 0)
        passed = int(m.group(2) or 0)
        return passed, failed
    m = _CARGO_SUMMARY.search(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    ok = len(_GO_OK.findall(text))
    fail = len(_GO_FAIL.findall(text))
    if ok or fail:
        return ok, fail
    m = _GENERIC.search(text)
    if m:
        return int(m.group(1)), int(m.group(2) or 0)
    return 0, 0
