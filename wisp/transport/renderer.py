"""CLI rendering utilities — pure functions for formatting terminal output.

Extracted from wisp/transport/cli.py to make rendering logic testable
and reusable across transports.

Uses width-aware rendering (CJK, emoji, combining chars) with fallback
modes: unicode, ascii, accessible, minimal.
"""

from __future__ import annotations

from typing import Any, Optional

from wisp.colors import bold, dim, error, warning, success, accent
from wisp.core.events import AgentEvent
from wisp.terminal_width import (
    display_width,
    pad_right,
    wrap_text_wide,
    BoxChars,
    OutputMode,
    get_output_mode,
    is_accessible,
    status_symbols,
    truncate,
)


def result_is_error(result: Any) -> bool:
    """Authoritative tool-result failure check (Finding A + 13F.1 R2).

    success icon <=> this returns False. Delegates to the canonical outcome
    classifier in `wisp.core.events` — the module that owns the status
    taxonomy — so this and every other consumer answer the question the same
    way. See `OutcomeClass` for the full taxonomy (a POLICY_DENIED result is
    a failure that must not be retried; a transient ERROR may be).
    """
    from wisp.core.events import is_error_outcome
    return is_error_outcome(result)


def format_duration(duration_ms: float | None) -> str:
    """Format a duration in milliseconds to a human-readable string."""
    if duration_ms is None:
        return ""
    if duration_ms < 1:
        return f"{duration_ms * 1000:.0f}μs"
    if duration_ms < 1000:
        return f"{duration_ms:.0f}ms"
    if duration_ms < 60000:
        return f"{duration_ms / 1000:.1f}s"
    mins = int(duration_ms / 60000)
    secs = (duration_ms % 60000) / 1000
    return f"{mins}m {secs:.0f}s"


def format_arg_value(key: str, value) -> str:
    """Format a single argument value for display."""
    if key in ("path", "command", "pattern", "filepath"):
        s = str(value)
        if len(s) > 60:
            s = s[:57] + "..."
        return s
    if key in ("content", "text", "old", "new", "old_text", "new_text", "patch"):
        if isinstance(value, str):
            lines = len(value.splitlines())
            if lines > 1:
                return f"({lines} lines, {len(value)} chars)"
            return f"({len(value)} chars)"
        return str(value)[:60]
    if key in ("edits",):
        if isinstance(value, list):
            return f"({len(value)} edit blocks)"
        return str(value)[:40]
    if key in ("arguments", "args"):
        if isinstance(value, dict):
            return f"({len(value)} keys)"
        return str(value)[:40]
    s = " ".join(str(value).split())
    if len(s) > 80:
        s = s[:77] + "..."
    return s


def wrap_text(text: str, width: int, indent: str = "") -> list[str]:
    """Wrap text to display width, accounting for wide characters.

    Uses display-width-aware wrapping instead of naive character count.
    """
    return wrap_text_wide(text, width, indent)


def render_tool_call(name: str, args: dict, box_mode: bool = True) -> str:
    """Render a tool call with structured argument display."""
    box = BoxChars()
    if box.mode == OutputMode.ACCESSIBLE:
        lines = [dim(f"  [TOOL] {name}")]
    elif box.mode == OutputMode.MINIMAL:
        lines = [f"  tool: {name}"]
    else:
        lines = [dim(f"  🔧 {name}")]
    if args:
        for key, value in args.items():
            val_str = format_arg_value(key, value)
            lines.append(dim(f"  │  {key}: {val_str}"))
    return "\n".join(lines)


def render_thinking_block(text: str, box_mode: bool, width: int) -> Optional[str]:
    """Render buffered thinking text as a block."""
    if not text.strip():
        return None
    inner_w = width - 4
    wrapped = wrap_text(text.strip(), inner_w)

    if is_accessible():
        # Accessible mode: semantic label, no emoji
        header = _rule("─", "Reasoning:", style_fn=dim, width=width)
        if box_mode:
            body = "\n".join(dim(f"  {line}") for line in wrapped)
        else:
            body = "\n".join(dim(f"  {line}") for line in wrapped)
        return f"{header}\n{body}"

    if box_mode:
        header = _rule("·", "🧠 Reasoning", style_fn=dim, width=width)
        body = "\n".join(dim(f"  {line}") for line in wrapped)
        return f"{header}\n{body}"
    else:
        header = _rule("─", "🧠 Reasoning", style_fn=dim, width=width)
        body = "\n".join(dim(f"  {line}") for line in wrapped)
        return f"{header}\n{body}"


def render_content_block(text: str, box_mode: bool, width: int) -> Optional[str]:
    """Render buffered content text as a block.

    The assistant's answer is left to breathe — no framing rule. Accessible
    mode keeps a ``[Response]`` label so screen readers can announce it.
    """
    if not text.strip():
        return None
    inner_w = width - 4
    wrapped = wrap_text(text.strip(), inner_w)
    if is_accessible():
        return "[Response]\n" + "\n".join(wrapped)
    return "\n".join(wrapped)


