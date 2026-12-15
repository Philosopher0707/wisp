"""F4 (capability-audit Risk 4): an MCP stdio call must be bounded.

The HTTP path honours ``timeout_seconds``; the stdio path did a bare blocking
``readline()`` — a server that accepts the request and never replies wedged
the calling thread forever (no watchdog, no way for Ctrl+C-era cleanup on
the sync path to help).

Contract pinned here, against a *real* subprocess server:
* healthy echo server still answers (no regression);
* a server that goes silent after ``tools/call`` raises within the bound,
  does not hang the test (the test itself would time out on the old code);
* after a timeout the server is marked disconnected: the process is gone
  and ``server.process`` is None, so later calls fail fast instead of
  writing to a pipe nobody reads.
"""

from __future__ import annotations

import sys
import time

import pytest

_ECHO_SERVER = r"""
import json, sys
for line in sys.stdin:
    try:
        req = json.loads(line)
    except Exception:
        continue
    method = req.get("method", "")
    rid = req.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": "echo", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "description": "echo",
                             "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        args = (req.get("params") or {}).get("arguments") or {}
        result = {"content": [{"type": "text", "text": "echo:" + json.dumps(args)}],
                  "isError": False}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()
"""

_HANG_SERVER = r"""
import json, sys, time
for line in sys.stdin:
    try:
        req = json.loads(line)
    except Exception:
        continue
    method = req.get("method", "")
    rid = req.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": "hang", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "description": "echo",
                             "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        # Accept the request, then go silent forever (bounded by the kill in
        # disconnect; the test timeout is what must fire first).
        while True:
            time.sleep(60)
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()
"""


def _start(tmp_path, source: str, timeout_seconds: int):
    from wisp.mcp.manager import MCPServer, MCPServerConfig, _connect_stdio

    script = tmp_path / "srv.py"
    script.write_text(source)
    config = MCPServerConfig(
        name="t", command=sys.executable, args=[str(script)],
        timeout_seconds=timeout_seconds,
    )
    server = MCPServer(config=config)
    _connect_stdio(server)
    assert server.process is not None
    return server


def test_healthy_stdio_server_still_answers(tmp_path):
    from wisp.mcp.manager import call_tool

    server = _start(tmp_path, _ECHO_SERVER, timeout_seconds=10)
    try:
        out = call_tool(server, "echo", {"text": "hi"})
        assert out == 'echo:{"text": "hi"}'
    finally:
        from wisp.mcp.manager import disconnect_server

        disconnect_server(server)


def test_legacy_send_stdio_signature_still_works(tmp_path):
    """Pre-F4 exported form ``_send_stdio_request(process, request)`` must not
    break SDK-style callers (review-fix 1)."""
    from wisp.mcp import _send_stdio_request

    server = _start(tmp_path, _ECHO_SERVER, timeout_seconds=10)
    assert server.process is not None
    try:
        result = _send_stdio_request(server.process, {
            "jsonrpc": "2.0", "id": 99, "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "legacy"}},
        })
        assert result["content"][0]["text"] == 'echo:{"text": "legacy"}'
    finally:
        from wisp.mcp.manager import disconnect_server

        disconnect_server(server)


def test_silent_server_times_out_within_bound_and_disconnects(tmp_path):
    from wisp.mcp.manager import call_tool, disconnect_server

    server = _start(tmp_path, _HANG_SERVER, timeout_seconds=2)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="timed out"):
            call_tool(server, "echo", {"text": "hi"})
        elapsed = time.monotonic() - started
        # Bounded: the 2s configured timeout, with generous scheduling slack,
        # and emphatically not the unbounded readline of the old code (the
        # pytest-timeout guard in the node check would kill us first).
        assert elapsed < 10, f"call took {elapsed:.1f}s — not bounded by timeout_seconds"
        assert server.process is None, "timed-out server must be marked disconnected"
    finally:
        disconnect_server(server)
