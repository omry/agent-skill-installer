from __future__ import annotations

import json
import os
from pathlib import Path
import zipfile

import pytest

from agent_skill_installer import __main__ as cli
from agent_skill_installer.config import CONFIG_FILE_NAME
from agent_skill_installer.installer import _native_command_line

SKILL = "---\nname: demo\ndescription: Test skill\n---\n"
CONFIG = """installer:
  payload:
    exclude: [private.txt]
  agents:
    codex:
      instructions:
        title: Demo
        body: Use demo.
      hooks:
        SessionStart:
          - hooks:
              - type: skill-command
                executable: bin/tool
  external_wheels:
    - package: demo-client==1.0
      editable: ../client
      copies:
        - wheel_path: demo_client/tool
          skill_path: bin/tool
          executable: true
"""


def make_preview_source(source, *, config=None, files=None):
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(SKILL)
    if config is not None:
        (source / CONFIG_FILE_NAME).write_text(config)
    for name, content in (files or {}).items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return source


def external_copy_config(mappings):
    copies = []
    for destination, replace in mappings:
        copies.extend(
            [
                "        - wheel_path: demo_client/command",
                f"          skill_path: {destination}",
            ]
        )
        if replace:
            copies.append("          replace: true")
    return (
        "installer:\n"
        "  external_wheels:\n"
        "    - package: demo-client==1.0\n"
        "      copies:\n"
        + "\n".join(copies)
        + "\n"
    )


