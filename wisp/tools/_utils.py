"""Shared utilities for Wisp tools.

This module contains common helpers used by all tool domains:
- Path resolution and security
- Input validation
- Dangerous command detection
- HTML text extraction
- Collaborative editing context variables
"""

import contextvars
import logging
import os
import re
import shlex
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

from wisp.pathsec import PROTECTED_PATH_FRAGMENTS, is_protected_path
from wisp.tools.errors import ToolError

logger = logging.getLogger(__name__)

# Per-agent context variables for multi-agent concurrency safety.
_file_lock_ctx: contextvars.ContextVar = contextvars.ContextVar("file_lock", default=None)
_change_tracker_ctx: contextvars.ContextVar = contextvars.ContextVar("change_tracker", default=None)
_lsp_manager_ctx: contextvars.ContextVar = contextvars.ContextVar("lsp_manager", default=None)
def set_collaboration_tools(file_lock=None, change_tracker=None):
    """Set file lock and change tracker for the current agent context."""
    _file_lock_ctx.set(file_lock)
    _change_tracker_ctx.set(change_tracker)
def set_lsp_manager(manager):
    """Set the LSP manager for the current agent context."""
    _lsp_manager_ctx.set(manager)
class _TextExtractor(HTMLParser):
    """HTML text extractor for web_fetch tool. Defined at module level to avoid redefinition on every call."""

    def __init__(self):
        super().__init__()
        self.text = []
        self.skip_tags = {"script", "style", "nav", "header", "footer"}
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.skip_tags:
            self._skip_depth += 1
        elif tag == "br":
            self.text.append("\n")
        elif tag in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6"):
            if self.text and not self.text[-1].endswith("\n"):
                self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in self.skip_tags:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.text.append("\n")

    def handle_data(self, data):
        if self._skip_depth <= 0:
            self.text.append(data)

    def get_text(self) -> str:
        text = "".join(self.text)
        lines = [line.strip() for line in text.splitlines()]
        return "\n".join(line for line in lines if line)
# ── Security constants ───────────────────────────────────────────────

_MAX_READ_SIZE = 50 * 1024 * 1024       # 50 MB
_MAX_WRITE_SIZE = 100 * 1024 * 1024     # 100 MB
_MAX_BASH_OUTPUT = 50_000               # chars of output to return to model
_TRUNCATION_MARK = "\n... [output truncated]"  # other code (tool metadata, tests) looks for this exact text
_MAX_CMD_LENGTH = 16384                 # max command length for safety
_MAX_OLD_TEXT_LENGTH = 5_000_000          # max length for old_text in edit operations
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')
def truncate_output(text: str, limit: int = _MAX_BASH_OUTPUT, head_share: float = 0.25) -> str:
    """`text` cut to at most `limit` characters keeping BOTH ends and saying how much was left out of the middle.

    A command that prints a lot prints its verdict last (a test run's `FAILED ...` lines and summary), so keeping only the start hid the one thing
    the model needed; the start still carries the exit code and the first errors. The tail gets most of the room. Cuts fall on line boundaries when a
    newline is near.
    """
    if len(text) <= limit:
        return text
    worst_note = f"{_TRUNCATION_MARK}\n({len(text):,} characters omitted from the middle; the end of the output follows)\n"
    room = max(0, limit - len(worst_note))
    head_n = int(room * head_share)
    head, tail = text[:head_n], text[len(text) - (room - head_n):] if room - head_n > 0 else ""
    cut = head.rfind("\n")
    if cut > 0 and cut >= len(head) - 200:
        head = head[:cut]
    cut = tail.find("\n")
    if 0 <= cut < 200:
        tail = tail[cut + 1:]
    note = f"{_TRUNCATION_MARK}\n({len(text) - len(head) - len(tail):,} characters omitted from the middle; the end of the output follows)\n"
    return head + note + tail


