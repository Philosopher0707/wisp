"""F7 (capability-audit Pillar 3): binary safety, CRLF fidelity, atomic writes.

* Binary files must be refused by the text tools (read/edit), never decoded
  with ``errors="replace"`` and handed back as if they were text — editing
  such a file re-encodes replacement characters and corrupts it silently.
* A CRLF file edited through ``edit_file`` keeps CRLF endings (whole-file
  conversion is a silent diff bomb); the edit tool's own new_text is LF by
  tool contract and lands converted to the file's style.
* Writes are atomic (temp file in the same directory + ``os.replace``):
  a crash or failure mid-write leaves the old file intact, never a
  truncated target.
"""

from __future__ import annotations

import os

import pytest

from wisp.tools._utils import ToolError
from wisp.tools.filesystem import tool_edit_file, tool_read_file, tool_write_file


@pytest.fixture()
def ws(tmp_path):
    return str(tmp_path)


def _write_bytes(ws: str, name: str, data: bytes) -> str:
    path = os.path.join(ws, name)
    with open(path, "wb") as f:
        f.write(data)
    return name


# ── Binary refusal ─────────────────────────────────────────────────────────


def test_read_file_refuses_binary(ws):
    _write_bytes(ws, "img.png", b"\x89PNG\r\n\x1a\n\x00\x01\x02binary\xff\xfe")
    with pytest.raises(ToolError, match="binary"):
        tool_read_file("img.png", ws)


def test_edit_file_refuses_binary(ws):
    _write_bytes(ws, "data.bin", b"\x00\x01\x02\x03not text at all\xff")
    with pytest.raises(ToolError, match="binary"):
        tool_edit_file("data.bin", ws, old_text="text", new_text="x")


def test_write_file_over_binary_refuses(ws):
    """write_file onto an existing binary path would destroy it as 'text'."""
    _write_bytes(ws, "blob.bin", b"\x00\xff\x01\x02")
    with pytest.raises(ToolError, match="binary"):
        tool_write_file("blob.bin", ws, content="now text")


def test_write_and_edit_refuse_nul_free_binary(ws):
    """Review-fix 2: NUL absence in the first 8 KiB is not text safety."""
    payload = bytes(range(1, 32)) + b"\xff\xfe\xfd binary without nul"
    _write_bytes(ws, "nulfree.bin", payload)
    with pytest.raises(ToolError, match="binary"):
        tool_write_file("nulfree.bin", ws, content="now text")
    with pytest.raises(ToolError, match="binary"):
        tool_edit_file("nulfree.bin", ws, old_text="binary", new_text="x")
    assert open(os.path.join(ws, "nulfree.bin"), "rb").read() == payload


def test_read_latin1_warns_but_edit_and_write_refuse(ws):
    """Review-fix 3: reading legacy text is useful; mutating it as UTF-8 is not."""
    _write_bytes(ws, "legacy.txt", "caf\xe9 \x93quoted\x94\n".encode("latin-1"))
    out = tool_read_file("legacy.txt", ws)
    assert "not valid UTF-8" in out
    assert "café" in out
    with pytest.raises(ToolError, match="binary"):
        tool_edit_file("legacy.txt", ws, old_text="café", new_text="cafe")
    with pytest.raises(ToolError, match="binary"):
        tool_write_file("legacy.txt", ws, content="cafe\n")


def test_compute_edit_diff_refuses_binary_preview(ws):
    """Review-fix 7: preview shares apply's strict failure shape."""
    from wisp.diff import EditOp, compute_edit_diff

    _write_bytes(ws, "preview.bin", b"valid prefix \xff\xfe binary")
    result = compute_edit_diff("preview.bin", [EditOp(old_text="valid", new_text="x")], ws)
    assert result.success is False
    assert "binary" in result.error


def test_text_files_still_work(ws):
    tool_write_file("a.txt", ws, content="hello world\n")
    out = tool_read_file("a.txt", ws)
    assert "hello world" in out


# ── CRLF fidelity ──────────────────────────────────────────────────────────


def test_crlf_edit_preserves_crlf(ws):
    _write_bytes(ws, "win.txt", b"line one\r\nline two\r\nline three\r\n")
    result = tool_edit_file("win.txt", ws, old_text="line two", new_text="LINE TWO")
    assert result["status"] == "ok"
    raw = open(os.path.join(ws, "win.txt"), "rb").read()
    assert raw == b"line one\r\nLINE TWO\r\nline three\r\n", raw


def test_lf_file_edit_stays_lf(ws):
    _write_bytes(ws, "unix.txt", b"one\ntwo\n")
    tool_edit_file("unix.txt", ws, old_text="two", new_text="TWO")
    raw = open(os.path.join(ws, "unix.txt"), "rb").read()
    assert raw == b"one\nTWO\n", raw


# ── Atomic writes ──────────────────────────────────────────────────────────


def test_failed_write_leaves_original_intact(ws, monkeypatch):
    """If the write fails partway, the original file must survive whole."""
    tool_write_file("keep.txt", ws, content="original content\n")

    import wisp.tools._utils as utils

    real_write = os.write
    calls = {"n": 0}

    def flaky_write(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            # partial write, then a disk-style failure
            real_write(fd, data[:4])
            raise OSError("simulated disk failure")
        return real_write(fd, data)

    monkeypatch.setattr(utils.os, "write", flaky_write)
    with pytest.raises(ToolError):
        tool_write_file("keep.txt", ws, content="replacement content that is longer\n")
    monkeypatch.undo()

    raw = open(os.path.join(ws, "keep.txt"), "r", encoding="utf-8").read()
    assert raw == "original content\n", raw
    leftovers = [n for n in os.listdir(ws) if ".tmp" in n]
    assert leftovers == [], f"temp files leaked: {leftovers}"


def test_successful_write_replaces_atomically(ws):
    tool_write_file("a.txt", ws, content="v1\n")
    tool_write_file("a.txt", ws, content="v2 longer\n")
    raw = open(os.path.join(ws, "a.txt"), "r", encoding="utf-8").read()
    assert raw == "v2 longer\n"
    assert [n for n in os.listdir(ws) if ".tmp" in n] == []
