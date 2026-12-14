from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_skill_installer.__main__ import main
from agent_skill_installer.config import CONFIG_FILE_NAME, InstallerConfig, load_installer_config_text
from agent_skill_installer.installer import Installer, InstallerError, SkillProject, manifest_path


AGENTS = ("codex", "claude", "gemini", "antigravity")
SKILL_TEXT = "---\nname: explicit-only\ndescription: Restate the last message.\ndisable-model-invocation: true\n---\n\n# Skill\n"


@pytest.fixture
def project(tmp_path: Path) -> SkillProject:
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text(SKILL_TEXT)
    (source / "tool.py").write_text("print('hook')\n")
    return SkillProject(
        package_name="explicit-only", import_name="explicit_only", version="1",
        skill_name="explicit-only", description="Restate the last message.",
        bundled_skill_source=source,
    )


def with_instructions(project: SkillProject, agent: str) -> SkillProject:
    config = {"installer": {"agents": {agent: {"instructions": {
        "title": "Explicit instructions", "body": "Use only when explicitly requested.",
    }}}}}
    return replace(project, installer_config=load_installer_config_text(json.dumps(config)))


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("scope", ["dir", "global"])
@pytest.mark.parametrize("config", [None, "empty", "other-agent"])
def test_no_instructions_creates_no_block_or_file(project, tmp_path, agent, scope, config):
    if config == "empty":
        project = replace(project, installer_config=InstallerConfig())
    elif config == "other-agent":
        project = with_instructions(project, "claude" if agent != "claude" else "codex")
    target = tmp_path / "target"
    target.mkdir()
    kwargs = {"repo": target, "home": tmp_path / "home"}
    for _ in range(2):
        result = Installer(project).install([agent], scope, **kwargs)[0]
        assert not result.hook_path.exists()
        assert (result.skill_dir / "SKILL.md").read_text() == SKILL_TEXT
        data = json.loads(manifest_path(project, result.skill_dir).read_text())
        assert data["created_hook_file"] is False
        if agent == "antigravity":
            assert not result.hook_path.parent.exists()
    Installer(project).uninstall([agent], scope, **kwargs)
    assert not result.skill_dir.exists()


@pytest.mark.parametrize("agent", AGENTS)
def test_packaged_config_instructions_are_per_agent(project, tmp_path, agent):
    assert project.bundled_skill_source is not None
    config = {"installer": {"agents": {agent: {"instructions": {
        "title": "Authored title", "body": "Authored body.",
    }}}}}
    (project.bundled_skill_source / CONFIG_FILE_NAME).write_text(json.dumps(config))
    target = tmp_path / "target"
    target.mkdir()
    results = Installer(project).install(AGENTS, "dir", repo=target)
    for result in results:
        if result.agent == agent:
            text = result.hook_path.read_text()
            assert "## Authored title\n\nAuthored body." in text
            assert "Restate the last message." not in text
        else:
            assert not result.hook_path.exists()


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("scope", ["dir", "global"])
@pytest.mark.parametrize("remove_instructions", [False, True])
def test_later_instructions_record_new_file_ownership(
    project, tmp_path, agent, scope, remove_instructions,
):
    target = tmp_path / "target"
    target.mkdir()
    kwargs = {"repo": target, "home": tmp_path / "home"}
    installed = Installer(project).install([agent], scope, **kwargs)[0]
    assert not installed.hook_path.exists()
    configured = with_instructions(project, agent)
    Installer(configured).install([agent], scope, **kwargs)
    data = json.loads(manifest_path(project, installed.skill_dir).read_text())
    assert data["created_hook_file"] is True
    assert installed.hook_path.is_file()
    if remove_instructions:
        Installer(project).install([agent], scope, **kwargs)
        assert not installed.hook_path.exists()
    Installer(configured).uninstall([agent], scope, **kwargs)
    assert not installed.hook_path.exists()


@pytest.mark.parametrize("agent", ["codex", "gemini", "antigravity"])
def test_runtime_hooks_do_not_imply_instructions(project, tmp_path, agent):
    config = {"installer": {"agents": {agent: {"hooks": {"SessionStart": [{"hooks": [{
        "type": "skill-command", "executable": "tool.py",
    }]}]}}}}}
    project = replace(project, installer_config=load_installer_config_text(json.dumps(config)))
    target = tmp_path / "target"
    target.mkdir()
    result = Installer(project).install(
        [agent], "dir", repo=target, **{f"enable_{agent}_hooks": True},
    )[0]
    assert result.runtime_hook_path is not None
    assert result.runtime_hook_path.is_file()
    assert not result.hook_path.exists()


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("scope", ["dir", "global"])
@pytest.mark.parametrize("user_content", [False, True])
@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_update_removes_old_block_and_preserves_unrelated_content(
    project, tmp_path, agent, scope, user_content, line_ending,
):
    target = tmp_path / "target"
    target.mkdir()
    kwargs = {"repo": target, "home": tmp_path / "home"}
    configured = with_instructions(project, agent)
    installed = Installer(configured).install([agent], scope, **kwargs)[0]
    # Model the old generated block, inside the same ASI-owned markers.
    text = installed.hook_path.read_text(encoding="utf-8").replace(
        "Use only when explicitly requested.", project.description,
    )
    if user_content:
        text += "\n# User notes\nKeep café.\n\n<!-- OTHER-START -->\nOther skill.\n<!-- OTHER-END -->\n"
    installed.hook_path.write_bytes(text.replace("\n", line_ending).encode("utf-8"))
    Installer(project).install([agent], scope, **kwargs)
    if user_content:
        remaining = installed.hook_path.read_text(encoding="utf-8")
        assert project.marker_start not in remaining
        assert project.description not in remaining
        assert "# User notes\nKeep café." in remaining
        assert "<!-- OTHER-START -->\nOther skill.\n<!-- OTHER-END -->" in remaining
        if agent == "antigravity":
            assert remaining.startswith("---\ntrigger: always_on\n---\n")
    else:
        assert not installed.hook_path.exists()
    Installer(project).uninstall([agent], scope, **kwargs)
    assert installed.hook_path.exists() is user_content


