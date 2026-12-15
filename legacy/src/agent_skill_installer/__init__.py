"""Compatibility imports for applications using the original package name."""

from importlib import import_module
import sys
import warnings

from asi_tool import *  # noqa: F403
from asi_tool import __all__, __version__

warnings.warn(
    "agent_skill_installer is deprecated. Depend on asi-tool and import asi_tool.",
    DeprecationWarning,
)

# Keep class identities intact even when callers mix old and new imports.
for _name in (
    "agent_configs", "agent_configs.antigravity", "agent_configs.claude",
    "agent_configs.codex", "agent_configs.common", "agent_configs.gemini",
    "cli", "config", "installer", "revisions",
):
    _module = import_module(f"asi_tool.{_name}")
    sys.modules[f"{__name__}.{_name}"] = _module
    if "." not in _name:
        globals()[_name] = _module
