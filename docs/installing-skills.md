# Installing Skills

Use Agent Stuff Installer (ASI) to install skills for Codex, Claude Code,
Gemini CLI, or Antigravity. You can install a skill directly from its directory
without creating a Python package.

Gemini CLI and Antigravity integrations are **experimental**. Antigravity has
had limited manual testing; Gemini CLI has not yet had manual testing. Check
the installed skills, discoverability, and hooks in the agent before relying
on them.

Choose targets by runtime behavior:

| Target | Best fit | Discoverability | Runtime hooks |
| --- | --- | --- | --- |
| Codex | OpenAI coding-agent workflows | `AGENTS.md` | Native `hooks.json` |
| Claude Code | Claude Code workflows | `CLAUDE.md` | Parsed for compatibility; not installed |
| Gemini CLI (experimental) | Gemini terminal workflows | `GEMINI.md` | `settings.json` `hooks` |
| Antigravity (experimental) | Antigravity CLI or IDE workflows | Per-skill `always_on` rules | Native `hooks.json` |

Use one target, a comma-separated list, or `--agent all`. The target controls
where the skill, discoverability instructions, and optional runtime hooks are
written; it does not change the skill payload itself.

## Raw Skills And Codex Plugins

ASI installs raw agent skills: directories containing `SKILL.md`, together with
the supporting files in that skill directory. A Codex plugin is a separate
Codex distribution format with a `.codex-plugin/plugin.json` manifest. Plugins
may bundle skills, MCP server configuration, app mappings, lifecycle hooks,
marketplace metadata, screenshots, or icons.

