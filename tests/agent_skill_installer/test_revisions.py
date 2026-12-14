from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import zipfile

import pytest

from agent_skill_installer import __main__ as cli
from agent_skill_installer import legacy, revisions

GITHUB = ["--github-url", "https://github.com/example/demo", "--github-ref", "topic"]
COMMIT = "a" * 40
CONFIG = """installer:
  external_wheels:
    - package: demo-client
      editable: ..
      copies:
        - wheel_path: demo_client/tool
          skill_path: bin/tool
          executable: true
"""
# A minimal in-tree PEP 517 backend. No network, compiler or build dependencies.
BACKEND = r'''
from pathlib import Path
import zipfile

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = "demo_client-1.0-py3-none-any.whl"
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as wheel:
        wheel.write("tool", "demo_client/tool")
        wheel.writestr("demo_client-1.0.dist-info/METADATA",
                       "Metadata-Version: 2.1\nName: demo-client\nVersion: 1.0\n")
        wheel.writestr("demo_client-1.0.dist-info/WHEEL",
                       "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr("demo_client-1.0.dist-info/RECORD", "")
    Path("skill/SKILL.md").write_text("build side effect")
    return name
'''
FILES = {
    "skill/SKILL.md": "instructions A",
    "skill/agent-skill-installer.yaml": CONFIG,
    "tool": "tool A",
    "pyproject.toml": '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n',
    "backend.py": BACKEND,
}
BAD_COMPANION_URL = (
    "demo-client @ https://[mistyped-host/demo-1.0-py3-none-any.whl"
)
BAD_COMPANION_CONFIG = f'''installer:
  external_wheels:
    - package: "{BAD_COMPANION_URL}"
      copies:
        - wheel_path: demo_client/tool
          skill_path: bin/tool
'''


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.delenv("PIP_FIND_LINKS", raising=False)

    def invoke(*args):
        return legacy.main([
            "--no-ui", "install", "--scope", "dir", "--agent", "codex",
            "--target-dir", str(tmp_path / "target"), "--home", str(tmp_path / "home"),
            "--skill-name", "demo", *args,
        ])
    return invoke


def installed(tmp_path):
    return tmp_path / "target/.codex/skills/demo"


def assert_revision(tmp_path, capsys, ref, commit):
    skill = installed(tmp_path)
    assert not skill.is_symlink()
    assert (skill / "SKILL.md").read_text() == "instructions A"
    assert (skill / "bin/tool").read_text() == "tool A"
    manifest = json.loads((skill / ".demo-install.json").read_text())
    assert manifest["source_commit"] == commit
    assert manifest["source_ref"] == ref
    assert manifest["external_wheels"][0]["editable"] == ".."
    assert commit in capsys.readouterr().out


def write_companion_wheel(kwargs, contents):
    wheel = kwargs["wheel_dir"] / f"{kwargs['package']}-1.0-py3-none-any.whl"
    name = kwargs["package"].split("-")[0]
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}/data", contents)
        archive.writestr(
            f"{name}-1.0.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {kwargs['package']}\nVersion: 1.0\n",
        )
        archive.writestr(
            f"{name}-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{name}-1.0.dist-info/RECORD", "")
    from agent_skill_installer import installer

    return wheel, installer.file_sha256(wheel), kwargs["package"], "1.0"


def github_archive(monkeypatch, files, *, mock_ref=True):
    downloads = []

    def download(source, directory):
        downloads.append((source.ref, directory))
        path = directory / "source.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, text in files.items():
                archive.writestr("repo-A/" + name, text)
        return path

    monkeypatch.setattr(cli, "download_github_archive", download)
    if mock_ref:
        monkeypatch.setattr(revisions, "vcs_output", lambda command: f"{COMMIT}\trefs/heads/topic")
    return downloads


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("selector", [GITHUB, ["github://example/demo?ref=topic"]])
def test_github_build_replaces_editable(tmp_path, monkeypatch, capsys, install, published, selector):
    local = tmp_path / "local"
    (local / "bin").mkdir(parents=True)
    (local / "SKILL.md").write_text("instructions B")
    (local / "bin/tool").write_text("tool B")
    if published:
        with zipfile.ZipFile(tmp_path / "demo_client-2.0-py3-none-any.whl", "w") as wheel:
            wheel.writestr("demo_client/tool", "published tool")
            wheel.writestr("demo_client-2.0.dist-info/METADATA",
                           "Metadata-Version: 2.1\nName: demo-client\nVersion: 2.0\n")
            wheel.writestr("demo_client-2.0.dist-info/WHEEL", "Wheel-Version: 1.0\n")
            wheel.writestr("demo_client-2.0.dist-info/RECORD", "")
        monkeypatch.setenv("PIP_FIND_LINKS", str(tmp_path))
    if not published:
        assert install("--skill-path", str(local), "--editable") == 0
        assert installed(tmp_path).is_symlink()
    downloads = github_archive(monkeypatch, FILES)
    assert install(*selector, "--build-from-source") == 0
    assert_revision(tmp_path, capsys, "topic", COMMIT)
    assert (local / "bin/tool").read_text() == "tool B"
    assert [ref for ref, _ in downloads] == [COMMIT]
    assert not downloads[0][1].exists()


