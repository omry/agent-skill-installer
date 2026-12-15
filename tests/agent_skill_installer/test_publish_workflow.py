from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import textwrap
import time
from urllib.error import HTTPError, URLError
import urllib.request

import pytest

from tools import pypi_release


WORKFLOW = Path(__file__).parents[2] / ".github/workflows/publish.yml"


@pytest.fixture
def verify_pypi(tmp_path, monkeypatch):
    """Run the release job's actual verification code with a simulated clock."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VERSION", "0.7.0")
    monkeypatch.setenv("COMMIT", "a" * 40)
    monkeypatch.setattr(pypi_release, "filenames", lambda *_: {"pkg.whl", "pkg.tar.gz"})
    Path("dist").mkdir()
    for name in ("pkg.whl", "pkg.tar.gz"):
        Path("dist", name).write_bytes(name.encode())

    def run(responses):
        elapsed = 0

        def sleep(seconds):
            nonlocal elapsed
            assert seconds > 0
            elapsed += seconds
            assert elapsed <= 600

        def fetch(url, timeout):
            assert url == "https://pypi.org/pypi/agent-skill-installer/0.7.0/json"
            assert 0 < timeout <= min(30, 600 - elapsed)
            response = next(responses)
            if isinstance(response, int):
                raise HTTPError(url, response, "test", {}, None)
            if isinstance(response, Exception):
                raise response
            if isinstance(response, bytes):
                body = response
            else:
                files = [
                    {"filename": name, "digests": {"sha256": sha256(data).hexdigest()}}
                    for name, data in response.items()
                ]
                body = json.dumps({"urls": files}).encode()
            return BytesIO(body)

        with monkeypatch.context() as patch:
            patch.setattr(urllib.request, "urlopen", fetch)
            patch.setattr(time, "monotonic", lambda: elapsed)
            patch.setattr(time, "sleep", sleep)
            pypi_release.check("agent-skill-installer", "0.7.0")
        return elapsed

    return run


def test_pypi_propagation_after_upload(verify_pypi):
    wheel = {"pkg.whl": b"pkg.whl"}
    complete = {**wheel, "pkg.tar.gz": b"pkg.tar.gz"}
    responses = [404] * 13 + [
        408, 429, 503, TimeoutError(), URLError("reset"), {}, wheel, complete
    ]
    assert verify_pypi(iter(responses)) > 60
    assert verify_pypi(iter([complete])) == 0


@pytest.mark.parametrize(
    "response",
    [
        b'{"urls":[',
        b"{}",
        b'{"urls":[{"filename":"pkg.whl","digests":{}}]}',
    ],
)
def test_pypi_retries_incomplete_metadata(verify_pypi, response):
    complete = {"pkg.whl": b"pkg.whl", "pkg.tar.gz": b"pkg.tar.gz"}
    assert verify_pypi(iter([response, complete])) == 10


@pytest.mark.parametrize("response", [{"pkg.whl": b"changed"}, {"extra.whl": b"extra"}])
def test_pypi_mismatch_fails_immediately(verify_pypi, response):
    with pytest.raises(SystemExit, match="do not match"):
        verify_pypi(iter([response]))


@pytest.mark.parametrize(
    "response",
    [
        b'{"urls":[{"filename":"extra.whl"},{"filename":"pkg.whl","digests":{}}]}',
        b'{"urls":[{"filename":"pkg.whl","digests":{"sha256":"wrong"}},{"filename":"pkg.tar.gz","digests":{}}]}',
    ],
)
def test_pypi_incomplete_metadata_does_not_hide_mismatch(verify_pypi, response):
    with pytest.raises(SystemExit, match="do not match"):
        verify_pypi(iter([response]))


def test_pypi_permanent_http_error_fails_immediately(verify_pypi):
    with pytest.raises(HTTPError, match="403"):
        verify_pypi(iter([403]))


@pytest.mark.parametrize(
    "response, reason",
    [
        (404, "HTTP 404"),
        ({"pkg.whl": b"pkg.whl"}, "pkg.tar.gz"),
        (b'{"urls":[', "incomplete JSON"),
        (b"{}", "incomplete metadata"),
        (b'{"urls":[{"filename":"pkg.whl","digests":{}}]}', "incomplete metadata"),
    ],
)
def test_pypi_visibility_timeout_names_recovery_commit(verify_pypi, response, reason):
    with pytest.raises(SystemExit) as error:
        verify_pypi(iter([response] * 100))
    message = str(error.value)
    assert reason in message
    assert f"python tools/release.py version=0.7.0 commit={'a' * 40} publish=true" in message


def test_pypi_verification_precedes_tagging():
    workflow = WORKFLOW.read_text()
    upload = workflow.index("uses: pypa/gh-action-pypi-publish")
    verify = workflow.index("- name: Verify PyPI artifact provenance")
    tag = workflow.index("- name: Create immutable release tag")
    core = workflow.index("python tools/pypi_release.py verify asi-tool")
    legacy = workflow.index("python tools/pypi_release.py stage agent-skill-installer")
    upload_legacy = workflow.rindex("uses: pypa/gh-action-pypi-publish")
    assert upload < core < legacy < upload_legacy < verify < tag
    assert "python tools/pypi_release.py verify\n" in workflow[verify:tag]
    assert "Wait for PyPI visibility" not in workflow[upload:verify]


def test_conflicting_tag_is_checked_before_pypi_upload() -> None:
    workflow = WORKFLOW.read_text()

    tag_preflight = workflow.index('remote_tag="$(git ls-remote')
    upload = workflow.index("uses: pypa/gh-action-pypi-publish")

    assert tag_preflight < upload
    assert 'if [[ "$existing_commit" != "$COMMIT" ]]' in workflow


def test_nonempty_release_notes_are_checked_before_pypi_upload() -> None:
    workflow = WORKFLOW.read_text()

    upload = workflow.index("uses: pypa/gh-action-pypi-publish")
    validation = workflow[:upload]

    assert "match is None or not match.group(1).strip()" in validation


@pytest.mark.parametrize(
    "version, title",
    [("0.8.0", "Agent Stuff Installer"), ("0.7.0", "Agent Skill Installer")],
)
def test_release_title_and_notes_follow_the_version_heading(
    tmp_path, monkeypatch, version, title
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VERSION", version)
    monkeypatch.setenv("GITHUB_ENV", "github-env")
    monkeypatch.setenv("RELEASE_NOTES_FILE", "notes.md")
    Path("NEWS.md").write_text(
        "<!-- TOWNCRIER -->\n"
        "## Agent Stuff Installer 0.8.0 (2026-12-15)\n\nNotes for 0.8.0\n\n"
        "## Agent Skill Installer 0.7.0 (2026-12-13)\n\nNotes for 0.7.0\n"
    )
    Path("pyproject.toml").write_text(f'version = "{version}"\n')
    Path("src/asi_tool").mkdir(parents=True)
    Path("src/asi_tool/__init__.py").write_text(f'__version__ = "{version}"\n')
    Path("legacy").mkdir()
    Path("legacy/pyproject.toml").write_text(
        f'version = "{version}"\ndependencies = ["asi-tool=={version}"]\n'
    )
    Path("news").mkdir()

    workflow = WORKFLOW.read_text()
    for name in ("Verify prepared release metadata", "Extract Towncrier release notes"):
        step = workflow.split(f"      - name: {name}\n", 1)[1]
        code = step.split("python - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
        exec(textwrap.dedent(code), {})

    assert Path("notes.md").read_text() == f"Notes for {version}\n"
    assert Path("github-env").read_text() == f"RELEASE_TITLE={title} {version}\n"


def test_existing_release_is_published_when_repaired() -> None:
    workflow = WORKFLOW.read_text()

    edit_start = workflow.index('gh release edit "$TAG"')
    edit_end = workflow.index("else", edit_start)

    assert "--draft=false" in workflow[edit_start:edit_end]


def test_publish_approval_is_available_while_validation_runs() -> None:
    workflow = WORKFLOW.read_text()
    publish_start = workflow.index("\n  publish:\n")
    release_start = workflow.index("\n  release:\n")
    publish = workflow[publish_start:release_start]

    assert "name: Approve and publish to PyPI" in publish
    assert "needs: publication_status" in publish
    assert "needs.validate" not in publish
    assert "needs.build" not in publish
    assert "environment:\n      name: pypi" in publish
    assert "needs.publication_status.outputs.already_published != 'true'" in publish


def test_publish_waits_for_successful_build_from_the_same_run() -> None:
    workflow = WORKFLOW.read_text()
    publish_start = workflow.index("\n  publish:\n")
    release_start = workflow.index("\n  release:\n")
    publish = workflow[publish_start:release_start]

    wait = publish.index("- name: Wait for release validation")
    upload = publish.index("uses: pypa/gh-action-pypi-publish")

    assert wait < upload
    assert "github.run_id" in publish
    assert "--paginate" in publish
    assert "--slurp" in publish
    assert "-f per_page=100 | jq -r '" in publish
    assert "-f filter=all" in publish
    assert '[.[].jobs[] |' in publish
    assert 'select(.name == "Build and verify distributions")' in publish
    assert 'any(.[];' in publish
    assert "completed:success" in publish
    assert "completed:*" in publish


@pytest.mark.skipif(os.name == "nt", reason="release job uses a POSIX shell")
@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_release_wait_executes_paginated_job_filter(tmp_path, conclusion) -> None:
    if shutil.which("jq") is None:
        pytest.skip("release runner's jq is unavailable")
    workflow = WORKFLOW.read_text()
    step = workflow.split("      - name: Wait for release validation\n", 1)[1]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0])
    script = script.replace("${{ github.repository }}", "omry/asi")
    script = script.replace("${{ github.run_id }}", "123")
    fixture = tmp_path / "jobs.json"
    fixture.write_text(json.dumps([
        {"jobs": [{"name": "Unrelated job", "status": "in_progress"}]},
        {"jobs": [{"name": "Build and verify distributions",
                   "status": "completed", "conclusion": conclusion}]},
    ]))
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        "for arg do\n"
        "  if [ \"$arg\" = --jq ]; then\n"
        "    echo 'gh rejects --slurp combined with --jq' >&2\n"
        "    exit 2\n"
        "  fi\n"
        "done\n"
        "cat \"$ASI_RELEASE_JOBS_FIXTURE\"\n"
    )
    gh.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
             "ASI_RELEASE_JOBS_FIXTURE": str(fixture)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == (0 if conclusion == "success" else 1), result.stderr
    if conclusion == "failure":
        assert "release validation did not pass (completed:failure)" in result.stdout


def test_publish_wait_covers_the_workflow_job_lifetime() -> None:
    workflow = WORKFLOW.read_text()
    publish_start = workflow.index("\n  publish:\n")
    release_start = workflow.index("\n  release:\n")
    publish = workflow[publish_start:release_start]

    assert "timeout-minutes: 360" in publish
    assert "deadline=$((SECONDS + 18600))" in publish


def test_failed_validation_cancels_pending_pypi_approval() -> None:
    workflow = WORKFLOW.read_text()
    cancel_start = workflow.index("\n  cancel_failed_publication:\n")
    publish_start = workflow.index("\n  publish:\n")
    cancel = workflow[cancel_start:publish_start]

    assert "always()" in cancel
    assert "needs.publication_status.result == 'success'" in cancel
    assert "needs.publication_status.outputs.already_published != 'true'" in cancel
    assert "needs.validate.result != 'success'" in cancel
    assert "needs.tests.result != 'success'" in cancel
    assert "needs.build.result != 'success'" in cancel
    assert "actions: write" in cancel
    assert 'gh api --method POST "$run_api/cancel"' in cancel
    assert 'gh api --method POST "$run_api/force-cancel"' in cancel


def test_already_published_recovery_skips_pypi_approval() -> None:
    workflow = WORKFLOW.read_text()
    status_start = workflow.index("\n  publication_status:\n")
    validate_start = workflow.index("\n  validate:\n")
    publish_start = workflow.index("\n  publish:\n")
    release_start = workflow.index("\n  release:\n")

    publication_status = workflow[status_start:validate_start]
    publish = workflow[publish_start:release_start]

    assert "already_published" in publication_status
    assert "needs: publication_status" in publish
    assert "needs.publication_status.outputs.already_published != 'true'" in publish


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("project", pypi_release.PROJECTS)
def test_recovery_stages_only_missing_artifacts(tmp_path, monkeypatch, count, project):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", "output")
    Path("dist").mkdir()
    names = sorted(pypi_release.filenames(project, "0.8.0"))
    for name in names:
        Path("dist", name).write_bytes(name.encode())

    def published(*args):
        if count == 0:
            raise HTTPError("url", 404, "not found", {}, None)
        return [
            {"filename": name, "digests": {"sha256": sha256(name.encode()).hexdigest()}}
            for name in names[:count]
        ]

    monkeypatch.setattr(pypi_release, "published", published)
    assert pypi_release.complete(project, "0.8.0") == (count == 2)
    pypi_release.check(project, "0.8.0", stage=True)
    assert sorted(p.name for p in Path("upload", project).iterdir()) == names[count:]
    assert Path("output").read_text().strip() == ("upload=true" if count < 2 else "upload=false")
