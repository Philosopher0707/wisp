"""CLI transport for Wisp v2.

Replaces: ad-hoc CLI handling in cli.py.
Clean separation: transport owns the wire protocol, runtime owns the logic.

Design:
  - Reads from stdin, writes to stdout
  - Routes input to runtime.run_turn()
  - Prints events in human-readable format with structured panels
  - Handles EOF and exit commands gracefully
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import select
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

# Import readline to enable arrow-key/editing support in input().
# Silently skip on platforms where it's unavailable (e.g. some Docker images).
try:
    import readline  # noqa: F401
except ImportError:
    pass

from .base import Transport
from .renderer import (
    format_duration as _format_duration,
    render_tool_call as _render_tool_call,
    render_thinking_block as _render_thinking_block,
    render_content_block as _render_content_block,
    render_markdown_block as _render_markdown_block,
    _md_is_block_start,
    _md_lang,
    _box,
    _rule,
)
from wisp.colors import bold, dim, error, warning, success, info
from wisp.approval_state import ApprovalSessionState, SessionPolicy
from wisp.infra.security import redact_sensitive_tool_args
from wisp.core.events import AgentEvent, EventType
from wisp.terminal_width import (
    is_accessible, get_output_mode,
    status_symbols,
    OutputMode,
)
from wisp.transport.progress import ProgressTracker
from wisp.transport.spinner import Spinner
from wisp.transport.typeahead import TypeAheadBuffer
from wisp.transport.renderer import render_phase_bar, render_provider_status, render_subagent_status

logger = logging.getLogger(__name__)

# Global transport registry for signal handling
_transport_instances: list = []
_old_sigint_handler = None


def _is_interactive() -> bool:
    """Return True if stdin is a tty."""
    return sys.stdin.isatty()


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;]*[A-Za-z]"           # CSI sequences (colors, cursor, etc.)
    r"|\x1b\].*?\x07"                   # OSC sequences (title, etc.)
    r"|\x1b[()][AB0DEHM]"               # Character set selection
    r"|\x1b\[[0-9;]*~"                  # Bracketed paste (200~, 201~) and function keys
    r"|[^\x20-\x7e\s]"                  # Non-printable control chars (keep newlines/tabs)
)


def _strip_ansi(s: str) -> str:
    """Remove ANSI escape sequences and non-printable control chars from a string."""
    return _ANSI_ESCAPE_RE.sub("", s)


def _input_line(prompt: str, allow_multiline: bool = True) -> str | None:
    r"""Read a line from stdin. Returns None on EOF.

    Strips any ANSI escape sequences that leak through when readline
    is unavailable (e.g. arrow keys emitted as raw ESC sequences).

    Supports:
      - Multiline with trailing backslash (\)
      - Readline history/editing when the tty provides it
    """
    try:
        if sys.stdin.isatty():
            # Interactive mode - use input() with readline support
            line = input(prompt)
            line = _strip_ansi(line)
            
            # Handle multiline with trailing backslash
            if allow_multiline and line.rstrip().endswith("\\"):
                lines = [line.rstrip()[:-1]]  # Remove trailing backslash
                while True:
                    try:
                        cont = input("... ")
                        cont = _strip_ansi(cont)
                        if cont.rstrip().endswith("\\"):
                            lines.append(cont.rstrip()[:-1])
                        else:
                            lines.append(cont)
                            break
                    except EOFError:
                        break
                return "\n".join(lines)
            return line
        
        # Non-tty: read from buffer to handle piped input
        # StringIO (used in tests) doesn't have .buffer — fall back to readline()
        if hasattr(sys.stdin, "buffer"):
            data = sys.stdin.buffer.readline()
            if not data:
                return None
            return data.decode("utf-8", errors="replace").rstrip("\n\r")
        line = sys.stdin.readline()
        if not line:
            return None
        return line.rstrip("\n\r")
    except EOFError:
        return None
    except UnicodeDecodeError:
        return ""


def _input_multiline(prompt: str = "➜ ", continuation_prompt: str = "... ") -> str | None:
    """Read multiline input with explicit continuation.

    Uses blank line (double Enter) to terminate, or Ctrl+D.
    More intuitive than backslash for pasted code blocks.
    """
    if not sys.stdin.isatty():
        # Non-interactive: read what remains of stdin. Exhausted stdin is
        # EOF (None), not an empty submission — otherwise piped sessions
        # would spin forever on empty prompts.
        if hasattr(sys.stdin, "buffer"):
            data = sys.stdin.buffer.read()
            if not data:
                return None
            return data.decode("utf-8", errors="replace").strip()
        data = sys.stdin.read()
        if not data:
            return None
        return data.strip()
    
    print(prompt, end="", flush=True)
    lines = []
    empty_count = 0
    
    try:
        while True:
            try:
                line = input()
                line = _strip_ansi(line)
            except EOFError:
                break
            
            if line == "":
                empty_count += 1
                if empty_count >= 2:
                    # Double empty line = end of input
                    if lines and lines[-1] == "":
                        lines.pop()  # Remove the last empty line
                    break
            else:
                empty_count = 0
            
            lines.append(line)
            print(continuation_prompt, end="", flush=True)

        if not lines:
            return None
        return "\n".join(lines)
    except KeyboardInterrupt:
        # Multiline mode's documented contract: Ctrl+C clears the current
        # input, it does not exit the REPL. Empty string re-prompts.
        print(f"\n{status_symbols()['fail']} Input cleared")
        return ""

def _args_preview(args: dict) -> str:
    """Compact preview of tool arguments."""
    if not args:
        return "..."
    if "path" in args:
        return str(args["path"])
    if "command" in args:
        # Multi-line commands (heredocs) must not leak newlines into the
        # spinner's single-line redraw zone.
        collapsed = " ".join(str(args["command"]).split())
        if len(collapsed) > 60:
            return collapsed[:57] + "..."
        return collapsed
    if "content" in args:
        content = str(args["content"])
        if len(content) > 40:
            content = content[:37] + "..."
        return f"{content} ({len(str(args['content']))} chars)"
    # Fallback: show first key=value
    k, v = next(iter(args.items()))
    sv = str(v)
    if len(sv) > 40:
        sv = sv[:37] + "..."
    return f"{k}={sv}"


_FULL_OUTPUT_TOOLS: set[str] = {
    # Shell tools: the payload arrives already collapsed by
    # agent/tools/runner.py (head lines + collapse badge + "Full output ->"
    # pointer). Re-truncating it here to 3 lines gave the human strictly less
    # than the model and cut the pointer that names the complete logfile.
    "run_bash",
    "run_tests",
    "plan_task",
    "mark_step_done",
    "update_plan",
    "web_search",
    "git_status",
    "git_diff",
    "git_branch",
    "git_commit",
    "git_push",
    "gh_pr_create",
    "list_files",
    "grep",
    "glob",
    "search_symbols",
    "search_codebase",
    "lsp_diagnostics",
    "lsp_definition",
    "lsp_references",
    "lsp_hover",
    "lsp_symbols",
    "diagnose",
    "recall",
}


def _term_width() -> int:
    """Get terminal width, with a sensible minimum."""
    try:
        return shutil.get_terminal_size().columns
    except Exception:
        return 80



_SPAWN_ENVELOPE_KEYS = frozenset({
    "ok", "summary", "files", "error", "evidence", "tool_results", "note",
    "claimed_but_not_seen", "flags", "elapsed_seconds", "role", "agent_id",
})


def _one_line(text: Any, limit: int) -> str:
    """Collapse whitespace and cap a display fragment at ``limit`` characters."""
    body = " ".join(str(text or "").split())
    return body[: limit - 1] + "…" if len(body) > limit else body


def _render_fanout_digest(agg: dict) -> str:
    """One honest line per child instead of the raw envelope."""
    if isinstance(agg.get("data"), dict):
        agg = agg["data"]
    results = agg.get("results", [])
    ok_n = sum(1 for r in results if r.get("ok"))
    try:
        sym = status_symbols()
        ok_m, fail_m = sym["ok"], sym["fail"]
    except Exception:
        ok_m, fail_m = "OK", "X"
    header = f"fanout: {ok_n}/{len(results)} succeeded"
    total = agg.get("total_elapsed_seconds")
    if isinstance(total, (int, float)):
        header += f" · {total:.1f}s"
    lines = [header]
    for r in results:
        prompt = r.get("prompt") or r.get("task") or "subagent"
        elapsed = r.get("elapsed_seconds")
        meta: list[str] = []
        if isinstance(elapsed, (int, float)):
            meta.append(f"{elapsed}s")
        if r.get("ok"):
            files = r.get("files") or []
            if isinstance(files, list) and files:
                meta.append(f"{len(files)} file{'s' if len(files) != 1 else ''}")
            summary = _one_line(r.get("summary", ""), 140)
            tail = f" — {summary}" if summary else ""
            mark = ok_m
        else:
            tail = f" — {_one_line(r.get('error') or 'failed', 160)}"
            mark = fail_m
        meta_text = f" · {' · '.join(meta)}" if meta else ""
        lines.append(f"{mark} {_one_line(prompt, 64)}{meta_text}{tail}")
    return "\n".join(lines)


def _render_background_launch(agg: dict) -> str:
    """One line per launched agent + the wait hint, instead of raw JSON.

    The non-blocking fanout envelope is {mode:'background',agents:[…],
    note} — the user should read 'who is running', not ids.
    """
    agents = agg.get("agents") or []
    if not isinstance(agents, list) or not agents:
        return ""
    try:
        sym = status_symbols()
        run_m = sym.get("run", "·")
    except Exception:
        run_m = "·"
    roles: dict[str, int] = {}
    for a in agents:
        if isinstance(a, dict):
            roles[str(a.get("role", "?"))] = roles.get(str(a.get("role", "?")), 0) + 1
    roster = ", ".join(f"{n}× {role}" if n > 1 else role for role, n in roles.items())
    lines = [f"launched {len(agents)} background agent(s): {roster}"]
    for a in agents:
        if not isinstance(a, dict):
            continue
        label = str(a.get("label", ""))[:48]
        lines.append(f"  {run_m} {label}")
    note = str(agg.get("note", "")).strip()
    if note:
        lines.append(dim(note[:200]))
    return "\n".join(lines)


def _render_structured_tool_data(payload: dict) -> str | None:
    """Digest a known structured tool payload (fanout/spawn/background), or None.

    Accepts both the outer tool envelope ({status, tool, data: {...}}) and
    the inner data dict, because events arrive either way (a JSON string
    envelope from the provider path, a parsed dict for the same tools).
    """
    data = payload.get("data")
    candidate = data if isinstance(data, dict) else payload
    if candidate.get("mode") == "background" and isinstance(candidate.get("agents"), list):
        return _render_background_launch(candidate) or None
    results = candidate.get("results")
    if (
        isinstance(results, list)
        and results
        and all(isinstance(r, dict) for r in results)
    ):
        return _render_fanout_digest(candidate)
    # spawn/spawn_background wrap their result as {ok, summary, files, ...};
    # unwrap it so users read the summary, not keys.
    if (
        "summary" in candidate
        and "ok" in candidate
        and set(candidate) <= _SPAWN_ENVELOPE_KEYS
    ):
        parts = [str(candidate.get("summary") or "")]
        files = candidate.get("files") or []
        if isinstance(files, list) and files:
            shown = ", ".join(str(f) for f in files[:4])
            more = f" +{len(files) - 4}" if len(files) > 4 else ""
            parts.append(f"Files: {shown}{more}")
        err = candidate.get("error")
        if err:
            parts.append(f"error: {err}")
        return "\n".join(p for p in parts if p) or None
    return None


def _coerce_tool_data(value: Any) -> str:
    """Coerce a tool result value to a display string."""
    if value is None:
        return ""
    if isinstance(value, str):
        # Fanout/spawn_parallel aggregates carry a per-child result list;
        # a digest line per child beats a raw JSON dump (+53 lines live).
        stripped = value.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                return value
            if isinstance(parsed, dict):
                rendered = _render_structured_tool_data(parsed)
                if rendered:
                    return rendered
        return value
    if isinstance(value, dict):
        rendered = _render_structured_tool_data(value)
        if rendered:
            return rendered
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, indent=2, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _preview_lines(text: str, max_lines: int = 3, max_line_width: int = 200) -> str:
    """Format multi-line tool output as a clean indented preview.

    Each shown line is dimmed and indented two spaces. Long single lines are
    truncated to ``max_line_width``. When the source has more than
    ``max_lines`` lines, a trailing ``… +N more`` marker is appended instead
    of dumping the whole output.
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = _coerce_tool_data(text)
    lines = text.split("\n")
    while lines and lines[-1].strip() == "":
        lines.pop()
    if not lines:
        return ""
    shown: list[str] = []
    for line in lines[:max_lines]:
        if len(line) > max_line_width:
            line = line[: max_line_width - 1] + "…"
        shown.append(dim(f"  {line}"))
    if len(lines) > max_lines:
        shown.append(dim(f"  … +{len(lines) - max_lines} more"))
    return "\n".join(shown)


