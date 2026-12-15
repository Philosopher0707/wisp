"""Regression tests for the provider tool-name length guard (F9).

Incident (2026-12-15): the auto skill capture minted a 64-char slug
(``auto-read-the-rsi-research-laltest-md-file-and-propose-some-arch``);
advertised as ``skill__<slug>`` it is 71 chars, over the provider's
64-char function-name limit, so EVERY request 400'd before any output.
Three guards, three tests:

1. capture caps slugs at 57 so ``skill__`` + slug always fits;
2. SkillExtension refuses to advertise an over-long wire name;
3. ``_provider_tools`` drops any over-long schema from ANY source.
"""

from __future__ import annotations

import types

from wisp.skill_capture import MAX_SKILL_SLUG_LENGTH, _slugify, capture_resolved_skill


class TestSlugCap:
    def test_long_task_slug_capped(self):
        slug = _slugify("auto-" + "word " * 40)
        assert len(slug) <= MAX_SKILL_SLUG_LENGTH
        assert len("skill__" + slug) <= 64

    def test_slug_never_ends_on_dash(self):
        slug = _slugify("a " * 100)
        assert not slug.endswith("-")
        assert len(slug) <= MAX_SKILL_SLUG_LENGTH

    def test_short_slug_unchanged(self):
        assert _slugify("My Skill!") == "my-skill"

    def test_incident_slug_shape(self):
        # The exact incident slug, from a 60-char task head.
        task = ("read the rsi-research laltest md file and propose some "
                "architecture design for the whole system")
        slug = _slugify(f"auto-{task[:60]}")
        assert len(slug) <= 57
        assert len("skill__" + slug) <= 64

    def test_captured_skill_on_disk_is_capped(self, tmp_path):
        task = "word " * 40
        steps = [("write_file", {"path": "a.py"}), ("run_tests", {})]
        skill_dir = capture_resolved_skill(task, steps, str(tmp_path))
        assert skill_dir is not None
        assert skill_dir.exists()
        assert len(skill_dir.name) <= MAX_SKILL_SLUG_LENGTH
        body = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        name_line = next(l for l in body.splitlines() if l.startswith("name:"))
        assert len(name_line.split(":", 1)[1].strip()) <= MAX_SKILL_SLUG_LENGTH


class TestSkillExtensionRefusesLongNames:
    def _ext_with(self, *names):
        from wisp.extensions.skills import SkillExtension

        ext = SkillExtension(".")
        ext._skills = [
            types.SimpleNamespace(
                name=n, description="d", instructions="i", model_invocable=True)
            for n in names
        ]
        return ext

    def test_over_long_skill_not_advertised(self):
        long_name = "a" * 64  # skill__ + 64 = 71 chars, the incident shape
        ext = self._ext_with(long_name, "short-one")
        tools = ext.tools()
        names = [t["function"]["name"] for t in tools]
        assert "skill__" + long_name not in names
        assert "skill__short-one" in names

    def test_exactly_at_limit_advertised(self):
        ext = self._ext_with("a" * 57)  # skill__ + 57 = 64, the limit
        names = [t["function"]["name"] for t in ext.tools()]
        assert names == ["skill__" + "a" * 57]

    def test_one_over_limit_not_advertised(self):
        ext = self._ext_with("a" * 58)  # 65 chars
        assert ext.tools() == []


class TestProviderToolsDropsLongNames:
    def _core(self, monkeypatch):
        from wisp.core.stateless import WispAgentCore

        core = WispAgentCore()
        long_schema = {"type": "function",
                       "function": {"name": "x" * 71, "description": "bad",
                                    "parameters": {"type": "object", "properties": {}}}}
        ok_schema = {"type": "function",
                     "function": {"name": "fine_tool", "description": "ok",
                                  "parameters": {"type": "object", "properties": {}}}}
        at_limit = {"type": "function",
                    "function": {"name": "y" * 64, "description": "edge",
                                 "parameters": {"type": "object", "properties": {}}}}
        monkeypatch.setattr(core, "_get_tool_schemas",
                            lambda: [long_schema, ok_schema, at_limit])
        monkeypatch.setattr(core, "_profile_names", lambda: None)
        return core

    def test_over_long_schema_dropped(self, monkeypatch):
        core = self._core(monkeypatch)
        tools = core._provider_tools({})
        names = [t["function"]["name"] for t in tools]
        assert "x" * 71 not in names
        assert "fine_tool" in names
        assert "y" * 64 in names
        assert all(len(n) <= 64 for n in names)

    def test_no_builtin_schema_exceeds_limit(self):
        from wisp.tools.registry import TOOL_SCHEMAS

        for s in TOOL_SCHEMAS:
            name = s.get("function", {}).get("name", "")
            assert len(name) <= 64, name
