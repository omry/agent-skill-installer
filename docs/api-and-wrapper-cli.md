# API And Wrapper CLI

This guide is for maintainers who want to expose a project-specific installer
command or use the installer from Python. To publish a skill as a Python
package, including platform-specific wheel layouts, see
[Packaging](packaging.md).

Gemini CLI and Antigravity integrations are **experimental**, including when
used through the Python API or a wrapper CLI. See
[Installing Skills](installing-skills.md) for their testing status.

## Optional Wrapper CLI

A package may expose its own installer command for branded UX, custom defaults,
or direct integration with the shared installer UI. In that case, add a runtime
dependency and delegate to `agent_skill_installer.cli.main`.

```toml
[project]
name = "your-skill-package"
version = "1.2.3"
dependencies = [
  "agent-skill-installer>=0.1.0",
]

[project.scripts]
your-skill-package = "your_skill_package.cli:main"
```

Example `src/your_skill_package/cli.py`:

```python
from __future__ import annotations

from agent_skill_installer import SkillProject
from agent_skill_installer.cli import main as installer_main

from . import __version__


PROJECT = SkillProject(
    package_name="your-skill-package",
    import_name="your_skill_package",
    version=__version__,
    skill_name="your-skill-package",
    description="Use this skill for my project workflows.",
    bundled_skill_path="skill",
)


def main(argv=None) -> int:
    return installer_main(argv, project=PROJECT)
```

Wrapper commands open the text UI by default when they run in an interactive
terminal and the command is missing required choices such as the target agent or
scope. Pass `--no-ui` to disable the UI and require a complete noninteractive
command:

```bash
your-skill-package --no-ui install --agent codex --scope dir --repo
```

For wrapper commands, `--pypi` installs from the wrapper project's PyPI package
and lets pip resolve the compatible wheel:

```bash
your-skill-package --no-ui install --pypi --agent codex --scope dir --repo
```

Use `--pypi-version VERSION` only when you need an exact wrapper-project
version:

```bash
your-skill-package --no-ui install --pypi-version 1.2.3 --agent codex --scope dir --repo
```

Important `SkillProject` fields:

| Field | Purpose |
| --- | --- |
| `package_name` | Distribution name and internal install-manifest ownership name. Usually the PyPI project name. |
| `import_name` | Import package that contains the bundled skill files. |
| `version` | Version recorded in install manifests and shown by wrapper CLIs. Keep it aligned with the package version. |
| `skill_name` | Installed skill directory name and default discoverability trigger. |
| `description` | Skill description for selection lists; not copied into agent instructions. |
| `bundled_skill_path` | Package-relative bundled skill directory. Required for packaged skill resources unless `bundled_skill_source` is set. |
| `bundled_skill_source` | Optional filesystem directory for tests or custom development tooling. |
| `pypi_project_name` | Optional PyPI project name when it differs from `package_name`. |
| `installer_config` | Optional `InstallerConfig` with per-agent `instructions` and runtime hooks. Instructions blocks require an explicit per-agent config. |
| `manifest_package_aliases` | Optional old package names accepted when migrating existing installs. |
| `declared_skill_name` | Optional name declared in `SKILL.md` frontmatter. Leave unset; the installer reads it from the bundled payload and warns when it disagrees with `skill_name`. |
| `marker_slug_override` | Optional discoverability marker slug for preserving hook markers during renames. |

The former `hook_blocks` field is removed. Provide per-agent `instructions`
in `agent-skill-installer.yaml` or `installer_config` instead.

## Python API

Applications, tests, or custom automation can import `Installer` directly:

```python
from agent_skill_installer import Installer, SkillProject

PROJECT = SkillProject(
    package_name="your-skill-package",
    import_name="your_skill_package",
    version="1.2.3",
    skill_name="your-skill-package",
    description="Use this skill for my project workflows.",
    bundled_skill_path="skill",
)

installer = Installer(PROJECT)
installer.install(["codex"], "global")
installer.install(["claude"], "repo")
installer.uninstall(["codex"], "global")
```

Runtime hooks are opt-in for Codex, Gemini CLI, and Antigravity. Pass
`enable_codex_hooks=True`, `enable_gemini_hooks=True`, or
`enable_antigravity_hooks=True` when installing a project that declares hooks
for that agent. All three default to `False`, matching non-interactive CLI
installs. Interactive CLI and text UI installs ask for approval with No as
the default. Codex also requires its native `/hooks` trust review.

The `bundled_skill_path` value is explicit: in the example above, bundled
installs read skill files from `your_skill_package/skill` inside the project
package. Tests or development tools can point `bundled_skill_source` at a
filesystem directory instead:

```python
from pathlib import Path

PROJECT = SkillProject(
    package_name="api-demo-agent-skill",
    import_name="api_demo_agent_skill",
    version="0.1.0",
    skill_name="api-demo-agent-skill",
    description="Use this API demo skill.",
    bundled_skill_source=Path("skill"),
)
```

The API also exposes inspection helpers through `Installer`:

```python
installer.discover_managed_installations()
installer.inspect_installations()
installer.published_pypi_versions()
```

See [`examples/demo-installer/`](../examples/demo-installer/) for a wrapper CLI
and [`examples/api-install/`](../examples/api-install/) for direct API usage.

## Replace An Installed Skill

`Installer(project).install(..., replace_skill="old-name")` explicitly authorizes
replacement of that ASI-managed installation by `project.skill_name` in the
selected targets. API calls do not prompt. The old name must differ from the
new name, every selected target must contain the old owned installation, and
the destination must be unused. Runtime-hook approval remains separate.

Wrapper CLIs accept `--replace-skill OLD`. Interactive CLI and text UI installs
ask for confirmation; unattended installs also require `--confirm-replacement`.
See [replacement behavior and examples](installing-skills.md#replace-an-installed-skill-under-a-new-name).