@pytest.mark.parametrize("with_sibling", [False, True])
def test_revision_build_uses_literal_bracketed_directory(
    tmp_path, monkeypatch, install, with_sibling
):
    editable = "../native-client[cpu]"
    config = f'''installer:
  external_wheels:
    - package: demo-client
      editable: {editable}
      copies:
        - wheel_path: demo_client/tool
          skill_path: bin/tool
'''
    files = {
        "skill/SKILL.md": "instructions A",
        "skill/agent-skill-installer.yaml": config,
    }
    source_dirs = [("native-client[cpu]", "bracketed tool")]
    if with_sibling:
        source_dirs.append(("native-client", "unbracketed tool"))
    for directory, tool in source_dirs:
        files[f"{directory}/pyproject.toml"] = (
            '[build-system]\nrequires=[]\nbuild-backend="backend"\n'
            'backend-path=["."]\n'
        )
        files[f"{directory}/backend.py"] = BACKEND
        files[f"{directory}/tool"] = tool
        files[f"{directory}/skill/SKILL.md"] = "build side effect"

    downloads = github_archive(monkeypatch, files)
    from agent_skill_installer import installer

    temporary_dirs = []
    make_temporary_directory = installer.tempfile.TemporaryDirectory

    def record_temporary_directory(*args, **kwargs):
        temporary_dir = make_temporary_directory(*args, **kwargs)
        temporary_dirs.append(temporary_dir)
        return temporary_dir

    monkeypatch.setattr(
        installer.tempfile, "TemporaryDirectory", record_temporary_directory
    )
    assert install(*GITHUB, "--build-from-source") == 0
    skill = installed(tmp_path)
    assert (skill / "SKILL.md").read_text() == "instructions A"
    assert (skill / "bin/tool").read_text() == "bracketed tool"
    manifest = json.loads((skill / ".demo-install.json").read_text())
    assert manifest["external_wheels"][0]["editable"] == editable
    assert not downloads[0][1].exists()
    assert temporary_dirs and all(not Path(item.name).exists() for item in temporary_dirs)


@pytest.mark.parametrize("vcs", ["git", "sl"])
def test_local_revision_ignores_checkout(tmp_path, monkeypatch, install, capsys, vcs):
    if not shutil.which(vcs):
        pytest.skip(f"{vcs} not installed")
    repo = tmp_path / "demo"
    repo.mkdir()

    def run(*args):
        return subprocess.check_output([vcs, *args], cwd=repo, text=True).strip()

    run("init")
    if vcs == "git":
        run("config", "user.email", "example@example.com")
        run("config", "user.name", "Test")
        run("config", "commit.gpgsign", "false")
    else:
        monkeypatch.setenv("HGUSER", "Test <example@example.com>")
    for name, text in FILES.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    run("add", ".")
    run("commit", "-m", "A")
    head = ["rev-parse", "HEAD"] if vcs == "git" else ["log", "-r", ".", "-T", "{node}"]
    commit = run(*head)
    if vcs == "git":
        run("branch", "topic")
    (repo / "tool").write_text("tool B")
    if vcs == "git":
        (repo / "skill/SKILL.md").write_text("instructions B")
        run("commit", "-m", "B", "tool", "skill/SKILL.md")
        run("replace", commit, run(*head))
        replacement_refs = run("replace", "-l")
    else:
        run("commit", "-m", "B", "tool")
        replacement_refs = None
    (repo / "skill/SKILL.md").write_text("pending")
    before = run(*head), run("status")
    ref = "topic" if vcs == "git" else commit
    original = revisions.vcs_output
    snapshots = []

    def move_branch(command, **kwargs):
        result = original(command, **kwargs)
        if "rev-parse" in command:
            original(["git", "branch", "-f", "topic", "HEAD"], cwd=repo)
        if "archive" in command:
            snapshots.append(Path(next(arg.removeprefix("--output=") for arg in command
                                       if arg.endswith(".zip"))))
        return result

    monkeypatch.setattr(revisions, "vcs_output", move_branch)
    with monkeypatch.context() as environment:
        if vcs == "git":
            environment.setenv("GIT_DIR", str(tmp_path / "other/.git"))
            environment.setenv("GIT_WORK_TREE", str(tmp_path / "other"))
        assert install("--local-repo", str(repo), "--rev", ref, "--build-from-source") == 0
    assert_revision(tmp_path, capsys, ref, commit)
    assert before == (run(*head), run("status"))
    if replacement_refs is not None:
        assert run("replace", "-l") == replacement_refs
    assert (repo / "tool").read_text() == "tool B"
    assert (repo / "skill/SKILL.md").read_text() == "pending"
    assert len(snapshots) == 1 and not snapshots[0].parent.exists()