def _full_lines(text: str) -> str:
    """Every line, dimmed and indented — no count cap, no truncation marker.

    The human terminal renders everything the event carries; width is left
    to the terminal's own wrapping so no content is ever cut. (Model-side
    caps upstream are a separate, context-protecting concern.)
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = _coerce_tool_data(text)
    lines = text.split("\n")
    while lines and lines[-1].strip() == "":
        lines.pop()
    if not lines:
        return ""
    return "\n".join(dim(f"  {line}") for line in lines)


_LOG_POINTER_RE = re.compile(r"\.agent/logs/[\w.\-]+\.log")


def _resolve_full_output(text: str, workspace: str = "") -> str:
    """Swap a collapsed sink preview for the complete log on disk.

    The run_bash sink ships the model a ~10-line preview plus a pointer
    (``[<tick> Full output → .agent/logs/run_….log]``); the human terminal
    shows everything, so read the artifact the pointer names. Best-effort:
    unreadable/missing → the preview stands.
    """
    if not text:
        return text
    m = _LOG_POINTER_RE.search(text)
    if not m:
        return text
    rel = m.group(0)
    candidates = [rel]
    if workspace:
        candidates.append(str(Path(workspace) / rel))
    for cand in candidates:
        try:
            return Path(cand).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return text


def _transport_workspace(transport: Any) -> str:
    """Best-effort workspace for resolving relative log pointers."""
    config = getattr(transport, "config", None)
    try:
        if isinstance(config, dict):
            return str(config.get("workspace", "") or "")
        return str(getattr(config, "workspace", "") or "")
    except Exception:
        return ""


def _detect_language(path: str) -> str:
    """Detect programming language from file extension for diff highlighting."""
    ext = path.split(".")[-1].lower() if "." in path else ""
    lang_map = {
        "py": "python",
        "js": "javascript",
        "ts": "typescript",
        "jsx": "jsx",
        "tsx": "tsx",
        "rs": "rust",
        "go": "go",
        "java": "java",
        "kt": "kotlin",
        "rb": "ruby",
        "php": "php",
        "c": "c",
        "cpp": "cpp",
        "h": "c",
        "hpp": "cpp",
        "cs": "csharp",
        "swift": "swift",
        "scala": "scala",
        "sh": "bash",
        "bash": "bash",
        "zsh": "zsh",
        "fish": "fish",
        "ps1": "powershell",
        "sql": "sql",
        "yaml": "yaml",
        "yml": "yaml",
        "json": "json",
        "toml": "toml",
        "xml": "xml",
        "html": "html",
        "css": "css",
        "scss": "scss",
        "sass": "sass",
        "less": "less",
        "md": "markdown",
        "markdown": "markdown",
        "dockerfile": "dockerfile",
        "makefile": "makefile",
        "cmake": "cmake",
        "lua": "lua",
        "r": "r",
        "pl": "perl",
        "pm": "perl",
        "t": "perl",
        "dart": "dart",
        "flutter": "dart",
        "ex": "elixir",
        "exs": "elixir",
        "erl": "erlang",
        "hrl": "erlang",
        "clj": "clojure",
        "cljs": "clojure",
        "hs": "haskell",
        "lhs": "haskell",
        "ml": "ocaml",
        "mli": "ocaml",
        "fs": "fsharp",
        "fsx": "fsharp",
        "fsi": "fsharp",
        "nim": "nim",
        "zig": "zig",
        "v": "v",
        "vlang": "v",
        "cr": "crystal",
        "jl": "julia",
        "pas": "pascal",
        "pp": "pascal",
        "d": "d",
        "groovy": "groovy",
        "gradle": "groovy",
        "tf": "terraform",
        "hcl": "hcl",
        "nix": "nix",
        "elm": "elm",
        "purescript": "purescript",
        "purs": "purescript",
        "coffee": "coffeescript",
        "litcoffee": "coffeescript",
        "vue": "vue",
        "svelte": "svelte",
        "astro": "astro",
        "solidity": "solidity",
        "vy": "vyper",
        "cairo": "cairo",
        "move": "move",
        "noir": "noir",
        "circom": "circom",
        "lean": "lean",
        "agda": "agda",
        "idris": "idris",
        "coq": "coq",
        "isabelle": "isabelle",
        "twig": "twig",
        "smarty": "smarty",
        "liquid": "liquid",
        "jinja": "jinja",
        "jinja2": "jinja",
        "mustache": "mustache",
        "handlebars": "handlebars",
        "ejs": "ejs",
        "pug": "pug",
        "haml": "haml",
        "slim": "slim",
        "erb": "erb",
        "rhtml": "erb",
    }
    return lang_map.get(ext, "")


class AgentAdapter:
    """Adapts the new runtime+session+config to the old WispAgentCore API.

    This lets existing slash commands in wisp/commands.py work without
    modification. Uses session dict directly instead of _SessionAdapter.
    """

    def __init__(self, runtime: Any, config: Any, session: dict, loop: asyncio.AbstractEventLoop | None = None):
        self.runtime = runtime
        self.config = config
        self.session = session  # Use session dict directly
        self.messages = session["messages"]
        self._system_prompt_cache: dict = {}
        self._active_skill: str | None = None
        self._pending_continue: bool = False
        self._interrupted: bool = False
        self._paused = asyncio.Event()
        self._paused.set()
        self._loop = loop

    # ── Provider access ─────────────────────────────────────────────

    @property
    def client(self):
        """Return the provider from the cached core, if available."""
        try:
            return self.runtime.get_core_provider()
        except Exception:
            return None

    # ── Metrics / circuit breaker ─────────────────────────────────────

    @property
    def metrics(self):
        from wisp.metrics import AgentMetrics
        if not hasattr(self, '_agent_metrics'):
            self._agent_metrics = AgentMetrics()
        return self._agent_metrics

    # ── Session helpers ─────────────────────────────────────────────

    def _save_session(self) -> None:
        store = getattr(self.runtime, "store", None)
        if store is not None:
            store.save_session(self.session)

    def _maybe_compact_session(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.run_until_complete(
                self.runtime.maybe_compact(self.session)
            )
        else:
            asyncio.run(self.runtime.maybe_compact(self.session))

    def _build_system_prompt(
        self, skill_name: str | None = None, query: str = ""
    ) -> str:
        # Try to delegate to core
        try:
            core = self.runtime._get_core()
            if hasattr(core, "_build_system_prompt"):
                return core._build_system_prompt(self.session, query=query or skill_name or "")
        except Exception:
            pass
        # Fallback
        return "You are Wisp, a helpful coding assistant."

    def _estimate_tokens(self, messages: list[dict]) -> int:
        chars = sum(len(str(m.get("content", ""))) for m in messages)
        return chars // 4

    def _add_message(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content})

    _CONTINUATION_TRIGGERS = frozenset({
        "continue", "go on", "more", "and?", "keep going", "next", "proceed",
        "finish", "tell me more", "expand on that", "elaborate", "what else",
    })

    def _expand_continuation(self, text: str) -> str:
        """Rewrite bare continuation words into explicit, anaphora-free prompts.

        After compaction the model may have lost the exact last assistant message.
        This hook disambiguates 'continue' by injecting the topic from the
        compacted summary or the last verbatim assistant message.
        """
        lowered = text.strip().lower().rstrip("?.!")
        if lowered not in self._CONTINUATION_TRIGGERS:
            return text

        parts: list[str] = [text]

        # Try to grab the last verbatim assistant message in hot context
        last_assistant = ""
        for m in reversed(self.messages):
            if m.get("role") == "assistant":
                last_assistant = m.get("content", "") or ""
                break

        if last_assistant:
            tail = last_assistant[-200:].replace("\n", " ")
            parts.append(
                f"\n[Context: Continue your previous response. "
                f"Do NOT repeat anything already said. "
                f"Pick up exactly after: {tail}]"
            )

        return "\n".join(parts)

    def _run_turn_streaming(self, system: str) -> dict:
        """Backward-compat for /continue."""
        return {}

    # ── Steering ──────────────────────────────────────────────────────

    def pause(self) -> None:
        self._paused.clear()

    def resume(self, injected_text: str | None = None) -> None:
        self._paused.set()


class CLITransport(Transport):
    """CLI transport layer with structured output matching legacy CLI."""

    def __init__(
        self,
        runtime: Any,
        config: Any | None = None,
        background_agents: Any | None = None,
        hook_manager: Any | None = None,
    ):
        self.runtime = runtime
        self.config = config
        # Lifecycle fan-out for spawn_background agents; the server transport
        # pushes these over WS — the CLI prints settlement notices instead.
        self.background_agents = background_agents
        # ToolHookManager for /hooks listing (executor owns execution).
        self.hook_manager = hook_manager
        self._bg_task: asyncio.Task[None] | None = None
        self._bg_queue: Any | None = None
        # Monitor suspension (GH#10): while the alternate-screen worker
        # monitor owns the terminal, bg notices buffer here instead of
        # writing stdout — drained in order when the monitor exits.
        self._suspend_bg_output = False
        self._pending_bg_lines: list[str] = []
        self._gate_key_reader = None  # Injectable single-keystroke reader; None keeps the line reader
        self._stdin: Any = None
        self._stdout: Any = None
        # Stream discipline (docs/repl-aesthetics.md §0): stdout carries
        # model prose + data; stderr carries ALL chrome. On a TTY both
        # interleave as before; piped, `> file` captures clean answers.
        self._stderr: Any = None
        self._thinking_buffer: list[str] = []

        self._content_buffer: list[str] = []
        self._in_thinking: bool = False
        self._in_content: bool = False
        self._streaming_content_live: bool = False
        # Markdown stager: holds ONLY partial lines confirmed to start a
        # block construct (heading/fence/list); flowing prose paints
        # instantly, markdown snaps styled at line completion (§4).
        self._md_hold: str = ""
        self._md_fence_open = False
        self._md_fence_body: list[str] = []
        # Per-turn warning dedup (§9): unique message -> occurrence count.
        self._warn_counts: dict[str, int] = {}
        # NOTE: no show_thinking snapshot here — _flush_thinking reads
        # self.config live so command toggles (/thinking) take effect.
        self._last_block_was_tool = False
        self.show_tool_output: bool = True
        # Session-level per-tool approval memory
        self._approval_state = ApprovalSessionState()
        self._force_approval_mode = not _is_interactive()
        # Progress tracking
        self._progress = ProgressTracker()
        self._spinner: Spinner | None = None
        self._turn_number: int = 0
        self._phase: str = "understand"
        self._interrupted: bool = False
        # Serializes interactive approval prompts: parallel tool calls in
        # one iteration must not share stdin, or answers cross prompts and
        # the wrong tool gets approved/denied (then re-emitted -> loop).
        # Created lazily — asyncio primitives must not bind a loop here.
        self._approval_lock: asyncio.Lock | None = None
        _transport_instances.append(self)

    def is_interrupted(self) -> bool:
        """Return True if this transport has been interrupted (Ctrl+C)."""
        return self._interrupted

    # ── Transport ABC implementation ────────────────────────────────

    async def send(self, event: dict) -> None:
        """Render one engine event onto its proper stream."""
        self._ensure_background_watch()
        if self._stdout is not None or self._stderr is not None:
            self._render_event(self._stdout, event, self._stderr)

    async def recv(self) -> str | None:
        """Receive a prompt from stdin.

        Uses asyncio.to_thread() to avoid blocking the event loop.
        """
        if self._stdin is None:
            return None
        try:
            line = await asyncio.to_thread(self._stdin.readline)
        except Exception:
            return None
        if not line:
            return None
        prompt = line.strip()
        if prompt.lower() in ("exit", "quit"):
            return None
        return prompt

    def auto_approval_verdict(self, tool_call: dict) -> bool | None:
        """The verdict `approve()` reaches without prompting, or None when it needs the person.

        Same conditions and order as `approve()`. A subagent relay consults
        this before counting a request or writing its "is asking" chrome, so
        a session policy that already answers neither consumes the child's
        prompt budget nor announces a prompt that will never appear.
        """
        tool_name = tool_call.get("name", "unknown")
        # Autonomous mode: auto-approve without prompt (Cursor-like).
        # Dangerous commands are denied by the executor's danger gate,
        # which runs unconditionally before any approval request — so by
        # the time approve() is consulted, nothing dangerous can arrive.
        # The transport therefore owns no danger semantics (F9: no
        # tool-layer imports here).
        _cfg = getattr(self, "config", None)
        if _cfg is not None and bool(getattr(_cfg, "autonomous", False)):
            return True
        state = getattr(self, "_approval_state", None)
        if state is None:
            return None
        # Non-interactive / piped input = auto-deny unless session policy is auto
        if getattr(self, "_force_approval_mode", False) or state.session_policy is SessionPolicy.AUTO:
            return state.session_policy is SessionPolicy.AUTO
        if state.session_policy is SessionPolicy.BLOCK:
            return False
        if tool_name in state.allowed_tools:
            return True
        if tool_name in state.denied_tools:
            return False
        return None

    async def approve(self, tool_call: dict) -> bool:
        """Interactive approval with session-level per-tool memory and structured diff preview.

        Prompts the user with choices:
          y = yes (once)         Y = yes (always this tool this session)
          v = view diff (edits)  a = approve ALL tools this session
          n = no (once)          N = no (always deny this tool)
          d = deny ALL tools this session
          c = cancel turn
        """
        from wisp.cli.approval import (
            parse_tool_approval,
            render_approval_badge,
            render_approval_options,
        )

        tool_name = tool_call.get("name", "unknown")
        args_map = redact_sensitive_tool_args(tool_call.get("arguments", {}))

        verdict = self.auto_approval_verdict(tool_call)
        if verdict is not None:
            return verdict

        # Stop spinner so its background thread doesn't overwrite the
        # approval prompt with \r frames while waiting for input().
        if self._spinner is not None:
            self._spinner.stop()

        # Parse tool approval info with sanitized parameters & diff stats
        approval_info = parse_tool_approval(tool_call)

        # Show interactive prompt
        print(file=sys.stderr)  # blank line before prompt
        print(render_approval_badge(approval_info), file=sys.stderr)
        print(render_approval_options(approval_info.is_file_edit), file=sys.stderr)
        # stdout may be the only stream a wrapper/GUI surfaces; an approval
        # prompt invisible there reads as an infinitely "working" spinner.
        print(warning("⏸ waiting for your approval to continue…"), flush=True)

        # Exclusive stdin: the typeahead reader polls fd 0 while a turn
        # runs; without pausing it, answers typed here are consumed as
        # steering notes and this prompt spins in the reminder loop forever.
        typeahead = TypeAheadBuffer.active_instance()
        if typeahead is not None and typeahead.enabled:
            typeahead.pause()
        # getattr-tolerant: bare __new__ instances in tests skip __init__.
        _lock = getattr(self, "_approval_lock", None)
        if _lock is None:
            _lock = asyncio.Lock()
            try:
                self._approval_lock = _lock
            except AttributeError:
                pass
        from wisp.cli.ui.guard import maybe_arm_gate
        _guard = maybe_arm_gate(self)
        try:
            async with _lock:
                return await self._prompt_loop(tool_call, tool_name, args_map, approval_info)
        finally:
            if _guard is not None:
                _guard.restore()
            if typeahead is not None and typeahead.enabled:
                typeahead.resume()

    async def approve_for_subagent(self, tool_call: dict) -> bool:
        """`approve()` for a subagent's tool call.

        The prompt starts a spinner for the tool it just approved and this transport stops it when that tool's result is rendered. A subagent's results are not
        rendered here (the graph prints its own progress lines, `/spawn` its own status), so nothing would stop it and it kept repainting the terminal for as long as
        the REPL sat at its prompt.
        """
        try:
            return await self.approve(tool_call)
        finally:
            if self._spinner is not None:
                self._spinner.stop()

    async def _prompt_loop(self, tool_call: dict, tool_name: str,
                           args_map: dict, approval_info: Any) -> bool:
        """Run the y/n/v/a/d/c prompt until it resolves to allow/deny.

        Mapping lives in :func:`prompt_for_approval` (pure, piped-testable).
        ``CANCEL`` raises :class:`ApprovalCancelled` — a verdict, NOT a
        task cancellation: callers record it as an explicit denial so the
        model sees an outcome instead of replaying the call. Genuine
        external cancellation (SIGINT task-cancel) propagates untouched
        because only CancelledError/KeyboardInterrupt carry it, and this
        loop never synthesizes either from input bytes.
        """
        from wisp.cli.approval import (
            ApprovalCancelled,
            ApprovalTimeout,
            normalize_answer,
            prompt_for_approval,
            ApprovalVerdict,
            render_diff_view,
            render_approval_badge,
            render_approval_options,
        )

        while True:
            try:
                _reader = getattr(self, "_gate_key_reader", None)
                if _reader is not None:
                    raw = await asyncio.to_thread(_reader)
                    if raw == "":
                        print("No response within 30s — denying (fail-closed).", file=sys.stderr)
                        raise ApprovalTimeout(tool_name)
                else:
                    raw = await self._read_approval_answer_with_reminders(is_file_edit=approval_info.is_file_edit)
            except (EOFError, OSError):
                return False
            choice = normalize_answer(raw)
            try:
                verdict = prompt_for_approval(choice, is_file_edit=approval_info.is_file_edit)
            except KeyboardInterrupt:
                # Literal Ctrl+C byte only — genuine interrupt semantics.
                raise
            if verdict == ApprovalVerdict.VIEW:
                diff_output = render_diff_view(approval_info)
                print(file=sys.stderr)
                print(diff_output, file=sys.stderr)
                print(file=sys.stderr)
                print(render_approval_badge(approval_info), file=sys.stderr)
                print(render_approval_options(approval_info.is_file_edit), file=sys.stderr)
                continue
            if verdict in (ApprovalVerdict.APPROVE, ApprovalVerdict.APPROVE_ALWAYS):
                if verdict == ApprovalVerdict.APPROVE_ALWAYS:
                    self._approval_state.allow_tool(tool_name)
                self._get_spinner().start(f"{tool_name} {_args_preview(args_map)}")
                return True
            if verdict == ApprovalVerdict.AUTO_ALL:
                self._approval_state.set_auto()
                self._get_spinner().start(f"{tool_name} {_args_preview(args_map)}")
                return True
            if verdict in (ApprovalVerdict.REJECT, ApprovalVerdict.REJECT_ALWAYS):
                if verdict == ApprovalVerdict.REJECT_ALWAYS:
                    self._approval_state.deny_tool(tool_name)
                return False
            if verdict == ApprovalVerdict.BLOCK_ALL:
                self._approval_state.set_block()
                return False
            if verdict == ApprovalVerdict.CANCEL:
                print(dim(f"{status_symbols()['cancel']}  Turn cancelled."), file=sys.stderr)
                raise ApprovalCancelled(tool_name)
            # Unmapped input is fail-closed deny (mapper guarantees this,
            # but the loop stays total even if the mapper ever changes).
            return False

    @staticmethod
    def _read_approval_line(prompt_text: str, stop: threading.Event) -> str:
        """Blocking stdin read that notices cancellation within ~0.2s.

        select() keeps the worker thread polling instead of parking inside
        input(), so a cancelled approval can't leave an orphaned reader
        swallowing the user's next typed line — or worse, parking forever
        in input() on a pipe and hanging interpreter shutdown (to_thread
        workers are joined at loop close). Pipes are select()-able on
        POSIX, so the tty check is gone: any fileno-backed stdin polls;
        only fileno-less streams (StringIO, Windows console) use input().
        A stop that is already set returns immediately: parking in input()
        when cancellation predates the read reproduces the exact pipe-hang
        this helper exists to prevent (and breaks fileno-less test doubles).
        """
        if stop.is_set():
            return ""
        sys.stderr.write(prompt_text)
        sys.stderr.flush()
        selectable = False
        try:
            fileno = sys.stdin.fileno() if hasattr(sys.stdin, "fileno") else -1
            selectable = isinstance(fileno, int) and fileno >= 0 and hasattr(select, "select")
        except Exception:
            selectable = False
        if not selectable:
            try:
                return input(prompt_text)
            except (EOFError, OSError):
                return ""
        while not stop.is_set():
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.2)
            except (OSError, ValueError):
                # Non-selectable console (e.g. Windows): blocking input()
                # is the only option — same as the historical behavior.
                try:
                    return input(prompt_text)
                except (EOFError, OSError):
                    return ""
            if ready:
                try:
                    line = sys.stdin.readline()
                except Exception:
                    return ""
                return line if line else ""
        return ""

    async def _read_approval_answer(self) -> str:
        """Await one approval line; cancellation releases the reader thread."""
        stop = threading.Event()
        try:
            return await asyncio.to_thread(self._read_approval_line, dim("Approve? "), stop)
        finally:
            stop.set()

    _APPROVAL_REMINDER_EVERY_S = 45.0

    async def _read_approval_answer_with_reminders(self, is_file_edit: bool = False) -> str:
        """Read the answer, re-announcing on stdout while it pends.

        An unanswered prompt must never be indistinguishable from work in
        progress — the original hang report was exactly that confusion.
        """
        hint = "(y/n/v/a/d/c)" if is_file_edit else "(y/n/a/d/c)"
        while True:
            try:
                return await asyncio.wait_for(
                    self._read_approval_answer(),
                    timeout=self._APPROVAL_REMINDER_EVERY_S,
                )
            except asyncio.TimeoutError:
                print(warning(
                    f"⏸ still waiting for approval — check the prompt above "
                    f"{hint}"), flush=True)


    async def _send(self, event: dict) -> None:
        """Send compatibility shim.
        (some call-sites expect _send instead of send)."""
        await self.send(event)


    def start(self) -> None:
        """Start the transport."""
        logger.debug("CLITransport started")

    def stop(self) -> None:
        """Stop the transport."""
        if self._bg_task is not None:
            self._bg_task.cancel()
            self._bg_task = None
        if self._bg_queue is not None and self.background_agents is not None:
            try:
                self.background_agents.unsubscribe(self._bg_queue)
            except Exception:
                pass
            self._bg_queue = None
        logger.debug("CLITransport stopped")

    def _ensure_background_watch(self) -> None:
        """Start the settlement watcher once we're inside a running loop."""
        if (
            self.background_agents is None
            or self._bg_task is not None
            or self._stdout is None
        ):
            return
        try:
            self._bg_task = asyncio.get_running_loop().create_task(
                self._watch_background()
            )
        except RuntimeError:
            pass

    def _write_bg_line(self, out: Any, text: str) -> None:
        """Write one background notice without tearing the spinner row.

        Same pause/write/resume protocol as the SUBAGENT branch: the
        watcher shares stdout with the spinner, so an unpaused notice
        landing mid-frame smears the live row (GH#8).

        While the worker monitor owns the terminal (_suspend_bg_output),
        the line buffers instead — replayed in order on monitor exit.
        """
        if self._suspend_bg_output:
            self._pending_bg_lines.append(text)
            return
        spinner = self._get_spinner()
        had_row = self._spinner is not None and getattr(self._spinner, "_active", False)
        if had_row:
            spinner.pause()
        out.write(text)
        out.flush()
        if had_row:
            spinner.resume()

    def open_subagent_monitor(self) -> str:
        """Run the alternate-screen worker monitor; restore REPL after.

        /subagents bridge (GH#10): stops the spinner row, parks the
        typeahead stdin reader (same handshake as approval prompts), and
        suspends bg-notice writes while the Textual monitor owns the
        terminal. Everything is restored in ``finally`` — buffered notices
        replay in order — so the REPL scrollback continues (**no
        prompt_toolkit or Rich Live enters the REPL path**).
        Returns a one-line status for the REPL to print.
        """
        mgr = self.background_agents
        telemetry = getattr(mgr, "telemetry", None) if mgr is not None else None
        if mgr is None or telemetry is None:
            return "No background agents in this session."
        if not sys.stdin.isatty():
            return "The worker monitor needs an interactive terminal."
        if self._spinner is not None:
            self._spinner.stop()
        typeahead = TypeAheadBuffer.active_instance()
        parked = typeahead is not None and typeahead.enabled
        if parked:
            typeahead.pause()
        self._suspend_bg_output = True
        pending: list[str] = []
        try:
            from wisp.repl.subagent_monitor import SubagentMonitorApp
            SubagentMonitorApp(telemetry, manager=mgr).run()
        except Exception as exc:
            logger.debug("Subagent monitor failed", exc_info=True)
            return f"Monitor failed: {exc}"
        finally:
            self._suspend_bg_output = False
            if parked:
                typeahead.resume()
            pending, self._pending_bg_lines = self._pending_bg_lines, []
            out = self._stdout or sys.stdout
            for line in pending:
                self._write_bg_line(out, line)
        return f"Monitor closed ({len(pending)} buffered notice(s) replayed)."

    async def _watch_background(self) -> None:
        """Print spawn_background lifecycle notices between turn output.

        Mirrors the WebSocket settlement pusher (server/routes/agents.py):
        same subscription, terminal transport instead of a socket.
        """
        self._bg_queue = self.background_agents.subscribe()
        try:
            while True:
                event = await self._bg_queue.get()
                etype = event.get("type", "")
                if etype == "agent_settled":
                    who = event.get("label") or event.get("agent_id", "?")
                    mark = status_symbols()["ok" if event.get("ok") else "fail"]
                    parts = [f"[bg] {mark} {who} settled"]
                    elapsed = event.get("elapsed_seconds")
                    if elapsed is not None:
                        parts.append(f"in {elapsed}s")
                    # A failure's error matters more than partial output.
                    summary = event.get("error") or event.get("summary") or ""
                    if summary:
                        parts.append(f"\u2014 {summary[:160]}")
                    parts.append(
                        f'fetch: subagent_result {{"agent_id": "{event.get("agent_id", "")}"}}'
                    )
                    out = self._stdout or sys.stdout
                    self._write_bg_line(out, "\n" + dim(" ".join(str(x) for x in parts)) + "\n")
                elif etype == "agent_started":
                    who = event.get("label") or event.get("agent_id", "?")
                    # Batch fanout launches are announced once by the
                    # tool-result render; per-agent started lines would
                    # only duplicate that roster.
                    if str(who).startswith("fanout-"):
                        continue
                    out = self._stdout or sys.stdout
                    self._write_bg_line(out, "\n" + dim(f"[bg] started {who} (continues across turns)") + "\n")
                # agent_progress intentionally unrendered: per-turn noise.
                # Full fidelity lives in the telemetry rings (GH#9/10) for the
                # monitor; subagent_list remains the polling surface.
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Background watcher stopped", exc_info=True)

    # ── Backward compatibility with old WispAgentCore ───────────────

    async def _execute_turn(self, system: str, workspace: str) -> None:
        """Backward-compat shim for old WispAgentCore._execute_loop.

        Note: new code path uses entry.py → runtime.run_turn → engine.turn.
        This shim exists only for callers that still go through old agent.py.
        """
        runtime = self.runtime
        # Pop the last user message (old behavior)
        if hasattr(runtime, "messages") and runtime.messages:
            if runtime.messages[-1].get("role") == "user":
                runtime.messages.pop()
        try:
            if hasattr(runtime, "_arun"):
                async for _event in runtime._arun(system, workspace):
                    pass
                self._interrupted = False
                if hasattr(runtime, "_interrupted"):
                    runtime._interrupted = False
        except KeyboardInterrupt:
            self._interrupted = True
            if hasattr(runtime, "_interrupted"):
                runtime._interrupted = True
            raise
        except asyncio.CancelledError:
            self._interrupted = True
            if hasattr(runtime, "_interrupted"):
                runtime._interrupted = True
            raise

    # ── Banner ──────────────────────────────────────────────────────

    @staticmethod
    def _tidy_session_info(session: dict) -> tuple[str, str]:
        """Short session id and home-collapsed workspace for display.

        The full UUID stays available via /resume; the banner only needs
        enough to recognize a session at a glance.
        """
        sid = str(session.get("id", "unknown"))
        short_id = sid.split("-")[0] if "-" in sid else sid[:8]
        ws = str(session.get("workspace", "."))
        home = str(Path.home())
        if ws == home:
            ws_display = "~"
        elif ws.startswith(home + "/"):
            ws_display = "~" + ws[len(home):]
        else:
            ws_display = ws
        return short_id, ws_display

    def print_banner(
        self, stdout: Any, session: dict, model: str, skill: str | None = None
    ) -> None:
        """Print REPL startup banner with session info.

        Compact two-line header — no box panel. The REPL is interactive; a
        heavy frame on every launch is noise.
        """
        short_id, ws_display = self._tidy_session_info(session)
        msg_count = len(session.get("messages", []))

        title = bold("🔮 Wisp")
        meta_bits = [model]
        if skill:
            meta_bits.append(skill)
        stdout.write(f"\n  {title} {dim('· ' + ' · '.join(meta_bits))}\n")
        info_bits = [short_id, ws_display]
        if msg_count:
            info_bits.append(f"{msg_count} messages")
        stdout.write(f"  {dim(' · '.join(info_bits))}\n")
        stdout.write(f"  {dim('/help for commands · Ctrl+C/D to exit')}\n\n")
        stdout.flush()

    def print_continuation_banner(self, stdout: Any, session: dict, model: str) -> None:
        """Print session continuation banner — compact, un-boxed."""
        short_id, ws_display = self._tidy_session_info(session)
        msg_count = len(session.get("messages", []))
        title = session.get("title", "")

        header = "📋 Continuing Session"
        if title:
            header = f"{header} · {title}"
        stdout.write(f"\n  {bold(header)} {dim('· ' + model)}\n")
        info_bits = [short_id, f"{msg_count} messages", ws_display]
        stdout.write(f"  {dim(' · '.join(info_bits))}\n")

        # Find last user message
        last_user = None
        for m in reversed(session.get("messages", [])):
            if m.get("role") == "user":
                text = m.get("content", "")
                if isinstance(text, str) and text.strip():
                    last_user = text.strip()
                    break
        if last_user:
            preview = last_user[:80].replace("\n", " ")
            if len(last_user) > 80:
                preview += "..."
            stdout.write(f"  {dim('Last: ' + preview)}\n")

        stdout.write(f"  {dim('/help for commands · Ctrl+C/D to exit')}\n\n")
        stdout.flush()

    # ── Thinking / content buffering ────────────────────────────────

    def _buffer_thinking(self, text: str) -> None:
        """Accumulate thinking text instead of rendering immediately."""
        self._thinking_buffer.append(text)
        self._in_thinking = True

    def _buffer_content(self, text: str) -> None:
        """Accumulate content text instead of rendering immediately."""
        self._content_buffer.append(text)
        self._in_content = True

    def _md_ensure_state(self) -> None:
        """Lazily init stager state — transports built by hand in tests."""
        if not hasattr(self, "_md_hold"):
            self._md_hold = ""
            self._md_fence_open = False
            self._md_fence_body = []

    def _feed_markdown(self, stdout: Any, text: str) -> None:
        """Stream deltas; style markdown block lines once complete.

        Flowing paragraphs paint token-by-token with zero delay. Lines that
        START a block construct are held until their newline arrives, then
        painted styled. Fence bodies accumulate until the closing tick.
        """
        self._md_ensure_state()
        buf = self._md_hold + text
        self._md_hold = ""
        while True:
            nl = buf.find("\n")
            if nl < 0:
                break
            line = buf[:nl]
            buf = buf[nl + 1:]
            self._paint_md_line(stdout, line + "\n")
        # No newline yet: hold only confirmed block-start partials.
        if buf and (self._md_fence_open or _md_is_block_start(buf)):
            self._md_hold = buf
        elif buf:
            stdout.write(buf)
            stdout.flush()

    def _paint_md_line(self, stdout: Any, line: str) -> None:
        """Paint one completed line through the markdown state machine."""
        s = line.strip()
        if self._md_fence_open:
            if s.startswith("```"):
                self._md_fence_body.append("")
                block = "```" + _md_lang(self._md_fence_body[0]) + "\n" \
                        + "\n".join(self._md_fence_body[1:-1]) + "\n```"
                stdout.write(_render_markdown_block(block, width=_term_width())
                             + "\n")
                self._md_fence_open = False
                self._md_fence_body = []
            else:
                self._md_fence_body.append(line.rstrip("\n"))
            return
        if s.startswith("```"):
            self._md_fence_open = True
            self._md_fence_body = [s]
            return
        if _md_is_block_start(line.rstrip("\n")):
            stdout.write(_render_markdown_block(line.rstrip("\n"),
                                                width=_term_width()) + "\n")
        else:
            stdout.write(line)
        stdout.flush()

    def _flush_md_hold(self, stdout: Any) -> None:
        """Turn end / tool boundary: paint anything still held."""
        self._md_ensure_state()
        if self._md_hold:
            held = self._md_hold
            self._md_hold = ""
            if self._md_fence_open:
                block = "```" + _md_lang(self._md_fence_body[0] if self._md_fence_body else "") + "\n" \
                        + "\n".join(self._md_fence_body[1:] if len(self._md_fence_body) > 1 else []) + "\n" + held
                stdout.write(_render_markdown_block(block, width=_term_width()) + "\n")
                self._md_fence_open = False
                self._md_fence_body = []
            else:
                stdout.write(held)
            stdout.flush()

    def _flush_thinking(self, stdout: Any, width: int | None = None) -> None:
        """Render accumulated thinking as a structured block."""
        if not self._thinking_buffer:
            return
        full = "".join(self._thinking_buffer)
        self._thinking_buffer = []
        self._in_thinking = False
        if not full.strip():
            return
        w = width or _term_width()
        show_thinking = (
            getattr(self.config, "show_thinking", False) if self.config else False
        )
        if show_thinking:
            rendered = _render_thinking_block(full, box_mode=True, width=w)
            if rendered:
                stdout.write(rendered + "\n")
        else:
            line_count = full.count("\n") + 1
            # Extract first meaningful line as preview
            preview = ""
            for line in full.strip().splitlines():
                stripped = line.strip()
                if stripped:
                    preview = stripped[:60]
                    if len(stripped) > 60:
                        preview += "..."
                    break
            if preview:
                plural = "line" if line_count == 1 else "lines"
                if is_accessible():
                    stdout.write(
                        dim(f'  [Thinking] "{preview}" — {line_count} {plural}, /thinking to expand\n')
                    )
                else:
                    stdout.write(
                        dim(f'  {status_symbols()["thinking"]} Thinking: "{preview}" ({line_count} {plural} — /thinking to expand)\n')
                    )
            else:
                plural = "line" if line_count == 1 else "lines"
                if is_accessible():
                    stdout.write(
                        dim(f"  [Thinking] {line_count} {plural} — use /thinking to expand\n")
                    )
                else:
                    stdout.write(
                        dim(f"  {status_symbols()['thinking']} Thinking... ({line_count} {plural} — /thinking to expand)\n")
                    )
        stdout.flush()

    def _flush_content(self, stdout: Any, width: int | None = None) -> None:
        """Render accumulated content as a structured block."""
        self._flush_md_hold(stdout)
        if getattr(self, "_streaming_content_live", False):
            # Deltas already went to the terminal live — just end the line.
            self._streaming_content_live = False
            self._in_content = False
            stdout.write("\n")
            stdout.flush()
            return
        if not self._content_buffer:
            return
        full = "".join(self._content_buffer)
        self._content_buffer = []
        self._in_content = False
        if not full.strip():
            return
        w = width or _term_width()
        # The response is the payload of the turn; when it follows heavy
        # tool output, one blank line keeps it from blurring into noise.
        prefix = "\n" if getattr(self, "_last_block_was_tool", False) else ""
        self._last_block_was_tool = False
        rendered = _render_content_block(full, box_mode=True, width=w)
        if rendered:
            stdout.write(prefix + rendered + "\n")
        stdout.flush()

    # ── Wait clock (latency contract) ──────────────────────────────

    def start_wait_clock(self, stdout: Any | None = None) -> None:
        """Render growing elapsed time while nothing else has rendered.

        The dead-air rule: between Enter and the first provider event the
        terminal must show that time is passing. Tty-only — piped output
        stays clean for scripting. Minimal mode keeps only outcome lines,
        so the ticker is suppressed there too.
        """
        out = stdout or self._stdout or sys.stdout
        if not hasattr(out, "isatty") or not out.isatty():
            return
        if get_output_mode() == OutputMode.MINIMAL:
            return
        self._wait_started = time.monotonic()
        self._wait_stop = threading.Event()
        # Serializes ticks against shutdown: without it a tick already
        # past its sleep check can land after stop_wait_clock returns,
        # printing 'waiting' below real output.
        self._wait_lock = threading.Lock()

        def _label(elapsed: float) -> str:
            # Mode parity (design principle 5): unicode glyphs only in the
            # unicode mode; accessible spells the state out.
            if is_accessible():
                return f"[waiting] {elapsed:.1f}s"
            if get_output_mode() == OutputMode.UNICODE:
                return f"… waiting · {elapsed:.1f}s"
            return f"... waiting - {elapsed:.1f}s"

        def _tick() -> None:
            while not self._wait_stop.wait(0.25):
                with self._wait_lock:
                    if self._wait_stop.is_set():
                        break
                    elapsed = time.monotonic() - self._wait_started
                    try:
                        out.write(f"\r  {dim(_label(elapsed))}")
                        out.flush()
                    except Exception:
                        break

        self._wait_thread = threading.Thread(target=_tick, daemon=True)
        self._wait_thread.start()

    def stop_wait_clock(self, stdout: Any | None = None) -> None:
        stop = getattr(self, "_wait_stop", None)
        if stop is None:
            return
        stop.set()
        thread = getattr(self, "_wait_thread", None)
        if thread is not None:
            thread.join(timeout=1.0)
        lock = getattr(self, "_wait_lock", None)
        if lock is not None:
            with lock:
                pass  # any in-flight tick has fully landed
        self._wait_stop = None
        self._wait_thread = None
        out = stdout or self._stdout or sys.stdout
        if hasattr(out, "isatty") and out.isatty():
            # Erase the ticker line so real output starts clean.
            out.write("\r\033[K")
            out.flush()

    def _reset_buffers(self) -> None:
        """Reset all buffers for a new turn."""
        self._thinking_buffer = []
        self._content_buffer = []

        self._in_thinking = False
        self._in_content = False
        if self._spinner is not None:
            self._spinner.stop()
        self._turn_number += 1
        self._progress.start_turn(self._turn_number)
        self._phase = "understand"

    def _get_spinner(self) -> Spinner:
        """Lazily create spinner bound to the chrome stream."""
        if self._spinner is None:
            stream = getattr(self, "_stderr", None) or sys.stderr
            self._spinner = Spinner(stream, mode=get_output_mode())
        return self._spinner

    @staticmethod
    def _is_error_result(result: Any) -> bool:
        """Check if a tool result indicates an error."""
        from wisp.transport.renderer import result_is_error
        return result_is_error(result)

    # ── CLI-specific methods ──────────────────────────────────────

    def _render_event(self, stdout: Any, event: AgentEvent | dict,
                      stderr: Any = None) -> None:
        """Render an event with structured formatting.

        Prose/data write to ``stdout``; every chrome line writes to
        ``stderr``. Falls back to ``stdout`` when no stderr is wired so
        existing single-stream callers and tests keep working.
        """
        err = stderr or getattr(self, "_stderr", None) or stdout
        self.stop_wait_clock(stdout)
        # Normalize to AgentEvent
        if isinstance(event, dict):
            ev_data = event.get("data", {})
            if not ev_data:
                ev_data = {k: v for k, v in event.items() if k != "type"}
            ev = AgentEvent(type=event.get("type", ""), data=ev_data)
        else:
            ev = event

        etype = ev.type
        width = _term_width()

        # Feed to progress tracker for phase detection
        new_phase = self._progress.on_event(ev)
        if new_phase and new_phase != self._phase:
            self._phase = new_phase
            bar = render_phase_bar(new_phase, {"tools_run": self._progress.progress.tools_run}, width)
            if bar:
                err.write(bar + "\n")
                err.flush()

        if etype == EventType.THINKING:
            if self._in_content:
                return
            if not self._in_thinking:
                self._flush_content(stdout, width)
                self._in_thinking = True
            self._buffer_thinking(ev.text)

        elif etype == EventType.CONTENT:
            if self._in_thinking:
                self._flush_thinking(err, width)
            # Token streaming: write each delta as it arrives. The old
            # behavior buffered everything and painted one block at the
            # first boundary — users watched silence for the whole answer.
            if not getattr(self, "_streaming_content_live", False):
                prefix = "\n" if self._last_block_was_tool else ""
                self._last_block_was_tool = False
                if is_accessible():
                    stdout.write(prefix + "[Response]\n")
                else:
                    stdout.write(prefix)
                self._streaming_content_live = True
            self._feed_markdown(stdout, ev.text)

        elif etype == EventType.TOOL_CALL:
            self._flush_thinking(err, width)
            self._flush_content(stdout, width)
            name = ev.data.get("name", "")
            args = ev.data.get("arguments", {})
            if name == "run_bash" and get_output_mode() != OutputMode.MINIMAL:
                # The human sees the exact command, all lines of it — the
                # spinner label below stays a collapsed live row.
                cmd = str((args or {}).get("command", "") or "")
                if cmd.strip():
                    cmd_lines = cmd.strip("\n").split("\n")
                    stdout.write(dim(f"  $ {cmd_lines[0]}") + "\n")
                    for cont in cmd_lines[1:]:
                        stdout.write(dim(f"    {cont}") + "\n")
                    stdout.flush()
            label = f"{name} {_args_preview(args)}"
            spinner = self._get_spinner()
            spinner.start(label)

        elif etype == EventType.TOOL_RESULT:
            self._flush_thinking(err, width)
            self._flush_content(stdout, width)
            name = ev.data.get("name", "")
            result = ev.data.get("result", "")
            duration_ms = ev.data.get("duration_ms")
            if duration_ms and duration_ms < 50:
                # Fast tools: stop spinner, show result inline
                if self._spinner is not None:
                    self._spinner.stop()
                rendered = self._render_tool_result(name, result, duration_ms, width)
                if rendered:
                    self._last_block_was_tool = True
                    stdout.write(rendered + "\n")
                    stdout.flush()
            else:
                spinner = self._get_spinner()
                duration_str = _format_duration(duration_ms) if duration_ms else ""
                label = f"{name} {duration_str}".strip()
                if self._is_error_result(result):
                    spinner.fail(label)
                else:
                    spinner.succeed(label)
                # Show result content below spinner line
                rendered = self._render_tool_result(name, result, duration_ms, width, skip_header=True)
                if rendered:
                    self._last_block_was_tool = True
                    stdout.write(rendered + "\n")
                    stdout.flush()

        elif etype == EventType.DONE:
            self._flush_thinking(err, width)
            self._flush_md_hold(stdout)
            self._flush_content(stdout, width)
            if getattr(self, "_warn_counts", None):
                self._warn_counts.clear()
            # Ensure spinner is stopped on turn completion
            if self._spinner is not None:
                self._spinner.stop()

        elif etype == EventType.ERROR:
            self._flush_thinking(err, width)
            self._flush_content(stdout, width)
            # Stop spinner on errors so it doesn't keep spinning
            if self._spinner is not None:
                self._spinner.stop()
            msg = ev.data.get("message", "")
            code = ev.data.get("code")
            if code:
                # rustc-style structured diagnostic (aesthetics §3).
                header = f"error[{code}]: {msg}"
                err.write(error(header) + "\n")
                for ctx_line in ev.data.get("context") or []:
                    err.write(dim(f"  → {ctx_line}") + "\n")
                hint = ev.data.get("hint")
                if hint:
                    err.write(dim(f"help: {hint}") + "\n")
                err.flush()
            else:
                error_prefix = "[ERROR] " if is_accessible() else f"{status_symbols()['fail']} "
                err.write(
                    _box(f"{error_prefix}{msg}", title="Error", style="error", double=True, width=width)
                    + "\n"
                )
                err.flush()

        elif etype == EventType.PROVIDER_STATUS:
            self._flush_thinking(err, width)
            rendered = render_provider_status(ev, width)
            if rendered:
                stdout.write(rendered + "\n")
                stdout.flush()

        elif etype == EventType.SUBAGENT:
            self._flush_thinking(err, width)
            rendered = render_subagent_status(ev, width)
            if rendered:
                # Permanent line: finalize the live status row above it,
                # then let the spinner reclaim the bottom edge.
                spinner = self._get_spinner()
                had_row = self._spinner is not None and getattr(self._spinner, "_active", False)
                if had_row:
                    spinner.pause()
                err.write(rendered + "\n")
                err.flush()
                if had_row:
                    spinner.resume()

        elif etype == EventType.STEERING_INJECT:
            self._flush_thinking(err, width)
            self._flush_content(stdout, width)
            text = str(ev.data.get("text", "")).strip()
            if text and get_output_mode() != OutputMode.MINIMAL:
                sym = status_symbols()
                if is_accessible():
                    line = f"  [STEER] {text}"
                else:
                    line = f"  {sym['steer']} steering · {text}"
                err.write(dim(line) + "\n")
                err.flush()

        elif etype == EventType.SYSTEM:
            self._flush_thinking(err, width)
            self._flush_content(stdout, width)
            level = ev.data.get("level", "info")
            if level == "debug":
                return
            msg = ev.data.get("message", "")
            # Heartbeats are motion, not history: refresh the live status
            # row instead of appending lines (aesthetics §2).
            if msg.startswith("⏳") and get_output_mode() != OutputMode.MINIMAL:
                spinner = self._get_spinner()
                if getattr(self._spinner, "_active", False):
                    spinner.update(msg)
                    return
            if level == "warning":
                counts = getattr(self, "_warn_counts", None)
                if counts is None:
                    counts = self._warn_counts = {}
                n = counts.get(msg, 0) + 1
                self._warn_counts[msg] = n
                if n == 1:
                    err.write(warning(f"  ⚠ {msg}\n"))
                elif n == 3:
                    err.write(warning(f"  ⚠ ×{n} {msg}\n"))
                # 2nd and 4th+ occurrences stay silent — noise budget.
            else:
                err.write(info(f"  ℹ {msg}\n"))
            err.flush()

        elif etype == EventType.APPROVAL_REQUEST:
            # Silently absorbed — handler resolves on next step
            pass

        elif etype == EventType.STEERING_PAUSED:
            err.write(
                warning(f"  ⏸  Steering paused: {ev.data.get('reason', '')}\n")
            )
            err.flush()

        elif etype == EventType.STEERING_RESUMED:
            err.write(success("  ▶  Steering resumed\n"))
            err.flush()

        else:
            # Default: silently ignore unknown event types
            # (checkpoint, stream_complete, custom extension events, etc.)
            pass

    def _render_tool_result(
        self, name: str, result: Any, duration_ms: float | None, width: int,
        skip_header: bool = False,
    ) -> str | None:
        """Render a tool result with structured output and diff support.
        
        Supports all output modes: unicode, ascii, accessible, minimal.
        """
        duration_str = _format_duration(duration_ms)

        # Parse JSON result and determine true success/error status
        meta: dict | None = None
        parsed: dict | None = None
        result_text: str
        if isinstance(result, str) and result.startswith("{"):
            try:
                parsed = json.loads(result)
                meta = parsed.get("metadata", {})
                result_text = _coerce_tool_data(parsed.get("data", result))
            except (json.JSONDecodeError, KeyError):
                result_text = str(result)
        elif isinstance(result, dict):
            meta = result.get("metadata", {})
            # Structured payloads (spawn/fanout/MCP) carry non-string data;
            # coercing here keeps preview/wrap code on strings downstream.
            result_text = _coerce_tool_data(result.get("data", result))
        else:
            result_text = str(result)

        from wisp.transport.renderer import result_is_error
        is_error = result_is_error(result)

        # Mode-aware icon selection
        sym = status_symbols()
        icon = sym["fail"] if is_error else sym["ok"]

        diff_text = (meta or {}).get("diff", "")
        is_edit_tool = name in ("write_file", "edit_file", "edit_file_multi")

        # Helper: clean header \u2014 icon colored, name plain, duration dim. No fill dots.
        def _build_header(icon_str: str, tool_name: str, dur_str: str) -> str:
            icon_color = error if is_error else success
            head = f"  {icon_color(icon_str)} {tool_name}"
            if dur_str:
                dur = "\u00B7 " + dur_str
                head += f" {dim(dur)}"
            return head

        # Edit tools with a diff: show diff regardless of success/failure.
        # Minimal mode skips the box entirely (summary line is enough);
        # accessible mode strips ANSI so screen readers get clean text.
        if is_edit_tool and diff_text:
            mode = get_output_mode()
            if mode == OutputMode.MINIMAL:
                summary = _preview_lines(result_text, max_lines=1)
                header = _build_header(icon, name, duration_str) \
                    if not skip_header else ""
                parts = [p for p in (header, summary) if p]
                return "\n".join(parts)
            summary = _preview_lines(result_text, max_lines=1)
            try:
                from wisp.diff_renderer import render_diff_box, shorten_diff_title
                lang = _detect_language(meta.get("path", ""))
                plain_diff = mode == OutputMode.ACCESSIBLE
                diff_box = render_diff_box(
                    diff_text,
                    title=shorten_diff_title(meta.get("path", "")),
                    width=width,
                    box_mode=True,
                    language=None if plain_diff else lang,
                    plain=plain_diff,
                    # 0 = unlimited. getattr-with-default so configs and
                    # test doubles predating the setting keep today's cap.
                    max_lines=(getattr(self.config, "diff_max_lines", 50)
                               if self.config else 50),
                )
                if skip_header:
                    return f"{summary}\n{diff_box}"
                header = _build_header(icon, name, duration_str)
                return f"{header}\n{summary}\n{diff_box}"
            except ImportError:
                pass

        # Full-output tools (non-edit): the human terminal renders everything
        # — resolve sink previews to their on-disk logs, then show all lines.
        if name in _FULL_OUTPUT_TOOLS and not is_edit_tool:
            output_str = _resolve_full_output(result_text, _transport_workspace(self))
            if not self.show_tool_output:
                line_count = output_str.count("\n") + 1
                return f"{_build_header(icon, name, duration_str)}{dim(f' — {line_count} lines')}"

            # Light framing: thin dim rule + indented output (no heavy box, no emoji)
            label_str = f"{name} output"
            rule = _rule("-", label_str, style_fn=dim, width=width)
            indented = _full_lines(output_str)
            if skip_header:
                return indented
            header = _build_header(icon, name, duration_str)
            return f"{header}\n{rule}\n{indented}"

        # Regular / compact tool results: every line, no truncation marker.
        if not self.show_tool_output:
            if skip_header:
                return None
            return _build_header(icon, name, duration_str)

        preview = _full_lines(result_text)
        if skip_header:
            return preview
        header = _build_header(icon, name, duration_str)
        return f"{header}\n{preview}" if preview else header