@pytest.fixture
def preview(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("dry run started staging, downloading, or building")

    for name in ("stage_install_target", "download_github_archive", "build_pypi_wheel",
                 "local_revision"):
        monkeypatch.setattr(cli, name, unexpected)
    monkeypatch.setattr("agent_skill_installer.installer.build_external_wheel", unexpected)

    def invoke(source, *args, agent="codex"):
        return cli.main([
            "--no-ui", "install", str(source), "--dry-run", "--agent", agent,
            "--scope", "dir", "--target-dir", str(tmp_path / "target"), *args,
        ])

    return invoke


@pytest.mark.parametrize("wheel", [False, True])
def test_preview_copy_and_companions(tmp_path, preview, capsys, wheel):
    files = {"SKILL.md": SKILL, CONFIG_FILE_NAME: CONFIG, "readme.txt": "ok",
             "private.txt": "secret", "ignored.pyc": "ignored"}
    if wheel:
        source = tmp_path / "demo_pkg-1.0-py3-none-any.whl"
        with zipfile.ZipFile(source, "w") as archive:
            for name, content in files.items():
                archive.writestr(f"demo_pkg/skill/{name}", content)
            archive.writestr("demo_pkg/unrelated.py", "")
            archive.writestr("demo_pkg-1.0.dist-info/METADATA", "Name: demo-pkg\nVersion: 1.0")
    else:
        source = tmp_path / "local"
        source.mkdir()
        for name, content in files.items():
            (source / name).write_text(content)

    flags = [] if wheel else ["--copy"]
    assert preview(source, "--enable-codex-hooks", *flags) == 0
    out = capsys.readouterr().out
    target = tmp_path / "target"
    assert "Dry run" in out and str(source) in out
    assert "Discovered skills: demo" in out and "Target: codex (dir)" in out
    assert f"Installer config (not copied): {CONFIG_FILE_NAME}" in out
    assert "Files to copy:\n    SKILL.md\n    readme.txt\n" in out
    assert all(name not in out for name in ("private.txt", "ignored.pyc", "unrelated.py"))
    assert str(target / ".codex/skills/demo/.demo-install.json") in out
    assert str(target / "AGENTS.md") in out
    assert str(target / ".codex/hooks.json") in out
    assert "demo_client/tool -> bin/tool" in out
    if wheel:
        assert "Wheel metadata (not copied): demo_pkg-1.0.dist-info/METADATA" in out
        assert f"Would resolve demo-client==1.0 from wheelhouse {source.parent} (unverified)" in out
        assert not list(source.parent.glob("demo-client*.whl"))
    else:
        assert f"Would build demo-client==1.0 from {tmp_path / 'client'}" in out
    assert not target.exists()


def test_preview_editable_and_renamed_skills(tmp_path, preview, capsys):
    source = tmp_path / "collection"
    for name in ("demo", "other"):
        (source / name).mkdir(parents=True)
        (source / name / "SKILL.md").write_text(SKILL.replace("demo", name))
    (source / "demo" / CONFIG_FILE_NAME).write_text(CONFIG)
    (source / "demo/private.txt").touch()
    tool = source / "demo/bin/tool"
    tool.parent.mkdir()
    tool.touch(mode=0o755)
    assert preview(source, "--rename", "demo:new", agent="codex,gemini") == 0
    out = capsys.readouterr().out
    assert "Discovered skills: demo, other" in out
    assert "Skill: demo -> new" in out and "Skill: other" not in out
    assert "directory symlink" in out and "private.txt" in out
    assert "Companion skipped" in out and "Skip new runtime hooks" in out
    for agent in ("codex", "gemini"):
        assert str(tmp_path / f"target/.{agent}/skills/.new-install.json") in out
    assert not (tmp_path / "target").exists()
    if os.name != "nt":
        tool.chmod(0o644)
        assert preview(source, "--skill", "demo") == 1
        assert "must already be executable" in capsys.readouterr().err
        assert tool.stat().st_mode & 0o111 == 0


@pytest.mark.parametrize(("config", "error"), [
    (None, "SKILL.md"),
    ("installer: [", "syntax error"),
    ("installer: {version: 9}", "unsupported installer.version"),
    ("installer: {payload: {exclude: [SKILL.md]}}", "did not include SKILL.md"),
    (CONFIG.replace("skill_path: bin/tool", "skill_path: SKILL.md"), "overwrite"),
    (CONFIG.replace("executable: bin/tool", "executable: absent"), "missing from planned"),
])
def test_invalid_source_stops_preview(tmp_path, preview, capsys, config, error):
    if config is not None:
        (tmp_path / "SKILL.md").write_text(SKILL)
        (tmp_path / CONFIG_FILE_NAME).write_text(config)
    assert preview(tmp_path, "--copy") == 1
    output = capsys.readouterr()
    assert error in output.err
    assert not output.out and not (tmp_path / "target").exists()


@pytest.mark.parametrize("args", [
    ["pypi://demo"], ["github://example/demo"], ["./demo", "--rev", "main"],
    ["./demo", "--build-from-source"],
])
def test_preview_rejects_remote_and_build_before_ui(args, monkeypatch, capsys):
    monkeypatch.setattr(cli, "running_on_tty", lambda: True)
    monkeypatch.setattr(cli, "complete_with_ui", lambda _: pytest.fail("entered UI"))
    assert cli.main(["install", "--dry-run", *args]) == 2
    assert "--dry-run supports local" in capsys.readouterr().err


def test_force_preview_preserves_existing_files(tmp_path, preview, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "SKILL.md").write_text(SKILL)
    existing = tmp_path / "target/.codex/skills/demo"
    existing.mkdir(parents=True)
    (existing / "user-file").write_text("mine")
    assert preview(source) == 1
    assert "unowned" in capsys.readouterr().err
    assert preview(source, "--force") == 0
    assert f"Replace skill directory symlink: {existing} -> {source}" in capsys.readouterr().out
    assert (existing / "user-file").read_text() == "mine"


def test_preview_replacement_preserves_original(tmp_path, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "SKILL.md").write_text(SKILL)
    (source / CONFIG_FILE_NAME).write_text(CONFIG.split("      hooks:")[0])
    home = tmp_path / "home"
    args = ["--no-ui", "install", str(source), "--copy", "--agent", "codex",
            "--scope", "global", "--codex-home", str(home)]
    assert cli.main(args) == 0
    capsys.readouterr()
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    assert cli.main([*args, "--dry-run", "--replace-skill", "demo", "--rename", "demo:new"]) == 0
    out = capsys.readouterr().out
    assert f"Remove managed skill: {home / 'skills/demo'}" in out
    assert f"Remove old discoverability block: {home / 'AGENTS.md'}" in out
    (source / CONFIG_FILE_NAME).unlink()
    assert cli.main([*args, "--dry-run"]) == 0
    assert f"Remove discoverability block: {home / 'AGENTS.md'}" in capsys.readouterr().out
    assert before == {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}


def test_preview_validates_existing_discoverability_block(tmp_path, preview, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "SKILL.md").write_text(SKILL)
    (source / CONFIG_FILE_NAME).write_text(
        "installer:\n"
        "  agents:\n"
        "    codex:\n"
        "      instructions:\n"
        "        title: Demo\n"
        "        body: Use demo.\n"
    )
    hook = tmp_path / "target/AGENTS.md"
    hook.parent.mkdir()
    invalid = b"Existing text\n\n<!-- DEMO-DISCOVERABILITY-START -->\n"
    hook.write_bytes(invalid)

    assert preview(source, "--copy") == 1
    output = capsys.readouterr()
    assert "without matching" in output.err
    assert not output.out
    assert hook.read_bytes() == invalid

    balanced = (
        "Existing text\n\n"
        "<!-- DEMO-DISCOVERABILITY-START -->\nOld instructions\n"
        "<!-- DEMO-DISCOVERABILITY-END -->\n\nMore user text\n"
    ).encode()
    hook.write_bytes(balanced)
    assert preview(source, "--copy") == 0
    output = capsys.readouterr()
    assert f"Update discoverability: {hook}" in output.out
    assert hook.read_bytes() == balanced


def test_preview_rejects_duplicate_skill_directory(tmp_path, preview, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "SKILL.md").write_text(SKILL)
    same_home = tmp_path / "same-home"

    assert preview(
        source,
        "--scope",
        "global",
        "--codex-home",
        str(same_home),
        "--gemini-home",
        str(same_home),
        agent="codex,gemini",
    ) == 1
    output = capsys.readouterr()
    assert "duplicate install target" in output.err
    assert str(same_home / "skills/demo") in output.err
    assert not output.out
    assert not same_home.exists()

    codex_home = tmp_path / "codex-home"
    gemini_home = tmp_path / "gemini-home"
    assert preview(
        source,
        "--scope",
        "global",
        "--codex-home",
        str(codex_home),
        "--gemini-home",
        str(gemini_home),
        agent="codex,gemini",
    ) == 0
    output = capsys.readouterr()
    assert str(codex_home / "skills/demo") in output.out
    assert str(gemini_home / "skills/demo") in output.out
    assert not codex_home.exists() and not gemini_home.exists()


def test_wheel_preview_rejects_direct_companion_reference(tmp_path, preview, capsys):
    wheel = tmp_path / "demo_pkg-1.0-py3-none-any.whl"
    config = (
        "installer:\n"
        "  external_wheels:\n"
        '    - package: "demo-client @ file:///tmp/demo-client.whl"\n'
        "      copies: []\n"
    )
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo_pkg/skill/SKILL.md", SKILL)
        archive.writestr(f"demo_pkg/skill/{CONFIG_FILE_NAME}", config)
        archive.writestr(
            "demo_pkg-1.0.dist-info/METADATA",
            "Name: demo-pkg\nVersion: 1.0\n",
        )
        archive.writestr("demo_pkg-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\n")

    assert preview(wheel) == 1
    output = capsys.readouterr()
    assert "must not use a direct reference" in output.err
    assert str(wheel.parent) in output.err
    assert not output.out
    assert not (tmp_path / "target").exists()


def test_wheel_preview_rejects_file_directory_conflict_and_accepts_siblings(
    tmp_path, preview, capsys
):
    def wheel(path, files):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("demo_pkg/skill/SKILL.md", SKILL)
            for name in files:
                archive.writestr(f"demo_pkg/skill/{name}", "content")
            archive.writestr(
                "demo_pkg-1.0.dist-info/METADATA",
                "Name: demo-pkg\nVersion: 1.0\n",
            )
    conflicting = tmp_path / "conflicting-1.0-py3-none-any.whl"
    wheel(conflicting, ["assets", "assets/icon.txt"])

    assert preview(conflicting) == 1
    output = capsys.readouterr()
    assert "planned skill paths conflict: assets and assets/icon.txt" in output.err
    assert not output.out
    assert not (tmp_path / "target").exists()

    valid = tmp_path / "valid-1.0-py3-none-any.whl"
    wheel(valid, ["assets/icon.txt", "scripts/main.py"])
    assert preview(valid) == 0
    output = capsys.readouterr().out
    assert "assets/icon.txt" in output and "scripts/main.py" in output
    assert not (tmp_path / "target").exists()


def test_local_copy_rejects_manifest_parent_but_editable_accepts_it(
    tmp_path, preview, capsys
):
    source = make_preview_source(
        tmp_path / "src",
        files={".demo-install.json/tool": "payload"},
    )

    assert preview(source, "--copy") == 1
    output = capsys.readouterr()
    assert "planned skill paths conflict: .demo-install.json and .demo-install.json/tool" in output.err
    assert not output.out
    assert not (tmp_path / "target").exists()

    assert preview(source) == 0
    output = capsys.readouterr().out
    assert f"Create skill directory symlink: {tmp_path / 'target/.codex/skills/demo'} -> {source}" in output
    assert ".demo-install.json/tool" in output
    assert not (tmp_path / "target").exists()


@pytest.mark.parametrize("destination", [".demo-install.json/tool", "."])
def test_preview_rejects_companion_manifest_and_root_destinations(
    tmp_path, preview, capsys, destination
):
    source = make_preview_source(
        tmp_path / "src",
        config=external_copy_config([(destination, False)]),
    )
    source_before = {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file()
    }

    assert preview(source, "--copy") == 1
    output = capsys.readouterr()
    assert not output.out
    assert destination in output.err
    if destination == ".":
        assert "unsafe external wheel skill path" in output.err
    else:
        assert "overlap installed skill file" in output.err
    assert source_before == {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file()
    }
    assert not (tmp_path / "target").exists()


def test_preview_redacts_companion_credentials(tmp_path, preview, capsys):
    secret = "synthetic-password"
    direct = (
        "demo-client @ https://user:synthetic-password@"
        "example.invalid/demo.whl"
    )
    config = (
        "installer:\n"
        "  external_wheels:\n"
        f'    - package: "{direct}"\n'
        "      copies: []\n"
    )
    source = make_preview_source(tmp_path / "src", config=config)
    assert preview(source, "--copy") == 0
    output = capsys.readouterr().out
    assert secret not in output and "user:" not in output
    assert "Would resolve demo-client (direct reference) (unverified)" in output

    assert preview(source) == 0
    output = capsys.readouterr().out
    assert secret not in output and "user:" not in output
    assert "Companion skipped for editable install: demo-client (direct reference)" in output

    wheel = tmp_path / "demo_pkg-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo_pkg/skill/SKILL.md", SKILL)
        archive.writestr(f"demo_pkg/skill/{CONFIG_FILE_NAME}", config)
        archive.writestr(
            "demo_pkg-1.0.dist-info/METADATA",
            "Name: demo-pkg\nVersion: 1.0\n",
        )
    assert preview(wheel) == 1
    output = capsys.readouterr()
    assert secret not in output.err and "user:" not in output.err
    assert "demo-client (direct reference)" in output.err
    assert not output.out
    assert not (tmp_path / "target").exists()