@pytest.mark.parametrize(("path", "message"), [
    ("../..", "escapes"), ("missing", "missing companion"), ("..", "pip wheel failed"),
    ('"missing\\0source"', "invalid companion build path"),
])
def test_bad_source_never_falls_back(tmp_path, monkeypatch, capsys, install, path, message):
    files = dict(FILES, **{"skill/agent-skill-installer.yaml": CONFIG.replace("editable: ..", f"editable: {path}"),
                           "backend.py": "raise RuntimeError('broken build')"})
    downloads = github_archive(monkeypatch, files)
    assert install(*GITHUB, "--build-from-source") == 1
    error = capsys.readouterr().err
    assert message in error
    if "\\0" in path:
        assert "Traceback" not in error
        assert "pip wheel failed" not in error
        assert "broken build" not in error
    assert not (tmp_path / "target").exists()
    assert not downloads[0][1].exists()


def test_github_without_consent_ignores_build_directory(tmp_path, monkeypatch, install):
    downloads = github_archive(monkeypatch, FILES)
    assert install(*GITHUB) == 1  # no published demo-client, no build
    assert downloads[0][0] == "topic"
    assert not installed(tmp_path).exists()


@pytest.mark.parametrize("package", ["./local-client", "demo-client @ file:///local-client"])
def test_package_cannot_select_local_files(tmp_path, monkeypatch, install, capsys, package):
    files = FILES.copy()
    files["skill/agent-skill-installer.yaml"] = CONFIG.replace("demo-client", package)
    github_archive(monkeypatch, files)
    assert install(*GITHUB) == 1
    assert "external wheel package" in capsys.readouterr().err
    assert not installed(tmp_path).exists()


def test_mixed_companions_use_separate_sources(tmp_path, monkeypatch, install):
    files = FILES.copy()
    files["skill/agent-skill-installer.yaml"] = CONFIG + """
    - package: other @ https://example.org/other-1.0-py3-none-any.whl
      copies:
        - wheel_path: other/file
          skill_path: other
"""
    github_archive(monkeypatch, files)
    from agent_skill_installer import installer
    build = installer.build_external_wheel

    def resolve(**kwargs):
        if kwargs["editable"] is not None:
            return build(**kwargs)
        assert kwargs["package"].startswith("other @ https://")
        assert not list(kwargs["cwd"].iterdir())
        wheel = kwargs["wheel_dir"] / "other-1.0-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("other/file", "published")
        return wheel, installer.file_sha256(wheel), "other", "1.0"

    monkeypatch.setattr(installer, "build_external_wheel", resolve)
    assert install(*GITHUB, "--build-from-source") == 0
    assert (installed(tmp_path) / "other").read_text() == "published"
    assert (installed(tmp_path) / "bin/tool").read_text() == "tool A"


def test_github_bare_wheel_url_companion_supported(tmp_path, monkeypatch, install):
    package = "https://example.org/demo_client-1.0-py3-none-any.whl"
    config = f'''installer:
  external_wheels:
    - package: {package}
      copies:
        - wheel_path: demo/data
          skill_path: bin/tool
'''
    files = FILES.copy()
    files["skill/agent-skill-installer.yaml"] = config
    github_archive(monkeypatch, files)
    from agent_skill_installer import installer

    requests = []

    def resolve(**kwargs):
        requests.append(kwargs["package"])
        return write_companion_wheel(
            {**kwargs, "package": "demo-client"}, "downloaded companion"
        )

    monkeypatch.setattr(installer, "build_external_wheel", resolve)
    assert install(*GITHUB) == 0
    assert requests == [package]
    assert (installed(tmp_path) / "bin/tool").read_text() == "downloaded companion"


