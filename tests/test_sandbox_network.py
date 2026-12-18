"""Sandbox network availability (F3).

Observed failure (2026-12-15): inside the live REPL's bash, `pip install`
failed with DNS errors, so the TDD the operator asked for could not run
at all. The Docker tier already had an operator switch
(``WISP_SANDBOX_NETWORK``); the PTY tier -- the one actually serving this
machine, there being no Docker daemon -- had no network concept at all:
network worked only by accident (a host process inherits the host
network), with no guarantee, no switch, and no way to say "loopback
only" for a session that must not reach the internet.

Contract now: ``sandbox_network_allowance()`` is the one authority.
"none" (fail-closed default) asks the PTY tier for loopback-only via
seatbelt when available; any other value (``bridge``/named Docker
network) opens egress and leaves the PTY tier on the host network.
The router passes the Docker network through unchanged, so
``WISP_SANDBOX_NETWORK=bridge`` makes every tier usable for installs.
"""

from __future__ import annotations

import shutil

import pytest

from wisp.sandbox import sandbox_network, sandbox_network_allowance


class TestSandboxNetworkAllowance:
    def test_default_is_loopback_only(self, monkeypatch):
        monkeypatch.delenv("WISP_SANDBOX_NETWORK", raising=False)
        assert sandbox_network() == "none"
        assert sandbox_network_allowance() == "loopback"

    def test_bridge_opens_egress(self, monkeypatch):
        monkeypatch.setenv("WISP_SANDBOX_NETWORK", "bridge")
        assert sandbox_network_allowance() == "full"

    def test_named_network_opens_egress(self, monkeypatch):
        monkeypatch.setenv("WISP_SANDBOX_NETWORK", "corp-net")
        assert sandbox_network_allowance() == "full"

    def test_blank_is_loopback_only(self, monkeypatch):
        monkeypatch.setenv("WISP_SANDBOX_NETWORK", "   ")
        assert sandbox_network_allowance() == "loopback"


class TestPtyTierNetworkPosture:
    """The PTY tier honours the allowance: loopback-only gets a seatbelt
    profile that denies non-loopback network; full gets none (host
    network, unchanged behaviour)."""

    @pytest.mark.skipif(
        shutil.which("sandbox-exec") is None,
        reason="macOS seatbelt sandbox-exec unavailable; the PTY tier degrades with a warning",
    )
    def test_loopback_posture_builds_a_denying_profile(self, monkeypatch):
        from wisp.sandbox.router import _pty_network_profile

        monkeypatch.delenv("WISP_SANDBOX_NETWORK", raising=False)
        profile = _pty_network_profile()
        assert profile is not None
        # Deny non-loopback outbound by default, then re-allow localhost
        # (seatbelt has no CIDR syntax; this is the shape that parses and
        # that actually blocks -- verified live, shape A/B in sessions).
        assert "(deny network-outbound)" in profile
        assert "localhost" in profile

    def test_full_posture_has_no_profile(self, monkeypatch):
        from wisp.sandbox.router import _pty_network_profile

        monkeypatch.setenv("WISP_SANDBOX_NETWORK", "bridge")
        assert _pty_network_profile() is None

    def test_tier_carries_the_allowance(self, monkeypatch, tmp_path):
        from wisp.sandbox.router import PtySandbox

        monkeypatch.setenv("WISP_SANDBOX_NETWORK", "bridge")
        assert PtySandbox(str(tmp_path)).network_allowance == "full"
        monkeypatch.delenv("WISP_SANDBOX_NETWORK", raising=False)
        assert PtySandbox(str(tmp_path)).network_allowance == "loopback"


class TestRouterPassesDockerNetwork:
    def test_router_tier_uses_env_network(self, monkeypatch, tmp_path):
        from wisp.sandbox.router import SandboxRouter

        monkeypatch.setenv("WISP_SANDBOX_NETWORK", "bridge")
        router = SandboxRouter(str(tmp_path))
        docker_tier = router.tiers[0]
        assert docker_tier.name == "docker"
        assert docker_tier.network == "bridge"
    