For every target, ASI warns when `SKILL.md` lacks a non-empty string for
`name` or `description`. Installation continues, but agents may have trouble
discovering the skill. Fix the [skill metadata](authoring-skills.md#skill-metadata)
in the source. Invalid YAML still stops installation.

ASI does not install a Codex plugin as a plugin. Point ASI directly at the
bundled skill directory when you want to install a raw skill; ASI does not
resolve a plugin root's `.codex-plugin/plugin.json` manifest or its skill paths.
ASI copies files in the selected raw skill directory, but it does not interpret
or register the plugin's MCP, app, hook, marketplace, or presentation metadata,
and it does not manage plugin enable/disable state. Use [Codex's plugin workflow](https://developers.openai.com/codex/plugins/build)
for a reusable Codex plugin, especially when those plugin-level features are
part of the package. ASI's plugin support remains a separate design question;
see [issue #14](https://github.com/omry/asi/issues/14).

## Install The Installer

```bash
python -m pip install asi-tool
```

Run `asi` in a terminal to open the text UI. For existing installs, see the [migration guide](migration.md).

```bash
asi
```

When the UI starts from a checkout that contains `SKILL.md` or
`skill/SKILL.md`, it offers that local source first. PyPI package and GitHub URL
prompts remember the 10 most recent successful installs in
`~/.agent-skill-installer/recent-installations.json`.

Use `--no-ui` in scripts or non-interactive shells. In no-UI mode, `install`
requires exactly one install source, an agent target, and a scope. `uninstall`
requires a skill name, an agent target, and a scope.

## Install Sources

Pass one source after `asi install`. In a terminal, ASI prompts for any
remaining choices.

```bash
asi install github://OWNER/REPO
asi install 'github://OWNER/REPO?ref=release/v1'
asi install pypi://your-skill-package
asi install ./my-skill
asi install dist/my_skill-1.0-py3-none-any.whl
```

Use an explicit path for a local directory. `./demo`, `file:demo`, and
`file:./demo` select the same local directory. On Unix, `/demo`, `file:/demo`,
and `file:///demo` all select the absolute path `/demo`. A local path ending
in `.whl` selects a wheel automatically.

Bare names such as `demo` and `owner/repo` are reserved for future repository
lookup. ASI reports an error even if a directory with that name exists.
Use `./owner/repo` for the checkout or `github://owner/repo` for GitHub.

### Preview an install

Use `--dry-run` with a local directory or a wheel to check the selected
skills, files, destinations, manifests, and hooks before installing.

```bash
asi --no-ui install ./my-skill --copy --dry-run --agent codex --scope global
asi --no-ui install dist/my_skill-1.0-py3-none-any.whl --dry-run --agent codex --scope dir
```

The preview uses the same skill selection, renames, and ownership checks as
an install. For local directories, the default editable mode links the entire
source directory and skips companion packages. Use `--copy` to see the
filtered payload. Include a flag such as `--enable-codex-hooks` to preview
new runtime hooks. A preview never asks for replacement confirmation.

ASI reads the source and existing target state without changing either.
It lists companion packages and their declared file mappings without
downloading, building, or checking those packages. GitHub, PyPI, `--rev`,
and `--build-from-source` are unavailable in a dry run.

### Migrating existing scripts

Use `asi` or `python -m asi_tool` with the current syntax.
The separate `agent-skill-installer` compatibility package provides the legacy command. It also accepts the
current syntax and emits one deprecation warning each time it runs.

To migrate a script, update its arguments first, then change the command to
`asi`. The legacy executable and its options will be removed together after
several major releases.

| Legacy syntax | Current syntax |
| --- | --- |
| `agent-skill-installer` | `asi` |
| `--skill-path demo` or `--local-repo demo` | `./demo` or `file:demo` |
| `--wheel-file dist/pkg.whl` or `--wheel dist/pkg.whl` | `dist/pkg.whl` |
| `--github-url https://github.com/OWNER/REPO --github-ref v1 --github-path skills/a` | `'github://OWNER/REPO/skills/a?ref=v1'` |
| `--pypi-package demo==1.2` | `'pypi://demo?version=1.2'` |
| `--src-skill NAME` | `--skill NAME` |
| `--skill-name NEW` on install | `--rename SRC:NEW` |
| `--scope repo` | `--scope dir --repo` |

Use one source per install. Uninstall still uses `--skill-name`.

### PyPI

```bash
asi --no-ui install pypi://your-skill-package \
  --agent all \
  --scope global
```

By default, PyPI installs pass the package name to pip and use the wheel pip
resolves or builds. Add a version specifier when you want a pinned version or
range:

```bash
asi --no-ui install 'pypi://your-skill-package?version=1.2.3' \
  --agent codex \
  --scope dir \
  --repo
```

Version ranges and wildcards are also supported, for example
`'pypi://your-skill-package>=1.2,<2'` or
`'pypi://your-skill-package==1.*'`. Pip selects the matching
distribution for the current Python and platform.

PyPI source installs run `python -m pip wheel --no-deps --wheel-dir ...` in a
temporary directory and extract the skill payload from the resulting wheel. They
do not install the downloaded skill package into the current Python environment.
If the skill metadata declares external wheels, the installer uses the same pip
wheel flow for each declared companion package, then copies only the declared
files from the resulting wheel into the installed skill directory.

### Local wheel

```bash
asi --no-ui install dist/your_skill_package-1.2.3-py3-none-any.whl \
  --agent codex \
  --scope dir \
  --repo
```

Local wheel installs read the bundled `SKILL.md` from the wheel file without
installing the Python package into the current environment. This is useful for
testing the exact artifact you plan to publish.

If the skill metadata declares external wheels, a local wheel install resolves
each declared companion from the directory holding the skill wheel, and only
from that directory. ASI runs
`python -m pip wheel --no-deps --isolated --no-index --only-binary=:all: --find-links <dir>`
for the declared spec with `PIP_CONFIG_FILE` pointed at the null device, so no
index is consulted, no source distribution is built, and neither ambient pip
environment variables such as `PIP_FIND_LINKS` nor global, user, or site pip
configuration can add another location. Place both artifacts in one directory:

```
wheelhouse/your_skill_package-1.2.3-py3-none-any.whl
wheelhouse/your_companion_package-1.2.3-py3-none-manylinux_2_17_x86_64.whl
```

A companion that is missing from that directory, carries the wrong version for
the declared spec, or has no wheel compatible with the current Python and
platform fails the install instead of falling back to an index. The declared
package spec, including `${package.version}`, stays authoritative.

To keep that boundary meaningful, a companion spec resolved this way must be an
ordinary distribution name and version requirement. A direct reference such as
`companion @ https://example.com/companion.whl`, a path to a wheel, or a bare
wheel filename is rejected, because pip treats those as explicit targets that
`--no-index` does not restrict. ASI also runs pip from an empty directory it
creates for the purpose, so a target string cannot be reinterpreted as a file
that happens to sit in the caller's working directory.

Any wheel in that directory matching the declared distribution and version
can be used. If the skill declares companions, install from a directory you
control and avoid shared download directories.

PyPI and ordinary GitHub installs resolve companions through the configured
index. For builds from repository sources, see the revision examples below.

### GitHub

```bash
asi --no-ui install github://OWNER/REPO \
  --agent codex \
  --scope dir \
  --repo
```

Repository-root GitHub installs use the `main` ref by default and look for
`skill/SKILL.md` first, then root `SKILL.md`. You can point at a tree URL:

```bash
asi --no-ui install https://github.com/OWNER/REPO/tree/v1/packages/my-skill \
  --agent claude \
  --scope global
```

Append the directory within the repository and use `?ref=` for a branch, tag,
or commit. Quote URLs that contain shell metacharacters. Percent-encode
special characters in query values, such as `?ref=release%2Bv1` for the
branch `release+v1`.

```bash
asi --no-ui install 'github://OWNER/REPO/packages/my-skill?ref=v1' \
  --agent codex \
  --scope dir \
  --repo
```

To test instructions and a companion from the same commit, use one of these
commands. Only use `--build-from-source` for a revision you trust. Its build
code runs with your permissions and can fetch build dependencies.

```bash
asi --no-ui install 'github://OWNER/REPO?ref=v1' --build-from-source \
  --agent codex --scope dir --target-dir ./project

asi --no-ui install ./my-skill --rev v1 --build-from-source \
  --agent codex --scope dir --target-dir ./project
```

For a GitHub source build, supply a full commit SHA or a branch or tag name.
Named refs require Git. Use `refs/heads/NAME` or `refs/tags/NAME` if both exist.
Local `--rev` uses Git or Sapling to export one committed revision without
switching the checkout, including pending edits, or requiring a push. It
implies `--copy` and rejects `--editable`. These installs print the full commit
ID and save it as `source_commit` alongside the requested `source_ref`.

With `--build-from-source`, ASI builds each companion that declares an
`external_wheels[].editable` directory inside the snapshot. A missing directory
or failed build stops installation. Companions without a build path still use
their package requirement. Without the flag, GitHub and local `--rev` installs
use package requirements for all companions. For GitHub and local revision
installs, specify a distribution requirement or a direct HTTP(S) wheel URL,
either bare or named. ASI rejects local paths and direct source references in
`package` and runs package resolution from an empty directory. Revision
snapshots reject symlinks.

### Local directory or repository

```bash
asi --no-ui install ./my-skill \
  --editable \
  --agent codex \
  --scope dir \
  --repo
```

A local source can be a directory that contains `SKILL.md`, a repository that
contains `skill/SKILL.md`, or a parent directory whose immediate children are
skill directories. Local installs default to editable symlinks, so changes are
visible immediately during development. Use `--copy` to install a snapshot of
the current files instead.

When a source contains more than one skill, non-interactive installs require an
explicit selection. Repeat `--skill` to select multiple source skills.

```bash
asi --no-ui install ./skills-root \
  --skill skill-one \
  --skill skill-two \
  --agent codex \
  --scope dir \
  --repo
```

Use `--all-src-skills` to intentionally install every discovered source skill,
including skills added to that source in the future. Use `--rename SRC:DST` to
select and rename a source skill, or `--skill SRC --dst-skill DST` to rename
one explicitly selected source skill.

Renaming changes the installed directory only. `SKILL.md` frontmatter is copied
as-is, so a rename leaves the skill declaring its original name, and the
installer warns when the two disagree:

```
asi: warning: installing into skill directory renamed-skill
but SKILL.md frontmatter declares name: example-skill; the installer copies
frontmatter as-is, so the installed skill keeps the declared name
```

Instructions blocks are installed only when the skill config provides
`installer.agents.<agent>.instructions` for the selected target. Skills without
those instructions do not create an instructions file or block. Installing or
updating such a skill removes its existing ASI-marked block, while preserving
unrelated content. Empty files are deleted only when ASI created them.
The `--description` option has been removed; skill descriptions stay in `SKILL.md`.

## Replace An Installed Skill Under A New Name

To replace an existing installation, select exactly one source skill and name
its old installation with `--replace-skill OLD`. Interactive CLI and text UI
installs ask for confirmation, with No selected by default. Unattended installs
must also pass `--confirm-replacement`:

```bash
asi --no-ui install ./my-skill \
  --rename my-skill:new-name \
  --replace-skill old-name --confirm-replacement \
  --agent claude --scope global
```

ASI requires an existing manifest for the named old installation in every
selected target, and an unused destination name. `--force` does not bypass
these requirements. Replacement installs the new payload and removes the old
skill directory or symlink, its recorded discoverability block, and its owned
runtime hooks. User instructions and hooks remain. If the transaction fails,
ASI restores the old installation. New runtime hooks still require the
agent's normal hook approval.

Source-selection options such as `--rename SRC:DST` choose the new install name;
use `--replace-skill OLD` as well when retiring a previous installation. Without
replacement, separate installation names remain separate installs. ASI does not
infer an old installation from similar names or unowned Markdown blocks.

## Targets

### Target paths

Use `--scope global` to install into the selected agent's config directory, or
`--scope dir` to install into a directory. Add `--repo` with `--scope dir` when
the directory must be resolved to, and asserted as, a Git or Sapling repository
root. Plain directory installs use the exact target directory and do not imply
that any agent runtime will automatically discover that directory.

| Agent | Scope | Skill directory | Instructions | Runtime hooks |
| --- | --- | --- | --- | --- |
| Codex | `dir` / `global` | `<target>/.codex/skills/<skill_name>` / `~/.codex/skills/<skill_name>` | `<target>/AGENTS.md` / `~/.codex/AGENTS.md` | `<target>/.codex/hooks.json` / `~/.codex/hooks.json` |
| Claude Code | `dir` / `global` | `<target>/.claude/skills/<skill_name>` / `~/.claude/skills/<skill_name>` | `<target>/CLAUDE.md` / `~/.claude/CLAUDE.md` | Parsed only; not installed |
| Gemini CLI (experimental) | `dir` / `global` | `<target>/.gemini/skills/<skill_name>` / `~/.gemini/skills/<skill_name>` | `<target>/GEMINI.md` / `~/.gemini/GEMINI.md` | `<target>/.gemini/settings.json` / `~/.gemini/settings.json` |
| Antigravity (experimental) | `dir` / `global` | `<target>/.agents/skills/<skill_name>` / `~/.gemini/config/skills/<skill_name>` | `<target>/.agents/rules/<skill_name>.md` / `~/.gemini/config/rules/<skill_name>.md` | `<target>/.agents/hooks.json` / `~/.gemini/config/hooks.json` |

Antigravity per-skill rules must use `trigger: always_on` so the installed
discoverability block is active. If an existing rule uses another trigger, the
installer reports the conflict and leaves that rule and skill installation
unchanged. User content in a compatible `always_on` rule is preserved.

For directory targets, pass `--target-dir PATH` to install somewhere other than
the current working directory. With `--repo`, the installer walks upward from
that path to find a `.git` or `.sl` root. For global targets, pass
`--codex-home PATH`, `--claude-home PATH`, `--gemini-home PATH`, or
`--antigravity-home PATH` to override the default agent home directories.

In the text UI, the install location screen offers agent config directory,
current repository directory when one is detected, and directory.
When the install source is a local repository or skill directory, the UI also
asks whether to install an editable symlink or a copied snapshot. If the source
contains multiple skills, the UI prompts for source skill selection and defaults
to no selected skills.

## List Installed Skills

`asi list` shows one row per ASI-managed installation, with the installed
name, agent, scope, install mode, and version. It reads local manifests
without prompting, changing files, or checking for updates. Skills installed
outside ASI are omitted.

```bash
asi list
asi list --agent codex,claude --scope global
asi list --target-dir ~/dev/project
asi list --repo
asi --verbose list my-skill
asi list --scope dir --json
```

By default, ASI checks all agents' global homes, the current directory, and
the nearest enclosing Git or Sapling root. Use `--agent` with a single name,
a comma-separated list, or `all`. A positional name matches the exact
installed name, including any rename.

Use `--scope dir` to exclude global homes. `--target-dir PATH` selects only
that directory. `--repo` selects only the repository root found from that
path or the current directory and fails if there is no repository. Both
options imply directory scope and conflict with `--scope global`.

`--json` returns an array sorted by `skill`, `agent`, `scope`, and installed
`path`. Each record also includes `mode`, `version`, `package`, `source_url`,
`source_path`, `source_ref`, and `source_commit`. The source path can be an
editable directory, a wheel file, or a path within a GitHub repository.
Missing metadata is `null`. No matches returns `[]` with exit status zero.

## Uninstall

Uninstall a skill installed by this tool:

```bash
asi --no-ui uninstall \
  --skill-name my-skill \
  --agent codex \
  --scope dir \
  --repo
```

Uninstall uses the install manifest written by the installer. It removes the
installed skill directory or symlink, the matching discoverability block,
owned Codex, Gemini CLI, and Antigravity runtime hook entries after their last
ASI owner is gone, and directories the installer created when they become empty.

## Ownership And Safety

Each install writes an internal JSON manifest. This file is generated by the
installer, not supplied by the user or skill author. Normal installs write it
next to `SKILL.md` as `.<skill_name>-install.json`; symlinked local installs
write a sidecar file with the same name next to the symlink.

The manifest records the owning package or skill name, version, installed
files, hook markers, source details, source skill identity when it differs from
the installed name, and created directories. If the install copied files from
external wheels, the manifest records them under `external_wheels` with the
declared package spec, resolved distribution and version, selected wheel
filename, SHA256 digest, resolver method, and each `wheel_path` to installed
`skill_path` copy.
For Codex, Gemini CLI, and Antigravity hooks, the manifest also records each
exact native hook entry that ASI owns. Existing user settings and hook entries
are preserved, including an identical entry that predates installation.
Runtime hooks require explicit approval for every supported target: Codex,
Gemini CLI, and Antigravity. Interactive CLI and text UI installs ask before
installing new hooks, with No as the default. Use `--enable-codex-hooks`,
`--enable-gemini-hooks`, or `--enable-antigravity-hooks` to approve hooks for
that agent without a prompt. Non-interactive installs skip new hooks unless
the matching flag is set. Python API callers must pass
`enable_codex_hooks=True`, `enable_gemini_hooks=True`, or
`enable_antigravity_hooks=True`; all three default to `False`.

On upgrades without approval, unchanged previously approved hook entries stay
installed. Added or changed entries require approval when the install already
owns hooks. Removed declarations remove the corresponding owned entries.
Installer approval does not grant native agent trust: review and trust Codex
hooks with `/hooks`, review enabled Gemini CLI hooks with `/hooks`, and review
Antigravity hooks in `hooks.json`. Packaged hooks name a skill-relative
executable; ASI validates it against the staged skill, ensures copied and
packaged payloads are executable on POSIX, and writes the installation's
absolute executable path into a host-quoted native hook command. Editable source
entry points must already be executable and are not modified. This pins the
entry point to that installed skill, but is not a sandbox for programs the entry
point may launch.
ASI manages standalone native `hooks.json` (Codex and Antigravity) and
`settings.json` `hooks` (Gemini CLI) entries only; Codex plugin packaging
and installation is tracked separately in
[issue #14](https://github.com/omry/asi/issues/14).
Reinstalls replace previously owned installs. If an existing skill directory has
no matching manifest, the installer refuses to replace it unless you pass
`--force`.

Pass the global `--verbose` option before the subcommand to print installed
skill, source, instruction, and runtime-hook paths:

```bash
asi --no-ui --verbose install ...
```