def render_done_reason(event: AgentEvent, iterations: int) -> Optional[str]:
    """Render the turn completion reason."""
    reason = event.data.get("reason", "")
    if is_accessible():
        # Accessible mode: text descriptions instead of emoji
        if reason == "max_iterations":
            return warning(
                f"\n  [WARNING] Max iterations ({iterations}) reached. "
                "Type 'continue' or increase --max-iterations."
            )
        elif reason == "max_reflections":
            return warning(f"\n  [REFLECT] Reflective loop detected after {iterations} iterations.")
        elif reason == "interrupted":
            return dim("\n  [INTERRUPTED]")
        elif reason == "error":
            return error("\n  [ERROR] Stream error — turn aborted.")
        return None

    if reason == "max_iterations":
        return warning(
            f"\n  ⚠️  Max iterations ({iterations}) reached. "
            "Type 'continue' or increase --max-iterations."
        )
    elif reason == "max_reflections":
        return warning(f"\n  🔄  Reflective loop detected after {iterations} iterations.")
    elif reason == "interrupted":
        return dim("\n  ⏹  Interrupted.")
    elif reason == "error":
        return error("\n  ✗ Stream error — turn aborted.")
    return None


# ── Internal helpers (also used by cli.py) ─────────────────────────

def _box(content: str, title: str = "", style: str = "dim",
         double: bool = False, width: Optional[int] = None) -> str:
    """Wrap content in a box-drawn panel."""
    from wisp.colors import muted

    box = BoxChars()
    mode = box.mode

    if width is None:
        width = 80

    # Pick style function
    style_fn = {"dim": dim, "error": error, "success": success, "muted": muted}.get(style, dim)

    if mode == OutputMode.MINIMAL:
        # Minimal mode: no boxes
        if title:
            return f"[{title}]\n{content}"
        return content

    inner_width = width - 4

    # Build top border
    if title:
        if mode == OutputMode.ACCESSIBLE:
            title_text = f"[ {title} ]"
            top = title_text + "-" * max(0, width - display_width(title_text))
        else:
            title_text = f" {title} "
            available = width - 2
            title_width = display_width(title_text)
            if title_width > available:
                title_text = title_text[:available]
                title_width = display_width(title_text)
            left = (available - title_width) // 2
            right = available - title_width - left
            if double:
                hz = "═"
                top = "╔" + hz * left + title_text + hz * right + "╗"
            else:
                top = box.tl + box.hz * left + title_text + box.hz * right + box.tr
    else:
        if mode != OutputMode.ACCESSIBLE and double:
            # Only use unicode double borders in unicode mode
            hz = "═"
            top = "╔" + hz * (width - 2) + "╗"
        else:
            top = box.top(width)

    # Build bottom border
    if double:
        if mode == OutputMode.ACCESSIBLE:
            bottom = "-" * width
        elif mode == OutputMode.MINIMAL:
            bottom = ""
        else:
            hz_b = "═" * (width - 2)
            bottom = "╚" + hz_b + "╝"
    else:
        bottom = box.bottom(width)

    lines = content.split("\n")
    result_lines = [style_fn(top)]

    if title:
        result_lines.append(style_fn(f"{box.vt} {' ' * inner_width} {box.vt}"))

    for line in lines:
        if not line.strip():
            if mode != OutputMode.ACCESSIBLE:
                result_lines.append(style_fn(f"{box.vt} {' ' * inner_width} {box.vt}"))
            continue

        # Use display_width-aware wrapping
        wrapped = wrap_text(line, inner_width)
        for w in wrapped:
            padded = pad_right(w, inner_width)
            if mode == OutputMode.ACCESSIBLE:
                result_lines.append(style_fn(f"  {padded}"))
            else:
                result_lines.append(style_fn(f"{box.vt} {padded} {box.vt}"))

    if title:
        result_lines.append(style_fn(f"{box.vt} {' ' * inner_width} {box.vt}"))

    result_lines.append(style_fn(bottom))
    return "\n".join(result_lines)