# ── Signal handling ────────────────────────────────────────────────


def _handle_sigint(signum, frame):
    """Mark interruption on all live transport instances AND their cores."""
    for inst in _transport_instances:
        inst._interrupted = True
        if hasattr(inst, "runtime") and hasattr(inst.runtime, "_interrupted"):
            inst.runtime._interrupted = True
        if hasattr(inst, "core") and hasattr(inst.core, "_interrupted"):
            inst.core._interrupted = True
        # Stop spinner immediately so it doesn't keep writing frames
        if hasattr(inst, "_spinner") and inst._spinner is not None:
            inst._spinner.stop()
    print(error("\n\n⏹  Interrupted. Finishing current step... (Ctrl+C again to force quit)"))
    signal.signal(signal.SIGINT, signal.default_int_handler)


def _install_signal_handler():
    """Register interrupt handler and reset interrupt state on all instances."""
    global _old_sigint_handler
    for inst in _transport_instances:
        inst._interrupted = False
    _old_sigint_handler = signal.signal(signal.SIGINT, _handle_sigint)


def _restore_signal_handler():
    """Restore the previous SIGINT handler."""
    global _old_sigint_handler
    if _old_sigint_handler is not None:
        signal.signal(signal.SIGINT, _old_sigint_handler)
        _old_sigint_handler = None