@pytest.mark.parametrize("terminal", [False, True])
def test_empty_github_ref_fails_before_resolution(
    tmp_path, monkeypatch, capsys, terminal
):
    monkeypatch.setattr(cli, "running_on_tty", lambda: terminal)
    if terminal:
        monkeypatch.setattr(cli, "needs_ui", lambda args: True)
        monkeypatch.setattr(cli, "complete_with_ui", lambda args: args)

    def unexpected_resolution(*args, **kwargs):
        pytest.fail("an empty GitHub ref reached source resolution")

    monkeypatch.setattr(cli, "validate_github_skill_source", unexpected_resolution)
    arguments = [
        "install", "--github-url", "https://github.com/example/demo",
        "--github-ref", "", "--build-from-source", "--agent", "codex",
        "--scope", "dir", "--target-dir", str(tmp_path / "target"),
        "--home", str(tmp_path / "home"), "--skill-name", "demo",
    ]
    if not terminal:
        arguments.insert(0, "--no-ui")

    assert legacy.main(arguments) == 2
    assert "--github-ref must not be empty" in capsys.readouterr().err
    assert not (tmp_path / "target").exists()


def test_omitted_github_ref_uses_url_ref_or_main():
    url = "https://github.com/example/demo"
    tree_url = f"{url}/tree/release/skill"
    assert cli.parse_github_url(url).ref == "main"
    assert cli.parse_github_url(f"{url}?ref=release").ref == "release"
    assert (
        cli.parse_github_url(f"{url}?ref=release&ref=hotfix", ref="topic").ref
        == "topic"
    )
    assert cli.parse_github_url(tree_url).ref == "release"
    assert cli.parse_github_url(tree_url, ref="topic").ref == "topic"


@pytest.mark.parametrize(
    ("query", "message"),
    [("ref=", "must not be empty"),
     ("ref=release&ref=hotfix", "conflicting ref query values"),
     ("ref=release&ref=release%C2%A0", "conflicting ref query values")],
)
def test_source_build_rejects_invalid_root_ref_query(
    tmp_path, monkeypatch, capsys, install, query, message
):
    def unexpected_resolution(*args, **kwargs):
        pytest.fail("invalid root ref query reached GitHub resolution")

    monkeypatch.setattr(cli, "github_commit", unexpected_resolution)
    monkeypatch.setattr(cli, "download_github_archive", unexpected_resolution)
    from agent_skill_installer import installer

    monkeypatch.setattr(installer, "build_external_wheel", unexpected_resolution)
    url = f"https://github.com/example/demo?{query}"
    assert install("--github-url", url, "--build-from-source") == 1
    assert message in capsys.readouterr().err
    assert not (tmp_path / "target").exists()


def test_revision_build_rejects_companion_created_by_prior_build(
    tmp_path, monkeypatch, capsys, install
):
    config = """installer:
  external_wheels:
    - package: first-client
      editable: ..
      copies:
        - wheel_path: first/data
          skill_path: bin/first
    - package: second-client
      editable: ../generated
      copies:
        - wheel_path: second/data
          skill_path: bin/second
"""
    files = FILES.copy()
    files["skill/agent-skill-installer.yaml"] = config
    downloads = github_archive(monkeypatch, files)
    from agent_skill_installer import installer

    builds = []

    def build(**kwargs):
        builds.append(kwargs["package"])
        if kwargs["package"] == "first-client":
            Path(kwargs["cwd"]).joinpath("generated").mkdir()
        return write_companion_wheel(kwargs, "built")

    monkeypatch.setattr(installer, "build_external_wheel", build)
    assert install(*GITHUB, "--build-from-source") == 1
    assert "missing companion build directory: ../generated" in capsys.readouterr().err
    assert builds == []
    assert not (tmp_path / "target").exists()
    assert not downloads[0][1].exists()


