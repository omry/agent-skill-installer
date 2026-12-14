import json

import pytest

from agent_skill_installer import __main__ as cli
from agent_skill_installer import installer


@pytest.fixture
def inventory(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "running_on_tty", lambda: True)
    source = tmp_path / "demo"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: demo\ndescription: Test skill\n---\n")
    home = ["--home", str(tmp_path / "home")]

    def install(agent, scope, *args):
        assert cli.main(["--no-ui", "install", str(source), "--agent", agent,
                         "--scope", scope, *home, *args]) == 0
        capsys.readouterr()

    def listing(*args, verbose=False):
        flags = ["--verbose"] if verbose else []
        result = cli.main([*flags, "list", *home, *args])
        out, err = capsys.readouterr()
        assert result == 0 and not err
        return json.loads(out) if "--json" in args else out

    return install, listing


def test_list_managed_only(tmp_path, inventory):
    install, listing = inventory
    (tmp_path / ".git").mkdir()
    unmanaged = tmp_path / ".codex/skills/manual"
    unmanaged.mkdir(parents=True)
    (unmanaged / "SKILL.md").write_text("Manual skill")
    (unmanaged / ".other-install.json").write_bytes(b"\xff")
    before = set(tmp_path.rglob("*"))
    assert "No matching" in listing()
    assert listing("--json") == []
    assert set(tmp_path.rglob("*")) == before

    install("codex,claude", "global", "--editable")
    assert [line.split() for line in listing().splitlines()] == [
        ["SKILL", "AGENT", "SCOPE", "MODE", "VERSION"],
        ["demo", "claude", "global", "editable", "local"],
        ["demo", "codex", "global", "editable", "local"],
    ]
    assert listing("dem", "--json") == []
    path = tmp_path / "home/.codex/skills/demo"
    record, = listing("demo", "--agent", "codex", "--json")
    assert record["path"] == str(path)
    assert record["source_path"] == str(tmp_path / "demo")
    assert record["source_ref"] is None
    details = listing("demo", "--agent", "codex", verbose=True)
    assert f"Path: {path}" in details and f"Source path: {tmp_path / 'demo'}" in details


def test_list_ignores_staged_and_misplaced_manifests(tmp_path, inventory):
    install, listing = inventory
    install("codex", "global", "--editable")
    skills_dir = tmp_path / "home/.codex/skills"
    skill_dir = skills_dir / "demo"
    sidecar = skills_dir / ".demo-install.json"
    staged = skills_dir / ".demo.install-test"
    staged.mkdir()
    (staged / sidecar.name).write_text(sidecar.read_text())

    skill_dir.unlink()
    sidecar.unlink()
    assert listing("--json") == []

    install("codex", "global", "--editable")
    unrelated = skills_dir / "unrelated"
    unrelated.mkdir()
    (unrelated / sidecar.name).write_text(sidecar.read_text())
    records = listing("--json")
    assert len(records) == 1
    assert records[0]["mode"] == "editable"


def test_list_accepts_copied_and_legacy_scripts_manifests(tmp_path, inventory):
    install, listing = inventory
    install("codex", "global", "--copy")
    skill_dir = tmp_path / "home/.codex/skills/demo"
    current = skill_dir / ".demo-install.json"
    data = json.loads(current.read_text())
    data["package"] = "underlying-distribution"
    current.write_text(json.dumps(data))
    records = listing("--json")
    assert len(records) == 1 and records[0]["mode"] == "copy"

    legacy = skill_dir / "scripts/.demo-install.json"
    legacy.parent.mkdir()
    legacy_data = json.loads(current.read_text())
    legacy_data["package_version"] = "legacy-version"
    legacy.write_text(json.dumps(legacy_data))
    records = listing("--json")
    assert len(records) == 1 and records[0]["version"] == "local"

    current.unlink()
    records = listing("--json")
    assert len(records) == 1 and records[0]["version"] == "legacy-version"


def test_list_skips_disappearing_manifest(tmp_path, inventory, monkeypatch):
    install, listing = inventory
    install("codex,claude", "global", "--editable")
    codex_manifest = tmp_path / "home/.codex/skills/.demo-install.json"
    read_manifest_file = installer.read_manifest_file

    def read(path):
        if path == codex_manifest:
            raise FileNotFoundError(path)
        return read_manifest_file(path)

    monkeypatch.setattr(installer, "read_manifest_file", read)
    records = listing("--json")
    assert [record["agent"] for record in records] == ["claude"]


def test_list_reports_persistent_manifest_read_error(tmp_path, inventory, monkeypatch, capsys):
    install, _ = inventory
    install("codex", "global", "--copy")
    manifest = tmp_path / "home/.codex/skills/demo/.demo-install.json"

    def unreadable(path):
        if path == manifest:
            raise PermissionError(13, "Permission denied", str(path))
        raise AssertionError(f"unexpected manifest read: {path}")

    monkeypatch.setattr(installer, "read_manifest_file", unreadable)
    result = cli.main(["list", "--json", "--home", str(tmp_path / "home")])
    out, err = capsys.readouterr()
    assert result == 1
    assert out == ""
    assert "could not read install manifest" in err
    assert str(manifest) in err


def test_list_escapes_control_characters_in_human_output(tmp_path, inventory):
    install, listing = inventory
    install("codex", "global", "--editable")
    manifest = tmp_path / "home/.codex/skills/.demo-install.json"
    data = json.loads(manifest.read_text())
    data["source_path"] = "source\ncontinued"
    data["package_version"] = "1.0\ncontinued\t\x1b"
    manifest.write_text(json.dumps(data))

    record, = listing("--json")
    assert record["source_path"] == "source\ncontinued"
    assert record["version"] == "1.0\ncontinued\t\x1b"
    verbose = listing(verbose=True)
    assert "Source path: source\\ncontinued" in verbose
    assert "Version: 1.0\\ncontinued\\t\\x1b" in verbose
    compact = listing()
    assert len(compact.splitlines()) == 2
    assert "1.0\\ncontinued\\t\\x1b" in compact.splitlines()[1]


@pytest.mark.parametrize("marker", [".git", ".sl"])
def test_list_scopes_and_roots(tmp_path, monkeypatch, inventory, marker):
    install, listing = inventory
    (tmp_path / marker).mkdir()
    install("codex", "global", "--copy")
    install("gemini", "dir", "--copy")
    nested = tmp_path / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    install("codex", "dir", "--copy", "--repo")
    install("antigravity", "dir", "--copy", "--rename", "demo:renamed")

    def agents(*args):
        return [r["agent"] for r in listing(*args, "--json")]

    assert agents() == ["codex", "codex", "gemini", "antigravity"]
    assert agents("--scope", "global") == ["codex"]
    assert agents("--scope", "dir", "--agent", "codex,gemini") == ["codex", "gemini"]
    assert agents("--repo") == ["codex", "gemini"]
    assert agents("--target-dir", ".") == ["antigravity"]
    assert agents("renamed") == ["antigravity"]
    monkeypatch.chdir(tmp_path)
    assert agents("--agent", "all") == ["codex", "codex", "gemini"]
    assert agents("--repo", "--target-dir", "nested") == ["codex", "gemini"]


def test_list_invalid_targets(monkeypatch, capsys):
    monkeypatch.setattr("agent_skill_installer.installer.find_repo_root", lambda _: None)
    assert cli.main(["list", "--scope", "global", "--target-dir", "."]) == 2
    assert "--scope global" in capsys.readouterr().err
    assert cli.main(["list", "--repo"]) == 1
    assert "--repo requires" in capsys.readouterr().err
