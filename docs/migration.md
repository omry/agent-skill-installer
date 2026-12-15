# Migrating to Agent Stuff Installer

Starting with 0.8.0, install `asi-tool` and run `asi`. You can keep existing skills
in place. ASI still reads their manifests, `agent-skill-installer.yaml` and
`~/.agent-skill-installer/recent-installations.json`.

## pip

If you still need the old command or imports, upgrade the compatibility
package in the same Python environment. It installs the matching `asi-tool`
version and provides the old interface.

```bash
python -m pip install --upgrade agent-skill-installer
asi list
```

While both packages are installed, upgrade them together through the command
above. Once all scripts and dependencies use the new names, remove the wrapper
and manage `asi-tool` directly.

```bash
python -m pip uninstall agent-skill-installer
python -m pip install --upgrade asi-tool
python -m pip check
```

## pipx and uv

These tools use isolated environments. Install `asi-tool` directly to expose
`asi` on your PATH. Use the same tool you used for the original installation.
Keep the old tool until you finish migrating scripts.

```bash
pipx install asi-tool
asi list
# After migration
pipx uninstall agent-skill-installer
```

```bash
uv tool install asi-tool
asi list
# After migration
uv tool uninstall agent-skill-installer
```

## Scripts and Python packages

For example, change `agent-skill-installer install --skill-path demo` to
`asi install ./demo`. See the [flag conversion table](installing-skills.md#migrating-existing-scripts).
The old command warns on stderr each time it runs.

Replace the Python dependency with `asi-tool>=0.8.0` and change imports
from `agent_skill_installer` to `asi_tool`, including submodules.

```python
from asi_tool import Installer, SkillProject
from asi_tool.cli import main
```

The compatibility imports emit a Python `DeprecationWarning`. Use
`python -Wd` to see these warnings during migration.

## Pinning the old interface

A future release will stop running the legacy command and raise `ImportError`
for legacy imports. We will announce the last compatible version before that
change. Older releases will remain on PyPI. Installed versions do not expire.

To stay on the 0.8.0 compatibility pair, pin the wrapper. Its dependency pins
the matching core automatically.

```bash
python -m pip install 'agent-skill-installer==0.8.0'
```

If you also declare `asi-tool` directly, pin it to the same version.

## Development checkouts

If you installed an unreleased checkout that already provided `asi`, uninstall
that editable package before installing the split projects. Run these commands
from the repository root in your development environment.

```bash
python -m pip uninstall agent-skill-installer
python -m pip install -e . -e ./legacy
```

If upgrading the old checkout removed the `asi` executable, reinstall the
core with `python -m pip install --no-deps -e .` to restore it.
