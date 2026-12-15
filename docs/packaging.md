# Packaging

This guide covers packaging skills as Python wheels for Agent Stuff Installer
(ASI). For skills installed from a local directory or GitHub, start with
[Authoring Skills](authoring-skills.md). For wrapper commands and the Python
API, see [API And Wrapper CLI](api-and-wrapper-cli.md).

## Skill Payload

ASI detects skills by finding `SKILL.md` files. The directory containing each
`SKILL.md` is the skill payload:

```text
skill/
  SKILL.md
  agent-skill-installer.yaml  # Optional install-time metadata, not deployed
```

Files and directories under that payload directory, such as `bin/`, `scripts/`,
agent configs, or references, are installed with the skill. ASI does not copy
`agent-skill-installer.yaml` or Python cache files (`__pycache__/`, `*.pyc`)
from the payload into the installed skill.

If the payload directory also contains package-maintenance files, use
`installer.payload.include` and `installer.payload.exclude` in
`agent-skill-installer.yaml` to select the installed payload files explicitly:

```yaml
installer:
  payload:
    include:
      - SKILL.md
      - agents/**
      - bin/**
      - scripts/**
      - references/**
    exclude:
      - tests/**
      - pyproject.toml
```

Rules are matched against POSIX-style paths relative to the `SKILL.md`
directory. A file is installed when it matches at least one `include` pattern
and no `exclude` pattern. Excludes win over includes. `include` defaults to
`["**"]`, and `exclude` defaults to `[]`, so omitting `payload` preserves the
old recursive-copy behavior.

Pattern matching uses Python `fnmatch` semantics, not `.gitignore` semantics:
`*` can match `/`, `**` is not a special recursive operator, and patterns are
matched against the whole relative path. Prefer explicit directory prefixes like
`bin/**` and `scripts/**` for clarity. `SKILL.md` must remain selected; ASI
rejects a payload selection that excludes it.

Payload filters apply when ASI copies a local skill directory or extracts a
skill from a wheel or GitHub archive. Editable local installs are symlinks and
therefore expose the source tree as-is.

A package can contain multiple skills. Each directory with a `SKILL.md` is
detected as a separate source skill:

```text
skills/
  skill-one/
    SKILL.md
  skill-two/
    SKILL.md
```

The payload directory name is not special. The examples use `skill/` because it
is convenient for local development: the same directory can be symlinked into an
agent.

## Python Wheel Shape

A wheel should place the skill payload inside a distribution-specific Python
package directory, not as a top-level `skill/` package:

```text
your-skill-package/
  pyproject.toml
  MANIFEST.in
  your_skill_package/
    __init__.py
    skill/
      SKILL.md
      agent-skill-installer.yaml
```

Minimal setuptools metadata:

```toml
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "your-skill-package"
version = "1.2.3"
description = "Agent skill for my project workflows"
requires-python = ">=3.10"

[tool.setuptools]
include-package-data = true
```

Include the payload as package data:

```text
recursive-include your_skill_package/skill *
```

For other build backends, configure the equivalent package-data rule so the
built wheel contains `SKILL.md`, optional `agent-skill-installer.yaml`, and the
payload files.

Before publishing, preview the files ASI would deploy from the built wheel.
You can run this check outside a repository.

```bash
asi --no-ui install dist/your_skill_package-1.2.3-py3-none-any.whl \
  --dry-run --agent codex --scope dir
```