@pytest.mark.parametrize("agent", AGENTS)
def test_install_removes_legacy_block_without_claiming_user_file(project, tmp_path, agent):
    target = tmp_path / "target"
    target.mkdir()
    # Resolve the normal path without installing or creating instructions.
    result = Installer(project).install([agent], "dir", repo=target)[0]
    result.hook_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = f"{project.marker_start}\n{project.description}\n{project.marker_end}\n"
    result.hook_path.write_text(legacy)
    Installer(project).install([agent], "dir", repo=target)
    assert result.hook_path.exists()
    assert result.hook_path.read_text() == ""
    Installer(project).uninstall([agent], "dir", repo=target)
    assert result.hook_path.exists()


def test_no_instructions_preserves_unrelated_manual_antigravity_rule(project, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    rule = target / ".agents" / "rules" / f"{project.skill_name}.md"
    rule.parent.mkdir(parents=True)
    original = "---\ntrigger: manual\n---\n\n# User rule\nKeep café.\n"
    rule.write_bytes(original.encode("utf-8"))
    Installer(project).install(["antigravity"], "dir", repo=target)
    assert rule.read_bytes() == original.encode("utf-8")


def test_cleanup_rolls_back_with_other_install_changes(project, tmp_path, monkeypatch):
    import agent_skill_installer.installer as module
    target = tmp_path / "target"
    target.mkdir()
    config = {"installer": {"agents": {agent: {"instructions": {
        "title": "Old", "body": "Old instructions.",
    }} for agent in ("codex", "claude")}}}
    configured = replace(project, installer_config=load_installer_config_text(json.dumps(config)))
    Installer(configured).install(["codex", "claude"], "dir", repo=target)
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    original = module.uninstall_hook
    def fail_second(spec, **kwargs):
        original(spec, **kwargs)
        if spec.agent == "claude":
            raise OSError("injected cleanup failure")
    monkeypatch.setattr(module, "uninstall_hook", fail_second)
    with pytest.raises(InstallerError, match="rolled back"):
        Installer(project).install(["codex", "claude"], "dir", repo=target)
    after = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert after == before


def test_description_option_is_removed(capsys):
    with pytest.raises(SystemExit) as error:
        main(["--no-ui", "install", "./skill", "--description", "Override"])
    assert error.value.code == 2
    assert "unrecognized arguments: --description Override" in capsys.readouterr().err


@pytest.mark.parametrize("agent", AGENTS)
def test_malformed_legacy_block_fails_before_updating_skill(project, tmp_path, agent):
    target = tmp_path / "target"
    target.mkdir()
    result = Installer(with_instructions(project, agent)).install([agent], "dir", repo=target)[0]
    result.hook_path.write_text(result.hook_path.read_text().replace(project.marker_end, ""))
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    with pytest.raises(InstallerError, match="without matching"):
        Installer(project).install([agent], "dir", repo=target)
    after = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert after == before


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("malformed", [False, True])
def test_generic_update_cleans_up_recorded_custom_markers(project, tmp_path, agent, malformed):
    target = tmp_path / "target"
    target.mkdir()
    configured = replace(with_instructions(project, agent), marker_slug_override="LEGACY")
    installed = Installer(configured).install([agent], "dir", repo=target)[0]
    if malformed:
        original = installed.hook_path.read_text(encoding="utf-8")
        installed.hook_path.write_text(original.replace(configured.marker_end, ""), encoding="utf-8")
    else:
        with installed.hook_path.open("a", encoding="utf-8") as stream:
            stream.write("\nUser instructions.\n")
    manifest = manifest_path(project, installed.skill_dir)
    before_manifest = manifest.read_bytes()
    before_hook = installed.hook_path.read_bytes()
    code = main([
        "--no-ui", "install", "--skill-path", str(project.bundled_skill_source),
        "--copy", "--agent", agent, "--scope", "dir", "--target-dir", str(target),
    ])
    if malformed:
        assert code == 1
        assert manifest.read_bytes() == before_manifest
        assert installed.hook_path.read_bytes() == before_hook
    else:
        assert code == 0
        remaining = installed.hook_path.read_text(encoding="utf-8")
        assert configured.marker_start not in remaining
        assert "User instructions." in remaining
        Installer(project).uninstall([agent], "dir", repo=target)
        assert "User instructions." in installed.hook_path.read_text(encoding="utf-8")