def check_dangerous_command(command: str) -> Optional[str]:
    """Check if a shell command is potentially dangerous.

    Returns a human-readable reason string if dangerous, None if safe.
    This is a surface-level heuristic; it cannot catch obfuscated commands.
    """
    if not command or not isinstance(command, str):
        return None
    cmd_lower = command.lower().strip()

    # sudo: any privilege escalation
    if re.search(r'\bsudo\b', cmd_lower):
        return "privilege escalation (sudo)"

    # su -c privilege escalation
    if re.search(r'\bsu\s+-[\w]*c\b', cmd_lower):
        return "privilege escalation (su -c)"

    # rm family — anchored to command position: split on shell separators
    # so `echo rm -rf /` (prints text, deletes nothing) is not blocked
    # while `cd /tmp; rm -rf /` still is. The head word is lexed with shlex
    # so quoting (`"rm" -rf /`) cannot move the command out of position.
    for _segment in re.split(r'[;&|\n]+', cmd_lower):
        try:
            _words = shlex.split(_segment, posix=True)
        except ValueError:
            _words = _segment.strip().split()
        while len(_words) > 1 and re.match(r'^[A-Za-z_]\w*=', _words[0]):
            _words.pop(0)  # leading VAR=x assignments are not the command
        if not _words or _words[0] != 'rm':
            continue
        for t in _words[1:]:
            if t.startswith('-') and 'r' in t:
                if '--no-preserve-root' in _words:
                    return "recursive deletion of root filesystem"
                if re.search(r'\brm\s+(-[a-zA-Z]*r|--recursive).*?\s*/\s*$',
                             ' '.join(_words)):
                    return "recursive deletion of root"
                return "recursive deletion"
            if t == '--recursive':
                return "recursive deletion"

    # Detect rm -rf inside bash -c or sh -c (common obfuscation)
    if re.search(r'\b(bash|sh|zsh)\s+-[\w]*c\b', cmd_lower):
        inner = re.sub(r'^\S+\s+-[\w]*c\s+', '', cmd_lower)
        if re.search(r'\brm\s+\S*r\S*\s+/', inner):
            return "recursive deletion (nested shell)"
        if re.search(r'\bsudo\b', inner):
            return "privilege escalation (nested shell)"
        if re.search(r'\bcurl\b.*\|\s*\b(sh|bash|zsh)\b', inner):
            return "remote code execution (nested pipe to shell)"

    # dd to block device
    if re.search(r'\bdd\b', cmd_lower) and re.search(r'\bof\s*=\s*/dev/', cmd_lower):
        return "direct disk write (dd)"

    # mkfs / fdisk / parted
    if re.search(r'\bmkfs\.?\w*\b', cmd_lower):
        return "filesystem formatting"
    if re.search(r'\bfdisk\b', cmd_lower):
        return "disk partitioning"
    if re.search(r'\bparted\b', cmd_lower):
        return "disk partitioning"

    # curl/wget piped to shell
    if re.search(r'\b(curl|wget)\b.*\|\s*(sh|bash|zsh)\b', cmd_lower):
        return "remote code execution (pipe to shell)"

    # redirect to block device
    if re.search(r'[>]\s*/dev/(sd|nvme|hd|xvd|loop)', cmd_lower):
        return "redirect to block device"

    # chmod 777 on system paths
    if re.search(r'\bchmod\s+(-[rR]+\s*)*777\s*/', cmd_lower):
        return "recursive world-writable system path"

    # git destructive
    if re.search(r'\bgit\s+reset\s+--hard\b', cmd_lower):
        return "destructive git reset"
    if re.search(r'\bgit\s+clean\s+-[fd]*[fd]', cmd_lower):
        return "destructive git clean"

    # docker prune
    if re.search(r'\bdocker\s+system\s+prune\b', cmd_lower):
        return "docker system prune"

    # git push --force
    if re.search(r'\bgit\s+push\b.*(-f|--force)\b', cmd_lower):
        return "force push (rewrites remote history)"

    # shutdown/reboot
    if re.search(r'\b(shutdown|reboot|halt|poweroff|init\s+0)\b', cmd_lower):
        return "system shutdown/reboot"

    # curl/wget piped to any interpreter
    if re.search(r'\b(curl|wget)\b.*\|\s*(sh|bash|zsh|python3?|perl|ruby|node)\b', cmd_lower):
        return "remote code execution (pipe to interpreter)"

    # (rm-of-root rules live in the anchored rm-family loop above.)

    # fork bomb heuristic
    if re.search(r'\(\)\s*\{[^}]*\|[^}]*&[^}]*\}', cmd_lower):
        return "fork bomb detected"

    # -- Obfuscation / indirect execution vectors --

    # eval of any kind (eval "$(...)", eval `...`, eval 'string')
    if re.search(r'\beval\b', cmd_lower):
        return "dynamic code execution (eval)"

    # source / dot command with process substitution or remote fetch
    if re.search(r'\b(source|\.)\s+.*\b(curl|wget)\b', cmd_lower):
        return "remote code execution (source from curl/wget)"
    if re.search(r'\b(source|\.)\s*\s*<\s*\(', cmd_lower):
        return "dynamic code execution (source with process substitution)"

    # bash -c with dangerous subcommands
    if re.search(r'\bbash\s+-c\b', cmd_lower):
        return "dynamic code execution (bash -c)"

    # python/perl/ruby/node with -c or -e containing system/exec/os.system/child_process
    if re.search(r'\bpython3?\s+-[ce]\b', cmd_lower) and re.search(r'\b(os\.system|subprocess\.|exec\(|system\()', cmd_lower):
        return "dynamic code execution (python interpreter)"
    if re.search(r'\bperl\s+-[ce]\b', cmd_lower) and re.search(r'\b(system|exec|qx\()', cmd_lower):
        return "dynamic code execution (perl interpreter)"
    if re.search(r'\bruby\s+-[ce]\b', cmd_lower) and re.search(r'\b(system|exec|eval|backtick|`[^`]*`)', cmd_lower):
        return "dynamic code execution (ruby interpreter)"
    if re.search(r'\bnode\s+-[ce]\b', cmd_lower) and re.search(r'\b(child_process|exec|spawn|eval)', cmd_lower):
        return "dynamic code execution (node interpreter)"

    # find with -exec rm / -ok rm / -execdir rm
    if re.search(r'\bfind\b', cmd_lower) and re.search(r'-exec(dir)?\s+\b(rm|mv|cp|chmod|chown|dd)\b', cmd_lower):
        return "dangerous find -exec"
    if re.search(r'\bfind\b', cmd_lower) and re.search(r'(^|\s)-delete\b', cmd_lower):
        return "dangerous find -delete"

    # awk with system() or exec
    if re.search(r'\bawk\b', cmd_lower) and re.search(r'\b(system|exec)\s*\(', cmd_lower):
        return "dynamic code execution (awk system/exec)"

    # xargs with dangerous commands
    if re.search(r'\bxargs\b', cmd_lower) and re.search(r'\b(rm|mv|cp|chmod|chown|dd|sh|bash)\b', cmd_lower):
        return "dangerous xargs command"

    # command substitution $(...) or backticks in combination with bash/sh/eval
    if re.search(r'\b(bash|sh|zsh|eval)\b', cmd_lower) and re.search(r'[\$`]\s*\(|`[^`]*`', cmd_lower):
        return "dynamic code execution (command substitution)"

    # process substitution <(...) -- often used to hide curl | bash
    if re.search(r'\b(bash|sh|zsh|source|\.)\b.*<\s*\(', cmd_lower):
        return "dynamic code execution (process substitution)"

    # base64 / hex / rot13 decoded and executed
    if re.search(r'\b(base64|xxd|openssl)\b.*\|\s*(bash|sh|zsh|eval)', cmd_lower):
        return "encoded payload execution"

    # -- Hook-controlled paths --
    # Writing to .wisp/hooks/ via shell would let one approved command install
    # a persistent escalation path: hooks re-execute with the full process
    # environment before every later tool call. Mirrors the filesystem tools'
    # _is_hook_controlled_path guard (reads stay allowed).
    if ".wisp/hooks" in cmd_lower or ".wisp\\hooks" in cmd_lower:
        if re.search(
            r'(>>?>|\btee\b|\bcp\b|\bmv\b|\brm\b|\btouch\b|\bmkdir\b|\bln\b'
            r'|\brsync\b|\binstall\b|\btruncate\b|\bchmod\b|\bchown\b'
            r'|\bsed\b[^\n|;&]*-[a-z]*i)',
            cmd_lower,
        ):
            return "write to hook-controlled directory (.wisp/hooks)"

    return None
