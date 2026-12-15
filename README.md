# Agent Stuff Installer (ASI)

|  | Description |
| --- | --- |
| Project | [![PyPI version](https://badge.fury.io/py/asi-tool.svg)](https://badge.fury.io/py/asi-tool)[![Downloads](https://pepy.tech/badge/asi-tool/month)](https://pepy.tech/project/asi-tool) [![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://pypi.org/project/asi-tool/) [![License](https://img.shields.io/pypi/l/asi-tool.svg)](https://github.com/omry/asi/blob/main/LICENSE) |
| Status | [![CI](https://github.com/omry/asi/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/omry/asi/actions/workflows/ci.yml) [![Publish](https://github.com/omry/asi/actions/workflows/publish.yml/badge.svg)](https://github.com/omry/asi/actions/workflows/publish.yml) |
| Docs and support | [![Zulip chat](https://img.shields.io/badge/chat-Zulip-2e77d0?logo=zulip)](https://hydra-framework.zulipchat.com/#narrow/channel/agent-skill-installer) |

**Agent Skill Installer is now Agent Stuff Installer (ASI).** The new name
reflects plans to expand beyond skills. Near-term goals include installing
agent plugins and managing `AGENTS.md` instruction files.

Starting with 0.8.0, use the shorter `asi` command in place of
`agent-skill-installer`. The old command still works but is deprecated.

ASI installs, lists, and removes skills for Codex, Claude Code, Gemini CLI,
and Antigravity. Install from a local directory, a GitHub repository, PyPI, or
a wheel file. Skills can include companion packages with native binaries.

Install globally or in a directory. Add `--repo` to target the root of a Git
or Sapling repository. ASI tracks the files and integrations it manages so you
can upgrade or uninstall a skill later.

ASI installs raw agent skills: directories containing `SKILL.md`. A Codex
plugin is a separate distribution format identified by
`.codex-plugin/plugin.json`; it can also bundle MCP servers, apps, hooks, and
other plugin metadata. ASI does not install Codex plugins as plugins. Use
[Codex's plugin workflow](https://developers.openai.com/codex/plugins/build)
when those plugin-level features are required.

### Agent targets

Gemini CLI and Antigravity integrations are **experimental**. Antigravity has
had limited manual testing; Gemini CLI has not yet had manual testing. Verify
the installed skills, discoverability, and hooks in the agent before relying
on them.

Use one target, a comma-separated list, or `--agent all`:

| Target | Directory discovery | Global discovery | Runtime hooks |
| --- | --- | --- | --- |
| `codex` | `.codex/skills` and `AGENTS.md` | `~/.codex/skills` and `~/.codex/AGENTS.md` | `.codex/hooks.json` |
| `claude` | `.claude/skills` and `CLAUDE.md` | `~/.claude/skills` and `~/.claude/CLAUDE.md` | Not installed |
| `gemini` (experimental) | `.gemini/skills` and `GEMINI.md` | `~/.gemini/skills` and `~/.gemini/GEMINI.md` | `.gemini/settings.json` |
| `antigravity` (experimental) | `.agents/skills` and `.agents/rules/*.md` | `~/.gemini/config/skills` and `~/.gemini/config/rules/*.md` | `.agents/hooks.json` |

Instructions files and rules are written only when the skill provides per-agent
`instructions` in its installer config.

The complete path matrix, target-home overrides, hook behavior, and uninstall
ownership rules are in [Installing Skills](docs/installing-skills.md). Skill
metadata and per-agent hook schemas are in [Authoring Skills](docs/authoring-skills.md).

## Install

```bash
python -m pip install asi-tool
```

Run `asi` to choose a source interactively or pass the source to `asi install`.

Upgrading from `agent-skill-installer`? Your installed skills stay in place.
The [migration guide](https://github.com/omry/asi/blob/main/docs/migration.md)
explains how to switch to `asi-tool` with pip, pipx, or uv and how to keep
older scripts working during the transition.

```bash
asi
asi install github://OWNER/REPO
asi install 'github://OWNER/REPO?ref=v1' --skill my-skill
asi install pypi://your-skill-package
asi install ./my-skill
```

![Interactive install source picker](https://raw.githubusercontent.com/omry/asi/main/docs/images/ui-install.png)

Use `--no-ui` for scripts:

```bash
asi --no-ui install ./my-skill \
  --editable \
  --agent codex \
  --scope dir \
  --repo
```

Add [`--dry-run`](docs/installing-skills.md#preview-an-install) to preview a
local directory or wheel without changing the target or running builds.

Run [`asi list`](docs/installing-skills.md#list-installed-skills) to see
ASI-managed skills across agents. Use `asi --verbose list my-skill` for
installed paths and source details, or `asi list --json` for scripts.

## Documentation

| Audience | Start here |
| --- | --- |
| Installing a skill | [Installing Skills](https://github.com/omry/asi/blob/main/docs/installing-skills.md) |
| Writing a skill directory or GitHub skill repo | [Authoring Skills](https://github.com/omry/asi/blob/main/docs/authoring-skills.md) |
| Publishing a skill on PyPI or with platform wheels | [Packaging](https://github.com/omry/asi/blob/main/docs/packaging.md) |
| Embedding the installer API or exposing a wrapper CLI | [API And Wrapper CLI](https://github.com/omry/asi/blob/main/docs/api-and-wrapper-cli.md) |
| Maintaining releases | [Maintainer Guide](https://github.com/omry/asi/blob/main/docs/maintainer-guide.md) |

## Examples

The [`examples/`](https://github.com/omry/asi/blob/main/examples/README.md) directory contains runnable integrations:

- `examples/demo-installer/` is a complete Python package that carries a bundled
  skill and exposes a project-specific wrapper command.
- `examples/wheel-skill/` shows how to install a skill from a local wheel.
- `examples/api-install/` shows direct Python API usage without a wrapper
  console script.
