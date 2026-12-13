# Authoring Skills

This guide is for people writing a skill directory or a GitHub repository that
can be installed by `agent-skill-installer`.

A skill is just a directory with `SKILL.md` and any supporting files it needs.
It does not need `pyproject.toml` or `MANIFEST.in` unless you also want to
publish it as a Python package.

## Agent compatibility

The same skill payload can target all four runtimes. Keep the shared
instructions in `SKILL.md`; use `agent-skill-installer.yaml` only when a target
needs an instructions block or native hook fields.

Gemini CLI and Antigravity integrations are **experimental**. See
[Installing Skills](installing-skills.md) for their testing status.

ASI's skill payload is a raw skill directory containing `SKILL.md`. Codex
plugins are a separate distribution format with a `.codex-plugin/plugin.json`
manifest and may include plugin-level MCP, app, hook, marketplace, or
presentation metadata. Packaging a raw skill for ASI does not package or
register those plugin-level features; ASI still copies files that are inside the
selected raw skill directory. See [Codex's plugin documentation](https://developers.openai.com/codex/plugins/build)
when the plugin itself is the distribution unit. ASI's plugin support remains a
separate design question; see
[issue #14](https://github.com/omry/agent-skill-installer/issues/14).

| Target | Default activation text | Instruction file or rule | Hook representation |
| --- | --- | --- | --- |
| Codex | `$<skill_name>` | `AGENTS.md` | Native `hooks.json` |
| Claude Code | `/<skill_name>` | `CLAUDE.md` | Parsed only; runtime install is unsupported |
| Gemini CLI (experimental) | Activate by skill name | `GEMINI.md` | `settings.json` `hooks` |
| Antigravity (experimental) | Activate by skill name | Per-skill `trigger: always_on` rule | Native `hooks.json` |

Use the per-agent sections in the metadata below only for fields that differ
between runtimes. A hook declaration that is valid for one target is not
automatically valid for another target because matcher shapes and timeout units
are native to each runtime.

## Directory Layout

A minimal standalone skill:

```text
my-skill/
  SKILL.md
  agent-skill-installer.yaml  # Optional install-time metadata, see below
  scripts/
    helper.py
```

A repository can also keep the skill under `skill/`:

```text
my-skill-repo/
  skill/
    SKILL.md
    agent-skill-installer.yaml  # Optional install-time metadata, see below
    scripts/
      helper.py
```

Local and GitHub installs detect either root `SKILL.md` or `skill/SKILL.md`.
Runtime supporting files in the skill directory are installed with the skill;
installer metadata files are consumed during install and omitted from copied
installs.

## Skill Metadata

The [Agent Skills specification](https://agentskills.io/specification) requires
`name` and `description` in the YAML frontmatter at the top of `SKILL.md`.
Use a non-empty string for each. Agents such as Codex use this information to
discover the skill and decide when to load it.

The installer reads only `name`, `description`, and `version`:

```markdown
---
name: my-skill
description: Use this skill when working on my project workflows.
version: 0.1.0
---

# My Skill

Instructions for the agent go here.
```

`name` sets the default installation directory name. ASI shows `description`
in skill selection lists and records the optional `version` in its manifest.

For every agent target, ASI warns if either required field is missing, blank,
or a non-string value. Installation continues, even if the entire frontmatter
is absent. ASI can infer a directory name or generate a description for its
own use, but it leaves `SKILL.md` unchanged. Quote values such as `"123"`
to keep YAML from interpreting them as numbers.

When present, frontmatter must parse as a YAML mapping delimited by `---`.
Malformed YAML, such as an unquoted `: ` inside a plain scalar, still stops
installation before ASI replaces an existing skill.

## Optional Installer Config

`agent-skill-installer.yaml` is optional. Put it next to `SKILL.md` when you
want to provide an instructions block for `AGENTS.md`,
`CLAUDE.md`, `GEMINI.md`, or Antigravity rule files, or install supported agent
runtime hooks.

```yaml
installer:
  version: 1
  agents:
    codex:
      instructions:
        title: My Skill
        body: Use this skill when working on my project workflows.
      hooks:
        SessionStart:
          - matcher: startup
            hooks:
              - type: skill-command
                executable: scripts/my-skill-helper
                args: [prepare]
                timeout: 30
                statusMessage: Preparing My Skill
    claude:
      instructions:
        title: My Skill
        body: Use this skill when working on my project workflows.
    gemini:
      instructions:
        title: My Skill
        body: Use this skill when working on my project workflows.
      hooks:
        SessionStart:
          - matcher: startup
            hooks:
              - type: skill-command
                executable: scripts/my-skill-helper
                args: [prepare]
                name: my-skill-prepare
                timeout: 30000
                description: Preparing My Skill
    antigravity:
      instructions:
        title: My Skill
        body: Use this skill when working on my project workflows.
      hooks:
        PreToolUse:
          - matcher: run_command
            hooks:
              - type: skill-command
                executable: scripts/my-skill-helper
                args: [check]
                timeout: 15
        SessionStart:
          - hooks:
              - type: skill-command
                executable: scripts/my-skill-helper
                args: [prepare]
                timeout: 30
```

The installer writes an instructions block only when `installer.agents.<agent>.instructions`
is configured for that target. Without it, the installer creates no instructions
file or block, even when the config provides runtime hooks. On install or update,
it removes any existing block with that skill's ASI markers and preserves content
outside the block. It deletes an empty instructions file only when ASI created it.
`SKILL.md` descriptions and invocation settings remain unchanged in the payload.

### Trigger Names

A skill answers to its skill name: `$<skill_name>` for Codex, `/<skill_name>`
for Claude Code, and skill activation by name for Gemini CLI and Antigravity.
There is no alias field, so writing a different trigger into an `instructions`
body does not register it. An authored body is copied verbatim, so keep any
trigger it mentions in sync with the skill name by hand.

### Payload File Selection

Copied installs include every file under the directory containing `SKILL.md` by
default. The installer always skips its own metadata, install manifests, Python
cache directories, and `.pyc` files:

- `agent-skill-installer.yaml`
- `.<skill_name>-install.json`
- `__pycache__/`
- `*.pyc`

If the skill directory also contains packaging, test, or maintenance files,
declare the installed payload explicitly with `installer.payload.include` and
`installer.payload.exclude`:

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
      - bin/cache/**
      - tests/**
```

Payload rules are evaluated against POSIX-style paths relative to the directory
that contains `SKILL.md`. A file is installed when it matches at least one
`include` pattern and no `exclude` pattern. Excludes win over includes.

Pattern matching uses Python `fnmatch` semantics, not `.gitignore` semantics:

- Patterns are matched against the whole relative path, such as
  `scripts/tool.py`.
- `/` is not special to `*`, so `*.py` can match `scripts/tool.py`.
- `**` is not a special recursive operator; it behaves like repeated `*`.
- Prefer explicit directory prefixes like `scripts/**` or `bin/**` when the
  selected files should be easy to read.

`include` defaults to `["**"]`, and `exclude` defaults to `[]`, preserving the
old recursive-copy behavior. `SKILL.md` must remain selected; installation fails
if the include/exclude rules remove it.

Payload filters apply to copied local installs, PyPI wheel extraction, and
GitHub archive extraction. Editable local installs remain symlinks to the source
directory, so they expose the source tree exactly as it exists on disk.

Only `installer.version: 1` is currently supported. Unknown fields are rejected
in typed config sections so typos are caught during install. `installer.shared`
and per-agent `hooks_direct` are escape hatches for shared or backend-specific
data.

The installer loads this file with OmegaConf, resolves interpolations, rejects
unknown fields in typed sections, and merges the result into the local dataclass
schema. For copied installs from a local directory, GitHub archive, or wheel,
the installer consumes this metadata file but does not copy it into the
installed skill directory. The schema shape is:

```python
@dataclass
class InstallerConfig:
    installer: InstallerRoot = field(default_factory=InstallerRoot)

@dataclass
class PayloadFiles:
    include: list[str] = field(default_factory=lambda: ["**"])
    exclude: list[str] = field(default_factory=list)

@dataclass
class InstallerRoot:
    version: int = 1
    payload: PayloadFiles = field(default_factory=PayloadFiles)
    shared: dict[str, Any] = field(default_factory=dict)
    agents: AgentConfigs = field(default_factory=AgentConfigs)

@dataclass
class AgentConfigs:
    codex: CodexAgentConfig | None = None
    claude: ClaudeAgentConfig | None = None
    gemini: GeminiAgentConfig | None = None
    antigravity: AntigravityAgentConfig | None = None

@dataclass
class CodexAgentConfig:
    version: int = 1
    requires: CodexRequires = field(default_factory=CodexRequires)
    instructions: AgentInstructions | None = None
    hooks: CodexHooks = field(default_factory=dict)
    hooks_direct: dict[str, Any] = field(default_factory=dict)

@dataclass
class ClaudeAgentConfig:
    version: int = 1
    requires: ClaudeRequires = field(default_factory=ClaudeRequires)
    instructions: AgentInstructions | None = None
    hooks: ClaudeHooks = field(default_factory=dict)
    hooks_direct: dict[str, Any] = field(default_factory=dict)

@dataclass
class GeminiAgentConfig:
    version: int = 1
    requires: GeminiRequires = field(default_factory=GeminiRequires)
    instructions: AgentInstructions | None = None
    hooks: GeminiHooks = field(default_factory=dict)
    hooks_direct: dict[str, Any] = field(default_factory=dict)

@dataclass
class AntigravityAgentConfig:
    version: int = 1
    requires: AntigravityRequires = field(default_factory=AntigravityRequires)
    instructions: AgentInstructions | None = None
    hooks: AntigravityHooks = field(default_factory=dict)
    hooks_direct: dict[str, Any] = field(default_factory=dict)

@dataclass
class AgentInstructions:
    title: str
    body: str

@dataclass
class CodexSkillCommandHook:
    type: str = "skill-command"
    executable: str
    args: list[str] = field(default_factory=list)
    timeout: int | None = None
    statusMessage: str | None = None

@dataclass
class CodexHookMatcher:
    matcher: str | None = None
    hooks: list[CodexSkillCommandHook] = field(default_factory=list)

CodexHooks = dict[str, list[CodexHookMatcher]]

@dataclass
class ClaudeHook:
    type: str = "command"
    command: str | None = None
    timeout: int | None = None
    url: str | None = None
    prompt: str | None = None
    tool: str | None = None
    args: dict[str, Any] | None = None

@dataclass
class ClaudeHookMatcher:
    matcher: str | None = None
    hooks: list[ClaudeHook] = field(default_factory=list)

ClaudeHooks = dict[str, list[ClaudeHookMatcher]]

@dataclass
class GeminiSkillCommandHook:
    type: str = "skill-command"
    executable: str
    args: list[str] = field(default_factory=list)
    name: str | None = None
    timeout: int | None = None
    description: str | None = None

@dataclass
class GeminiHookMatcher:
    matcher: str | None = None
    sequential: bool | None = None
    hooks: list[GeminiSkillCommandHook] = field(default_factory=list)

GeminiHooks = dict[str, list[GeminiHookMatcher]]

@dataclass
class AntigravitySkillCommandHook:
    type: str = "skill-command"
    executable: str
    args: list[str] = field(default_factory=list)
    timeout: int | None = None

@dataclass
class AntigravityHookMatcher:
    matcher: str | None = None
    hooks: list[AntigravitySkillCommandHook] = field(default_factory=list)

AntigravityHooks = dict[str, list[AntigravityHookMatcher]]
```

The agent schemas live in separate modules because their matcher and handler
shapes can evolve independently. Event names are open strings rather than a
shared enum, so a new native event does not require an installer schema release.

For Codex targets, `hooks` skill-command handlers are merged into the target's
native `hooks.json`: `.codex/hooks.json` for a directory target and
`~/.codex/hooks.json` for a global target. For Gemini CLI targets, `hooks`
skill-command handlers are merged into the `hooks` object of the target's
native `settings.json`: `.gemini/settings.json` for a directory target and
`~/.gemini/settings.json` for a global target. For Antigravity targets, `hooks`
skill-command handlers are merged under a top-level entry named for the
installed skill in `.agents/hooks.json` (directory target) or
`~/.gemini/config/hooks.json` (global target), emitting grouped `{matcher, hooks}`
entries for tool events (`PreToolUse`, `PostToolUse`) and flat handler lists for
lifecycle events (`SessionStart`, `PreInvocation`, `PostInvocation`, `Stop`).
`hooks_direct` uses the same event mapping but permits additional native matcher
and handler fields. Both forms require `type: skill-command`; legacy packaged `type: command` declarations are
rejected with a migration error rather than reinterpreted. Existing top-level
settings, events, and matcher groups are preserved.
Gemini's native line and block comments in `settings.json` are also preserved
when ASI updates its owned hook groups.
In Gemini CLI, hook `timeout` values are in milliseconds; in Antigravity, hook
`timeout` values are in seconds.

`executable` is a normalized POSIX-style path relative to the installed skill
root. It must name a regular file in the final staged payload. Absolute paths,
`.` or `..` segments, backslashes, missing files, directories, and symlinks that
resolve outside the skill are rejected. On POSIX, ASI makes a copied or packaged
entry point executable in the staged payload; an editable source entry point
must already be executable and is never modified. Companion-wheel files are
copied before this check, so an `external_wheels` copy can provide the entry
point. `args` is a list of strings; ASI writes the native Codex command using the
exact absolute path for that installation and shell-quotes the path and every
argument. On Windows, the generated command uses an encoded PowerShell launcher
so `cmd.exe` cannot reinterpret shell metacharacters in those values.

This boundary guarantees only the selected hook entry point. It is not a sandbox:
the installed executable can read other files or launch other programs.
Installing a skill from source or a wheel extracts its payload but does not
install its Python package or console scripts, so package any required runtime
files in the skill payload or copy them from a companion wheel.

ASI records the exact matcher groups it added in the install manifest. Reinstall
can replace those groups, and uninstall removes a group only after its last ASI
owner is gone. An identical group that already existed before installation is
treated as user-owned and is not removed later.

Runtime hook installation requires explicit approval in the CLI, text UI, and
Python API for Codex, Gemini CLI, and Antigravity; see
[Installing Skills](installing-skills.md#ownership-and-safety).
Codex also requires the user to review and trust new or changed hooks with
`/hooks`; installation never grants trust automatically. Gemini CLI hooks can
also be reviewed with `/hooks`. Claude hook declarations are parsed against the
Claude-specific schema, but runtime installation is not yet supported and fails
without changing the target.

This support manages standalone native `hooks.json` (Codex and Antigravity) and
`settings.json` `hooks` (Gemini CLI) entries only. Packaging and installing
Codex plugin-provided hooks or MCP servers is tracked separately in
[issue #14](https://github.com/omry/agent-skill-installer/issues/14).

You can check a config file directly from Python:

```bash
python -c 'from agent_skill_installer import load_installer_config; load_installer_config("agent-skill-installer.yaml")'
```

## Local Testing

From a repository or directory that contains `SKILL.md` or `skill/SKILL.md`,
run:

```bash
agent-skill-installer --no-ui install \
  --skill-path . \
  --editable \
  --agent codex \
  --scope dir \
  --repo \
  --target-dir /path/to/test-repo
```

Then inspect `/path/to/test-repo/.codex/skills/<skill_name>` and, if Codex
instructions are configured, `/path/to/test-repo/AGENTS.md`. Local installs
default to symlinks, so edits to
the source skill directory are immediately visible from the installed skill
path. Use `--copy` when you want to test the exact copied snapshot an installer
would leave behind.

Uninstall after testing:

```bash
agent-skill-installer --no-ui uninstall \
  --skill-name my-skill \
  --agent codex \
  --scope dir \
  --repo \
  --target-dir /path/to/test-repo
```

## GitHub Installs

For GitHub distribution without PyPI, publish the same skill directory in a
repository. The installer can install from repository root, from `skill/`, or
from an explicit tree path:

```bash
agent-skill-installer --no-ui install \
  --github-url https://github.com/OWNER/REPO/tree/main/skill \
  --agent all \
  --scope global
```

Use the [Packaging](packaging.md) guide when you want to ship the skill inside a
Python wheel. Use [API And Wrapper CLI](api-and-wrapper-cli.md) when you want to
expose a custom installer command or call the installer from Python code.