def test_preview_reports_invalid_utf8_wheel_config(tmp_path, preview, capsys):
    wheel = tmp_path / "demo_pkg-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo_pkg/skill/SKILL.md", SKILL)
        archive.writestr(f"demo_pkg/skill/{CONFIG_FILE_NAME}", b"installer: \xff")
        archive.writestr(
            "demo_pkg-1.0.dist-info/METADATA",
            "Name: demo-pkg\nVersion: 1.0\n",
        )
    assert preview(wheel) == 1
    output = capsys.readouterr()
    assert "archive entry is not valid UTF-8" in output.err
    assert f"demo_pkg/skill/{CONFIG_FILE_NAME}" in output.err
    assert "Traceback" not in output.err
    assert not output.out and not (tmp_path / "target").exists()


def test_preview_reports_unreadable_discoverability_file(tmp_path, preview, capsys):
    config = (
        "installer:\n"
        "  agents:\n"
        "    codex:\n"
        "      instructions:\n"
        "        title: Demo\n"
        "        body: Use demo.\n"
    )
    source = make_preview_source(tmp_path / "src", config=config)
    hook = tmp_path / "target/AGENTS.md"
    hook.parent.mkdir(parents=True)
    hook.write_bytes(b"\xff")
    source_before = {
        path.name: path.read_bytes()
        for path in (source / "SKILL.md", source / CONFIG_FILE_NAME)
    }

    assert preview(source, "--copy") == 1
    output = capsys.readouterr()
    assert "failed to read discoverability file" in output.err
    assert str(hook) in output.err
    assert "Traceback" not in output.err and not output.out
    assert hook.read_bytes() == b"\xff"
    assert source_before == {
        path.name: path.read_bytes()
        for path in (source / "SKILL.md", source / CONFIG_FILE_NAME)
    }
    assert not (tmp_path / "target/.codex").exists()


