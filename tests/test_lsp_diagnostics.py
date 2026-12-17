"""Diagnostics never fetch a linter from the network."""

from __future__ import annotations

import os
from unittest.mock import patch

from wisp.tools.lsp import tool_lsp_diagnostics


def test_missing_local_eslint_is_skipped_without_subprocess(tmp_path):
    (tmp_path / "a.js").write_text("const x = 1;\n")
    with patch("subprocess.run", side_effect=AssertionError("must not run npx")):
        result = tool_lsp_diagnostics("a.js", str(tmp_path))
    assert "No diagnostics available" in result


def test_missing_local_tsc_is_skipped_without_subprocess(tmp_path):
    (tmp_path / "a.ts").write_text("const x: number = 1;\n")
    with patch("subprocess.run", side_effect=AssertionError("must not run npx")):
        result = tool_lsp_diagnostics("a.ts", str(tmp_path))
    assert "No diagnostics available" in result


def test_local_eslint_is_used_when_installed(tmp_path):
    (tmp_path / "a.js").write_text("var x = 1\n")
    local = tmp_path / "node_modules" / ".bin" / "eslint"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\necho 'no-unused-vars x'\nexit 1\n")
    os.chmod(local, 0o755)
    result = tool_lsp_diagnostics("a.js", str(tmp_path))
    assert "Found issues (exit 1)" in result
    assert "no-unused-vars" in result


def test_hoisted_parent_node_modules_linter_is_found(tmp_path):
    local = tmp_path / "node_modules" / ".bin" / "eslint"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/sh\necho 'no-unused-vars x'\nexit 1\n")
    os.chmod(local, 0o755)
    app = tmp_path / "packages" / "app"
    app.mkdir(parents=True)
    (app / "a.js").write_text("var x = 1\n")
    result = tool_lsp_diagnostics("a.js", str(app))
    assert "Found issues (exit 1)" in result
    assert "no-unused-vars" in result
