# Maintainer Guide

This guide covers releases of Agent Stuff Installer (ASI). Publish `asi-tool`
first, then the matching `agent-skill-installer` compatibility package.

## Release Model

Releases use a maintainer-controlled local command and a protected GitHub
Actions workflow:

1. Run a local dry run for the intended version.
2. Run the same command with `publish=true` when the result is ready.
3. Approve the protected `pypi` environment near the start, after a quick PyPI
   status check; remote validation continues independently, and publication
   waits for both to succeed.
4. The workflow publishes to PyPI, creates the immutable version tag, and
   creates the GitHub Release from the matching Towncrier section in `NEWS.md`.

The local command makes repository and remote changes only when
`publish=true` is explicit. The workflow builds from the exact release
commit, rebuilds and verifies the distributions remotely, and cannot publish
until the `pypi` environment is approved.

GitHub Actions does not create or approve pull requests for releases. Release
commits and pushes use the maintainer's local Sapling or Git identity, while
PyPI uses GitHub Actions Trusted Publishing.

## Prerequisites

Start from a clean `main` checkout at `remote/main` with Sapling or
`origin/main` with Git. Install the local release tools in the project virtual
environment and authenticate GitHub CLI:

```bash
source .venv/bin/activate
python -m pip install --requirement tools/release-requirements.txt
gh auth status
```

Configure both PyPI projects for Trusted Publishing from `omry/asi`, workflow
`publish.yml`, environment `pypi`. For the first release of `asi-tool`, configure
a pending publisher. Remove the old repository binding after the rename.

The repository's `pypi` environment must require the intended reviewer and be
configured as the PyPI Trusted Publisher environment. The publish job fails
closed before downloading artifacts if that required-reviewer rule is absent.

## Dry Run

Run the release tool without `publish=true`:

```bash
python tools/release.py version=0.8.0
```

The dry run:

- verifies that the version is not already on PyPI
- copies the current checkout into a temporary release workspace
- updates both package versions, the dependency pin and the Python version constant in that workspace
- consumes `news/` fragments with Towncrier in that workspace
- runs the complete test suite
- builds both wheels and source distributions
- runs `twine check`
- smoke-installs both wheels without dependencies and verifies its metadata
- prints the exact GitHub Release notes

Successful subprocess output is hidden by default so the command reports only
its progress, release notes, and result. Pass `verbose=true` to print every
command and its detailed output; failures always print their captured output:

```bash
python tools/release.py version=0.8.0 verbose=true
```

It does not modify the checkout, commit, push, dispatch a workflow, create a
tag, publish to PyPI, or create a GitHub Release.

Use `date=YYYY-MM-DD` only when the Towncrier release date must differ from the
current UTC date:

```bash
python tools/release.py version=0.8.0 date=2026-12-15
```

## Publish

After reviewing a successful dry run, repeat it with `publish=true`:

```bash
python tools/release.py version=0.8.0 publish=true
```

The command repeats the dry-run checks before changing anything. It then:

- verifies that the `pypi` environment has a required reviewer and links its
  settings page when the approval gate is missing
- updates `pyproject.toml` and `legacy/pyproject.toml`
- updates `src/asi_tool/__init__.py`
- consumes the news fragments into `NEWS.md`
- commits those release files as `Prepare <version> release`
- pushes the release commit directly to `main` using the maintainer's identity
- dispatches **Publish** with the exact 40-character commit SHA and
  `publish=true`

After dispatch, the command prints the exact workflow-run URL and labels it as
the place to approve the release after a quick PyPI status check. The protected
approval appears before full remote validation finishes, and publication starts
only after both have succeeded. If GitHub CLI confirms the dispatch but does not
return the run URL, the command preserves that success and links the Publish
workflow runs page instead.

The remote workflow verifies that the commit is on `main`, that all version
declarations and the Towncrier section match, and that no unconsumed news
fragments remain. It then runs the full Python and operating-system test
matrix, rebuilds the distributions, runs `twine check`, and tests both commands
and removes the wrapper to check that `asi` still works.

The workflow uses the exact Python and build-tool versions pinned in `tools/`
and normalizes archive metadata from the release commit timestamp. This makes
later exact-commit recovery builds byte-for-byte comparable with the artifacts
published by the original run.

The workflow presents the protected `pypi` environment approval after a quick
PyPI status check, while release validation runs separately. Already-published
recovery runs skip that no-op approval. Approving early does not publish
immediately: the approved job waits for the test matrix and verified build to
succeed before using Trusted Publishing.

Before uploading the wrapper, the workflow verifies both `asi-tool` files.
Before tagging, it verifies all four files. Each check waits up to 10 minutes
per project for PyPI to list the expected files. It retries metadata reads on temporary failures or missing
files. It never retries the upload. An unexpected filename or a different
SHA-256 hash stops verification immediately. Only after all files match does
the workflow create `v<version>` at the exact release commit and create the
GitHub Release from that version's `NEWS.md` section.

If verification times out, check that PyPI lists both the wheel and the source
distribution. Once both appear, use the exact-commit recovery command printed
in the failed step.

Do not create or publish the GitHub Release manually before PyPI publishing
succeeds.

## Recovery And Remote Dry Runs

Every publish run is pinned to an exact commit. To rerun remote validation for
an existing prepared commit without uploading, pass its full SHA:

```bash
python tools/release.py \
  version=0.8.0 \
  commit=<full-40-character-sha>
```

To resume publication or repair the tag and GitHub Release from that same
commit, add `publish=true`:

```bash
python tools/release.py \
  version=0.8.0 \
  commit=<full-40-character-sha> \
  publish=true
```

Commit recovery does not modify, commit, or push the local checkout. The
workflow requires the commit to be on `main` and validates its prepared release
state before continuing.

If either package is partially published, resume with the original commit.
The workflow checks filenames and SHA-256 hashes against the rebuilt files
and stages only missing artifacts for upload. If both projects already have
both files, it skips upload approval and verifies the hashes before tagging. It then performs
exact-commit tag verification and GitHub Release creation or repair. It refuses
to move an existing version tag to a different commit.