def test_preview_reports_discoverability_read_error(tmp_path, preview, capsys):
    config = (
        "installer:\n"
        "  agents:\n"
        "    codex:\n"
        "      instructions:\n"
        "        title: Demo\n"
        "        body: Use demo.\n"
    )
    source = make_preview_source(tmp_path / "src", config=config)
    hook = tmp_path / "target/AGENTS.md"
    hook.mkdir(parents=True)
    (hook / "user-file").write_text("preserve")
    source_before = {
        path.name: path.read_bytes()
        for path in (source / "SKILL.md", source / CONFIG_FILE_NAME)
    }

    assert preview(source, "--copy") == 1
    output = capsys.readouterr()
    assert "failed to read discoverability file" in output.err
    assert str(hook) in output.err
    assert "Traceback" not in output.err and not output.out
    assert (hook / "user-file").read_text() == "preserve"
    assert source_before == {
        path.name: path.read_bytes()
        for path in (source / "SKILL.md", source / CONFIG_FILE_NAME)
    }


def test_editable_preview_describes_full_source_symlink(tmp_path, preview, capsys):
    source = make_preview_source(
        tmp_path / "src",
        files={
            "regular.txt": "regular",
            "cache.pyc": "cached",
            "__pycache__/module.pyc": "cached module",
        },
    )
    linked_target = tmp_path / "linked-target"
    linked_target.mkdir()
    (linked_target / "inside.txt").write_text("linked content")
    linked_dir = source / "linked-dir"
    try:
        linked_dir.symlink_to(linked_target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"directory symlinks are unavailable: {error}")
    source_before = {
        name: (source / name).read_bytes()
        for name in ("SKILL.md", "regular.txt", "cache.pyc", "__pycache__/module.pyc")
    }
    link_before = os.readlink(linked_dir)
    skill_dir = tmp_path / "target/.codex/skills/demo"

    assert preview(source) == 0
    output = capsys.readouterr().out
    assert f"Create skill directory symlink: {skill_dir} -> {source}" in output
    assert "The symlink exposes the full source tree, including caches and linked directories." in output
    assert "Files recorded in the manifest (filtered):" in output
    assert "SKILL.md" in output and "regular.txt" in output
    assert "cache.pyc" not in output and "linked-dir/inside.txt" not in output
    assert source_before == {
        name: (source / name).read_bytes()
        for name in source_before
    }
    assert os.readlink(linked_dir) == link_before
    assert not (tmp_path / "target").exists()