def test_revision_companions_build_from_independent_snapshots(
    tmp_path, monkeypatch, install
):
    config = """installer:
  external_wheels:
    - package: first-client
      editable: ..
      copies:
        - wheel_path: first/data
          skill_path: bin/first
    - package: second-client
      editable: ..
      copies:
        - wheel_path: second/data
          skill_path: bin/second
"""
    files = FILES.copy()
    files["skill/agent-skill-installer.yaml"] = config
    downloads = github_archive(monkeypatch, files)
    from agent_skill_installer import installer

    build_roots = []

    def build(**kwargs):
        source = Path(kwargs["cwd"])
        build_roots.append(source)
        if kwargs["package"] == "first-client":
            (source / "tool").write_text("generated by first build")
        contents = (
            "first build"
            if kwargs["package"] == "first-client"
            else (source / "tool").read_text()
        )
        return write_companion_wheel(kwargs, contents)

    monkeypatch.setattr(installer, "build_external_wheel", build)
    assert install(*GITHUB, "--build-from-source") == 0
    assert len(build_roots) == 2
    assert build_roots[0] != build_roots[1]
    assert (installed(tmp_path) / "bin/second").read_text() == "tool A"
    assert not downloads[0][1].exists()


@pytest.mark.parametrize("existing_install", [False, True])
def test_keyboard_interrupt_cleans_source_build_staging(
    tmp_path, monkeypatch, capsys, install, existing_install
):
    local = tmp_path / "local"
    local.mkdir()
    (local / "SKILL.md").write_text("editable source")
    (local / "tool").write_text("editable tool")
    if existing_install:
        assert install("--skill-path", str(local), "--editable") == 0

    downloads = github_archive(monkeypatch, FILES)
    from agent_skill_installer import installer

    def interrupt(**kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(installer, "build_external_wheel", interrupt)
    assert install(*GITHUB, "--build-from-source") == 130
    assert "Cancelled." in capsys.readouterr().err
    skills_parent = tmp_path / "target/.codex/skills"
    assert not list(skills_parent.glob(".demo.install-*"))
    if existing_install:
        assert installed(tmp_path).is_symlink()
        assert (installed(tmp_path) / "SKILL.md").read_text() == "editable source"
        assert (installed(tmp_path) / "tool").read_text() == "editable tool"
    else:
        assert not (tmp_path / "target").exists()
    assert not downloads[0][1].exists()


def test_revision_errors_precede_target_changes(tmp_path, monkeypatch, install):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True)
    assert install("--local-repo", str(repo), "--rev", "missing") == 1
    assert install("--local-repo", str(repo), "--rev", "HEAD", "--editable") == 2
    assert install("--skill-path", str(repo), "--build-from-source") == 2
    assert install(*GITHUB, "--editable") == 2
    monkeypatch.setattr(revisions, "vcs_output", lambda command:
                        f"{COMMIT}\trefs/heads/topic\n{COMMIT}\trefs/tags/topic")
    assert install(*GITHUB, "--build-from-source") == 1
    assert not (tmp_path / "target").exists()


@pytest.mark.parametrize("source", ["github", "local-rev"])
def test_malformed_companion_url_fails_cleanly(
    tmp_path, monkeypatch, capsys, install, source
):
    files = FILES.copy()
    files["skill/agent-skill-installer.yaml"] = BAD_COMPANION_CONFIG
    revision_temp_dirs = []
    if source == "github":
        downloads = github_archive(monkeypatch, files)
        arguments = GITHUB
    else:
        if not shutil.which("git"):
            pytest.skip("git not installed")
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "example@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.name", "Test"], check=True
        )
        subprocess.run(
            ["git", "-C", str(repo), "config", "commit.gpgsign", "false"],
            check=True,
        )
        for name, text in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "A"],
            check=True,
            capture_output=True,
        )
        arguments = ("--local-repo", str(repo), "--rev", "HEAD")
        downloads = None
        original_local_revision = cli.local_revision

        def record_local_revision(path, ref, temp, *, build):
            revision_temp_dirs.append(Path(temp))
            return original_local_revision(path, ref, temp, build=build)

        monkeypatch.setattr(cli, "local_revision", record_local_revision)

    from agent_skill_installer import installer

    def unexpected_build(**kwargs):
        pytest.fail("malformed companion requirement reached pip")

    monkeypatch.setattr(installer, "build_external_wheel", unexpected_build)
    assert install(*arguments) == 1
    error = capsys.readouterr().err
    assert "external wheel package" in error
    assert BAD_COMPANION_URL in error
    assert "Traceback" not in error
    assert not (tmp_path / "target").exists()
    if downloads is not None:
        assert not downloads[0][1].exists()
    else:
        assert revision_temp_dirs and not revision_temp_dirs[0].exists()


