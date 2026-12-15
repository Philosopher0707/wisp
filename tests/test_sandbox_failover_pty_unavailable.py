"""F1 (capability-audit Risk 1): a tier that cannot start must not dead-end bash.

``PtySandbox`` returns ``(-1, "", "pty unavailable: ...")`` when ``pty.openpty()``
fails (device exhaustion is the live shape seen 2026-12-14). The router only
failed over on *exceptions*, so the error tuple was returned to the caller and
every command failed unexecuted. These tests pin:

* tier-unavailable error tuples trigger failover to the next tier;
* a genuine command failure (exit != 0 with output) does NOT fail over and is
  not swallowed by a later tier;
* when every tier is unavailable the router still returns (-1, "", err)
  instead of raising, and never pollutes stdout.
"""

from __future__ import annotations

import asyncio

from wisp.sandbox import TierUnavailable
from wisp.sandbox.router import PtySandbox, SandboxRouter


def _pty_usable() -> bool:
    """True when this process can actually allocate a pty right now."""
    if not PtySandbox("unused").is_available():
        return False
    try:
        import pty as _pty

        master, slave = _pty.openpty()
    except OSError:
        return False
    import os

    os.close(master)
    os.close(slave)
    return True


class UnavailablePty:
    """Mirrors PtySandbox after F1: exhausted pty devices raise TierUnavailable."""

    name = "pty"

    def is_available(self) -> bool:
        # The provider reports available (hasattr(openpty)) — the failure only
        # appears at run time, which is exactly the live shape.
        return True

    async def run(self, command: str, cwd: str = "", timeout: int = 60):
        raise TierUnavailable("pty unavailable: [Errno 24] out of pty devices")


class RecordingHost:
    name = "host"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def is_available(self) -> bool:
        return True

    async def run(self, command: str, cwd: str = "", timeout: int = 60):
        self.calls.append(command)
        return (0, "ran-on-host", "")


def test_pty_unavailable_tuple_fails_over_to_host(tmp_path):
    host = RecordingHost()
    router = SandboxRouter(str(tmp_path), tiers=[UnavailablePty(), host])
    rc, out, err = asyncio.run(router.run("echo hello"))
    assert rc == 0, err
    assert out == "ran-on-host"
    assert host.calls == ["echo hello"]


class RealFailure:
    """A command that ran and failed: exit 3 with real output."""

    name = "pty"

    def is_available(self) -> bool:
        return True

    async def run(self, command: str, cwd: str = "", timeout: int = 60):
        return (3, "partial output", "boom")


def test_genuine_command_failure_does_not_fail_over(tmp_path):
    host = RecordingHost()
    router = SandboxRouter(str(tmp_path), tiers=[RealFailure(), host])
    rc, out, err = asyncio.run(router.run("false"))
    assert rc == 3
    assert out == "partial output"
    assert err == "boom"
    assert host.calls == [], "a real command failure must not be re-run on another tier"


def test_all_tiers_unavailable_returns_error_not_raise(tmp_path, capsys):
    router = SandboxRouter(str(tmp_path), tiers=[UnavailablePty()])
    rc, out, err = asyncio.run(router.run("echo x"))
    assert rc == -1
    assert "pty unavailable" in err
    assert out == ""
    assert capsys.readouterr().out == "", "failover polluted stdout"


class DockerUnavailable:
    """Docker tier whose container cannot start: TierUnavailable, post-F1."""

    name = "docker"

    def is_available(self) -> bool:
        return True

    async def run(self, command: str, cwd: str = "", timeout: int = 60):
        raise TierUnavailable("docker unavailable: container start failed: daemon gone")


def test_real_pty_tier_raises_tierunavailable_when_exhausted(tmp_path, monkeypatch):
    """Review-fix 5: deterministic on every host.

    Patch ``openpty`` to fail, then drive the *real* PtySandbox. No inverted
    skip: the old guard skipped precisely on healthy hosts, leaving the real
    raise path proven only when the table happened to be exhausted.
    """
    import pty as _pty

    def _raise():
        raise OSError("out of pty devices")

    monkeypatch.setattr(_pty, "openpty", _raise)
    tier = PtySandbox(str(tmp_path))
    async def _call():
        return await tier.run("echo hello")
    error = None
    try:
        asyncio.run(_call())
    except TierUnavailable as exc:
        error = exc
    assert error is not None and "pty unavailable" in str(error)
    # Review-fix 11: the typed signal must not be swallowed by broad
    # ``except RuntimeError`` handlers elsewhere.
    assert not isinstance(error, RuntimeError)


def test_docker_unavailable_tuple_fails_over(tmp_path):
    host = RecordingHost()
    router = SandboxRouter(str(tmp_path), tiers=[DockerUnavailable(), host])
    rc, out, err = asyncio.run(router.run("echo hello"))
    assert rc == 0, err
    assert host.calls == ["echo hello"]
