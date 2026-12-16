"""Environment variable scrubbing helpers for tool execution.

Two tiers:
- ``scrub_sensitive_env``: strict allow-list for *hook* subprocesses, which
  must be treated as untrusted (self-installable, full-lifetime execution).
- ``credential_free_env``: deny-list scrub for the agent's own bash tool —
  strips credential-bearing variables while keeping a usable POSIX
  environment (PATH/HOME/etc.), so LLM-generated commands cannot read
  API keys/cloud tokens from the environment.
"""

import os
import re
from pathlib import Path

# Keys that a hook subprocess is *allowed* to see.  Everything else is
# stripped so that a compromised / self-installed hook cannot exfiltrate
# API keys, cloud credentials, tokens, or HOME-based paths.
_ALLOWED_ENV_KEYS: frozenset[str] = frozenset({
    # Standard POSIX / cross-platform
    "PATH",
    "SHELL",
    "TERM",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
    "COLORTERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "PWD",
    "OLDPWD",
    "TMPDIR",
    "TEMP",
    "TMP",
    # Wisp-specific hooks need *only* these four ( injected by HookManager )
    "WISP_HOOK_EVENT",
    "WISP_TOOL_NAME",
    "WISP_WORKSPACE",
    "WISP_SESSION_ID",
})

# Keys always stripped from agent bash subprocesses regardless of pattern.
_ALWAYS_STRIPPED_ENV_KEYS: frozenset[str] = frozenset({
    "WISP_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SESSION_TOKEN",
    "AZURE_CLIENT_SECRET",
    "DOCKER_CONFIG",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HOMEBREW_GITHUB_API_TOKEN",
    "KUBECONFIG",
    "SSH_AGENT_LAUNCHER",
    "SSH_AUTH_SOCK",
})

# Normalized (underscores removed, lowercased) substring match.
# `docker`/`ollama` cover the daemon control plane (DOCKER_HOST,
# DOCKER_CERT_PATH, DOCKER_TLS_VERIFY, OLLAMA_HOST, …): a child that can
# reach the Docker socket escapes every other sandbox control.
_CREDENTIAL_ENV_PATTERN = re.compile(
    r"(apikey|token|secret|passw|credential|privatekey|accesskey|signingkey|ssh|docker|ollama)"
)


def scrub_sensitive_env(env: dict | None = None) -> dict[str, str]:
    """Return a copy of ``env`` with only safe variables preserved.

    If ``env`` is *None*, ``os.environ`` is used as the source.
    """
    src = env if env is not None else os.environ
    return {k: v for k, v in src.items() if k in _ALLOWED_ENV_KEYS}


# Keys a third-party child process (MCP server) may see under strict mode.
# Deliberately smaller than _ALLOWED_ENV_KEYS: MCP servers need a working
# POSIX runtime (PATH/HOME/locales/tmp), not hook plumbing or identity.
_MINIMAL_PROCESS_ENV_KEYS: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
})

# Windows-only runtime keys, added to the minimal set on nt.
_NT_MINIMAL_ENV_KEYS: frozenset[str] = frozenset({
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "PATHEXT",
    "COMSPEC",
    "WINDIR",
})


def strict_env_enabled() -> bool:
    """True when third-party children must get a minimal environment.

    Migration flag (F2): default off so existing MCP setups keep working
    for one release while the startup warning names what strict mode
    would drop. Flip to default-on once operators have adjusted.
    """
    return os.environ.get("WISP_STRICT_ENV", "").strip().lower() in ("1", "true", "on", "yes")


def _minimal_allowed_keys() -> set[str]:
    allowed = set(_MINIMAL_PROCESS_ENV_KEYS)
    if os.name == "nt":
        allowed |= _NT_MINIMAL_ENV_KEYS
    return allowed


