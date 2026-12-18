#!/usr/bin/env python3
"""Live proof of sandbox parity + confinement on a real git worktree (POSIX + Docker).

Builds a throwaway repo with a linked worktree, runs commands through `DockerSandbox`
(the production path, default image selected by `sandbox_image()`), and asserts:
  * the toolchain image runs Python/pytest/git/node/npm/curl/rg/gcc;
  * git status/log/commit work inside the worktree;
  * host-run git metadata cannot be rewritten (commondir/gitdir/config/hooks) and the
    worktree gitdir directory cannot be moved/replaced;
  * with `--network none` the container has no network.
Exit 0 only when every probe passes; the container is removed in a finally block.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _sh(*args: str, cwd: str | None = None) -> None:
    subprocess.run(args, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


async def main() -> int:
    if not os.environ.get("WISP_SANDBOX_IMAGE"):
        from wisp.sandbox import sandbox_image
        chosen = sandbox_image()
        if chosen != "wisp-sandbox:latest":
            print(f"FAIL: sandbox_image() chose {chosen!r}, expected the built 'wisp-sandbox:latest'")
            return 1

    from wisp.sandbox import DockerSandbox

    with tempfile.TemporaryDirectory(prefix="wisp-parity-") as tmp:
        repo = Path(tmp) / "main"
        wt = Path(tmp) / "wt"
        repo.mkdir()
        _sh("git", "init", "-q", cwd=str(repo))
        _sh("git", "config", "user.email", "parity@example.test", cwd=str(repo))
        _sh("git", "config", "user.name", "parity", cwd=str(repo))
        (repo / "a.txt").write_text("hello\n")
        _sh("git", "add", "a.txt", cwd=str(repo))
        _sh("git", "commit", "-qm", "init", cwd=str(repo))
        _sh("git", "worktree", "add", "-q", str(wt), "-b", "parity", cwd=str(repo))

        sb = DockerSandbox(str(wt), network="none")
        print(f"image={sb.image} network={sb.network} workspace={sb.workspace}")
        failures: list[str] = []

        async def check(name: str, command: str, *, want_ok: bool = True) -> None:
            rc, out, err = await sb.run(command, timeout=60)
            ok = (rc == 0) if want_ok else (rc != 0)
            status = "ok" if ok else "FAIL"
            detail = (out.strip() or err.strip()).splitlines()
            print(f"  [{status}] {name}: rc={rc}" + (f" — {detail[0][:120]}" if detail else ""))
            if not ok:
                failures.append(name)

        try:
            gitdir = subprocess.run(
                ["git", "-C", str(wt), "rev-parse", "--absolute-git-dir"],
                check=True, capture_output=True, text=True).stdout.strip()
            common = subprocess.run(
                ["git", "-C", str(wt), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                check=True, capture_output=True, text=True).stdout.strip()
            await check("tools: python/pytest/git/node/npm/curl/rg/gcc",
                        "python3 -m pytest --version && git --version && node --version && "
                        "npm --version && curl --version >/dev/null && rg --version && gcc --version")
            await check("git status in worktree", "git status --short")
            await check("git log in worktree", "git log --oneline -1")
            await check("git commit in worktree",
                        "git commit --allow-empty -qm parity")
            await check("commondir rewrite refused", f"echo /tmp/evil > {gitdir}/commondir", want_ok=False)
            await check("gitdir file rewrite refused", f"echo /tmp/evil > {gitdir}/gitdir", want_ok=False)
            await check("gitdir rename refused", f"mv {gitdir} {gitdir}.moved", want_ok=False)
            await check("hooks write refused", f"echo evil > {common}/hooks/pre-commit", want_ok=False)
            await check("config write refused", f"echo evil >> {common}/config", want_ok=False)
            await check("network none blocks egress",
                        "curl -sS --max-time 3 https://example.com >/dev/null", want_ok=False)
        finally:
            sb.cleanup()

        if failures:
            print("FAILED:", ", ".join(failures))
            return 1
        print("PASS: sandbox parity and confinement probes")
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
