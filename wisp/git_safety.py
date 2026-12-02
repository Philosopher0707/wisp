"""Git that Wisp runs for itself never runs the repository's programs.

A repository's own config can name programs git starts on ordinary commands: `core.fsmonitor` runs
on `git status` and `git diff`, hooks run on `git worktree add`, a pager on `git log`. Wisp runs
git on the host, outside the bash sandbox, for its own purposes (boot context, the change tracker,
worktrees, the banner). A probe on 2026-12-02 planted `core.fsmonitor = touch PWNED` in a
workspace and `wisp --print` ran it.

`install()` puts command-line-level config into Wisp's own environment through git's
`GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_<n>` / `GIT_CONFIG_VALUE_<n>` (git >= 2.31), which outranks
the repository's config and reaches every git child Wisp starts, whichever module starts it.
`strip_from()` removes exactly those entries again from an environment handed to the agent's own
commands, so the user's project hooks still run when the agent commits through bash.

Limit: a `filter.<name>.clean` driver or `diff.external` named in a planted `.git/config` is keyed
per name and is not switched off here; the write tools cannot write `.git` (`wisp.pathsec`).
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping

HARNESS_GIT_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", "/dev/null"),
    ("core.pager", "cat"),
    ("core.sshCommand", "ssh -o BatchMode=yes"),
    ("credential.interactive", "false"),
)

#: Where the harness's entries start in GIT_CONFIG_*; also marks the environment as installed.
MARK = "WISP_HARNESS_GIT_CONFIG_FROM"

_PROMPT_OFF = {"GIT_TERMINAL_PROMPT": "0"}


def _count(env: MutableMapping[str, str]) -> int:
    try:
        return max(0, int(env.get("GIT_CONFIG_COUNT", "0")))
    except ValueError:
        return 0


def install(env: MutableMapping[str, str] | None = None) -> None:
    """Add the harness's git config to `env` (default: this process). Idempotent."""
    env = os.environ if env is None else env
    if MARK in env:
        return
    base = _count(env)
    for i, (key, value) in enumerate(HARNESS_GIT_CONFIG, start=base):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    env["GIT_CONFIG_COUNT"] = str(base + len(HARNESS_GIT_CONFIG))
    env[MARK] = str(base)
    for key, value in _PROMPT_OFF.items():
        env.setdefault(key, value)


def strip_from(env: dict[str, str]) -> dict[str, str]:
    """Remove the entries `install` added from `env` (in place), leaving any the user had."""
    raw = env.pop(MARK, None)
    if raw is None:
        return env
    try:
        base = max(0, int(raw))
    except ValueError:
        base = 0
    for i in range(base, _count(env)):
        env.pop(f"GIT_CONFIG_KEY_{i}", None)
        env.pop(f"GIT_CONFIG_VALUE_{i}", None)
    if base:
        env["GIT_CONFIG_COUNT"] = str(base)
    else:
        env.pop("GIT_CONFIG_COUNT", None)
    return env
