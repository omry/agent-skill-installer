from __future__ import annotations

import json
import os
import zipfile

import pytest

from agent_skill_installer import __main__ as cli
from agent_skill_installer.config import CONFIG_FILE_NAME
from agent_skill_installer.installer import _native_command_line

SKILL = "---\nname: demo\ndescription: Test skill\n---\n"
INSTRUCTIONS = """installer:
  agents:
    codex:
      instructions:
        title: Demo
        body: Use demo.
"""
CONFIG = INSTRUCTIONS + """      hooks:
        SessionStart:
          - hooks:
              - type: skill-command
                executable: bin/tool
  payload:
    exclude: [private.txt]
  external_wheels:
    - package: demo-client==1.0
      editable: ../client
      copies:
        - wheel_path: demo_client/tool
          skill_path: bin/tool
          executable: true
"""


def make_source(root, config=None, *, files=None, wheel=False):
    payload = {"SKILL.md": SKILL, **(files or {})}
    if config is not None:
        payload[CONFIG_FILE_NAME] = config
    if wheel:
        path = root / "demo_pkg-1.0-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in payload.items():
                archive.writestr(f"demo_pkg/skill/{name}", content)
            archive.writestr("demo_pkg/unrelated.py", "")
            archive.writestr("demo_pkg-1.0.dist-info/METADATA", "Name: demo-pkg\nVersion: 1.0")
        return path
    source = root / "demo"
    for name, content in payload.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return source


def snapshot(root):
    """Include directories, permissions and symlink targets without following links."""
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            result[path] = os.readlink(path)
        else:
            result[path] = (path.stat().st_mode, path.read_bytes() if path.is_file() else None)
    return result