# ── Standalone event renderer (for programmatic use) ───────────────


def _render_event(
    event: AgentEvent,
    show_thinking: bool = False,
    show_tool_output: bool = True,
    box_mode: bool = True,
) -> Optional[str]:
    """Render an AgentEvent to a terminal string. Returns None for silent events."""
    etype = event.type

    if etype == EventType.CONTENT:
        raw = event.text
        if not box_mode:
            return raw
        return _render_content_block(raw, box_mode=True, width=80)

    if etype == EventType.THINKING:
        text = event.text
        if not show_thinking:
            line_count = text.count("\n") + 1
            return dim(f"  {status_symbols()['thinking']} Thinking... ({line_count} lines — /thinking to expand)")
        return _render_thinking_block(text, box_mode=True, width=80)

    if etype == EventType.TOOL_CALL:
        name = event.data.get("name", "")
        args = event.data.get("arguments", {})
        return _render_tool_call(name, args, box_mode=True)

    if etype == EventType.TOOL_RESULT:
        name = event.data.get("name", "")
        result = event.data.get("result", "")
        return f"  {status_symbols()['ok']} {name}: {result}"[:200]

    if etype == EventType.ERROR:
        return f"  {status_symbols()['fail']} Error: {event.text}"

    if etype == EventType.SYSTEM:
        return f"  ℹ {event.data.get('message', '')}"

    if etype == EventType.PROVIDER_STATUS:
        return render_provider_status(event, width=80)

    if etype == EventType.SUBAGENT:
        return render_subagent_status(event, width=80)

    if etype == EventType.DONE:
        return None

    return None