def _rule(char: str = "─", label: str = "", style_fn=None,
          width: Optional[int] = None) -> str:
    """Draw a horizontal rule, optionally with a label."""
    if width is None:
        width = 80
    style_fn = style_fn or dim

    box = BoxChars()

    if box.mode == OutputMode.MINIMAL:
        if label:
            return f"[{label}]"
        return ""

    if box.mode == OutputMode.ACCESSIBLE:
        # Accessible mode: simpler separators
        if label:
            return style_fn(f"-- {label} --")
        return style_fn("-" * width)

    if label:
        label_str = f" {label} "
        label_width = display_width(label_str)
        remaining = width - label_width
        left = char * (remaining // 2)
        right = char * (remaining - len(left))
        return style_fn(f"{left}{label_str}{right}")
    return style_fn(char * width)


# ── Phase bar ────────────────────────────────────────────────────

_PHASES = ("understand", "plan", "execute", "verify")


def render_phase_bar(phase: str, stats: dict, width: int = 80) -> str:
    """Render a phase progress indicator.

    Done phases get a check, the current phase gets a pointer and bold name,
    future phases get an empty circle. Returns empty string in minimal mode.
    """
    mode = get_output_mode()
    if mode == OutputMode.MINIMAL:
        return ""

    if mode == OutputMode.ACCESSIBLE:
        segments = []
        for p in _PHASES:
            if p == phase:
                segments.append(f"[{p.upper()}]")
            else:
                segments.append(p)
        return dim("  " + " > ".join(segments))

    current_idx = _PHASES.index(phase) if phase in _PHASES else 0
    segments = []
    for i, p in enumerate(_PHASES):
        if i < current_idx:
            mark = "✓" if mode == OutputMode.UNICODE else "x"
            segments.append(dim(f"{mark} {p}"))
        elif i == current_idx:
            ptr = "❯" if mode == OutputMode.UNICODE else ">"
            segments.append(f"{bold(ptr)} {bold(p)}")
        else:
            mark = "○" if mode == OutputMode.UNICODE else "o"
            segments.append(dim(f"{mark} {p}"))
    return "  " + "  ".join(segments)


def render_turn_stats(stats: dict, width: int = 80) -> str:
    """Render a one-line turn summary: turn number, tools, files, elapsed."""
    mode = get_output_mode()
    turn = stats.get("turn_number", 0)
    tools_run = stats.get("tools_run", 0)
    succeeded = stats.get("tools_succeeded", 0)
    failed = stats.get("tools_failed", 0)
    files = stats.get("files_changed", [])
    elapsed = stats.get("elapsed", 0.0)

    parts = [f"Turn {turn}"]

    tool_str = f"{tools_run} tools"
    if failed > 0:
        tool_str += f" ({succeeded} ok, {failed} failed)"
    parts.append(tool_str)

    n_files = len(files)
    parts.append(f"{n_files} files")

    if elapsed > 0:
        if elapsed < 60:
            parts.append(f"{elapsed:.1f}s")
        else:
            mins = int(elapsed / 60)
            secs = int(elapsed % 60)
            parts.append(f"{mins}m {secs}s")

    # Context meter: estimate only — labeled as such by position, never
    # presented as billing truth. Hidden without a limit to compare against.
    ctx_tokens = stats.get("ctx_tokens")
    ctx_limit = stats.get("ctx_limit")
    if ctx_tokens and ctx_limit and mode != OutputMode.MINIMAL:
        pct = round(100.0 * ctx_tokens / max(1, ctx_limit))
        k = ctx_tokens / 1024.0
        ctx_str = f"{k:.0f}k" if k >= 1 else f"{ctx_tokens}"
        parts.append(f"ctx {ctx_str} ({pct}%)")

    return dim("  " + " · ".join(parts))


def render_file_ticker(files: list[str], width: int = 80) -> str:
    """Render changed files as a compact inline list."""
    if not files:
        return ""

    mode = get_output_mode()
    if mode == OutputMode.ACCESSIBLE:
        prefix = "  Files changed: "
    else:
        prefix = "  Files: "

    shown = files[:4]
    more = f" +{len(files) - 4}" if len(files) > 4 else ""
    file_list = ", ".join(shown) + more

    return dim(f"{prefix}{file_list}")


def render_provider_status(event: AgentEvent, width: int = 80) -> Optional[str]:
    """Render a provider availability change (circuit breaker lifecycle).

    circuit_open warns with the retry horizon; circuit_closed confirms
    recovery. Minimal mode returns empty — the error event accompanying an
    open circuit carries the turn-relevant information.
    """
    status = str(event.data.get("status", ""))
    detail = str(event.data.get("detail", "")).rstrip()
    retry_after = event.data.get("retry_after")
    mode = get_output_mode()

    if mode == OutputMode.MINIMAL:
        return ""

    retry_part = ""
    if isinstance(retry_after, (int, float)) and retry_after > 0:
        retry_part = f" — retry in ~{retry_after:.0f}s"

    if status == "circuit_open":
        if mode == OutputMode.ACCESSIBLE:
            return warning(f"\n  [PROVIDER] Circuit open. {detail}{retry_part}")
        marker = "◌" if mode == OutputMode.UNICODE else "-"
        return warning(f"\n  {marker} Provider paused{retry_part}")

    if status == "circuit_closed":
        if mode == OutputMode.ACCESSIBLE:
            return success(f"\n  [PROVIDER] Recovered. {detail}".rstrip())
        check = "✓" if mode == OutputMode.UNICODE else "+"
        return success(f"\n  {check} Provider recovered")

    return None


def _subagent_lines(text: str, width: int, prefix: str, cont: str) -> list[str]:
    """Wrap text to display width under a hanging indent (plain lines)."""
    available = max(16, width - max(display_width(prefix), display_width(cont)))
    out: list[str] = []
    for para in str(text).strip("\n").split("\n"):
        clean = " ".join(para.split())
        if not clean:
            continue
        for segment in wrap_text_wide(clean, available) or [""]:
            lead = prefix if not out else cont
            out.append((lead + segment).rstrip())
    return out or [prefix.rstrip()]


def _subagent_fit(prefix: str, text: str, width: int, suffix: str = "…") -> str:
    """One display line clipped to terminal width."""
    return truncate(f"{prefix}{text}", max(24, width), suffix=suffix)


def render_subagent_status(event: AgentEvent, width: int = 80) -> Optional[str]:
    """Render a subagent lifecycle update from the orchestrator.

    task_started announces the child and, when the event carries it, wraps
    the full prompt it was given; task_progress shows each tool call/result
    live; task_completed confirms elapsed time, files, iteration count and
    a result preview; task_failed/task_retry warn. Minimal mode returns
    empty — the final tool_result already carries the full outcome.
    """
    data = event.data
    kind = str(data.get("kind", ""))
    role = str(data.get("role", "")).strip()
    name = str(data.get("name", "")).strip()
    detail = str(data.get("detail", "")).rstrip()
    mode = get_output_mode()

    if mode == OutputMode.MINIMAL:
        return ""

    who = f"[{role}]" if role else (f"[{name}]" if name else "[subagent]")
    ident = f"{who} {truncate(name, 32)}" if role and name else who
    body = f"{who} {detail}".rstrip()
    accessible = mode == OutputMode.ACCESSIBLE
    unicode_mode = mode == OutputMode.UNICODE
    bar = "  │ " if unicode_mode else "  | "
    ellipsis = "…" if unicode_mode or accessible else "..."

    if kind == "task_started":
        prompt = str(data.get("prompt", "") or "").strip()
        if not prompt:
            if accessible:
                return dim(f"\n  [SUBAGENT] Started. {body}")
            marker = "🧬" if unicode_mode else ">"
            return accent(f"\n  {marker} {body}")
        meta: list[str] = []
        timeout = data.get("timeout_seconds")
        if isinstance(timeout, (int, float)) and timeout > 0:
            meta.append(f"{timeout:.0f}s")
        iters = data.get("max_iterations")
        if isinstance(iters, int) and iters > 0:
            meta.append(f"max {iters} iters")
        head = ident + (f" · {' · '.join(meta)}" if meta else "")
        if accessible:
            lines = [dim(line) for line in _subagent_lines(
                head, width, "  [SUBAGENT] Started. ", "  [SUBAGENT]          ")]
            lines += [dim(line) for line in _subagent_lines(
                prompt, width, "  [SUBAGENT] Prompt: ", "  [SUBAGENT]         ")]
            return "\n" + "\n".join(lines)
        marker = "🧬" if unicode_mode else ">"
        lines = [accent(line) for line in _subagent_lines(
            head, width, f"  {marker} ", "    ")]
        lines += [dim(line) for line in _subagent_lines(
            prompt, width, bar + "prompt: ", bar + "        ")]
        return "\n" + "\n".join(lines)

    if kind == "task_progress":
        phase = str(data.get("phase", "") or "")
        tool = str(data.get("tool", "") or "")
        if phase not in ("call", "result") or not tool:
            return dim(f"\n  · {body}")
        if accessible:
            if phase == "call":
                text = f"{ident} Tool call. {tool} {data.get('args', '')}".rstrip()
                return dim(_subagent_fit("  [SUBAGENT] ", text, width, ellipsis))
            ok = bool(data.get("ok", True))
            dur = (format_duration(data.get("duration_ms"))
                   if isinstance(data.get("duration_ms"), (int, float)) else "")
            preview = " ".join(str(data.get("preview", "") or "").split())
            text = " ".join(p for p in (
                f"{ident} Tool {tool}", "" if ok else "(failed)", dur,
                f"— {preview}" if preview else "") if p)
            line = _subagent_fit("  [SUBAGENT] ", text, width, ellipsis)
            return (dim if ok else error)(line)
        if phase == "call":
            arrow = "→" if unicode_mode else "->"
            text = f"{tool} {data.get('args', '')}".rstrip()
            return dim(_subagent_fit(f"  · {ident} {arrow} ", text, width, ellipsis))
        ok = bool(data.get("ok", True))
        mark = ("✓" if unicode_mode else "+") if ok else ("✗" if unicode_mode else "x")
        dur = (format_duration(data.get("duration_ms"))
               if isinstance(data.get("duration_ms"), (int, float)) else "")
        preview = " ".join(str(data.get("preview", "") or "").split())
        text = " ".join(p for p in (tool, dur, f"— {preview}" if preview else "") if p)
        line = _subagent_fit(f"  · {ident} {mark} ", text, width, ellipsis)
        return (dim if ok else error)(line)

    if kind == "task_completed":
        files = data.get("files_changed")
        files = [str(f) for f in files] if isinstance(files, list) else []
        output = str(data.get("output", "") or "").strip()
        iterations = data.get("iterations_used")
        if not files and not output and not isinstance(iterations, int):
            if accessible:
                return success(f"\n  [SUBAGENT] Done. {body}")
            check = "✓" if unicode_mode else "+"
            return success(f"\n  {check} {body}")
        head = f"{ident} {detail}".rstrip()
        if isinstance(iterations, int) and iterations > 0:
            head += f" · {iterations} iter{'s' if iterations != 1 else ''}"
        shown = ""
        if files:
            shown = ", ".join(files[:8])
            if len(files) > 8:
                shown += f" (+{len(files) - 8} more)"
        if accessible:
            lines = [success(line) for line in _subagent_lines(
                head, width, "  [SUBAGENT] Done. ", "  [SUBAGENT]       ")]
            if shown:
                lines += [dim(line) for line in _subagent_lines(
                    shown, width, "  [SUBAGENT] Files: ", "  [SUBAGENT]        ")]
            if output:
                lines += [dim(line) for line in _subagent_lines(
                    output, width, "  [SUBAGENT] Result: ", "  [SUBAGENT]         ")]
            return "\n" + "\n".join(lines)
        check = "✓" if unicode_mode else "+"
        lines = [success(line) for line in _subagent_lines(
            head, width, f"  {check} ", "    ")]
        if shown:
            lines += [dim(line) for line in _subagent_lines(
                shown, width, bar + "files: ", bar + "       ")]
        if output:
            lines += [dim(line) for line in _subagent_lines(
                output, width, bar + "result: ", bar + "        ")]
        return "\n" + "\n".join(lines)

    if kind == "task_retry":
        if accessible:
            text = f"  [SUBAGENT] Retrying. {body}"
            if display_width(text) <= width:
                return warning(f"\n{text}")
            return "\n" + "\n".join(warning(line) for line in _subagent_lines(
                body, width, "  [SUBAGENT] Retrying. ", "  [SUBAGENT]           "))
        marker = "↻" if unicode_mode else "~"
        if display_width(f"  {marker} {body}") <= width:
            return warning(f"\n  {marker} {body}")
        return "\n" + "\n".join(warning(line) for line in _subagent_lines(
            body, width, f"  {marker} ", "    "))

    if kind == "task_failed":
        if accessible:
            text = f"  [SUBAGENT] Failed. {body}"
            if display_width(text) <= width:
                return error(f"\n{text}")
            return "\n" + "\n".join(error(line) for line in _subagent_lines(
                body, width, "  [SUBAGENT] Failed. ", "  [SUBAGENT]         "))
        cross = "✗" if unicode_mode else "x"
        if display_width(f"  {cross} {body}") <= width:
            return error(f"\n  {cross} {body}")
        return "\n" + "\n".join(error(line) for line in _subagent_lines(
            body, width, f"  {cross} ", "    "))

    return None


# ── Background agents ────────────────────────────────────────────

_AGENT_STATUS_ORDER = {"running": 0, "completed": 1, "failed": 2, "cancelled": 3}


def _agent_status_mark(status: str) -> tuple[str, str]:
    """(display mark, accessible word) for a background-agent status."""
    marks = {
        "running": ("●", "o", "RUNNING"),
        "completed": ("✓", "+", "DONE"),
        "failed": ("✗", "x", "FAILED"),
        "cancelled": ("⏹", "[]", "CANCELLED"),
    }
    uni, ascii_, word = marks.get(status, ("·", "-", status.upper()))
    mode = get_output_mode()
    if mode == OutputMode.ACCESSIBLE:
        return f"[{word}]", word
    return (uni if mode == OutputMode.UNICODE else ascii_), word


def _truncate(text: str, width: int) -> str:
    if width <= 0 or display_width(text) <= width:
        return text
    out = ""
    for ch in text:
        if display_width(out) + display_width(ch) > max(0, width - 3):
            return out + "..."
        out += ch
    return out


def render_background_agents(entries: list[dict], width: int = 80) -> str:
    """Render the background-agent registry table.

    Pure function over snapshot dicts (BackgroundAgentManager.snapshot()).
    Running agents sort first. All four output modes handled.
    """
    if not entries:
        mode = get_output_mode()
        hint = "Launch one with spawn_background."
        if mode == OutputMode.MINIMAL:
            return f"No background agents. {hint}"
        return dim(f"No background agents. {hint}")

    mode = get_output_mode()
    ordered = sorted(entries, key=lambda e: (
        _AGENT_STATUS_ORDER.get(e.get("status", ""), 9),
        -(e.get("elapsed_seconds", 0.0) or 0.0),
    ))

    lines: list[str] = []
    for e in ordered:
        mark, _word = _agent_status_mark(e.get("status", ""))
        agent_id = e.get("agent_id", "?")
        label = e.get("label", "")
        role = e.get("role", "generalist")
        turns = e.get("turns", 0)
        elapsed = e.get("elapsed_seconds", 0.0) or 0.0
        elapsed_str = (
            f"{elapsed:.0f}s" if elapsed < 60
            else f"{int(elapsed // 60)}m{int(elapsed % 60):02d}s"
        )
        task = str(e.get("task", "")).replace("\n", " ")

        if mode == OutputMode.MINIMAL:
            lines.append(f"{e.get('status', '?')} {agent_id} {elapsed_str} t{turns}")
            continue

        head = f"{mark} {agent_id} {label} ({role}) {elapsed_str}"
        if turns > 1:
            head += f" turn {turns}"

        if mode == OutputMode.ACCESSIBLE:
            lines.append(f"  [{_accessible_status(e.get('status', ''))}] {agent_id} {label} "
                         f"(role: {role}, elapsed: {elapsed_str}, turns: {turns})")
            if task:
                lines.append(f"    task: {_truncate(task, max(20, width - 10))}")
            result = e.get("result")
            if isinstance(result, dict):
                if result.get("error"):
                    lines.append(f"    error: {_truncate(str(result['error']), max(20, width - 12))}")
                elif result.get("summary"):
                    lines.append(f"    summary: {_truncate(str(result['summary']), max(20, width - 14))}")
            continue

        # unicode / ascii: one line, task snippet fills remaining width
        meta_w = display_width(head) + 6
        snippet = _truncate(task, max(10, width - meta_w))
        line = f"{head}  -  {snippet}" if snippet else head

        status = e.get("status", "")
        if status == "completed":
            lines.append(success(line))
        elif status == "failed":
            lines.append(error(line))
        elif status == "cancelled":
            lines.append(warning(line))
        else:
            lines.append(accent(line))

    header = f"{len(ordered)} background agent(s)"
    return dim(header) + "\n" + "\n".join(lines)


def _accessible_status(status: str) -> str:
    return {
        "running": "RUNNING",
        "completed": "DONE",
        "failed": "FAILED",
        "cancelled": "CANCELLED",
    }.get(status, status.upper())


def render_agent_detail(snapshot: dict, width: int = 80) -> str:
    """Render one background agent's full snapshot (fields + latest result)."""
    mode = get_output_mode()
    if not snapshot:
        return error("No such agent.")

    mark, _ = _agent_status_mark(snapshot.get("status", ""))
    task_line = str(snapshot.get("task", "")).replace("\n", " ")
    content = "\n".join([
        f"id:     {snapshot.get('agent_id', '?')}",
        f"label:  {snapshot.get('label', '')}",
        f"role:   {snapshot.get('role', 'generalist')}",
        f"status: {snapshot.get('status', '?')} {mark}".rstrip() if mode != OutputMode.MINIMAL
        else f"status: {snapshot.get('status', '?')}",
        f"turns:  {snapshot.get('turns', 0)}",
        f"task:   {_truncate(task_line, max(20, width - 10))}",
    ])

    result = snapshot.get("result")
    if isinstance(result, dict):
        if result.get("error"):
            content += f"\nerror:  {_truncate(str(result['error']), max(20, width - 10))}"
        if result.get("files"):
            content += f"\nfiles:  {', '.join(result['files'])}"
        summary = (result.get("summary") or "").strip()
        if summary:
            wrapped = wrap_text(summary, max(24, width - 8), indent="  ")
            content += "\n\n" + "\n".join(wrapped)

    if mode == OutputMode.MINIMAL:
        return content
    return _box(content, title=f"Agent {snapshot.get('agent_id', '?')}")

# ── Markdown answers (aesthetics v3 §4) ──────────────────────────

_MD_LINE_RE = None  # compiled lazily; module import cost matters at REPL boot


def _md_is_block_line(line: str) -> bool:
    """True when a line STARTS a markdown block construct.

    Only block-leading markers delay painting (until the line completes);
    flowing paragraphs stream raw with zero buffering.
    """
    s = line.lstrip()
    if s.startswith("```"):
        return True
    if s.startswith("#") and len(s) > 1 and s[1] in "# ":
        return True
    if s.startswith("- ") or s.startswith("* "):
        return True
    if len(s) > 2 and s[0].isdigit() and s[1] == ".":
        return True
    if set(s.strip()) == {"-"} and len(s.strip()) >= 3:
        return True  # --- horizontal rule
    return False


def render_markdown_block(text: str, width: int = 80,
                          unicode_ok: bool = True) -> str:
    """Style one completed markdown block for the terminal.

    Pure function. Handles the §4 subset: ATX headings, bullets/numbered
    lists, fenced code blocks (bordered, lang tag), inline code/bold,
    `---` rules. Unknown constructs pass through untouched.
    """
    from wisp.colors import bold, dim as _dim, accent
    out_lines: list[str] = []
    in_fence = False
    fence_lang = ""
    fence_body: list[str] = []

    def _flush_fence() -> None:
        nonlocal in_fence, fence_lang, fence_body
        inner_w = max(20, width - 4)
        top = "╭" + "─" * (inner_w + 2) + "╮"
        tag = f" {fence_lang} " if fence_lang else ""
        if tag:
            head = "╭─" + tag.ljust(inner_w + 1, "─") + "╮"
        else:
            head = top
        out_lines.append(_dim(head))
        for ln in fence_body:
            wrapped = wrap_text(ln, inner_w) or [""]
            for w_ln in wrapped:
                out_lines.append(_dim("│ ") + w_ln + _dim(" │"))
        out_lines.append(_dim("╰" + "─" * (inner_w + 2) + "╯"))
        in_fence = False
        fence_lang = ""
        fence_body = []

    def _style_inline(s: str) -> str:
        # Inline code first so bold inside code spans stays literal.
        while "`" in s:
            pre, _, rest = s.partition("`")
            code, tick, post = rest.partition("`")
            if not tick:
                s = pre + "`" + rest
                break
            s = f"{pre}{accent(code)}{post}"
        while "**" in s:
            pre, _, rest = s.partition("**")
            b, marks, post = rest.partition("**")
            if not marks:
                break
            s = f"{pre}{bold(b)}{post}"
        return s

    for raw in text.split("\n"):
        stripped = raw.rstrip()
        if in_fence:
            if stripped.lstrip().startswith("```"):
                _flush_fence()
            else:
                fence_body.append(raw)
            continue

        s = stripped.lstrip()
        if s.startswith("```"):
            in_fence = True
            fence_lang = s[3:].strip()
            continue

        if not stripped:
            out_lines.append("")
            continue

        # Headings: ## Title → bold line (no glyph prefix).
        if s.startswith("#") and len(s) > 1 and s[1] in "# ":
            level_txt = s.lstrip("#").strip()
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            out_lines.append(bold(level_txt))
            continue

        # Horizontal rule.
        if set(s) == {"-"} and len(s) >= 3:
            out_lines.append(_dim("─" * max(10, width - 4)))
            continue

        m_bullet = s[:2] in ("- ", "* ")
        m_num = len(s) > 2 and s[0].isdigit() and s[1] == "."
        if m_bullet or m_num:
            body = s[2:] if m_bullet else s[2:].lstrip()
            marker = "• " if (m_bullet and unicode_ok) else ("* " if m_bullet else s[:2] + " ")
            wrapped = wrap_text(body, max(20, width - 6))
            first = True
            for w_ln in wrapped:
                if first:
                    out_lines.append(marker + _style_inline(w_ln))
                    first = False
                else:
                    out_lines.append("  " + _style_inline(w_ln))
            continue

        out_lines.append(_style_inline(stripped))

    if in_fence and fence_body:
        _flush_fence()  # unclosed fence: flush honestly
    return "\n".join(out_lines)

def _md_is_block_start(partial_line: str) -> bool:
    """True when a possibly-incomplete line already commits to a block."""
    return _md_is_block_line(partial_line)


def _md_lang(first_fence_line: str) -> str:
    """Extract the language tag from a ```lang fence opening."""
    s = first_fence_line.lstrip()
    if s.startswith("```"):
        return s[3:].strip()
    return ""


def render_thought_row(text: str, elapsed_s: float, collapsed: bool, width: int) -> str:
    """Single-line thought trace; collapsed by default."""
    box = BoxChars()
    preview = truncate(" ".join(str(text).split()), width - 30)
    if box.mode == OutputMode.ACCESSIBLE:
        state = "(collapsed)" if collapsed else "(expanded)"
        return dim(f"  {status_symbols()['thinking']} {preview} [{elapsed_s:.1f}s] {state}")
    if box.mode == OutputMode.MINIMAL:
        return f"  think: {preview} [{elapsed_s:.1f}s]"
    if box.mode == OutputMode.ASCII:
        glyph = ">" if collapsed else "v"
    else:
        glyph = "\u25b8" if collapsed else "\u25be"
    tail = " (Collapsed)" if collapsed and box.mode == OutputMode.UNICODE else ""
    return dim(f"  {glyph} Thinking: {preview} [{elapsed_s:.1f}s]{tail}")


def render_tool_head(name: str, args: dict, width: int) -> str:
    """Row 1 of the tool envelope: glyph + identifier + concise params."""
    args = args or {}
    box = BoxChars()
    params = ", ".join(f"{k}={format_arg_value(k, v)}" for k, v in list(args.items())[:3])
    if len(args) > 3:
        params += ", ..."
    if box.mode == OutputMode.ACCESSIBLE:
        return dim(f"  [TOOL] {name}({params})")
    if box.mode == OutputMode.MINIMAL:
        return truncate(f"  tool: {name} {params}", width)
    glyph = "\u26a1" if box.mode == OutputMode.UNICODE else "!"
    return dim(truncate(f"  {glyph} Tool: {name}({params})", width))


def render_tool_done(name: str, duration_ms: float, ok: bool, summary: str, width: int) -> str:
    """Row 2 of the tool envelope: outcome + duration + summary."""
    box = BoxChars()
    if box.mode == OutputMode.ACCESSIBLE:
        mark = status_symbols()["ok"] if ok else status_symbols()["fail"]
    elif box.mode == OutputMode.MINIMAL:
        mark = "ok" if ok else "fail"
    elif box.mode == OutputMode.ASCII:
        mark = "[OK]" if ok else "[X]"
    else:
        mark = "\u2714" if ok else "\u2716"
    return dim(truncate(f"    {mark} {name} {format_duration(duration_ms)} {summary or ''}", width))


def render_diff_aggregate(files: list[tuple[str, int, int]]) -> str:
    """Aggregate row for big diffs, including the [v] pager offer."""
    box = BoxChars()
    added = sum(a for _, a, _ in files)
    removed = sum(r for _, _, r in files)
    n = len(files)
    word = "file" if n == 1 else "files"
    if box.mode == OutputMode.MINIMAL:
        return f"  diff: {n} {word} +{added} -{removed} [v]"
    if box.mode == OutputMode.ACCESSIBLE:
        return dim(f"  [DIFF] Modified {n} {word} (+{added}, -{removed}) [v] inspect")
    glyph = "\u270e" if box.mode == OutputMode.UNICODE else "diff:"
    return dim(f"  {glyph} Modified {n} {word} (+{added}, -{removed}) [v]")


def render_context_slice(payload: dict) -> str:
    """Non-mutating inspect view for spawn gates (VIEW branch without a diff)."""
    box = BoxChars()
    task = str(payload.get("task", "?"))[:60]
    files = payload.get("files", []) or []
    lines = [f"  Scoped context: {task}"]
    for f in files[:8]:
        lines.append(f"    - {f}")
    if len(files) > 8:
        lines.append(f"    ... +{len(files) - 8} more")
    if box.mode == OutputMode.MINIMAL:
        return "\n".join(l[2:] if l.startswith("  ") else l for l in lines)
    return "\n".join(dim(l) for l in lines)


def render_gate_legend(context: str) -> str:
    """Key legend block for gates (? key). Non-mutating, mode-aware."""
    box = BoxChars()
    if context == "spawn":
        keys = "[Enter]/y approve · n skip · v inspect · ? help"
    else:
        keys = "y yes · n no · v view · a always · d block all · c cancel · ? help"
    if box.mode == OutputMode.MINIMAL:
        return f"  keys: {keys}"
    return dim(f"  {keys}")


def render_telemetry_line(state: str, stats: dict, branch: str, width: int = 80) -> str:
    """Single-row status line reusing render_turn_stats fields + git branch.

    Cache-hit % and session cost are out of scope (provider accounting
    does not emit them). The tools_succeeded/failed breakdown is
    intentionally omitted (render_turn_stats owns the verbose form).
    """
    box = BoxChars()
    tools = stats.get("tools_run", 0)
    files = stats.get("files_changed", [])
    elapsed = stats.get("elapsed", 0.0)
    core = (f"{state} | turn {stats.get('turn_number', 0)} tools {tools} "
            f"files {len(files)} {elapsed:.1f}s")
    ctx_tokens = stats.get("ctx_tokens")
    ctx_limit = stats.get("ctx_limit")
    if ctx_tokens and ctx_limit and box.mode != OutputMode.MINIMAL:
        pct = round(100.0 * ctx_tokens / max(1, ctx_limit))
        core += f" ctx {ctx_tokens / 1024.0:.0f}k ({pct}%)"
    core += f" | {branch}"
    core = truncate(core, width)
    if box.mode == OutputMode.MINIMAL:
        return core
    return dim(core)


def render_ndjson_event(event: dict) -> str:
    """One NDJSON line mirroring CanonicalEvent.to_dict keys.

    Machine branch of the --json automation contract (stdout); see
    wisp/contracts/envelope.py CanonicalEvent.
    """
    import json
    import time
    etype = (event or {}).get("type", "unknown")
    data = (event or {}).get("data", {})
    d = {"type": etype, "data": data,
         "timestamp": time.time(), "schema_version": 1}
    if (event or {}).get("trace_id"):
        d["trace_id"] = event["trace_id"]
    if (event or {}).get("span_id"):
        d["span_id"] = event["span_id"]
    return json.dumps(d, ensure_ascii=False)


def _is_counts(files) -> bool:
    return (isinstance(files, list) and bool(files) and isinstance(files[0], (list, tuple))
            and len(files[0]) == 3 and isinstance(files[0][1], int))


def render_block(block, collapsed: bool, now: float, width: int):
    """Render one viewport block for streaming paint. None when unpaintable.

    Paint set: plan/gate/log/diff (see STREAM_PAINT_KINDS in wisp.cli.ui.blocks).
    Thought/tool rows are transport-owned in scrollback; their renderers serve
    pager/alt-screen consumers.
    """
    kind = getattr(block, "kind", "")
    p = getattr(block, "payload", {}) or {}
    ts = getattr(block, "ts", None)
    if kind == "thought":
        elapsed = max(0.0, now - ts) if ts else 0.0
        text = str(p.get("text", ""))
        if collapsed:
            return render_thought_row(text, elapsed, True, width)
        return render_thought_row(text, elapsed, False, width) + "\n" + "\n".join(wrap_text(text, width, indent="    "))
    if kind == "tool":
        name = str(p.get("name", "?"))
        args = p.get("arguments", {}) or {}
        if p.get("status") == "done":
            return render_tool_done(name, float(p.get("duration_ms", 0.0) or 0.0), True, str(p.get("summary", "")), width)
        return render_tool_head(name, args, width)
    if kind == "diff":
        counts = p.get("counts")
        if not counts and _is_counts(p.get("files")):
            counts = p["files"]
        if counts:
            return render_diff_aggregate(counts)
        return dim(truncate("  diff: " + str(p.get("summary", "changed")), width))
    if kind in ("plan", "gate", "log"):
        if kind == "plan" and isinstance(p.get("steps"), list):
            steps = p["steps"][:5]
            text = "plan: " + "; ".join(f"{i + 1}. {s}" for i, s in enumerate(steps))
            if len(p["steps"]) > 5:
                text += f"; +{len(p['steps']) - 5} more"
        else:
            text = str(p.get("text") or p.get("summary") or p.get("name") or kind)
        return dim(truncate("  " + text, width))
    return None