Check that the file list includes `SKILL.md` and the expected scripts and
assets. ASI lists `agent-skill-installer.yaml` separately when present.
The [preview](installing-skills.md#preview-an-install) leaves the target
unchanged. Companion file mappings come from the configuration. You still
need a real install to verify the companion wheels.

After publishing to PyPI, install by package requirement:

```bash
asi --no-ui install 'pypi://your-skill-package?version=1.2.3' \
  --agent codex \
  --scope dir \
  --repo
```

Omit the version to let pip choose the latest compatible release, or use a range
such as `your-skill-package>=1.2,<2`.

See [`examples/wheel-skill/`](../examples/wheel-skill/) for a minimal package.

## Platform-Specific Files

There are two supported ways to package platform-specific files. The choice is
about where the native or platform-specific files live:

- Put the platform-specific files directly in the skill package when the skill
  package owns those files. Publish one wheel per supported platform for the
  same skill package name and version. Pip installs the wheel for the current
  platform, and ASI installs the skill payload from that wheel. No
  `external_wheels` entry is needed.
- Put the platform-specific files in a companion package when another package
  owns them, such as an `arbiter-client` package that provides a native client
  executable. The skill package stays platform-neutral and declares which files
  to copy from the companion package. The companion package publishes normal
  platform-tagged wheels under one package name, and ASI lets pip select the
  right wheel.

Declare companion package copies in `agent-skill-installer.yaml`:

```yaml
installer:
  external_wheels:
    - package: "arbiter-client>=2.4,<2.5"
      editable: ../client
      copies:
        - wheel_path: arbiter_client/bin/arbiter
          skill_path: bin/arbiter
          executable: true
          replace: true
```

`package` is the pip package spec and version contract. ASI runs
`python -m pip wheel --no-deps --wheel-dir ...` for that spec, then copies only
the declared `wheel_path` files into the installed skill at the matching
`skill_path`. The default resolver uses the configured index. Local wheel
installs and builds from a declared source directory are described below.

For companion wheels, every platform wheel for the selected package should
contain the same declared `wheel_path`. Pip resolves which wheel file applies to
the current platform; ASI does not choose between platform-specific package
names.

`editable` is an optional build directory relative to the skill directory.
Local working-copy installs with `--copy` use it automatically. GitHub and
local `--rev` installs use it only with `--build-from-source`. The directory
must stay inside the selected snapshot. For example, use `..` for a build
at the repository root when the skill lives in `skill/`. ASI builds a regular
wheel and copies the declared files. An editable skill symlink skips wheels.

A local wheel install resolves companions from the directory holding the
skill wheel rather than from an index, which lets an unpublished release ship
both artifacts in one wheelhouse. See
[Installing Skills](installing-skills.md) for the index and trust semantics.

`skill_path` is always relative to the installed skill directory. Absolute
paths, empty path parts, `.`, and `..` are rejected. Set `executable: true` when
the copied file should be executable. External wheel copies cannot overwrite
files from the skill payload unless the copy rule sets `replace: true`; copies
cannot overwrite another external wheel copy.

`${package.version}` resolves to the version of the skill package being
installed. Use it only when the companion package intentionally shares the skill
package version, for example `package: companion-client==${package.version}`.

GitHub installs can build platform-specific companions when the snapshot
contains each companion's declared `editable` build directory. Pass
`--build-from-source` to allow those source builds. Build code runs with your
permissions, so use this option only for a revision you trust. Companions
without an `editable` directory still resolve from their package requirement.
The build directory must exist inside the selected snapshot. Each companion
build starts from a fresh copy of that snapshot.

See [Installing Skills](installing-skills.md#install-sources) for revision
selection, commit pinning, and the `--build-from-source` consent instructions.

## Binary Executables

For executable tools, use the same `skill_path` in every install mode:

- Published wheel or PyPI installs extract the skill payload, resolve the
  companion wheel with pip, and copy the platform-specific executable into the
  installed skill. Use `replace: true` when this should replace a bundled
  launcher at the same path.
- Local copied installs behave like published installs, but an optional
  `editable` path on the external wheel lets ASI build the companion package
  from a local checkout.
- Local editable installs symlink the top-level skill directory. ASI does not
  resolve or copy external wheels in this mode. Commit a launcher at the same
  `skill_path`, such as `bin/arbiter`, and have that launcher exec the live
  development binary.

See [`examples/companion-wheel-skill/`](../examples/companion-wheel-skill/) for
this launcher-plus-companion-wheel layout.