@pytest.mark.parametrize(
    "package",
    [BAD_COMPANION_URL, "https://example.org/demo_client-1.0-py3-none-any.whl"],
)
def test_wheelhouse_companion_urls_reject_before_pip(tmp_path, monkeypatch, package):
    from agent_skill_installer import installer

    calls = []

    def unexpected_pip(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("malformed wheelhouse requirement reached pip")

    monkeypatch.setattr(installer.subprocess, "run", unexpected_pip)
    target = tmp_path / "target"
    target.mkdir()
    sentinel = target / "existing"
    sentinel.write_text("unchanged")
    with pytest.raises(installer.InstallerError, match="must not use a direct reference"):
        installer.run_pip_wheel(
            package=package,
            wheel_dir=tmp_path / "wheel-build",
            find_links=tmp_path / "wheelhouse",
        )
    assert not calls
    assert sentinel.read_text() == "unchanged"


def test_valid_named_http_wheel_requirement_remains_allowed():
    from agent_skill_installer import installer

    installer.require_distribution_requirement(
        "demo-client @ https://example.invalid/demo-1.0-py3-none-any.whl",
        None,
    )


def test_github_source_build_rejects_nul_ref_before_resolution(
    tmp_path, monkeypatch, capsys, install
):
    def unexpected_resolution(*args, **kwargs):
        pytest.fail("NUL ref reached GitHub resolution")

    monkeypatch.setattr(revisions, "vcs_output", unexpected_resolution)
    monkeypatch.setattr(cli, "download_github_archive", unexpected_resolution)
    from agent_skill_installer import installer

    monkeypatch.setattr(installer, "build_external_wheel", unexpected_resolution)
    url = "https://github.com/example/demo?ref=release%00"
    assert install("--github-url", url, "--build-from-source") == 1
    error = capsys.readouterr().err
    assert "NUL" in error
    assert "Traceback" not in error
    assert not (tmp_path / "target").exists()


@pytest.mark.parametrize("selector", [
    ["--github-url", GITHUB[1], "--github-ref", "release\u00a0"],
    ["--github-url", GITHUB[1] + "?ref=release%C2%A0"],
    ["--github-url", GITHUB[1] + "/tree/release%C2%A0"],
])
def test_github_ref_is_literal(tmp_path, monkeypatch, install, selector):
    ref = "release\u00a0"
    downloads = github_archive(monkeypatch, {"SKILL.md": "instructions"}, mock_ref=False)
    output = f"{'b' * 40}\trefs/heads/release\n{COMMIT}\trefs/heads/{ref}\n"

    def advertise(command, **kwargs):
        assert command[:2] == ["git", "ls-remote"]
        assert f"refs/heads/{ref}" in command
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(subprocess, "run", advertise)
    assert install(*selector, "--build-from-source") == 0
    assert [commit for commit, _ in downloads] == [COMMIT]
    manifest = json.loads((installed(tmp_path) / ".demo-install.json").read_text())
    assert manifest["source_ref"] == ref
    assert manifest["source_commit"] == COMMIT


def test_github_commit_preserves_nonbreaking_space_in_ref(monkeypatch):
    ref = "release\N{NO-BREAK SPACE}candidate"
    source = cli.parse_github_url(
        "https://github.com/example/demo",
        ref=ref,
    )
    monkeypatch.setattr(
        revisions,
        "vcs_output",
        lambda command: f"{COMMIT}\trefs/heads/{ref}",
    )

    assert revisions.github_commit(source) == COMMIT


def test_github_ref_never_falls_back_to_trimmed_name(monkeypatch):
    source = cli.parse_github_url(GITHUB[1], ref="release\u00a0")
    monkeypatch.setattr(revisions, "vcs_output", lambda command: f"{COMMIT}\trefs/heads/release")
    with pytest.raises(revisions.InstallerError, match="missing or ambiguous"):
        revisions.github_commit(source)


def test_github_commit_rejects_malformed_ref_advertisement(monkeypatch):
    source = cli.parse_github_url("https://github.com/example/demo", ref="topic")
    monkeypatch.setattr(revisions, "vcs_output", lambda command: "malformed")

    with pytest.raises(revisions.InstallerError, match="malformed GitHub ref advertisement"):
        revisions.github_commit(source)


@pytest.mark.parametrize(
    "package",
    [
        "https://example.invalid/demo-1.0.tar.gz",
        "demo-client @ https://example.invalid/demo-1.0.tar.gz",
    ],
)
def test_source_archive_urls_remain_rejected_without_consent(package):
    from agent_skill_installer import installer

    with pytest.raises(installer.InstallerError, match="must not use a direct reference"):
        installer.require_distribution_requirement(package, None)