# Path fragments that are hook-controlled and should never be written
# to by agent tools, because hook scripts execute with the full process
# environment and can be self-installed by the agent, creating a privilege
# escalation path (write_file -> hook -> arbitrary code execution).
#
# The predicate itself lives in `wisp.pathsec` (Phase 10) so that every
# authorization path — the agent tool path, the filesystem tools, and the
# REST policy gate — consults ONE implementation. This name is kept because
# `tools/filesystem.py` and `tools/checkpoints.py` import it.
_SENSITIVE_HOOK_DIR_FRAGMENTS: frozenset[str] = PROTECTED_PATH_FRAGMENTS

# NOTE (Phase 10): a `_SENSITIVE_ENV_KEYS` frozenset used to live here. It had
# no consumer — every env scrub goes through `wisp/tools/_utils_env.py`, which
# is stricter and more nuanced than a static list:
#   - `scrub_sensitive_env` (hooks) uses an **allow-list** (_ALLOWED_ENV_KEYS),
#   - `credential_free_env` (bash/sandbox/MCP) pairs a deny-list with
#     _CREDENTIAL_ENV_PATTERN, which covers every key the old set named,
#   - `minimal_process_env` (strict MCP) uses its own reduced set.
# The old set also listed HOME/USER as sensitive; the live implementation
# deliberately *keeps* them for the agent's bash tool (a usable POSIX
# environment) while excluding them from hooks via the allow-list. Deleting it
# removes a trap: wiring the static list instead of the pattern would be a
# narrower control wearing a similar name. See PHASE_10_UNWIRED_CONTROLS_INVENTORY.md.