@pytest.mark.parametrize(
    ("payload", "mappings"),
    [
        ({"scripts/main.py": "main"}, [("scripts", False)]),
        ({"scripts": "file"}, [("scripts/main.py", False)]),
        ({}, [("scripts", False), ("scripts/main.py", False)]),
    ],
)
def test_preview_rejects_companion_path_prefix_collisions(
    tmp_path, preview, capsys, payload, mappings
):
    source = make_preview_source(
        tmp_path / "src",
        config=external_copy_config(mappings),
        files=payload,
    )

    assert preview(source, "--copy") == 1
    output = capsys.readouterr()
    assert "overlap installed skill file" in output.err
    assert not output.out
    assert not (tmp_path / "target").exists()


def test_preview_accepts_sibling_and_replacement_companion_paths(
    tmp_path, preview, capsys
):
    source = make_preview_source(
        tmp_path / "src",
        config=external_copy_config(
            [("scripts/tool", True), ("scripts/sibling", False)]
        ),
        files={"scripts/tool": "replace me"},
    )

    assert preview(source, "--copy") == 0
    output = capsys.readouterr().out
    assert "demo_client/command -> scripts/tool" in output
    assert "demo_client/command -> scripts/sibling" in output
    assert not (tmp_path / "target").exists()


def test_preview_runtime_hook_plan_does_not_claim_a_write(tmp_path, preview, capsys):
    config = """installer:
  agents:
    codex:
      hooks:
        SessionStart:
          - matcher: startup
            hooks:
              - type: skill-command
                executable: bin/tool
"""
    source = make_preview_source(
        tmp_path / "src",
        config=config,
        files={"bin/tool": "#!/bin/sh\n"},
    )
    tool = source / "bin/tool"
    tool.chmod(0o755)
    target = tmp_path / "target"
    skill_dir = target / ".codex/skills/demo"
    hook_file = target / ".codex/hooks.json"
    hook_file.parent.mkdir(parents=True)
    command = _native_command_line([str(skill_dir / "bin/tool")])
    matching = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "startup",
                    "hooks": [{"type": "command", "command": command}],
                }
            ]
        }
    }
    hook_file.write_text(json.dumps(matching))
    source_before = {
        path.relative_to(source): path.read_bytes()
        for path in (source / "SKILL.md", source / CONFIG_FILE_NAME, tool)
    }

    assert preview(source, "--enable-codex-hooks") == 0
    output = capsys.readouterr().out
    assert f"Plan runtime hooks: {hook_file}" in output
    assert "Update runtime hooks" not in output
    assert hook_file.read_text() == json.dumps(matching)

    changed = {"hooks": {}}
    changed_text = json.dumps(changed)
    hook_file.write_text(changed_text)
    assert preview(source, "--enable-codex-hooks") == 0
    output = capsys.readouterr().out
    assert f"Plan runtime hooks: {hook_file}" in output
    assert "Update runtime hooks" not in output
    assert hook_file.read_text() == changed_text
    assert source_before == {
        path.relative_to(source): path.read_bytes()
        for path in (source / "SKILL.md", source / CONFIG_FILE_NAME, tool)
    }
    assert not skill_dir.exists()


def test_ui_command_keeps_preview_flag():
    args = cli.build_parser().parse_args(["install", "./demo", "--dry-run"])
    cli.ensure_arg_defaults(args)
    cli.prepare_source(args)
    assert "--dry-run" in cli.build_no_ui_command(args)