@pytest.fixture
def preview(tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("dry run started staging, downloading, or building")

    def invoke(source, *args, agent="codex", error=None):
        command = ["--no-ui", "install", str(source), "--dry-run", "--agent", agent]
        if "--scope" not in args:
            command.extend(["--scope", "dir", "--target-dir", str(tmp_path / "target")])
        before = snapshot(tmp_path)
        with monkeypatch.context() as patch:
            for name in ("stage_install_target", "download_github_archive",
                         "build_pypi_wheel", "local_revision"):
                patch.setattr(cli, name, unexpected)
            patch.setattr("agent_skill_installer.installer.build_external_wheel", unexpected)
            status = cli.main([*command, *args])
        out, err = capsys.readouterr()
        assert snapshot(tmp_path) == before
        if error is None:
            assert status == 0, err
            return out
        assert status == 1 and not out
        assert error in err and "Traceback" not in err
        return err

    return invoke


@pytest.mark.parametrize("wheel", [False, True])
def test_preview_copy_and_companions(tmp_path, preview, wheel):
    files = {"readme.txt": "ok", "private.txt": "secret", "ignored.pyc": "ignored"}
    source = make_source(tmp_path, CONFIG, files=files, wheel=wheel)
    flags = [] if wheel else ["--copy"]
    out = preview(source, "--enable-codex-hooks", *flags)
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
        assert f"Would resolve demo-client==1.0 from wheelhouse {tmp_path} (unverified)" in out
    else:
        assert f"Would build demo-client==1.0 from {tmp_path / 'client'}" in out


def test_preview_editable_and_renamed_skills(tmp_path, preview):
    root = tmp_path / "collection"
    source = make_source(root, CONFIG, files={"private.txt": "", "bin/tool": ""})
    (root / "other").mkdir()
    (root / "other/SKILL.md").write_text(SKILL.replace("demo", "other"))
    tool = source / "bin/tool"
    tool.chmod(0o755)
    out = preview(root, "--rename", "demo:new", agent="codex,gemini")
    assert "Discovered skills: demo, other" in out
    assert "Skill: demo -> new" in out and "Skill: other" not in out
    assert "directory symlink" in out and "private.txt" in out
    assert "Companion skipped" in out and "Skip new runtime hooks" in out
    for agent in ("codex", "gemini"):
        assert str(tmp_path / f"target/.{agent}/skills/.new-install.json") in out
    if os.name != "nt":
        tool.chmod(0o644)
        preview(root, "--skill", "demo", error="must already be executable")


@pytest.mark.parametrize(("config", "error"), [
    (None, "SKILL.md"),
    ("installer: [", "syntax error"),
    ("installer: {version: 9}", "unsupported installer.version"),
    ("installer: {payload: {exclude: [SKILL.md]}}", "did not include SKILL.md"),
    (CONFIG.replace("skill_path: bin/tool", "skill_path: SKILL.md"), "overwrite"),
    (CONFIG.replace("executable: bin/tool", "executable: absent"), "missing from planned"),
])
def test_invalid_source_stops_preview(tmp_path, preview, config, error):
    source = tmp_path if config is None else make_source(tmp_path, config)
    preview(source, "--copy", error=error)


@pytest.mark.parametrize("args", [
    ["pypi://demo"], ["github://example/demo"], ["./demo", "--rev", "main"],
    ["./demo", "--build-from-source"],
])
def test_preview_rejects_remote_and_build_before_ui(args, monkeypatch, capsys):
    monkeypatch.setattr(cli, "running_on_tty", lambda: True)
    monkeypatch.setattr(cli, "complete_with_ui", lambda _: pytest.fail("entered UI"))
    assert cli.main(["install", "--dry-run", *args]) == 2
    assert "--dry-run supports local" in capsys.readouterr().err


def test_force_preview_preserves_existing_files(tmp_path, preview):
    source = make_source(tmp_path)
    existing = tmp_path / "target/.codex/skills/demo"
    existing.mkdir(parents=True)
    (existing / "user-file").write_text("mine")
    preview(source, error="unowned")
    assert f"Replace skill directory symlink: {existing} -> {source}" in preview(source, "--force")


def test_preview_replacement_preserves_original(tmp_path, preview, capsys):
    source = make_source(tmp_path, INSTRUCTIONS)
    home = tmp_path / "home"
    flags = ["--copy", "--scope", "global", "--codex-home", str(home)]
    assert cli.main(["--no-ui", "install", str(source), "--agent", "codex", *flags]) == 0
    capsys.readouterr()
    out = preview(source, *flags, "--replace-skill", "demo", "--rename", "demo:new")
    assert f"Remove managed skill: {home / 'skills/demo'}" in out
    assert f"Remove old discoverability block: {home / 'AGENTS.md'}" in out
    (source / CONFIG_FILE_NAME).unlink()
    assert f"Remove discoverability block: {home / 'AGENTS.md'}" in preview(source, *flags)


@pytest.mark.parametrize(("content", "error"), [
    (None, "failed to read discoverability file"),
    (b"\xff", "failed to read discoverability file"),
    (b"<!-- DEMO-DISCOVERABILITY-START -->\n", "without matching"),
    (b"<!-- DEMO-DISCOVERABILITY-START -->\nOld\n<!-- DEMO-DISCOVERABILITY-END -->\n", None),
])
def test_existing_discoverability(tmp_path, preview, content, error):
    source = make_source(tmp_path, INSTRUCTIONS)
    hook = tmp_path / "target/AGENTS.md"
    hook.parent.mkdir()
    if content is None:
        hook.mkdir()
        (hook / "user-file").write_text("preserve")
    else:
        hook.write_bytes(content)
    output = preview(source, "--copy", error=error)
    if error is None:
        assert f"Update discoverability: {hook}" in output
    elif error.startswith("failed to read"):
        assert str(hook) in output


def test_duplicate_skill_directory(tmp_path, preview):
    source = make_source(tmp_path)
    codex, gemini = tmp_path / "codex", tmp_path / "gemini"
    flags = ["--scope", "global", "--codex-home", str(codex), "--gemini-home"]
    err = preview(source, *flags, str(codex), agent="codex,gemini", error="duplicate install target")
    assert str(codex / "skills/demo") in err
    out = preview(source, *flags, str(gemini), agent="codex,gemini")
    for home in (codex, gemini):
        assert str(home / "skills/demo") in out


def test_wheel_paths(tmp_path, preview):
    wheel = make_source(tmp_path, files={"assets": "", "assets/icon.txt": ""}, wheel=True)
    preview(wheel, error="planned skill paths conflict: assets and assets/icon.txt")
    wheel = make_source(tmp_path, files={"assets/icon.txt": "", "scripts/main.py": ""}, wheel=True)
    out = preview(wheel)
    assert "assets/icon.txt" in out and "scripts/main.py" in out


def test_manifest_parent_only_conflicts_for_copy(tmp_path, preview):
    source = make_source(tmp_path, files={".demo-install.json/tool": "payload"})
    preview(source, "--copy",
            error="planned skill paths conflict: .demo-install.json and .demo-install.json/tool")
    assert ".demo-install.json/tool" in preview(source)


@pytest.mark.parametrize("url", [
    "file:///tmp/demo.whl", "https://user:synthetic-password@example.invalid/demo.whl",
])
def test_companion_direct_reference(tmp_path, preview, url):
    config = f'installer:\n  external_wheels:\n    - package: "demo-client @ {url}"\n'
    source = make_source(tmp_path, config)
    copied = preview(source, "--copy")
    editable = preview(source)
    wheel = make_source(tmp_path, config, wheel=True)
    err = preview(wheel, error="must not use a direct reference")
    assert str(tmp_path) in err
    assert "Would resolve demo-client (direct reference) (unverified)" in copied
    assert "Companion skipped for editable install: demo-client (direct reference)" in editable
    assert "demo-client (direct reference)" in err
    for output in (copied, editable, err):
        assert "synthetic-password" not in output and "user:" not in output


def test_invalid_utf8_wheel_config(tmp_path, preview):
    wheel = make_source(tmp_path, b"installer: \xff", wheel=True)
    err = preview(wheel, error="archive entry is not valid UTF-8")
    assert f"demo_pkg/skill/{CONFIG_FILE_NAME}" in err


def test_editable_preview_describes_full_source_symlink(tmp_path, preview):
    files = {"regular.txt": "", "cache.pyc": "", "__pycache__/module.pyc": ""}
    source = make_source(tmp_path, files=files)
    linked = tmp_path / "linked-target"
    linked.mkdir()
    (linked / "inside.txt").touch()
    try:
        (source / "linked-dir").symlink_to(linked, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"directory symlinks are unavailable: {error}")
    out = preview(source)
    assert f"Create skill directory symlink: {tmp_path / 'target/.codex/skills/demo'} -> {source}" in out
    assert "The symlink exposes the full source tree, including caches and linked directories." in out
    assert "Files recorded in the manifest (filtered):" in out
    assert "SKILL.md" in out and "regular.txt" in out
    assert "cache.pyc" not in out and "linked-dir/inside.txt" not in out


@pytest.mark.parametrize(("files", "destinations", "error"), [
    ({}, [".demo-install.json/tool"], "overlap installed skill file"),
    ({}, ["."], "unsafe external wheel skill path"),
    ({"scripts/main.py": ""}, ["scripts"], "overlap installed skill file"),
    ({"scripts": ""}, ["scripts/main.py"], "overlap installed skill file"),
    ({}, ["scripts", "scripts/main.py"], "overlap installed skill file"),
    ({"scripts/tool": ""}, ["scripts/tool", "scripts/sibling"], None),
])
def test_companion_copy_paths(tmp_path, preview, files, destinations, error):
    copies = [
        {"wheel_path": "demo_client/command", "skill_path": path, "replace": path in files}
        for path in destinations
    ]
    companion = {"package": "demo-client", "copies": copies}
    config = json.dumps({"installer": {"external_wheels": [companion]}})
    source = make_source(tmp_path, config, files=files)
    output = preview(source, "--copy", error=error)
    if error:
        assert destinations[0] in output
    else:
        for path in destinations:
            assert f"demo_client/command -> {path}" in output


def test_preview_runtime_hook_plan_does_not_claim_a_write(tmp_path, preview):
    source = make_source(tmp_path, CONFIG, files={"bin/tool": "#!/bin/sh\n"})
    (source / "bin/tool").chmod(0o755)
    home = tmp_path / "target/.codex"
    home.mkdir(parents=True)
    hook_file = home / "hooks.json"
    command = _native_command_line([str(home / "skills/demo/bin/tool")])
    matching = {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}
    for hooks in (matching, {}):
        hook_file.write_text(json.dumps({"hooks": hooks}))
        out = preview(source, "--enable-codex-hooks")
        assert f"Plan runtime hooks: {hook_file}" in out
        assert "Update runtime hooks" not in out


def test_ui_command_keeps_preview_flag():
    args = cli.build_parser().parse_args(["install", "./demo", "--dry-run"])
    cli.ensure_arg_defaults(args)
    cli.prepare_source(args)
    assert "--dry-run" in cli.build_no_ui_command(args)