def _is_hook_controlled_path(path: str) -> bool:
    """Return True if the path resolves inside a hook-controlled directory.

    Delegates to the canonical predicate (`wisp.pathsec.is_protected_path`).
    """
    return is_protected_path(path)


def _resolve_path(path: str, workspace: str) -> Path:
    """Resolve a path relative to workspace, with security boundary enforcement.

    Uses os.path.realpath to follow symlinks and verify the resolved path
    is physically within the workspace directory. This prevents symlink
    escapes where a link inside the workspace points outside it.

    Returns the resolved absolute Path if it's within the workspace.
    Raises ToolError on path traversal or symlink escape attempts.
    """
    from wisp.pathsec import resolve_contained

    try:
        return Path(resolve_contained(workspace, path, allow_absolute=True))
    except ValueError as exc:
        real_target = os.path.realpath(path if Path(path).is_absolute() else os.path.join(os.path.realpath(workspace), path))
        raise ToolError(
            f"Access denied: {path} resolves to {real_target}, "
            f"which is outside workspace {os.path.realpath(workspace)}"
        ) from exc
def _safe_open_read(path: str, workspace: str):
    """Open a file for reading with TOCTOU-safe flags.

    Uses O_NOFOLLOW so if a symlink swap occurs between resolution
    and open, the call fails with ELOOP instead of following the
    new link target.
    """
    resolved = _resolve_path(path, workspace)
    try:
        fd = os.open(str(resolved), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        if getattr(e, "errno", 0) == getattr(os, "ELOOP", 62):
            raise ToolError(f"TOCTOU blocked: {resolved} was replaced by a symlink")
        raise ToolError(f"Cannot open {resolved}: {e}")
    return fd, resolved
def _safe_read_bytes(path: str, workspace: str):
    """Read file content using TOCTOU-safe fd-based I/O.

    Returns (content_bytes, resolved_path).
    Raises ToolError on symlink swaps, permission errors, or I/O failure.
    """
    fd, resolved = _safe_open_read(path, workspace)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"" .join(chunks), resolved
    except OSError as e:
        raise ToolError(f"Read failed for {resolved}: {e}")
    finally:
        os.close(fd)
def _looks_binary(raw: bytes) -> bool:
    """Heuristic binary sniff (F7): a NUL byte in the first 8 KiB sample.

    NUL is the one byte that essentially never occurs in text the tools
    handle (source, config, markdown — even UTF-16 text announces itself
    with NULs immediately). This is only an early signal for reads. Mutation
    guards must not stop here: NUL-free binary can pass this sniff, so
    write/edit refuse anything that is not strict-decodable text instead
    (see ``_existing_text_or_refuse``).
    """
    return b"\x00" in raw[:8192]


def _decode_text_strict(raw: bytes, resolved, *, encoding: str = "utf-8") -> str:
    """Decode established text bytes, or refuse with the shared binary error."""
    if _looks_binary(raw):
        raise ToolError(f"Refusing to read binary file as text: {resolved}")
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as e:
        raise ToolError(
            f"Refusing to decode {resolved} as {encoding} text "
            f"(binary or non-{encoding} content): {e}"
        ) from e


def _existing_text_or_refuse(path: str, workspace: str, *, encoding: str = "utf-8") -> str | None:
    """Return existing file text for a mutation path, or None when absent.

    Review-fix 2: the mutation authority is strict decodability of the whole
    existing file, not merely NUL absence in an 8 KiB sample. A ToolError from
    the safe read propagates (symlink/permission failures stay loud); any other
    unexpected read failure also fails closed rather than treating unreadable
    bytes as an empty/new file.
    """
    raw, resolved = _safe_read_bytes(path, workspace)
    return _decode_text_strict(raw, resolved, encoding=encoding)


def _safe_read_text(path: str, workspace: str, *, encoding: str = "utf-8") -> str:
    """Read and decode file text using TOCTOU-safe I/O.

    NUL-bearing content is binary and refused. Non-UTF-8 text is returned via
    a latin-1 fallback with a warning prefix: reading it is useful and does not
    mutate bytes, whereas re-encoding that fallback through write/edit would
    corrupt it — mutation paths therefore use ``_existing_text_or_refuse`` and
    remain strict. Callers that must round-trip bytes use
    ``_safe_read_bytes`` instead.
    """
    raw, resolved = _safe_read_bytes(path, workspace)
    if _looks_binary(raw):
        raise ToolError(f"Refusing to read binary file as text: {resolved}")
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError:
        logger.warning(
            "File %s is not valid %s; returning latin-1 fallback for reading only "
            "(edit/write will refuse it rather than corrupt it)",
            resolved, encoding,
        )
        return (
            "[Warning: this file is not valid UTF-8; shown decoded as latin-1. "
            "Editing it as UTF-8 would corrupt bytes, so edit/write refuse it.]\n"
            + raw.decode("latin-1")
        )
def _safe_write_bytes(path: str, workspace: str, content: bytes):
    """Write bytes atomically using TOCTOU-safe fd-based I/O (F7).

    The content goes to a temp file in the *same directory* (same
    filesystem ⇒ ``os.replace`` is atomic), is fsynced, given the target's
    existing mode (0644 for a new file), and renamed over the target. A
    crash or I/O failure mid-write therefore leaves the old file intact —
    never a truncated target — and leaks no temp file. The rename also
    replaces a symlink itself rather than following it, which keeps the
    old O_NOFOLLOW guarantee by construction (the containment check in
    ``_resolve_path`` already refused symlink escapes up front).

    Returns the resolved Path.
    Raises ToolError on I/O failure.

    Trade-off (review-fix 6): ``os.replace`` gives the target a new inode, so
    hard links to the old file keep the old content and file watchers see a
    replace rather than an in-place modification. That is the price of
    crash-atomicity and is intentional here.
    """
    resolved = _resolve_path(path, workspace)
    parent = str(resolved.parent)
    os.makedirs(parent, exist_ok=True)
    try:
        if resolved.exists():
            mode = resolved.stat().st_mode & 0o7777
        else:
            # Review-fix 6: a new file inherits the process umask instead of a
            # blanket 0644. mkstemp creates 0600, so apply 0666 & ~umask before
            # rename. (Reading umask is not atomic in a threaded process, but
            # this matches the open()-with-createmode semantics closely enough
            # and avoids widening a restrictive operator umask.)
            current_umask = os.umask(0)
            os.umask(current_umask)
            mode = 0o666 & ~current_umask
    except OSError:
        mode = 0o644
    tmp_fd = None
    tmp_path = None
    try:
        tmp_fd, tmp_path = _mkstemp_sibling(parent, resolved.name)
        total = 0
        while total < len(content):
            written = os.write(tmp_fd, content[total:])
            if written == 0:
                raise ToolError(f"Write returned 0 for {resolved}")
            total += written
        os.fsync(tmp_fd)
        os.fchmod(tmp_fd, mode)
        os.close(tmp_fd)
        tmp_fd = None
        os.replace(tmp_path, resolved)
        tmp_path = None
        return resolved
    except ToolError:
        raise
    except OSError as e:
        raise ToolError(f"Write failed for {resolved}: {e}") from e
    finally:
        if tmp_fd is not None:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _mkstemp_sibling(parent: str, stem: str):
    """Create a hidden temp file beside the target (same directory ⇒ atomic
    rename). Name mirrors the target so leaks are greppable:
    ``.<name>.tmp-<pid>-<rand>``.
    """
    import tempfile as _tempfile

    fd, tmp = _tempfile.mkstemp(
        prefix=f".{stem}.tmp-", suffix="", dir=parent)
    return fd, tmp
def _safe_write_text(path: str, workspace: str, content: str, *, encoding: str = "utf-8"):
    """Write text to file using TOCTOU-safe I/O."""
    try:
        raw = content.encode(encoding)
    except UnicodeEncodeError as e:
        raise ToolError(f"Encode failed: {e}")
    return _safe_write_bytes(path, workspace, raw)

def _validate_string(value: Any, name: str, max_len: int = 4096, allow_empty: bool = False) -> str:
    """Validate that a value is a string within length limits."""
    if not isinstance(value, str):
        raise ToolError(f"{name} must be a string, got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise ToolError(f"{name} cannot be empty")
    if len(value) > max_len:
        raise ToolError(f"{name} too long ({len(value)} > {max_len} chars)")
    return value
def _validate_int(value: Any, name: str, min_val: int = 0, max_val: int = 10**6) -> int:
    """Validate that a value is an integer within range."""
    if not isinstance(value, (int, float)):
        raise ToolError(f"{name} must be a number, got {type(value).__name__}")
    val = int(value)
    if val < min_val:
        raise ToolError(f"{name} too small ({val} < {min_val})")
    if val > max_val:
        raise ToolError(f"{name} too large ({val} > {max_val})")
    return val
def _get_dependents(path: str, workspace: str) -> list[str]:
    """Find files that depend on the given file using the repo map."""
    try:
        from wisp.repo_map import RepoMap
        rm = RepoMap(Path(workspace).resolve())
        cached = rm.build(use_cache=True, fast_mode=True)
        if cached:
            return rm.get_dependents(path)[:10]
    except Exception:
        pass
    return []
def _relevance_score(text: str, query_lower: str, query_words: list[str]) -> float:
    """Relevance score for memory retrieval. Exact matches score highest.
    Partial word matches score lower to avoid generic text pollution.
    """
    text_lower = text.lower()
    score = 0.0

    # Exact substring match = very high signal
    if query_lower in text_lower:
        score += 5.0
        # Bonus for shorter exact matches (more precise)
        score += max(0, 3.0 - len(text) / 200)

    # Word overlap — require meaningful words only
    text_words = set(w for w in text_lower.split() if len(w) > 2)
    meaningful_query = [w for w in query_words if len(w) > 2]
    for word in meaningful_query:
        if word in text_words:
            score += 2.0
        # Partial match only for longer words (avoid "the" matching "then")
        elif len(word) >= 4:
            for tw in text_words:
                if word in tw or tw in word:
                    score += 0.5
                    break

    # Penalize very long generic text (session summaries can be noisy)
    if len(text) > 300:
        score *= 0.6
    elif len(text) > 150:
        score *= 0.8

    # Boost concise memory facts (they're usually high signal)
    if len(text) < 100 and score > 0:
        score *= 1.3

    return score