def minimal_process_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build the least-privilege environment for a third-party subprocess.

    Starts from the minimal key set above (never the full process env),
    then layers ``extra`` (e.g. per-server MCP config) on top — explicit
    configuration wins, ambient secrets never leak implicitly.
    """
    allowed = _minimal_allowed_keys()
    src = os.environ
    out = {k: src[k] for k in allowed if k in src}
    if extra:
        out.update({str(k): str(v) for k, v in extra.items()})
    return out


def non_minimal_keys(extra: dict[str, str] | None = None) -> list[str]:
    """Sorted environ key names strict mode would drop. Names only, never values."""
    allowed = _minimal_allowed_keys() | set(extra or {})
    return sorted(k for k in os.environ if k not in allowed)


#: Host toolchain directories the sandbox PATH always offers (F11). The host
#: shell builds PATH from ~/.zshenv (brew shellenv, cargo env, nvm default);
#: the PTY/Docker tiers receive only the scrubbed ``PATH`` (usually the
#: system default), so ``node``/``go``/``cargo`` were invisible to every
#: command the agent ran. These are directories, not secrets: offering them
#: leaks no credential, and the deny-list still strips every key that does.
_HOST_TOOLCHAIN_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "~/.cargo/bin",
    "~/.local/bin",
    "~/go/bin",
    # JDK homes: `java` on this machine is the /usr/bin stub (no JDK), while the
    # real javac 21 lives in the brew opt dir. Without it `mvn`/`gradle` tests
    # cannot run in the sandbox even though the toolchain is installed.
    "/opt/homebrew/opt/openjdk@21/bin",
    "/opt/homebrew/opt/openjdk@17/bin",
    "/opt/homebrew/opt/openjdk/bin",
)


def _nvm_default_bin() -> str:
    """The nvm default-version bin dir, or ``""`` — mirrors ~/.zshenv."""
    try:
        default = Path("~/.nvm/alias/default").expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    cand = Path("~/.nvm/versions/node").expanduser() / default / "bin"
    return str(cand) if cand.is_dir() else ""


def host_toolchain_dirs() -> tuple[str, ...]:
    """Existing host toolchain bin dirs, for the sandbox ``PATH`` (F11).

    Order matters: Homebrew first (the operator's ``node``/``go``/``gradle``
    live there), then the cargo/nvm/go-bin dirs the login shell adds.
    Directories that do not exist are omitted — a PATH entry for a missing
    dir is harmless but noise, and a missing dir usually means the toolchain
    is not installed, which the prompt must not pretend otherwise.
    """
    out: list[str] = []
    for cand in _HOST_TOOLCHAIN_DIRS:
        resolved = str(Path(cand).expanduser())
        if Path(resolved).is_dir() and resolved not in out:
            out.append(resolved)
    nvm = _nvm_default_bin()
    if nvm and nvm not in out:
        out.append(nvm)
    return tuple(out)


def _put_toolchains_on_path(env: dict[str, str]) -> None:
    """Put the host toolchain dirs on ``PATH`` (after the project venv).

    Called after ``_put_venv_first``: the venv stays first so the project's
    interpreter wins. The toolchain dirs go *before* the inherited system
    dirs, not after them — ``/usr/bin/java`` here is the no-JDK stub, so a
    toolchain dir appended at the end would never win, and ``mvn``/``gradle``
    tests would run (or fail) with the wrong ``java``. ``node``/``go``/
    ``cargo`` resolve in the sandbox exactly as they do in the operator's
    shell; the project venv still outranks every one of them.
    """
    dirs = list(host_toolchain_dirs())
    if not dirs:
        return
    path = env.get("PATH", "")
    parts = path.split(os.pathsep) if path else []
    # _put_venv_first already ran: keep every existing entry's relative order
    # (the project venv first), dedupe, then insert the toolchain dirs right
    # after the leading run of existing entries that precede the first
    # *system* dir. Simpler and safe: toolchain dirs go immediately after
    # the pre-existing PATH head when that head is the venv, else at front.
    # The invariant that matters: nothing we add may outrank the venv, and
    # the toolchain dirs must outrank /usr/bin (the java stub lives there).
    merged: list[str] = []
    for d in parts:
        if d not in merged:
            merged.append(d)
    # Insert toolchain dirs after the venv entry if present, else at front.
    venv_idx = next((i for i, d in enumerate(merged) if d.endswith(os.path.join(".venv", "bin")) or d.endswith(os.path.join(".venv", "Scripts"))), -1)
    insert_at = venv_idx + 1
    for d in dirs:
        if d in merged:
            merged.remove(d)
        merged.insert(insert_at, d)
        insert_at += 1
    env["PATH"] = os.pathsep.join(merged)


def _put_venv_first(env: dict[str, str], workspace: str | None) -> None:
    """Prepend ``<workspace>/.venv/bin`` (``Scripts`` on Windows) to ``PATH``.

    Idempotent, and a no-op when the workspace has no virtualenv, so a project without one is
    unaffected. ``VIRTUAL_ENV`` is deliberately **not** set — the point is which interpreter is on
    PATH, and setting it would change how a nested tool behaves.
    """
    if not workspace:
        return
    bindir = ""
    for sub in ("bin", "Scripts"):
        candidate = os.path.join(workspace, ".venv", sub)
        if os.path.isdir(candidate):
            bindir = candidate
            break
    if not bindir:
        return
    path = env.get("PATH", "")
    parts = path.split(os.pathsep) if path else []
    if bindir in parts:
        return
    env["PATH"] = os.pathsep.join([bindir, *parts])


def credential_free_env(env: dict | None = None,
                        workspace: str | None = None) -> tuple[dict[str, str], int]:
    """Return ``(scrubbed_env, stripped_count)`` with credential vars removed.

    Deny-list approach: keeps the general POSIX environment usable while
    dropping anything that looks like a credential (by exact name or by
    normalized pattern). If ``env`` is *None*, ``os.environ`` is used.

    **When *workspace* is given, its virtualenv goes on ``PATH`` first.** Without it the scrubbed
    PATH resolves ``python``/``python3`` to whatever the host happens to have — on this machine the
    managed 3.13.12, which has **no pytest** — while the prompt advertises ``Python: 3.12.8`` (the
    running interpreter) and suggests ``python -m pytest tests/ -x -q``. **The suggested command then
    cannot work in the environment the agent actually runs it in**: the verification loop can never
    close, and the model reads "command not found" as a failure of its own change rather than of the
    environment it was handed.
    """
    src = env if env is not None else os.environ
    out: dict[str, str] = {}
    stripped = 0
    for k, v in src.items():
        normalized = k.replace("_", "").replace("-", "").lower()
        if k in _ALWAYS_STRIPPED_ENV_KEYS or _CREDENTIAL_ENV_PATTERN.search(normalized):
            stripped += 1
            continue
        out[k] = v
    _put_venv_first(out, workspace)
    _put_toolchains_on_path(out)
    return out, stripped
