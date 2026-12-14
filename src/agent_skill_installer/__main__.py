from __future__ import annotations

import argparse
from dataclasses import replace
from email.parser import Parser
import json
import shlex
import sys
import tempfile
import urllib.parse
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Sequence

from packaging.requirements import InvalidRequirement, Requirement

from . import __version__
from .cli import (
    AGENT_LABELS,
    BackRequested,
    PROMPT_BACK,
    Prompter,
    SCOPE_LABELS,
    TARGET_ALL,
    TextualPrompter,
    UsageError as CliUsageError,
    codex_hook_consent,
    replacement_consent,
    antigravity_hook_consent,
    agent_arg_from_values,
    gemini_hook_consent,
    print_results,
    selected_agents_from_values,
    target_choices,
)
from .config import (
    CONFIG_FILE_NAME,
    InstallerConfig,
    InstallerConfigError,
    load_installer_config,
    load_installer_config_text,
)
from .installer import (
    AGENTS,
    GithubSource,
    Installer,
    InstallerError,
    InstallResult,
    InstallationStatus,
    Revision,
    SkillProject,
    StagedInstall,
    TargetSpec,
    cleanup_staged_installs,
    commit_staged_installs,
    build_pypi_wheel,
    declared_skill_name,
    default_repo_path,
    discover_managed_installations,
    discover_managed_installations_for_target,
    download_github_archive,
    emit_warnings,
    find_repo_root,
    github_archive_relative_path,
    install_warnings,
    local_skill_source_for_candidate,
    missing_parent_dirs,
    normalize_agents,
    parse_github_url,
    read_manifest,
    replacement_installation,
    remove_created_dirs,
    resolve_repo_root,
    resolve_target_directory,
    running_on_tty,
    split_source_url,
    stage_install_target,
    target_spec,
    validate_install_source_selection,
    wheel_metadata_entry,
)
from .preview import preview_install
from .revisions import extract_snapshot, github_commit, local_revision


CLI_NAME = "asi"
GENERIC_IMPORT_NAME = "agent_skill_installer"
RECENT_STATE_DIR_NAME = ".agent-skill-installer"
RECENT_INSTALLS_FILE_NAME = "recent-installations.json"
RECENT_PYPI_LIMIT = 10
RECENT_PYPI_KEY = "pypi_packages"
RECENT_GITHUB_KEY = "github_urls"
VALIDATED_PYPI_FIELDS = [
    "_validated_pypi_package",
    "_validated_pypi_requirement",
    "_validated_pypi_version",
    "_validated_pypi_wheel_path",
    "_validated_pypi_project",
    "_validated_pypi_projects",
    "_validated_pypi_temp_dir",
]
VALIDATED_WHEEL_FIELDS = [
    "_validated_wheel_file",
    "_validated_wheel_project",
    "_validated_wheel_projects",
]
VALIDATED_GITHUB_FIELDS = [
    "_validated_github_source",
    "_validated_github_archive_path",
    "_validated_github_project",
    "_validated_github_projects",
    "_validated_github_temp_dir",
]
INSTALL_SOURCE_FIELDS = [
    "_selected_install_source",
    "pypi_package",
    "pypi_version",
    "wheel_file",
    "github_url",
    "github_ref",
    "github_path",
    "skill_path",
    "editable",
    "src_skills",
    "all_src_skills",
    "renames",
    "dst_skill",
    *VALIDATED_PYPI_FIELDS,
    *VALIDATED_WHEEL_FIELDS,
    *VALIDATED_GITHUB_FIELDS,
]
TARGET_FIELDS = [
    "agent",
    "scope",
    "repo_target",
    "repo",
    "codex_home",
    "claude_home",
    "gemini_home",
    "antigravity_home",
]
UNINSTALL_FIELDS = [
    "skill_name",
    "package_name",
    "agent",
    "scope",
    "repo_target",
    "repo",
    "uninstall_statuses",
]
COMMAND_FIELDS = [
    "command",
    *INSTALL_SOURCE_FIELDS,
    *TARGET_FIELDS,
    *UNINSTALL_FIELDS,
]
SOURCE_SKILL_ALL = "__agent_skill_installer_all_source_skills__"
PromptStep = Callable[[Sequence[str], Callable[[], object]], object]


class UsageError(Exception):
    pass


def generic_project() -> SkillProject:
    return SkillProject(
        package_name="agent-skill-installer",
        import_name=GENERIC_IMPORT_NAME,
        version=__version__,
        skill_name="agent-skill-installer",
        cli_name=CLI_NAME,
        description="Install and uninstall agent skills.",
        installer_config=InstallerConfig(),
    )


def build_parser() -> argparse.ArgumentParser:
    parser, _, _ = command_parsers(CLI_NAME, scopes=("global", "dir"))
    return parser


def command_parsers(prog: str, *, scopes: Sequence[str]):
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Install or uninstall agent skills from generic sources.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--no-ui",
        action="store_true",
        help="Disable the interactive text UI.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show installed skill, source, and hook paths.",
    )
    subparsers = parser.add_subparsers(dest="command")

    install = subparsers.add_parser("install", help="Install a skill.")
    add_target_args(install, scopes)
    install.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview a local directory or wheel without writing files or running builds.",
    )
    install.add_argument(
        "--replace-skill", metavar="OLD",
        help="Replace this explicitly named ASI-managed installation after confirmation.",
    )
    install.add_argument(
        "--confirm-replacement", action="store_true",
        help="Confirm removal of the installation named by --replace-skill.",
    )
    install.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing unowned skill directory.",
    )
    install.add_argument(
        "--enable-codex-hooks",
        action="store_true",
        help=(
            "Enable Codex runtime hooks. Non-interactive installs skip new "
            "Codex hooks unless this flag is set."
        ),
    )
    install.add_argument(
        "--enable-gemini-hooks",
        action="store_true",
        help=(
            "Enable Gemini runtime hooks. Non-interactive installs skip new "
            "Gemini hooks unless this flag is set."
        ),
    )
    install.add_argument(
        "--enable-antigravity-hooks",
        action="store_true",
        help=(
            "Enable Antigravity runtime hooks. Non-interactive installs skip "
            "new Antigravity hooks unless this flag is set."
        ),
    )
    install.add_argument(
        "--dst-skill",
        dest="dst_skill",
        help="Install the single selected source skill under this name.",
    )
    install.add_argument(
        "--skill",
        dest="src_skills",
        action="append",
        metavar="NAME",
        help="Include this source skill. Repeat to include more than one.",
    )
    install.add_argument(
        "--all-src-skills",
        action="store_true",
        help="Install every discovered source skill, including future additions.",
    )
    install.add_argument(
        "--rename",
        dest="renames",
        action="append",
        metavar="SRC:DST",
        help="Include source skill SRC and install it as DST. Repeatable.",
    )
    source = install.add_mutually_exclusive_group()
    source.add_argument(
        "source",
        nargs="?",
        metavar="SOURCE",
        help=("github://OWNER/REPO[/PATH]?ref=REF, pypi://PACKAGE?version=VERSION, "
              "a GitHub URL, ./path, file:PATH, or a .whl file."),
    )
    install.add_argument(
        "--rev",
        help="Copy a committed Git or Sapling revision of a local repository.",
    )
    install.add_argument(
        "--build-from-source",
        action="store_true",
        help="Run declared companion builds from the selected GitHub or --rev snapshot.",
    )
    local_mode = install.add_mutually_exclusive_group()
    local_mode.add_argument(
        "--editable",
        dest="editable",
        action="store_true",
        default=None,
        help=(
            "Symlink local installs to the source directory. "
            "This is the local default unless --rev is given."
        ),
    )
    local_mode.add_argument(
        "--copy",
        dest="editable",
        action="store_false",
        default=None,
        help="Copy local installs instead of symlinking them.",
    )

    uninstall = subparsers.add_parser("uninstall", help="Uninstall a skill.")
    add_target_args(uninstall, scopes)
    uninstall.add_argument(
        "--skill-name",
        help="Installed skill directory name to remove.",
    )

    if prog == CLI_NAME:
        listing = subparsers.add_parser(
            "list",
            help="List ASI-managed skills.",
            description=(
                "List ASI-managed skills in agent homes, the current directory, "
                "and the enclosing repository. --target-dir or --repo selects "
                "only that directory or repository root."
            ),
        )
        add_target_args(listing, scopes)
        listing.add_argument("skill_name", nargs="?", metavar="NAME", help="Exact installed name.")
        listing.add_argument("--json", action="store_true", help="Print a JSON array.")

    return parser, install, source


def add_target_args(parser: argparse.ArgumentParser, scopes: Sequence[str]) -> None:
    parser.add_argument(
        "--agent",
        metavar="AGENT[,AGENT...]",
        help=(
            "Agent integration to target: codex, claude, gemini, antigravity, "
            "or all. Gemini CLI and Antigravity integrations are experimental."
        ),
    )
    parser.add_argument(
        "--scope",
        choices=scopes,
        help="Install location scope: global agent config home or a directory.",
    )
    parser.add_argument(
        "--target-dir",
        dest="repo",
        metavar="PATH",
        type=Path,
        help="Directory to use with --scope dir. Defaults to cwd.",
    )
    parser.add_argument(
        "--repo",
        dest="repo_target",
        action="store_true",
        help="With --scope dir, resolve and require a Git/Sapling repository root.",
    )
    parser.add_argument(
        "--codex-home",
        type=Path,
        help="Codex home directory for global scope. Defaults to ~/.codex.",
    )
    parser.add_argument(
        "--claude-home",
        type=Path,
        help="Claude Code home directory for global scope. Defaults to ~/.claude.",
    )
    parser.add_argument(
        "--gemini-home",
        type=Path,
        help="Gemini CLI home directory for global scope. Defaults to ~/.gemini.",
    )
    parser.add_argument(
        "--antigravity-home",
        type=Path,
        help=(
            "Antigravity home directory for global scope. "
            "Defaults to ~/.gemini/config."
        ),
    )
    parser.add_argument("--home", type=Path, help=argparse.SUPPRESS)


def command_choices() -> list[dict[str, str]]:
    return [
        {"name": "Install", "value": "install"},
        {"name": "Uninstall", "value": "uninstall"},
    ]


def install_source_choices() -> list[dict[str, str]]:
    local_choice = {
        "name": (
            "Local repo or skill directory (development mode)"
            if local_development_source() is not None
            else "Local repo or skill directory"
        ),
        "value": "local",
    }
    remote_choices = [
        {
            "name": "PyPI package wheel",
            "value": "pypi",
        },
        {
            "name": "Local wheel file",
            "value": "wheel",
        },
        {
            "name": "GitHub repository URL",
            "value": "github",
        },
    ]
    if local_development_source() is not None:
        return [local_choice, *remote_choices]
    return [*remote_choices, local_choice]


def local_install_mode_choices() -> list[dict[str, str]]:
    return [
        {
            "name": "Editable symlink (reflect source changes immediately)",
            "value": "editable",
        },
        {
            "name": "Copy files (snapshot of the current source)",
            "value": "copy",
        },
    ]


def scope_choices() -> list[dict[str, str]]:
    return [
        {"name": "Agent config directory", "value": "global"},
        {"name": "Current repository directory", "value": "repo"},
        {"name": "Directory", "value": "specific"},
    ]


def quote_command(parts: list[object]) -> str:
    return " ".join(shlex.quote(str(part)) for part in parts)


def normalize_args_scope(args: argparse.Namespace) -> None:
    if getattr(args, "scope", None) == "repo":
        args.scope = "dir"
        args.repo_target = True


def local_source_args(path: Path, *, wheel: bool) -> list[str]:
    text = str(path)
    if not path.is_absolute() and not text.startswith((".", "~/")):
        text = f"./{text}"
    # A trailing slash keeps a directory named *.whl unambiguously local.
    if not wheel and text.endswith(".whl"):
        return [text + "/"]
    if wheel and not text.endswith(".whl"):
        return ["--wheel-file", text]
    return [text]


def build_no_ui_command(args: argparse.Namespace) -> str | None:
    normalize_args_scope(args)
    command = getattr(args, "command", None)
    if command not in {"install", "uninstall"}:
        return None

    parts: list[object] = [CLI_NAME, "--no-ui", command]
    if command == "install":
        if getattr(args, "dry_run", False):
            parts.append("--dry-run")
        if getattr(args, "enable_codex_hooks", False):
            parts.append("--enable-codex-hooks")
        if getattr(args, "enable_gemini_hooks", False):
            parts.append("--enable-gemini-hooks")
        if getattr(args, "enable_antigravity_hooks", False):
            parts.append("--enable-antigravity-hooks")
        if getattr(args, "replace_skill", None) is not None:
            parts.extend(["--replace-skill", args.replace_skill])
        if getattr(args, "confirm_replacement", False):
            parts.append("--confirm-replacement")
        if getattr(args, "force", False):
            parts.append("--force")
        if getattr(args, "build_from_source", False):
            parts.append("--build-from-source")
        if getattr(args, "skill_path", None) is not None:
            parts.extend(local_source_args(args.skill_path, wheel=False))
            if getattr(args, "rev", None) is not None:
                parts.extend(["--rev", args.rev])
            if getattr(args, "editable", None) is True:
                parts.append("--editable")
            elif getattr(args, "editable", None) is False:
                parts.append("--copy")
        elif getattr(args, "github_url", None):
            parts.append(args.github_url.strip(" \t\r\n"))
            if getattr(args, "github_ref", None):
                parts.extend(["--github-ref", args.github_ref])
            if getattr(args, "github_path", None):
                parts.extend(["--github-path", args.github_path])
        elif getattr(args, "pypi_package", None):
            requirement = pypi_package_requirement(args)
            name, pin, version = requirement.partition("==")
            if pin and "," not in requirement and not version.startswith("="):
                requirement = f"{name}?version={urllib.parse.quote(version)}"
            parts.append(f"pypi://{requirement}")
        elif getattr(args, "wheel_file", None) is not None:
            parts.extend(local_source_args(args.wheel_file, wheel=True))
        else:
            return None
        for src_skill in getattr(args, "src_skills", None) or []:
            parts.extend(["--skill", src_skill])
        if getattr(args, "all_src_skills", False):
            parts.append("--all-src-skills")
        for rename in getattr(args, "renames", None) or []:
            parts.extend(["--rename", rename])
        dst_skill = getattr(args, "dst_skill", None)
        if dst_skill:
            parts.extend(["--dst-skill", dst_skill])

    skill_name = getattr(args, "skill_name", None)
    if command == "uninstall" and not skill_name:
        return None
    if skill_name:
        parts.extend(["--skill-name", skill_name])
    if command == "install" and (
        skill_name
        or getattr(args, "github_ref", None)
        or getattr(args, "github_path", None)
        or "--wheel-file" in parts
    ):
        # Only the old command can replay an explicit legacy option.
        parts[0] = "agent-skill-installer"
    agent = getattr(args, "agent", None) or TARGET_ALL
    repo_target = bool(getattr(args, "repo_target", False))
    scope = getattr(args, "scope", None) or ("dir" if repo_target else "global")
    parts.extend(["--agent", agent, "--scope", scope])
    if scope == "dir" and repo_target:
        parts.append("--repo")
    if scope == "dir" and getattr(args, "repo", None) is not None:
        parts.extend(["--target-dir", args.repo])
    if scope == "global":
        if getattr(args, "codex_home", None) is not None:
            parts.extend(["--codex-home", args.codex_home])
        if getattr(args, "claude_home", None) is not None:
            parts.extend(["--claude-home", args.claude_home])
        if getattr(args, "gemini_home", None) is not None:
            parts.extend(["--gemini-home", args.gemini_home])
        if getattr(args, "antigravity_home", None) is not None:
            parts.extend(["--antigravity-home", args.antigravity_home])
    return quote_command(parts)


def ensure_arg_defaults(args: argparse.Namespace) -> None:
    for name, value in {
        "force": False,
        "dry_run": False,
        "replace_skill": None,
        "enable_codex_hooks": False,
        "enable_gemini_hooks": False,
        "enable_antigravity_hooks": False,
        "skill_name": None,
        "pypi_package": None,
        "pypi_version": None,
        "wheel_file": None,
        "github_url": None,
        "github_ref": None,
        "github_path": None,
        "skill_path": None,
        "rev": None,
        "build_from_source": False,
        "editable": None,
        "src_skills": None,
        "all_src_skills": False,
        "renames": None,
        "dst_skill": None,
        "agent": None,
        "scope": None,
        "repo_target": False,
        "repo": None,
        "codex_home": None,
        "claude_home": None,
        "gemini_home": None,
        "antigravity_home": None,
        "home": None,
        "verbose": False,
        "package_name": None,
        "uninstall_statuses": None,
        "_selected_install_source": None,
    }.items():
        if not hasattr(args, name):
            setattr(args, name, value)


def copy_args(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(**vars(args))


def selected_install_source(args: argparse.Namespace) -> str | None:
    sources = [
        ("pypi", getattr(args, "pypi_package", None) is not None),
        ("wheel", getattr(args, "wheel_file", None) is not None),
        ("github", getattr(args, "github_url", None) is not None),
        ("local", getattr(args, "skill_path", None) is not None),
    ]
    selected = [name for name, enabled in sources if enabled]
    if len(selected) == 1:
        return selected[0]
    remembered = getattr(args, "_selected_install_source", None)
    if not selected and remembered in {"pypi", "wheel", "github", "local"}:
        return remembered
    return None


def install_source_count(args: argparse.Namespace) -> int:
    return sum(
        value is not None
        for value in (
            getattr(args, "pypi_package", None),
            getattr(args, "wheel_file", None),
            getattr(args, "github_url", None),
            getattr(args, "skill_path", None),
        )
    )


def clear_install_sources(args: argparse.Namespace) -> None:
    args._selected_install_source = None
    args.pypi_package = None
    args.pypi_version = None
    args.wheel_file = None
    args.github_url = None
    args.github_ref = None
    args.github_path = None
    args.skill_path = None
    args.editable = None


def local_development_source() -> tuple[Path, Path] | None:
    return local_skill_source_for_candidate(default_repo_path())


def default_skill_path() -> Path:
    source = local_development_source()
    if source is not None:
        return source[1]
    candidate = default_repo_path() / "skill"
    return candidate if candidate.exists() else default_repo_path()


def default_wheel_file() -> Path:
    dist_dir = default_repo_path() / "dist"
    wheels = sorted(dist_dir.glob("*.whl")) if dist_dir.is_dir() else []
    if wheels:
        return wheels[-1]
    return dist_dir


def preview_skill_path() -> Path:
    source = local_development_source()
    if source is None:
        return Path("./skill")
    skill_path = source[1]
    try:
        relative = skill_path.relative_to(default_repo_path())
    except ValueError:
        return skill_path
    return Path(".") if relative == Path(".") else relative


def local_summary_path(path: Path | None) -> Path:
    source_path = path or default_skill_path()
    try:
        return source_path.expanduser().resolve()
    except (RuntimeError, ValueError):
        return source_path


def preview_command(
    args: argparse.Namespace,
    **updates: object,
) -> str | None:
    preview_args = copy_args(args)
    for name, value in updates.items():
        setattr(preview_args, name, value)
    normalize_args_scope(preview_args)
    return build_no_ui_command(preview_args)


def editable_from_mode(mode: object | None) -> bool | None:
    if mode is None:
        return None
    if isinstance(mode, bool):
        return mode
    value = str(mode)
    if value == "editable":
        return True
    if value == "copy":
        return False
    return None


def preview_source_command(
    args: argparse.Namespace,
    source: object,
) -> str | None:
    preview_args = copy_args(args)
    clear_install_sources(preview_args)
    preview_args.command = "install"
    source_name = str(source)
    if source_name == "local":
        preview_args.skill_path = preview_skill_path()
    return build_no_ui_command(preview_args)


def preview_command_choice(
    args: argparse.Namespace,
    command: object,
) -> str | None:
    preview_args = copy_args(args)
    preview_args.command = str(command)
    if preview_args.command == "install":
        if install_source_count(preview_args) == 0:
            if local_development_source() is not None:
                preview_args.skill_path = preview_skill_path()
        preview_args.agent = preview_args.agent or TARGET_ALL
        preview_args.scope = preview_args.scope or "global"
    elif preview_args.command == "uninstall":
        preview_args.agent = preview_args.agent or TARGET_ALL
        preview_args.scope = preview_args.scope or "global"
    return build_no_ui_command(preview_args)


def install_decision_summary(
    args: argparse.Namespace,
    *,
    command: object | None = None,
    source: object | None = None,
    pypi_package: object | None = None,
    pypi_version: object | None = None,
    github_url: object | None = None,
    github_ref: object | None = None,
    wheel_file: object | None = None,
    skill_path: object | None = None,
    editable: object | None = None,
    agent: object | None = None,
    scope: object | None = None,
    repo: object | None = None,
) -> str | None:
    selected_command = (
        str(command)
        if command is not None
        else getattr(args, "command", None)
    )
    if selected_command == "uninstall":
        return "Uninstalling a skill"
    if selected_command != "install":
        return None

    if (
        source is None
        and pypi_package is None
        and pypi_version is None
        and wheel_file is None
        and github_url is None
        and github_ref is None
        and skill_path is None
        and editable is None
        and selected_install_source(args) is None
    ):
        return "Installing a skill"

    lines = [
        install_source_summary(
            args,
            source=source,
            pypi_package=pypi_package,
            pypi_version=pypi_version,
            wheel_file=wheel_file,
            github_url=github_url,
            github_ref=github_ref,
            skill_path=skill_path,
            editable=editable,
        )
    ]
    target_line = install_target_summary(
        args,
        agent=agent,
        scope=scope,
        repo=repo,
    )
    if target_line:
        lines.append(target_line)
    return "\n".join(lines)


def install_source_summary(
    args: argparse.Namespace,
    *,
    source: object | None = None,
    pypi_package: object | None = None,
    pypi_version: object | None = None,
    github_url: object | None = None,
    github_ref: object | None = None,
    wheel_file: object | None = None,
    skill_path: object | None = None,
    editable: object | None = None,
) -> str:
    selected_source = (
        str(source)
        if source is not None
        else selected_install_source(args)
    )
    if selected_source is None:
        selected_source = "local" if local_development_source() is not None else "pypi"
    if selected_source == "pypi":
        package = summary_value(
            pypi_package,
            getattr(args, "pypi_package", None),
            fallback="",
        )
        version = summary_value(
            pypi_version,
            getattr(args, "pypi_version", None),
            fallback="",
        )
        if not package:
            return "Installing from PyPI"
        if version:
            return f"Installing PyPI package {package} {version}"
        return f"Installing PyPI package {package}"
    if selected_source == "github":
        url = summary_value(
            github_url,
            getattr(args, "github_url", None),
            fallback="",
        )
        if not url:
            return "Installing from GitHub"
        ref = summary_value(
            github_ref,
            getattr(args, "github_ref", None),
            github_summary_ref(
                url,
                getattr(args, "github_path", None),
            ),
            fallback="",
        )
        name = github_summary_name(
            url,
            getattr(args, "skill_name", None),
            getattr(args, "github_path", None),
        )
        if ref:
            return f"Installing {name} from GitHub {url} at {ref}"
        return f"Installing {name} from GitHub {url}"
    if selected_source == "wheel":
        path_value = (
            Path(str(wheel_file))
            if wheel_file is not None
            else getattr(args, "wheel_file", None)
        )
        if path_value is None:
            return "Installing from a local wheel file"
        try:
            wheel_path = Path(str(path_value)).expanduser()
        except (RuntimeError, ValueError):
            wheel_path = Path(str(path_value))
        return f"Installing from local wheel file {wheel_path}"
    if selected_source == "local":
        path_value = (
            Path(str(skill_path))
            if skill_path is not None
            else getattr(args, "skill_path", None)
        )
        if getattr(args, "rev", None):
            return f"Installing a copy from {path_value} at {args.rev}"
        source_path = local_summary_path(path_value)
        name = local_summary_name(source_path, getattr(args, "skill_name", None))
        explicit_editable = (
            editable_from_mode(editable)
            if editable is not None
            else getattr(args, "editable", None)
        )
        if explicit_editable is True:
            return f"Installing {name} as editable symlink from {source_path}"
        if explicit_editable is False:
            return f"Installing a copy of {name} from {source_path}"
        return f"Installing {name} from local path {source_path}"
    return "Installing a skill"


def summary_value(
    *values: object | None,
    fallback: str,
) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return fallback


def github_summary_name(
    url: str,
    skill_name: str | None,
    github_path: str | None,
) -> str:
    if skill_name:
        return skill_name
    try:
        source = parse_github_url(url, path=github_path)
    except InstallerError:
        return "skill"
    if source.path is not None and source.path.name:
        return source.path.name
    return source.repo


def github_summary_ref(
    url: str,
    github_path: str | None,
) -> str | None:
    try:
        return parse_github_url(url, path=github_path).version_label
    except InstallerError:
        return None


def local_summary_name(path: Path | None, skill_name: str | None) -> str:
    if skill_name:
        return skill_name
    if path is None:
        return "skill"
    if path.name:
        return path.name
    return "skill"


def install_target_summary(
    args: argparse.Namespace,
    *,
    agent: object | None = None,
    scope: object | None = None,
    repo: object | None = None,
) -> str | None:
    selected_agent = (
        str(agent)
        if agent is not None
        else getattr(args, "agent", None)
    )
    selected_scope = (
        str(scope)
        if scope is not None
        else getattr(args, "scope", None)
    )
    if not selected_agent or not selected_scope:
        return None
    repo_target = bool(getattr(args, "repo_target", False))

    try:
        agents = normalize_agents([selected_agent])
    except InstallerError:
        return None

    targets = [
        install_target_label(
            args,
            agent_name,
            selected_scope,
            repo=repo,
            repo_target=repo_target,
        )
        for agent_name in agents
    ]
    return f"Into {', '.join(targets)}"


def install_target_label(
    args: argparse.Namespace,
    agent_name: str,
    scope: str,
    *,
    repo: object | None = None,
    repo_target: bool = False,
) -> str:
    label = {
        "claude": "Claude",
        "gemini": "Gemini (experimental)",
    }.get(agent_name, AGENT_LABELS.get(agent_name, agent_name))
    if scope == "dir":
        repo_path = target_repo_path(args, repo)
        kind = "repository" if repo_target else "directory"
        return f"{label} {repo_path.name or kind}"
    if scope == "global":
        return f"{label} Global"
    return f"{label} {scope}"


def target_repo_path(
    args: argparse.Namespace,
    repo: object | None,
) -> Path:
    if repo is not None:
        return Path(str(repo))
    existing_repo = getattr(args, "repo", None)
    if existing_repo is not None:
        return Path(str(existing_repo))
    return repo_root_for_ui(args) or default_repo_path()


def recent_installations_path(home: Path | None = None) -> Path:
    base = (home or Path.home()).expanduser()
    return base / RECENT_STATE_DIR_NAME / RECENT_INSTALLS_FILE_NAME


def load_recent_state(home: Path | None = None) -> dict[str, object]:
    try:
        data = json.loads(recent_installations_path(home).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_recent_values(key: str, home: Path | None = None) -> list[str]:
    try:
        data = load_recent_state(home)
        values = data.get(key)
        if not isinstance(values, list):
            return []
        recent: list[str] = []
        for value in values:
            if not isinstance(value, str):
                continue
            item = value.strip()
            if item and item not in recent:
                recent.append(item)
            if len(recent) >= RECENT_PYPI_LIMIT:
                break
        return recent
    except Exception:
        return []


def remember_recent_value(
    key: str,
    value: str,
    *,
    home: Path | None = None,
) -> None:
    item = value.strip()
    if not item:
        return
    values = [
        existing
        for existing in load_recent_values(key, home)
        if existing != item
    ]
    values.insert(0, item)
    data = load_recent_state(home)
    data[key] = values[:RECENT_PYPI_LIMIT]
    try:
        path = recent_installations_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    except Exception:
        return


def load_recent_pypi_packages(home: Path | None = None) -> list[str]:
    return load_recent_values(RECENT_PYPI_KEY, home)


def remember_recent_pypi_package(
    package_name: str,
    *,
    home: Path | None = None,
) -> None:
    remember_recent_value(RECENT_PYPI_KEY, package_name, home=home)


def load_recent_github_urls(home: Path | None = None) -> list[str]:
    return load_recent_values(RECENT_GITHUB_KEY, home)


def remember_recent_github_url(
    github_url: str,
    *,
    home: Path | None = None,
) -> None:
    remember_recent_value(RECENT_GITHUB_KEY, github_url, home=home)


def recent_pypi_package_choices(
    args: argparse.Namespace,
) -> list[dict[str, str]]:
    return value_choices(load_recent_pypi_packages(getattr(args, "home", None)))


def recent_github_url_choices(
    args: argparse.Namespace,
) -> list[dict[str, str]]:
    return value_choices(load_recent_github_urls(getattr(args, "home", None)))


def value_choices(values: list[str]) -> list[dict[str, str]]:
    return [{"name": value, "value": value} for value in values]


def validate_pypi_skill_package(args: argparse.Namespace) -> None:
    requested_spec = args.pypi_package
    requested_package = pypi_package_name(args)
    requested_requirement = pypi_package_requirement(args)
    cleanup_validated_pypi_download(args)
    temp_dir = tempfile.TemporaryDirectory(
        prefix="agent-skill-installer-validate-pypi-"
    )
    try:
        wheel_path, version = build_pypi_wheel(
            package=requested_requirement,
            wheel_dir=Path(temp_dir.name),
        )
        projects = read_pypi_projects(
            args,
            wheel_path,
            version,
            pypi_project_name=requested_package,
        )
    except Exception:
        temp_dir.cleanup()
        raise
    args._validated_pypi_package = requested_spec
    args._validated_pypi_requirement = requested_requirement
    args._validated_pypi_version = version
    args._validated_pypi_wheel_path = wheel_path
    args._validated_pypi_project = projects[0]
    args._validated_pypi_projects = projects
    args._validated_pypi_temp_dir = temp_dir


def validate_selected_pypi_skill_package(
    args: argparse.Namespace,
    *,
    package: str,
    version: str | None,
) -> None:
    validation_args = copy_args(args)
    validation_args.pypi_package = package
    validation_args.pypi_version = version
    normalize_pypi_package_args(validation_args)
    validate_pypi_skill_package(validation_args)
    cleanup_validated_pypi_download(args)
    args.pypi_package = validation_args.pypi_package
    args.pypi_version = validation_args.pypi_version
    for name in VALIDATED_PYPI_FIELDS:
        setattr(args, name, getattr(validation_args, name))


def cleanup_validated_pypi_download(args: argparse.Namespace) -> None:
    temp_dir = getattr(args, "_validated_pypi_temp_dir", None)
    if temp_dir is not None:
        temp_dir.cleanup()
    for name in VALIDATED_PYPI_FIELDS:
        if hasattr(args, name):
            delattr(args, name)


def validated_pypi_download(
    args: argparse.Namespace,
) -> tuple[Path, list[SkillProject]] | None:
    if getattr(args, "_validated_pypi_package", None) != args.pypi_package:
        return None
    try:
        requirement = pypi_package_requirement(args)
    except UsageError:
        return None
    if getattr(args, "_validated_pypi_requirement", None) != requirement:
        return None
    wheel_path = getattr(args, "_validated_pypi_wheel_path", None)
    projects = getattr(args, "_validated_pypi_projects", None)
    if not isinstance(wheel_path, Path) or not wheel_path.is_file():
        return None
    if not isinstance(projects, list) or not all(
        isinstance(project, SkillProject) for project in projects
    ):
        return None
    return wheel_path, projects


def validated_pypi_version(args: argparse.Namespace) -> str | None:
    version = getattr(args, "_validated_pypi_version", None)
    return version if isinstance(version, str) and version else None


def validate_wheel_file(args: argparse.Namespace) -> None:
    wheel_path = args.wheel_file.expanduser().resolve()
    if not wheel_path.is_file():
        raise InstallerError(f"wheel file does not exist: {wheel_path}")
    projects = read_pypi_projects(args, wheel_path, None)
    args.wheel_file = wheel_path
    args._validated_wheel_file = wheel_path
    args._validated_wheel_project = projects[0]
    args._validated_wheel_projects = projects


def validated_wheel_file(
    args: argparse.Namespace,
) -> tuple[Path, list[SkillProject]] | None:
    wheel_path = getattr(args, "_validated_wheel_file", None)
    projects = getattr(args, "_validated_wheel_projects", None)
    if not isinstance(wheel_path, Path) or not wheel_path.is_file():
        return None
    if not isinstance(projects, list) or not all(
        isinstance(project, SkillProject) for project in projects
    ):
        return None
    current = args.wheel_file.expanduser().resolve()
    if current != wheel_path:
        return None
    return wheel_path, projects


def cleanup_validated_wheel_file(args: argparse.Namespace) -> None:
    for name in VALIDATED_WHEEL_FIELDS:
        if hasattr(args, name):
            delattr(args, name)


def validate_github_skill_source(args: argparse.Namespace) -> None:
    cleanup_validated_github_download(args)
    source = parse_github_url(
        args.github_url,
        ref=args.github_ref,
        path=args.github_path,
    )
    temp_dir = tempfile.TemporaryDirectory(
        prefix="agent-skill-installer-validate-github-"
    )
    try:
        pinned = (
            replace(source, ref=github_commit(source))
            if getattr(args, "build_from_source", False) else source
        )
        archive_path = download_github_archive(pinned, Path(temp_dir.name))
        projects = read_github_projects(args, archive_path, source)
        if getattr(args, "build_from_source", False):
            revision = Revision(source.ref, pinned.ref, extract_snapshot(archive_path), True)
            projects = [replace(project, revision=revision) for project in projects]
    except (Exception, KeyboardInterrupt):
        temp_dir.cleanup()
        raise
    args._validated_github_source = source
    args._validated_github_archive_path = archive_path
    args._validated_github_project = projects[0]
    args._validated_github_projects = projects
    args._validated_github_temp_dir = temp_dir


def validate_selected_github_skill_source(
    args: argparse.Namespace,
    *,
    url: str,
) -> None:
    validation_args = copy_args(args)
    validation_args.github_url = url
    validate_github_skill_source(validation_args)
    cleanup_validated_github_download(args)
    args.github_url = validation_args.github_url
    args.github_ref = validation_args.github_ref
    args.github_path = validation_args.github_path
    for name in VALIDATED_GITHUB_FIELDS:
        setattr(args, name, getattr(validation_args, name))


def cleanup_validated_github_download(args: argparse.Namespace) -> None:
    temp_dir = getattr(args, "_validated_github_temp_dir", None)
    if temp_dir is not None:
        temp_dir.cleanup()
    for name in VALIDATED_GITHUB_FIELDS:
        if hasattr(args, name):
            delattr(args, name)


def validated_github_download(
    args: argparse.Namespace,
    source: GithubSource,
) -> tuple[Path, list[SkillProject]] | None:
    if getattr(args, "_validated_github_source", None) != source:
        return None
    archive_path = getattr(args, "_validated_github_archive_path", None)
    projects = getattr(args, "_validated_github_projects", None)
    if not isinstance(archive_path, Path) or not archive_path.is_file():
        return None
    if not isinstance(projects, list) or not all(
        isinstance(project, SkillProject) for project in projects
    ):
        return None
    return archive_path, projects


def repo_root_for_ui(args: argparse.Namespace) -> Path | None:
    repo = getattr(args, "repo", None)
    return find_repo_root(repo) if repo is not None else find_repo_root(default_repo_path())


def directory_repository_summary(directory: Path) -> str:
    repo = find_repo_root(directory)
    if repo is not None:
        return f"Directory: {directory} (repository: {repo})"
    return f"Directory: {directory} (repository: not detected)"


def repo_from_status(status: InstallationStatus) -> Path | None:
    if status.scope != "dir":
        return None
    if status.skill_dir is not None and len(status.skill_dir.parents) >= 3:
        return status.skill_dir.parents[2]
    if status.hook_path is not None:
        return status.hook_path.parent
    return None


def installation_name(status: InstallationStatus) -> str:
    if status.skill_name:
        return status.skill_name
    if status.skill_dir is not None:
        return status.skill_dir.name
    return "unknown-skill"


def installation_choice_name(status: InstallationStatus) -> str:
    target = (
        f"{AGENT_LABELS.get(status.agent, status.agent)} "
        f"{SCOPE_LABELS.get(status.scope, status.scope)}"
    )
    source = installed_source_phrase(status)
    return f"{installation_name(status)} - {target}{source}"


def installation_choice_description(status: InstallationStatus) -> str:
    lines: list[str] = []
    if status.skill_dir is not None:
        lines.append(str(status.skill_dir))
    if status.hook_path is not None:
        lines.append(f"Hook: {status.hook_path}")
    if status.source_url is not None:
        source = status.source_url
        if status.source_ref is not None:
            source += f" @ {status.source_ref}"
        if status.source_path is not None:
            source += f" / {status.source_path}"
        lines.append(f"Source: {source}")
    elif status.source_path is not None:
        lines.append(f"Source: {status.source_path}")
    elif status.package_name is not None:
        lines.append(f"Package: {status.package_name}")
    return "\n".join(lines)


def installed_skill_choices(
    statuses: list[InstallationStatus],
) -> list[dict[str, str]]:
    return [
        {
            "name": installation_choice_name(status),
            "description": installation_choice_description(status),
            "value": str(index),
        }
        for index, status in enumerate(statuses)
    ]


def source_skill_choices(projects: Sequence[SkillProject]) -> list[dict[str, object]]:
    choices: list[dict[str, object]] = [
        {
            "name": "All source skills",
            "description": "Install every discovered source skill.",
            "value": SOURCE_SKILL_ALL,
            "kind": "all",
        }
    ]
    choices.extend(
        {
            "name": source_skill_name(project),
            "description": project.description,
            "value": source_skill_name(project),
            "kind": "skill",
        }
        for project in projects
    )
    return choices


def install_source_projects_for_ui(args: argparse.Namespace) -> list[SkillProject]:
    source = selected_install_source(args)
    if source == "local" and args.skill_path is not None:
        return read_local_projects(args)
    if source == "wheel":
        validated = validated_wheel_file(args)
        return [] if validated is None else validated[1]
    if source == "github" and args.github_url is not None:
        parsed = parse_github_url(
            args.github_url,
            ref=args.github_ref,
            path=args.github_path,
        )
        validated = validated_github_download(args, parsed)
        return [] if validated is None else validated[1]
    if source == "pypi" and args.pypi_package is not None:
        validated = validated_pypi_download(args)
        return [] if validated is None else validated[1]
    return []


def source_selection_is_explicit(args: argparse.Namespace) -> bool:
    return bool(
        getattr(args, "all_src_skills", False)
        or getattr(args, "src_skills", None)
        or getattr(args, "renames", None)
    )


def uninstall_skill_key(status: InstallationStatus) -> tuple[str, str]:
    skill_name = installation_name(status)
    return skill_name, status.package_name or skill_name


def grouped_uninstall_statuses(
    statuses: list[InstallationStatus],
) -> dict[tuple[str, str], list[InstallationStatus]]:
    groups: dict[tuple[str, str], list[InstallationStatus]] = {}
    for status in statuses:
        groups.setdefault(uninstall_skill_key(status), []).append(status)
    return groups


def installed_skill_group_choices(
    groups: dict[tuple[str, str], list[InstallationStatus]],
) -> list[dict[str, str]]:
    choices: list[dict[str, str]] = []
    for index, ((skill_name, package_name), statuses) in enumerate(groups.items()):
        target_count = len(statuses)
        plural = "" if target_count == 1 else "s"
        choices.append(
            {
                "name": skill_name,
                "description": (
                    f"{target_count} installed target{plural}\n"
                    f"Package: {package_name}"
                ),
                "value": str(index),
            }
        )
    return choices


def installed_source_phrase(status: InstallationStatus) -> str:
    if status.install_mode == "github":
        ref = status.source_ref or status.version
        return f" - GitHub ref {ref}" if ref else " - GitHub"
    if status.install_mode == "pypi":
        return f" - PyPI version {status.version}" if status.version else " - PyPI"
    if status.install_mode == "wheel":
        return f" - wheel version {status.version}" if status.version else " - wheel"
    if status.install_mode == "editable":
        return f" - editable version {status.version}" if status.version else " - editable"
    if status.version:
        return f" - version {status.version}"
    return ""


def uninstall_target_choice_name(status: InstallationStatus) -> str:
    target = (
        f"{AGENT_LABELS.get(status.agent, status.agent)} "
        f"{SCOPE_LABELS.get(status.scope, status.scope)}"
    )
    return f"  {target}{installed_source_phrase(status)}"


def uninstall_target_choices(
    statuses: list[InstallationStatus],
) -> list[dict[str, object]]:
    skill_name = installation_name(statuses[0])
    choices: list[dict[str, object]] = [
        {
            "name": skill_name,
            "value": f"skill:{skill_name}",
            "disabled": True,
            "kind": "group",
        },
        {
            "name": "  All installed targets",
            "description": "Uninstall this skill from every listed target.",
            "value": TARGET_ALL,
            "kind": "all",
        },
    ]
    choices.extend(
        {
            "name": uninstall_target_choice_name(status),
            "description": installation_choice_description(status),
            "value": str(index),
            "kind": "target",
        }
        for index, status in enumerate(statuses)
    )
    return choices


def agent_arg_for_statuses(statuses: list[InstallationStatus]) -> str:
    selected = [
        agent
        for agent in AGENTS
        if any(status.agent == agent for status in statuses)
    ]
    if set(selected) == set(AGENTS):
        return TARGET_ALL
    return ",".join(selected)


def build_uninstall_command_for_statuses(
    args: argparse.Namespace,
    statuses: list[InstallationStatus],
) -> str | None:
    if not statuses:
        return None

    grouped_commands: list[str] = []
    groups: dict[tuple[str, str, str, str], list[InstallationStatus]] = {}
    for status in statuses:
        repo = repo_from_status(status)
        groups.setdefault(
            (
                installation_name(status),
                status.package_name or installation_name(status),
                status.scope,
                str(repo or ""),
            ),
            [],
        ).append(status)

    for group_statuses in groups.values():
        preview_args = copy_args(args)
        status = group_statuses[0]
        apply_uninstall_status(preview_args, status)
        preview_args.agent = agent_arg_for_statuses(group_statuses)
        command = build_no_ui_command(preview_args)
        if command:
            grouped_commands.append(command)

    return "\n".join(grouped_commands) if grouped_commands else None


def matching_uninstall_statuses(args: argparse.Namespace) -> list[InstallationStatus]:
    repo = getattr(args, "repo", None) or repo_root_for_ui(args)
    statuses = discover_managed_installations(
        generic_project(),
        repo=repo,
        home=getattr(args, "home", None),
        codex_home=getattr(args, "codex_home", None),
        claude_home=getattr(args, "claude_home", None),
        gemini_home=getattr(args, "gemini_home", None),
        antigravity_home=getattr(args, "antigravity_home", None),
    )
    agent = getattr(args, "agent", None)
    if agent is not None:
        selected_agents = set(normalize_agents([agent]))
        statuses = [
            status
            for status in statuses
            if status.agent in selected_agents
        ]
    scope = getattr(args, "scope", None)
    if scope is not None:
        statuses = [
            status
            for status in statuses
            if status.scope == scope
        ]
    return matching_installations(statuses, getattr(args, "skill_name", None))


def matching_installations(
    statuses: list[InstallationStatus], skill_name: str | None
) -> list[InstallationStatus]:
    if skill_name is not None:
        name = normalize_skill_name(skill_name)
        statuses = [status for status in statuses if installation_name(status) == name]
    return sorted(
        statuses,
        key=lambda status: (
            installation_name(status),
            status.agent,
            status.scope,
            str(status.skill_dir or ""),
        ),
    )


def human_list_value(value: object) -> str:
    return "".join(
        character if character.isprintable() else repr(character)[1:-1]
        for character in str(value)
    )


def list_targets(args: argparse.Namespace) -> Iterable[tuple[str, Path | None]]:
    if args.repo is not None or args.repo_target:
        if args.scope == "global":
            raise UsageError("--scope global cannot be combined with --target-dir or --repo")
        directory = resolve_target_directory(args.repo)
        yield "dir", resolve_repo_root(directory) if args.repo_target else directory
        return
    if args.scope != "dir":
        yield "global", None
    if args.scope != "global":
        directory = resolve_target_directory(None)
        yield "dir", directory
        root = find_repo_root(directory)
        if root is not None and root != directory:
            yield "dir", root


def list_installations(args: argparse.Namespace) -> None:
    project = generic_project()
    agents = normalize_agents([args.agent if args.agent is not None else "all"])
    statuses = []
    for scope, directory in list_targets(args):
        for agent in agents:
            spec = target_spec(
                project, agent, scope, repo=directory, home=args.home,
                codex_home=args.codex_home, claude_home=args.claude_home,
                gemini_home=args.gemini_home, antigravity_home=args.antigravity_home,
            )
            # Both plain and --repo installs can occupy the same directory.
            statuses.extend(
                discover_managed_installations_for_target(
                    spec, for_list=True
                )
            )

    records = [
        {
            "skill": installation_name(status),
            "agent": status.agent,
            "scope": status.scope,
            "mode": status.install_mode,
            "version": status.version,
            "path": str(status.skill_dir),
            "package": status.package_name,
            "source_url": status.source_url,
            "source_path": status.source_path or status.source_dir,
            "source_ref": status.source_ref,
            "source_commit": status.source_commit,
        }
        for status in matching_installations(statuses, args.skill_name)
    ]
    if args.json:
        print(json.dumps(records, indent=2))
    elif not records:
        print("No matching ASI-managed skills found.")
    elif args.verbose:
        for index, record in enumerate(records):
            if index:
                print()
            for key, value in record.items():
                if value is not None:
                    label = "Source URL" if key == "source_url" else key.replace("_", " ").capitalize()
                    print(f"{label}: {human_list_value(value)}")
    else:
        columns = ("skill", "agent", "scope", "mode", "version")
        rows = [[key.upper() for key in columns]]
        rows.extend(
            [human_list_value(record[key]) if record[key] else "-" for key in columns]
            for record in records
        )
        widths = [max(map(len, column)) for column in zip(*rows)]
        for row in rows:
            print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def apply_uninstall_status(
    args: argparse.Namespace,
    status: InstallationStatus,
) -> None:
    skill_name = normalize_skill_name(installation_name(status))
    args.skill_name = skill_name
    args.package_name = status.package_name or skill_name
    args.agent = status.agent
    args.scope = status.scope
    args.repo_target = status.repo_target
    if status.scope == "dir":
        args.repo = repo_from_status(status) or getattr(args, "repo", None)


def apply_uninstall_statuses(
    args: argparse.Namespace,
    statuses: list[InstallationStatus],
) -> None:
    if not statuses:
        raise UsageError("choose at least one installed target")
    args.uninstall_statuses = statuses
    apply_uninstall_status(args, statuses[0])
    same_scope = {status.scope for status in statuses}
    same_repo = {str(repo_from_status(status) or "") for status in statuses}
    if len(same_scope) == 1 and len(same_repo) == 1:
        args.agent = agent_arg_for_statuses(statuses)


def complete_install_with_ui(
    args: argparse.Namespace,
    prompter: Prompter,
    *,
    prompt_step: PromptStep | None = None,
) -> object | None:
    def run_prompt(
        fields: Sequence[str],
        prompt: Callable[[], object],
    ) -> object:
        if prompt_step is None:
            return prompt()
        return prompt_step(fields, prompt)

    source = selected_install_source(args)
    if source is None:
        if install_source_count(args) > 1:
            clear_install_sources(args)
        choices = install_source_choices()
        if args.dry_run:
            choices = [item for item in choices if item["value"] in {"local", "wheel"}]
        selected_source = run_prompt(
            INSTALL_SOURCE_FIELDS,
            lambda: prompter.select(
                "Install source",
                choices,
                command_preview_builder=lambda value: preview_source_command(args, value),
                summary_builder=lambda value: install_source_summary(args, source=value),
            ),
        )
        if selected_source == PROMPT_BACK:
            return PROMPT_BACK
        source = str(selected_source)
        clear_install_sources(args)
        args._selected_install_source = source

    if source == "pypi":
        if args.pypi_package is None:
            package_choices = recent_pypi_package_choices(args)
            default_package = (
                package_choices[0]["value"]
                if package_choices
                else ""
            )

            def validate_pypi_package(value: str) -> str | None:
                package_name = value.strip() or default_package
                if not package_name:
                    return "PyPI package name must not be empty"
                try:
                    validate_selected_pypi_skill_package(
                        args,
                        package=package_name,
                        version=None,
                    )
                except (InstallerError, InstallerConfigError, UsageError) as error:
                    return str(error)
                return None

            package_result = run_prompt(
                INSTALL_SOURCE_FIELDS,
                lambda: prompter.version(
                    "PyPI package name",
                    default_package,
                    package_choices,
                    command_preview_builder=lambda value: preview_command(
                        args,
                        command="install",
                        pypi_package=str(value).strip() or default_package or None,
                    ),
                    summary_builder=lambda value: install_decision_summary(
                        args,
                        command="install",
                        source="pypi",
                        pypi_package=str(value).strip() or default_package or None,
                    ),
                    validator=validate_pypi_package,
                ),
            )
            if package_result == PROMPT_BACK:
                return PROMPT_BACK
            package = str(package_result).strip()
            if not package:
                raise UsageError("PyPI package name must not be empty")
            args.pypi_package = package
        if validated_pypi_download(args) is None:
            validate_pypi_skill_package(args)
    elif source == "wheel":
        if args.wheel_file is None:
            def validate_wheel_path(value: str) -> str | None:
                validation_args = copy_args(args)
                try:
                    validation_args.wheel_file = Path(value).expanduser()
                    validate_wheel_file(validation_args)
                except (
                    InstallerError,
                    InstallerConfigError,
                    UsageError,
                    OSError,
                    UnicodeError,
                    RuntimeError,
                    ValueError,
                ) as error:
                    return str(error)
                return None

            wheel_file = run_prompt(
                ["wheel_file", *VALIDATED_WHEEL_FIELDS],
                lambda: prompter.path(
                    "Wheel file",
                    default_wheel_file(),
                    command_preview_builder=lambda value: preview_command(
                        args,
                        command="install",
                        wheel_file=Path(str(value)),
                    ),
                    summary_builder=lambda value: install_decision_summary(
                        args,
                        command="install",
                        source="wheel",
                        wheel_file=Path(str(value)),
                    ),
                    validator=validate_wheel_path,
                ),
            )
            if wheel_file == PROMPT_BACK:
                return PROMPT_BACK
            args.wheel_file = wheel_file
        if validated_wheel_file(args) is None:
            validate_wheel_file(args)
    elif source == "github":
        if args.github_url is None:
            url_choices = recent_github_url_choices(args)
            default_url = (
                url_choices[0]["value"]
                if url_choices
                else ""
            )

            def validate_github_url(value: str) -> str | None:
                url = str(value).strip(" \t\r\n") or default_url
                if not url:
                    return "GitHub URL must not be empty"
                try:
                    validate_selected_github_skill_source(args, url=url)
                except (InstallerError, InstallerConfigError, UsageError) as error:
                    return str(error)
                return None

            url_result = run_prompt(
                ["github_url", "github_ref", "github_path", *VALIDATED_GITHUB_FIELDS],
                lambda: prompter.version(
                    "GitHub repository URL",
                    default_url,
                    url_choices,
                    command_preview_builder=lambda value: preview_command(
                        args,
                        command="install",
                        github_url=str(value).strip(" \t\r\n") or default_url or None,
                    ),
                    summary_builder=lambda value: install_decision_summary(
                        args,
                        command="install",
                        source="github",
                        github_url=str(value).strip(" \t\r\n") or default_url or None,
                    ),
                    validator=validate_github_url,
                ),
            )
            if url_result == PROMPT_BACK:
                return PROMPT_BACK
            url = str(url_result).strip(" \t\r\n")
            if not url:
                raise UsageError("GitHub URL must not be empty")
            args.github_url = url
        source = parse_github_url(
            args.github_url,
            ref=args.github_ref,
            path=args.github_path,
        )
        if validated_github_download(args, source) is None:
            validate_github_skill_source(args)
    elif source == "local":
        if args.skill_path is None:
            def validate_local_path(value: str) -> str | None:
                validation_args = copy_args(args)
                try:
                    validation_args.skill_path = Path(value).expanduser()
                    read_local_projects(validation_args)
                except (
                    InstallerError,
                    InstallerConfigError,
                    UsageError,
                    OSError,
                    UnicodeError,
                    RuntimeError,
                    ValueError,
                ) as error:
                    return str(error)
                return None

            skill_path = run_prompt(
                ["skill_path"],
                lambda: prompter.path(
                    "Local repo or skill directory",
                    default_skill_path(),
                    command_preview_builder=lambda value: preview_command(
                        args,
                        command="install",
                        skill_path=Path(str(value)),
                    ),
                    summary_builder=lambda value: install_decision_summary(
                        args,
                        command="install",
                        source="local",
                        skill_path=Path(str(value)),
                    ),
                    validator=validate_local_path,
                ),
            )
            if skill_path == PROMPT_BACK:
                return PROMPT_BACK
            args.skill_path = skill_path
        if args.editable is None:
            install_mode = run_prompt(
                ["editable"],
                lambda: prompter.select(
                    "Local install mode",
                    local_install_mode_choices(),
                    command_preview_builder=lambda value: preview_command(
                        args,
                        command="install",
                        editable=editable_from_mode(value),
                    ),
                    summary_builder=lambda value: install_decision_summary(
                        args,
                        command="install",
                        source="local",
                        editable=value,
                    ),
                ),
            )
            if install_mode == PROMPT_BACK:
                return PROMPT_BACK
            args.editable = editable_from_mode(install_mode)
    else:
        raise UsageError(f"unknown install source: {source}")

    projects = install_source_projects_for_ui(args)
    if len(projects) > 1 and not source_selection_is_explicit(args):
        def source_skill_preview(selected_values: object) -> str | None:
            selected = (
                list(selected_values)
                if isinstance(selected_values, (list, tuple, set))
                else [str(selected_values)]
            )
            if not selected:
                return None
            if SOURCE_SKILL_ALL in {str(value) for value in selected}:
                return preview_command(args, command="install", all_src_skills=True)
            return preview_command(
                args,
                command="install",
                src_skills=[str(value) for value in selected],
            )

        def source_skill_summary(selected_values: object) -> str:
            selected = (
                list(selected_values)
                if isinstance(selected_values, (list, tuple, set))
                else [str(selected_values)]
            )
            if SOURCE_SKILL_ALL in {str(value) for value in selected}:
                return "Installing all source skills"
            count = len(selected)
            plural = "" if count == 1 else "s"
            return f"Installing {count} selected source skill{plural}"

        selected_skills = run_prompt(
            ["src_skills", "all_src_skills"],
            lambda: prompter.checkbox(
                "Select source skills",
                source_skill_choices(projects),
                command_preview_builder=source_skill_preview,
                summary_builder=source_skill_summary,
                empty_message="Choose at least one source skill.",
                accept_highlighted_on_empty=False,
            ),
        )
        if selected_skills == PROMPT_BACK:
            return PROMPT_BACK
        selected = [str(value) for value in selected_skills]
        if not selected:
            raise UsageError("choose at least one source skill")
        if SOURCE_SKILL_ALL in set(selected):
            args.all_src_skills = True
            args.src_skills = None
        else:
            args.src_skills = selected
            args.all_src_skills = False
    elif projects:
        select_source_projects(args, projects)
    return None


def complete_install_targets_with_ui(
    args: argparse.Namespace,
    prompter: Prompter,
    *,
    prompt_step: PromptStep | None = None,
) -> object | None:
    def run_prompt(
        fields: Sequence[str],
        prompt: Callable[[], object],
    ) -> object:
        if prompt_step is None:
            return prompt()
        return prompt_step(fields, prompt)

    if args.agent is None:
        def agent_preview(selected_values: object) -> str | None:
            values = (
                list(selected_values)
                if isinstance(selected_values, (list, tuple, set))
                else [str(selected_values)]
            )
            if not values:
                return None
            selected_agents_from_values(values)
            return preview_command(
                args,
                agent=agent_arg_from_values(values),
                scope=getattr(args, "scope", None) or "global",
            )

        def agent_summary(selected_values: object) -> str | None:
            values = (
                list(selected_values)
                if isinstance(selected_values, (list, tuple, set))
                else [str(selected_values)]
            )
            if not values:
                return install_decision_summary(args, command="install")
            return install_decision_summary(
                args,
                command="install",
                agent=agent_arg_from_values(values),
                scope=getattr(args, "scope", None) or "global",
            )

        selected_values = run_prompt(
            TARGET_FIELDS,
            lambda: prompter.checkbox(
                "Select agents",
                target_choices(),
                command_preview_builder=agent_preview,
                summary_builder=agent_summary,
                default_values=[TARGET_ALL],
            ),
        )
        if selected_values == PROMPT_BACK:
            return PROMPT_BACK
        args.agent = agent_arg_from_values(selected_values)

    if args.scope is None:
        def scope_preview(scope: object) -> str | None:
            selected = str(scope)
            if selected == "specific":
                return None
            repo = repo_root_for_ui(args) if selected == "repo" else None
            return preview_command(
                args,
                scope="dir" if selected == "repo" else selected,
                repo_target=selected == "repo",
                repo=repo,
            )

        def scope_summary(scope: object) -> str | None:
            selected = str(scope)
            if selected == "specific":
                return install_decision_summary(args, command="install")
            repo = repo_root_for_ui(args) if selected == "repo" else None
            summary = install_decision_summary(
                args,
                command="install",
                scope="dir" if selected == "repo" else selected,
                repo=repo,
            )
            if selected == "repo" and repo is not None:
                repo_summary = directory_repository_summary(repo)
                return "\n".join(
                    part for part in (summary, repo_summary) if part
                )
            return summary

        scope_result = run_prompt(
            ["scope", "repo_target", "repo"],
            lambda: prompter.select(
                "Install location",
                scope_choices(),
                command_preview_builder=scope_preview,
                summary_builder=scope_summary,
                submit_label="Install",
            ),
        )
        if scope_result == PROMPT_BACK:
            return PROMPT_BACK
        selected_scope = str(scope_result)
        if selected_scope == "specific":
            repo_result = run_prompt(
                ["scope", "repo_target", "repo"],
                lambda: prompter.path(
                    "Directory path",
                    default_repo_path(),
                    command_preview_builder=lambda value: preview_command(
                        args,
                        scope="dir",
                        repo_target=False,
                        repo=Path(str(value)),
                    ),
                    summary_builder=lambda value: directory_repository_summary(
                        Path(str(value))
                    ),
                    submit_label="Install",
                ),
            )
            if repo_result == PROMPT_BACK:
                return PROMPT_BACK
            args.scope = "dir"
            args.repo_target = False
            args.repo = repo_result
        elif selected_scope == "repo":
            args.scope = "dir"
            args.repo_target = True
            args.repo = repo_root_for_ui(args) or args.repo
        else:
            args.scope = selected_scope
            args.repo_target = False

    if args.scope == "dir" and args.repo_target and args.repo is None:
        repo = repo_root_for_ui(args)
        if repo is not None:
            args.repo = repo
        else:
            repo_result = run_prompt(
                ["repo_target", "repo"],
                lambda: prompter.path(
                    "Repository directory path",
                    default_repo_path(),
                    command_preview_builder=lambda value: preview_command(
                        args,
                        scope="dir",
                        repo_target=True,
                        repo=Path(str(value)),
                    ),
                    summary_builder=lambda value: directory_repository_summary(
                        Path(str(value))
                    ),
                    submit_label="Install",
                ),
            )
            if repo_result == PROMPT_BACK:
                return PROMPT_BACK
            args.repo = repo_result
    return None


def complete_uninstall_with_ui(
    args: argparse.Namespace,
    prompter: Prompter,
    *,
    prompt_step: PromptStep | None = None,
) -> object | None:
    def run_prompt(
        fields: Sequence[str],
        prompt: Callable[[], object],
    ) -> object:
        if prompt_step is None:
            return prompt()
        return prompt_step(fields, prompt)

    if (
        args.skill_name is not None
        and args.agent is not None
        and args.scope is not None
    ):
        return None

    statuses = matching_uninstall_statuses(args)
    if not statuses:
        raise UsageError("no installed skills were found for the selected target roots")

    groups = grouped_uninstall_statuses(statuses)
    group_values = list(groups.values())
    if args.skill_name is None:
        def uninstall_group_preview(selected_group: object) -> str | None:
            selected = str(selected_group)
            if not selected.isdigit():
                return None
            index = int(selected)
            if index >= len(group_values):
                return None
            return build_uninstall_command_for_statuses(args, group_values[index])

        def uninstall_group_summary(selected_group: object) -> str:
            selected = str(selected_group)
            if selected.isdigit():
                index = int(selected)
                if index < len(group_values):
                    return f"Uninstalling {installation_name(group_values[index][0])}"
            return "Uninstalling a skill"

        selected_skill = run_prompt(
            UNINSTALL_FIELDS,
            lambda: prompter.select(
                "Skills installed by Agent Skill Installer",
                installed_skill_group_choices(groups),
                command_preview_builder=uninstall_group_preview,
                summary_builder=uninstall_group_summary,
            ),
        )
        if selected_skill == PROMPT_BACK:
            return PROMPT_BACK
        target_statuses = group_values[int(str(selected_skill))]
    else:
        target_statuses = (
            group_values[0]
            if args.skill_name is None
            else statuses
        )

    def uninstall_preview(selected_values: object) -> str | None:
        selected = (
            list(selected_values)
            if isinstance(selected_values, (list, tuple, set))
            else [str(selected_values)]
        )
        if TARGET_ALL in {str(value) for value in selected}:
            selected_statuses = target_statuses
        else:
            selected_statuses = [
                target_statuses[int(value)]
                for value in selected
                if str(value).isdigit()
            ]
        return build_uninstall_command_for_statuses(args, selected_statuses)

    default_values = ["0"] if target_statuses else None
    selected_targets = run_prompt(
        UNINSTALL_FIELDS,
        lambda: prompter.checkbox(
            f"Select targets to uninstall for {installation_name(target_statuses[0])}",
            uninstall_target_choices(target_statuses),
            command_preview_builder=uninstall_preview,
            default_values=default_values,
            submit_label="Uninstall",
        ),
    )
    if selected_targets == PROMPT_BACK:
        return PROMPT_BACK
    if TARGET_ALL in {str(value) for value in selected_targets}:
        selected_statuses = target_statuses
    else:
        selected_statuses = [
            target_statuses[int(value)]
            for value in selected_targets
            if str(value).isdigit()
        ]
    apply_uninstall_statuses(args, selected_statuses)
    return None


def complete_with_ui(
    args: argparse.Namespace,
    prompter: Prompter | None = None,
) -> argparse.Namespace:
    ensure_arg_defaults(args)
    normalize_pypi_package_args(args)
    prompter = prompter or TextualPrompter(generic_project())
    args.runtime_hook_prompter = prompter
    print(CLI_NAME)

    missing = object()
    history: list[Callable[[], None]] = []

    def capture(fields: Sequence[str]) -> dict[str, object]:
        return {
            field: getattr(args, field, missing)
            for field in fields
        }

    def restore(snapshot: dict[str, object]) -> None:
        for field, value in snapshot.items():
            if value is missing:
                if hasattr(args, field):
                    delattr(args, field)
            else:
                setattr(args, field, value)

    def prompt_step(
        fields: Sequence[str],
        prompt: Callable[[], object],
    ) -> object:
        snapshot = capture(fields)
        try:
            result = prompt()
        except BackRequested:
            if not history:
                raise KeyboardInterrupt from None
            history.pop()()
            return PROMPT_BACK
        history.append(lambda snapshot=snapshot: restore(snapshot))
        return result

    while True:
        if args.command is None:
            command = prompt_step(
                COMMAND_FIELDS,
                lambda: prompter.select(
                    "What would you like to do?",
                    command_choices(),
                    command_preview_builder=lambda selected_command: preview_command_choice(
                        args,
                        selected_command,
                    ),
                    summary_builder=lambda selected_command: install_decision_summary(
                        args,
                        command=selected_command,
                    ),
                ),
            )
            if command == PROMPT_BACK:
                continue
            args.command = str(command)
            continue

        if args.command == "install":
            result = complete_install_with_ui(
                args,
                prompter,
                prompt_step=prompt_step,
            )
            if result == PROMPT_BACK:
                continue
            result = complete_install_targets_with_ui(
                args,
                prompter,
                prompt_step=prompt_step,
            )
            if result == PROMPT_BACK:
                continue
            break
        if args.command == "uninstall":
            result = complete_uninstall_with_ui(
                args,
                prompter,
                prompt_step=prompt_step,
            )
            if result == PROMPT_BACK:
                continue
            break
        raise UsageError(f"unknown command: {args.command}")

    return args


def needs_ui(args: argparse.Namespace) -> bool:
    ensure_arg_defaults(args)
    if args.command is None:
        return True
    if args.command == "install":
        return (
            install_source_count(args) != 1
            or install_source_skill_selection_needs_ui(args)
            or (
                getattr(args, "skill_path", None) is not None
                and getattr(args, "editable", None) is None
            )
            or args.agent is None
            or args.scope is None
        )
    if args.command == "uninstall":
        return (
            args.skill_name is None
            or args.agent is None
            or args.scope is None
        )
    return False


def install_source_skill_selection_needs_ui(args: argparse.Namespace) -> bool:
    if source_selection_is_explicit(args):
        return False
    if selected_install_source(args) in {"pypi", "wheel", "github"}:
        return True
    if getattr(args, "skill_path", None) is None:
        return False
    try:
        return len(read_local_projects(args)) > 1
    except (InstallerError, UsageError):
        return False


def require_noninteractive_args(args: argparse.Namespace) -> None:
    ensure_arg_defaults(args)
    normalize_args_scope(args)
    if args.command is None:
        raise UsageError("choose install or uninstall")
    if args.command not in {"install", "uninstall"}:
        raise UsageError(f"unknown command: {args.command}")
    if args.agent is None:
        raise UsageError("--agent is required when the text UI is disabled")
    normalize_agents([args.agent])
    if args.scope is None:
        if args.repo_target:
            args.scope = "dir"
        else:
            raise UsageError("--scope is required when the text UI is disabled")
    if args.scope == "global" and args.repo_target:
        raise UsageError("--repo can only be used with --scope dir")

    if args.command == "install":
        if install_source_count(args) != 1:
            raise UsageError(
                "choose exactly one install source: ./path, a wheel, github:// or pypi://"
            )
        if args.editable is not None and args.skill_path is None:
            flag = "--editable" if args.editable else "--copy"
            raise UsageError(f"{flag} requires a local directory")
        if args.pypi_package is not None:
            normalize_pypi_package_args(args)
        elif args.pypi_version is not None:
            args.pypi_version = args.pypi_version.strip()
            if not args.pypi_version:
                raise UsageError("PyPI version must not be empty")
        if args.wheel_file is not None:
            if not str(args.wheel_file).strip():
                raise UsageError("--wheel-file must not be empty")
        if args.github_url is not None:
            args.github_url = args.github_url.strip(" \t\r\n")
            if not args.github_url:
                raise UsageError("--github-url must not be empty")
        if args.github_path is not None:
            args.github_path = args.github_path.strip()
            if not args.github_path:
                raise UsageError("--github-path must not be empty")
        if args.github_url is None and (
            args.github_ref is not None or args.github_path is not None
        ):
            raise UsageError("--github-ref and --github-path require a GitHub source")
    else:
        if args.skill_name is None:
            raise UsageError("--skill-name is required when the text UI is disabled")
        args.skill_name = normalize_skill_name(args.skill_name)


def normalize_skill_name(value: str) -> str:
    skill_name = value.strip()
    if (
        not skill_name
        or skill_name in {".", ".."}
        or "/" in skill_name
        or "\\" in skill_name
    ):
        raise InstallerError(f"invalid skill name: {value!r}")
    return skill_name


def parse_pypi_package_spec(
    package_spec: str,
    version: str | None,
) -> tuple[str, str | None]:
    package_text = package_spec.strip()
    if not package_text:
        raise UsageError("PyPI requirement must not be empty")

    explicit_version = version.strip() if version is not None else None
    if explicit_version is not None and not explicit_version:
        raise UsageError("PyPI version must not be empty")

    try:
        requirement = Requirement(package_text)
    except InvalidRequirement as error:
        raise UsageError(
            "PyPI requirement must be a package name or requirement specifier"
        ) from error

    if requirement.url is not None:
        raise UsageError("PyPI source does not support direct URL requirements")
    if requirement.marker is not None:
        raise UsageError("PyPI source does not support environment markers")
    if requirement.extras:
        raise UsageError("PyPI source does not support extras")

    package_specifier = str(requirement.specifier) or None
    if package_specifier is not None and explicit_version is not None:
        raise UsageError("package spec already includes a PyPI version")

    return requirement.name, package_specifier or (
        f"=={explicit_version}" if explicit_version is not None else None
    )


def normalize_pypi_package_args(args: argparse.Namespace) -> None:
    if args.pypi_package is None:
        if args.pypi_version is not None:
            args.pypi_version = args.pypi_version.strip()
            if not args.pypi_version:
                raise UsageError("PyPI version must not be empty")
        return

    args.pypi_package = args.pypi_package.strip()
    _package_name, _version = parse_pypi_package_spec(
        args.pypi_package,
        args.pypi_version,
    )


def pypi_package_spec_arg(package_spec: str, version: str | None) -> str:
    if version:
        package_name, _version_spec = parse_pypi_package_spec(package_spec, None)
        return f"{package_name}=={version}"
    return package_spec


def pypi_package_requirement(args: argparse.Namespace) -> str:
    if args.pypi_package is None:
        raise UsageError("--pypi-package is required")
    return pypi_package_spec_arg(
        args.pypi_package,
        getattr(args, "pypi_version", None),
    )


def pypi_package_name(args: argparse.Namespace) -> str:
    if args.pypi_package is None:
        raise UsageError("--pypi-package is required")
    package_name, _version_spec = parse_pypi_package_spec(
        args.pypi_package,
        args.pypi_version,
    )
    return package_name


def unquote_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def skill_metadata(skill_text: str) -> dict[str, str]:
    if not skill_text.startswith("---\n"):
        return {}
    end = skill_text.find("\n---", 4)
    if end == -1:
        return {}
    metadata: dict[str, str] = {}
    for line in skill_text[4:end].splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        key = key.strip()
        if key in {"name", "description", "version"}:
            scalar = unquote_scalar(value)
            metadata[key] = scalar.strip() if key == "name" else scalar
    return metadata


def description_from_skill_text(skill_text: str, skill_name: str) -> str:
    metadata = skill_metadata(skill_text)
    description = metadata.get("description")
    if description:
        return description
    for paragraph in skill_text.split("\n\n"):
        text = paragraph.strip()
        if not text or text.startswith("---") or text.startswith("#"):
            continue
        return " ".join(text.split())
    return f"Use the {skill_name} agent skill."


def generic_source_skill_name(
    metadata: dict[str, str],
    fallback_name: str,
    declared_name: str | None,
) -> str:
    source_name = metadata.get("name") or fallback_name
    try:
        return normalize_skill_name(source_name)
    except InstallerError:
        if declared_name is not None:
            raise
        return normalize_skill_name(fallback_name)


def project_from_skill_text(
    *,
    skill_text: str,
    fallback_name: str,
    version: str,
    source_dir: Path | None = None,
    installer_config: InstallerConfig | None = None,
    skill_name: str | None = None,
    pypi_project_name: str | None = None,
    source_skill_path: str | None = None,
) -> SkillProject:
    metadata = skill_metadata(skill_text)
    declared_name = declared_skill_name(skill_text)
    source_skill_name = generic_source_skill_name(
        metadata,
        fallback_name,
        declared_name,
    )
    resolved_name = normalize_skill_name(skill_name or source_skill_name)
    return SkillProject(
        package_name=resolved_name,
        import_name=GENERIC_IMPORT_NAME,
        version=metadata.get("version") or version,
        skill_name=resolved_name,
        cli_name=CLI_NAME,
        description=description_from_skill_text(skill_text, resolved_name),
        installer_config=installer_config or InstallerConfig(),
        bundled_skill_source=source_dir,
        pypi_project_name=pypi_project_name,
        source_skill_name=source_skill_name,
        source_skill_path=source_skill_path,
        declared_skill_name=declared_name,
    )


def source_skill_name(project: SkillProject) -> str:
    return project.source_skill_name or project.skill_name


def legacy_target_skill_name(args: argparse.Namespace) -> str | None:
    dst_skill = getattr(args, "dst_skill", None)
    skill_name = getattr(args, "skill_name", None)
    if dst_skill is not None and skill_name is not None and dst_skill != skill_name:
        raise UsageError("--dst-skill and --skill-name cannot specify different names")
    return dst_skill or skill_name


def project_with_target_skill(project: SkillProject, skill_name: str) -> SkillProject:
    normalized = normalize_skill_name(skill_name)
    return replace(
        project,
        package_name=normalized,
        skill_name=normalized,
    )


def read_skill_project_from_dir(
    *,
    source: Path,
    fallback_name: str,
    version: str,
    skill_name: str | None = None,
    source_skill_path: str | None = None,
) -> SkillProject:
    skill_file = source / "SKILL.md"
    config = (
        load_installer_config(source / CONFIG_FILE_NAME, package_version=version)
        if (source / CONFIG_FILE_NAME).is_file()
        else None
    )
    return project_from_skill_text(
        skill_text=skill_file.read_text(),
        fallback_name=fallback_name,
        version=version,
        source_dir=source,
        installer_config=config,
        skill_name=skill_name,
        source_skill_path=source_skill_path,
    )


def immediate_child_skill_dirs(source: Path) -> list[Path]:
    if not source.is_dir():
        return []
    return [
        child
        for child in sorted(source.iterdir(), key=lambda item: item.name)
        if child.is_dir() and (child / "SKILL.md").is_file()
    ]


def read_local_project(args: argparse.Namespace) -> SkillProject:
    return read_local_projects(args)[0]


def read_local_projects(args: argparse.Namespace) -> list[SkillProject]:
    selected_source = args.skill_path.expanduser().resolve()
    revision = getattr(args, "_local_revision", None)
    if revision is not None:
        source = revision.root / selected_source.relative_to(resolve_repo_root(selected_source))
        projects = local_projects_at(args, source, selected_source.name)
        return [
            replace(
                project,
                revision=revision,
                source_skill_path=project.bundled_skill_source.relative_to(revision.root).as_posix(),
            )
            for project in projects
        ]
    return local_projects_at(args, selected_source, selected_source.name)


def local_projects_at(
    args: argparse.Namespace, selected_source: Path, directory_name: str
) -> list[SkillProject]:
    local_source = local_skill_source_for_candidate(selected_source)
    if local_source is not None:
        _, source = local_source
        return [
            read_skill_project_from_dir(
                source=source,
                fallback_name=directory_name,
                version="local",
                skill_name=legacy_target_skill_name(args),
                source_skill_path=(
                    source.name if source.parent == selected_source else None
                ),
            )
        ]

    child_skills = immediate_child_skill_dirs(selected_source)
    if not child_skills:
        raise InstallerError(
            "local source must contain SKILL.md or skill/SKILL.md: "
            f"{selected_source}"
        )
    return [
        read_skill_project_from_dir(
            source=source,
            fallback_name=source.name,
            version="local",
            source_skill_path=source.name,
        )
        for source in child_skills
    ]


def prefixed_path(prefix: PurePosixPath, name: str) -> PurePosixPath:
    return prefix / name if prefix.parts else PurePosixPath(name)


def read_prefixed_text(
    archive: zipfile.ZipFile,
    prefix: PurePosixPath,
    name: str,
    relative_path_for: Callable[[str], PurePosixPath | None],
) -> str | None:
    target = prefixed_path(prefix, name)
    for info in archive.infolist():
        if relative_path_for(info.filename) == target:
            try:
                return archive.read(info).decode()
            except UnicodeDecodeError as error:
                raise InstallerError(
                    f"archive entry is not valid UTF-8: {info.filename}"
                ) from error
            except (zipfile.BadZipFile, zlib.error, EOFError) as error:
                raise InstallerError(
                    f"archive entry could not be decompressed: {info.filename}"
                ) from error
            except OSError as error:
                raise InstallerError(
                    f"archive entry could not be read: {info.filename}"
                ) from error
    return None


def github_fallback_name(source: GithubSource) -> str:
    if source.path is not None and source.path.name != "skill":
        return source.path.name
    return source.repo


def github_prefix_uses_source_fallback(
    source: GithubSource,
    skill_prefix: PurePosixPath,
    files: set[PurePosixPath],
) -> bool:
    if source.path is None:
        return skill_prefix in (PurePosixPath("skill"), PurePosixPath("."))
    return (
        skill_prefix == source.path
        and prefixed_path(source.path, "SKILL.md") in files
    )


def github_archive_files(archive: zipfile.ZipFile) -> set[PurePosixPath]:
    return {
        relative
        for info in archive.infolist()
        if not info.is_dir()
        for relative in [github_archive_relative_path(info.filename)]
        if relative is not None
    }


def child_skill_prefixes(
    files: set[PurePosixPath],
    base: PurePosixPath,
) -> list[PurePosixPath]:
    prefixes: list[PurePosixPath] = []
    base_parts = () if not base.parts else base.parts
    for path in files:
        if path.name != "SKILL.md":
            continue
        parent = path.parent
        if parent == base:
            continue
        parent_parts = parent.parts
        if parent_parts[: len(base_parts)] != base_parts:
            continue
        if len(parent_parts) != len(base_parts) + 1:
            continue
        prefixes.append(parent)
    return sorted(set(prefixes), key=lambda item: item.as_posix())


def github_archive_skill_prefixes(
    archive: zipfile.ZipFile,
    source_path: PurePosixPath | None,
) -> list[PurePosixPath]:
    files = github_archive_files(archive)
    if source_path is not None:
        if prefixed_path(source_path, "SKILL.md") in files:
            return [source_path]
        prefixes = child_skill_prefixes(files, source_path)
        if prefixes:
            return prefixes
        raise InstallerError(
            "GitHub archive did not contain "
            f"{prefixed_path(source_path, 'SKILL.md').as_posix()} "
            f"or child skill directories under {source_path.as_posix()}"
        )
    for candidate in (PurePosixPath("skill"), PurePosixPath(".")):
        if prefixed_path(candidate, "SKILL.md") in files:
            return [candidate]
    prefixes = child_skill_prefixes(files, PurePosixPath("."))
    if prefixes:
        return prefixes
    raise InstallerError("GitHub archive did not contain SKILL.md or skill/SKILL.md")


def read_github_project(
    args: argparse.Namespace,
    archive_path: Path,
    source: GithubSource,
) -> SkillProject:
    return read_github_projects(args, archive_path, source)[0]


def read_github_projects(
    args: argparse.Namespace,
    archive_path: Path,
    source: GithubSource,
) -> list[SkillProject]:
    try:
        archive_file = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as error:
        raise InstallerError(
            f"GitHub archive is not a valid zip file: {archive_path}"
        ) from error
    with archive_file as archive:
        projects: list[SkillProject] = []
        files = github_archive_files(archive)
        prefixes = github_archive_skill_prefixes(archive, source.path)
        for skill_prefix in prefixes:
            skill_text = read_prefixed_text(
                archive,
                skill_prefix,
                "SKILL.md",
                github_archive_relative_path,
            )
            if skill_text is None:
                raise InstallerError("GitHub archive did not contain SKILL.md")
            config_text = read_prefixed_text(
                archive,
                skill_prefix,
                CONFIG_FILE_NAME,
                github_archive_relative_path,
            )
            config = (
                load_installer_config_text(
                    config_text,
                    source=f"{source.url}/{skill_prefix.as_posix()}/{CONFIG_FILE_NAME}",
                    package_version=source.version_label,
                )
                if config_text is not None
                else None
            )
            fallback_name = (
                github_fallback_name(source)
                if len(prefixes) == 1
                and github_prefix_uses_source_fallback(source, skill_prefix, files)
                else skill_prefix.name
            )
            projects.append(
                project_from_skill_text(
                    skill_text=skill_text,
                    fallback_name=fallback_name,
                    version=source.version_label,
                    installer_config=config,
                    skill_name=(
                        legacy_target_skill_name(args) if len(prefixes) == 1 else None
                    ),
                    source_skill_path=(
                        None
                        if not skill_prefix.parts
                        else skill_prefix.as_posix()
                    ),
                )
            )
        return projects


def wheel_skill_prefix(archive: zipfile.ZipFile) -> PurePosixPath:
    return wheel_skill_prefixes(archive)[0]


def wheel_skill_prefixes(archive: zipfile.ZipFile) -> list[PurePosixPath]:
    candidates: list[PurePosixPath] = []
    for info in archive.infolist():
        if info.is_dir():
            continue
        path = PurePosixPath(info.filename)
        if path.is_absolute() or ".." in path.parts or path.name != "SKILL.md":
            continue
        candidates.append(path.parent)
    if not candidates:
        raise InstallerError("wheel did not contain a bundled SKILL.md")
    return sorted(set(candidates), key=lambda item: item.as_posix())


def wheel_filename_metadata(wheel_path: Path) -> tuple[str, str]:
    name = wheel_path.name
    stem = name[:-4] if name.endswith(".whl") else wheel_path.stem
    parts = stem.split("-")
    if len(parts) >= 2:
        return parts[0].replace("_", "-"), parts[1]
    return wheel_path.stem.replace("_", "-"), "local"


def wheel_archive_metadata(archive: zipfile.ZipFile) -> dict[str, str]:
    info = wheel_metadata_entry(archive)
    if info is None:
        return {}
    text = archive.read(info).decode("utf-8", errors="replace")
    message = Parser().parsestr(text)
    return {
        "name": (message.get("Name") or "").strip(),
        "version": (message.get("Version") or "").strip(),
    }


def wheel_prefix_uses_package_fallback(prefix: PurePosixPath) -> bool:
    return not prefix.parts or prefix.name == "skill"


def read_pypi_project(
    args: argparse.Namespace,
    wheel_path: Path,
    version: str | None,
) -> SkillProject:
    return read_pypi_projects(args, wheel_path, version)[0]


def read_pypi_projects(
    args: argparse.Namespace,
    wheel_path: Path,
    version: str | None,
    *,
    pypi_project_name: str | None = None,
) -> list[SkillProject]:
    fallback_package, fallback_version = wheel_filename_metadata(wheel_path)
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            prefixes = wheel_skill_prefixes(archive)
            archive_metadata = wheel_archive_metadata(archive)
            project_inputs = []
            for prefix in prefixes:
                skill_text = read_prefixed_text(archive, prefix, "SKILL.md", PurePosixPath)
                if skill_text is None:
                    raise InstallerError("wheel did not contain SKILL.md")
                config_text = read_prefixed_text(
                    archive,
                    prefix,
                    CONFIG_FILE_NAME,
                    PurePosixPath,
                )
                project_inputs.append((prefix, skill_text, config_text))
    except (zipfile.BadZipFile, zlib.error, EOFError) as error:
        raise InstallerError(f"wheel file is not a valid zip file: {wheel_path}") from error

    package_name = (
        pypi_project_name
        or (
            pypi_package_name(args)
            if getattr(args, "pypi_package", None) is not None
            else None
        )
        or archive_metadata.get("name")
        or fallback_package
    )
    wheel_version = version or archive_metadata.get("version") or fallback_version

    projects: list[SkillProject] = []
    for prefix, skill_text, config_text in project_inputs:
        config = (
            load_installer_config_text(
                config_text,
                source=f"{package_name} wheel/{prefix.as_posix()}/{CONFIG_FILE_NAME}",
                package_version=wheel_version,
            )
            if config_text is not None
            else None
        )
        import_name = prefix.parts[0] if prefix.parts else ""
        bundled_skill_path = (
            PurePosixPath(*prefix.parts[1:]).as_posix()
            if len(prefix.parts) > 1
            else ""
        )
        metadata = skill_metadata(skill_text)
        fallback_name = (
            package_name
            if wheel_prefix_uses_package_fallback(prefix)
            else prefix.name
        )
        declared_name = declared_skill_name(skill_text)
        source_name = generic_source_skill_name(
            metadata,
            fallback_name,
            declared_name,
        )
        target_name = (
            legacy_target_skill_name(args)
            if len(project_inputs) == 1
            else None
        ) or source_name
        projects.append(
            SkillProject(
                package_name=target_name,
                import_name=import_name,
                version=metadata.get("version") or wheel_version,
                skill_name=target_name,
                cli_name=CLI_NAME,
                description=description_from_skill_text(skill_text, target_name),
                installer_config=config or InstallerConfig(),
                bundled_skill_path=bundled_skill_path,
                pypi_project_name=package_name,
                source_skill_name=source_name,
                source_skill_path=prefix.as_posix() if prefix.parts else None,
                declared_skill_name=declared_name,
            )
        )
    return projects


def parse_rename_specs(values: Sequence[str] | None) -> dict[str, str]:
    renames: dict[str, str] = {}
    for value in values or []:
        src, separator, dst = value.partition(":")
        if not separator:
            raise UsageError(f"--rename must use SRC:DST syntax: {value!r}")
        src_name = normalize_skill_name(src)
        dst_name = normalize_skill_name(dst)
        existing = renames.get(src_name)
        if existing is not None and existing != dst_name:
            raise UsageError(f"--rename specified conflicting targets for {src_name}")
        renames[src_name] = dst_name
    return renames


def duplicate_values(values: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return duplicates


def source_skill_map(projects: Sequence[SkillProject]) -> dict[str, SkillProject]:
    names = [source_skill_name(project) for project in projects]
    duplicates = duplicate_values(names)
    if duplicates:
        joined = ", ".join(sorted(duplicates))
        raise UsageError(f"duplicate source skill names: {joined}")
    return dict(zip(names, projects, strict=True))


def multiple_source_selection_error(projects: Sequence[SkillProject]) -> UsageError:
    names = [source_skill_name(project) for project in projects]
    lines = [
        "multiple source skills are available; choose explicit source skills, "
        "or opt in to all current and future source skills:",
    ]
    lines.extend(f"  {name}" for name in names)
    if names:
        lines.append(f"Use --skill {names[0]} to select one skill.")
    lines.append("Use --all-src-skills to install every discovered source skill.")
    return UsageError("\n".join(lines))


def selected_source_names(
    args: argparse.Namespace,
    projects: Sequence[SkillProject],
) -> list[str]:
    by_source = source_skill_map(projects)
    renames = parse_rename_specs(getattr(args, "renames", None))
    requested_src = [
        normalize_skill_name(value)
        for value in (getattr(args, "src_skills", None) or [])
    ]
    missing = sorted(
        {
            name
            for name in [*requested_src, *renames.keys()]
            if name not in by_source
        }
    )
    if missing:
        available = ", ".join(sorted(by_source))
        raise UsageError(
            f"unknown source skill(s): {', '.join(missing)}. "
            f"Available source skills: {available}"
        )

    if getattr(args, "all_src_skills", False):
        selected = list(by_source)
    else:
        selected = []
    for name in [*requested_src, *renames.keys()]:
        if name not in selected:
            selected.append(name)

    if not selected:
        if len(projects) == 1:
            return [source_skill_name(projects[0])]
        raise multiple_source_selection_error(projects)
    return selected


def select_source_projects(
    args: argparse.Namespace,
    projects: Sequence[SkillProject],
) -> list[SkillProject]:
    if not projects:
        raise UsageError("no source skills were found")

    renames = parse_rename_specs(getattr(args, "renames", None))
    dst_skill = getattr(args, "dst_skill", None)
    legacy_skill_name = getattr(args, "skill_name", None)
    if (
        dst_skill is not None
        and legacy_skill_name is not None
        and dst_skill != legacy_skill_name
    ):
        raise UsageError("--dst-skill and --skill-name cannot specify different names")
    if dst_skill is not None and renames:
        raise UsageError("--dst-skill cannot be combined with --rename")
    if dst_skill is not None:
        requested = getattr(args, "src_skills", None) or []
        if getattr(args, "all_src_skills", False) or len(requested) != 1:
            example = source_skill_name(projects[0])
            raise UsageError(
                "--dst-skill requires exactly one --skill so the rename "
                "stays stable if the source later adds skills.\n"
                f"Use --skill {example} --dst-skill {dst_skill}, or "
                f"--rename {example}:{dst_skill}."
            )

    by_source = source_skill_map(projects)
    selected_names = selected_source_names(args, projects)
    target_override = dst_skill or legacy_skill_name
    selected: list[SkillProject] = []
    for name in selected_names:
        project = by_source[name]
        target_name = renames.get(name)
        if target_name is None and target_override is not None:
            target_name = target_override
        if target_name is not None:
            project = project_with_target_skill(project, target_name)
        selected.append(project)

    duplicate_targets = duplicate_values(project.skill_name for project in selected)
    if duplicate_targets:
        raise UsageError(
            "multiple selected source skills map to the same target skill name: "
            + ", ".join(sorted(duplicate_targets))
        )
    duplicate_markers = duplicate_values(project.marker_slug for project in selected)
    if duplicate_markers:
        raise UsageError(
            "multiple selected source skills map to the same discoverability marker: "
            + ", ".join(sorted(duplicate_markers))
        )
    return selected


def stage_project_for_targets(
    project: SkillProject,
    args: argparse.Namespace,
    *,
    editable_source_dir: Path | None = None,
    external_wheel_source_dir: Path | None = None,
    github_source: GithubSource | None = None,
    github_archive_path: Path | None = None,
    pypi_version: str | None = None,
    pypi_wheel_path: Path | None = None,
    transaction_created_dirs: Iterable[Path] = (),
) -> list[StagedInstall]:
    validate_install_source_selection(
        editable=editable_source_dir is not None,
        pypi_version=pypi_version,
        wheel_path=pypi_wheel_path if pypi_version is None else None,
        github_source=github_source,
    )
    repo = args.repo if args.scope == "dir" else None
    enable_codex_hooks = (
        codex_hook_consent(project, args)
        if "codex" in normalize_agents([args.agent])
        else False
    )
    enable_gemini_hooks = (
        gemini_hook_consent(project, args)
        if "gemini" in normalize_agents([args.agent])
        else False
    )
    enable_antigravity_hooks = (
        antigravity_hook_consent(project, args)
        if "antigravity" in normalize_agents([args.agent])
        else False
    )
    staged: list[StagedInstall] = []
    try:
        for agent in normalize_agents([args.agent]):
            staged.append(
                stage_install_target(
                    project,
                    target_spec(
                        project,
                        agent,
                        args.scope,
                        repo_target=args.repo_target,
                        repo=repo,
                        home=args.home,
                        codex_home=args.codex_home,
                        claude_home=args.claude_home,
                        gemini_home=getattr(args, "gemini_home", None),
                        antigravity_home=getattr(args, "antigravity_home", None),
                    ),
                    force=args.force,
                    editable_source_dir=editable_source_dir,
                    external_wheel_source_dir=external_wheel_source_dir,
                    pypi_version=pypi_version,
                    pypi_wheel_path=pypi_wheel_path,
                    github_source=github_source,
                    github_archive_path=github_archive_path,
                    transaction_created_dirs=transaction_created_dirs,
                    replace_skill=getattr(args, "replace_skill", None),
                    enable_codex_hooks=enable_codex_hooks,
                    enable_gemini_hooks=enable_gemini_hooks,
                    enable_antigravity_hooks=enable_antigravity_hooks,
                )
            )
    except (Exception, KeyboardInterrupt):
        cleanup_staged_installs(staged)
        raise
    return staged


def validate_install_plan(
    projects: Sequence[SkillProject],
    args: argparse.Namespace,
) -> list[tuple[SkillProject, list[TargetSpec]]]:
    plan = []
    seen_targets: set[Path] = set()
    for project in projects:
        targets = []
        for agent in normalize_agents([args.agent]):
            spec = target_spec(
                project,
                agent,
                args.scope,
                repo_target=args.repo_target,
                repo=args.repo if args.scope == "dir" else None,
                home=args.home,
                codex_home=args.codex_home,
                claude_home=args.claude_home,
                gemini_home=getattr(args, "gemini_home", None),
                antigravity_home=getattr(args, "antigravity_home", None),
            )
            replacement_source = (
                project.bundled_skill_source
                if getattr(args, "editable", None) is not False
                else None
            )
            replacement_installation(
                project,
                spec,
                getattr(args, "replace_skill", None),
                source_dir=replacement_source,
            )
            if spec.skill_dir in seen_targets:
                raise InstallerError(f"duplicate install target: {spec.skill_dir}")
            seen_targets.add(spec.skill_dir)
            if spec.skill_dir.exists() or spec.skill_dir.is_symlink():
                manifest = read_manifest(project, spec.skill_dir)
                if manifest is None and not args.force:
                    raise InstallerError(
                        f"refusing to replace unowned skill directory: {spec.skill_dir}"
                    )
            targets.append(spec)
        plan.append((project, targets))
    return plan


def emit_install_plan_warnings(
    projects: Sequence[SkillProject],
    args: argparse.Namespace,
) -> None:
    messages: list[str] = []
    for project in projects:
        for message in install_warnings(project):
            if message not in messages:
                messages.append(message)
    emit_warnings(messages, prefix=CLI_NAME)


def transaction_created_dirs(
    plan: Sequence[tuple[SkillProject, list[TargetSpec]]],
) -> list[Path]:
    created_dirs: list[Path] = []
    for _, targets in plan:
        for spec in targets:
            for path in (spec.skill_dir, spec.hook_path):
                for directory in missing_parent_dirs(path):
                    if directory not in created_dirs:
                        created_dirs.append(directory)
    return created_dirs


def stage_selected_project_for_targets(
    project: SkillProject,
    args: argparse.Namespace,
    *,
    local_editable: bool = False,
    github_source: GithubSource | None = None,
    github_archive_path: Path | None = None,
    pypi_version: str | None = None,
    pypi_wheel_path: Path | None = None,
    transaction_created_dirs: Iterable[Path] = (),
) -> list[StagedInstall]:
    editable_source_dir = (
        project.bundled_skill_source
        if local_editable
        else None
    )
    external_wheel_source_dir = (
        project.bundled_skill_source
        if not local_editable
        else None
    )
    project_github_source = github_source
    if github_source is not None and project.source_skill_path is not None:
        project_github_source = replace(
            github_source,
            path=PurePosixPath(project.source_skill_path),
        )
    return stage_project_for_targets(
        project,
        args,
        editable_source_dir=editable_source_dir,
        external_wheel_source_dir=external_wheel_source_dir,
        github_source=project_github_source,
        github_archive_path=github_archive_path,
        pypi_version=pypi_version,
        pypi_wheel_path=pypi_wheel_path,
        transaction_created_dirs=transaction_created_dirs,
    )


def install_projects_for_targets(
    discovered: Sequence[SkillProject],
    args: argparse.Namespace,
    *,
    local_editable: bool = False,
    github_source: GithubSource | None = None,
    github_archive_path: Path | None = None,
    pypi_version: str | None = None,
    pypi_wheel_path: Path | None = None,
) -> list[InstallResult]:
    projects = select_source_projects(args, discovered)
    normalize_args_scope(args)
    if getattr(args, "replace_skill", None) is not None and len(projects) != 1:
        raise InstallerError("--replace-skill requires exactly one selected source skill")
    plan = validate_install_plan(projects, args)
    if not args.dry_run or not args.replace_skill:
        replacement_consent(args, projects[0].skill_name)
    emit_install_plan_warnings(projects, args)
    if args.dry_run:
        enable_hooks = {
            agent for agent in AGENTS if getattr(args, f"enable_{agent}_hooks", False)
        }
        lines = [
            "Dry run — no changes will be made.",
            "Discovered skills: " + ", ".join(map(source_skill_name, discovered)),
        ]
        for project, targets in plan:
            lines.extend(
                preview_install(
                    project, targets, editable=local_editable, wheel=pypi_wheel_path,
                    replace_skill=args.replace_skill, enable_hooks=enable_hooks,
                )
            )
        print("\n".join(lines))
        return []
    created_dirs = transaction_created_dirs(plan)
    staged_installs: list[StagedInstall] = []
    commit_started = False
    try:
        for project in projects:
            staged_installs.extend(
                stage_selected_project_for_targets(
                    project,
                    args,
                    local_editable=local_editable,
                    github_source=github_source,
                    github_archive_path=github_archive_path,
                    pypi_version=pypi_version,
                    pypi_wheel_path=pypi_wheel_path,
                    transaction_created_dirs=created_dirs,
                )
            )
        commit_started = True
        return commit_staged_installs(staged_installs)
    except (Exception, KeyboardInterrupt):
        if not commit_started:
            cleanup_staged_installs(staged_installs)
            remove_created_dirs(created_dirs)
        raise


def validate_preview_source(args: argparse.Namespace) -> None:
    if args.dry_run and (
        args.github_url is not None
        or args.pypi_package is not None
        or args.rev is not None
        or args.build_from_source
    ):
        raise UsageError(
            "--dry-run supports local directories and wheels only, "
            "without --rev or --build-from-source"
        )


def run_install(args: argparse.Namespace) -> list[InstallResult]:
    ensure_arg_defaults(args)
    validate_preview_source(args)
    if args.github_url is None and (
        args.github_ref is not None or args.github_path is not None
    ):
        raise InstallerError("--github-ref and --github-path require a GitHub source")
    if args.pypi_package is None and args.pypi_version is not None:
        raise InstallerError("PyPI version requires --pypi-package")

    if args.skill_path is not None:
        projects = read_local_projects(args)
        if any(project.bundled_skill_source is None for project in projects):
            raise InstallerError("local install source was not resolved")
        return install_projects_for_targets(
            projects,
            args,
            local_editable=getattr(args, "editable", None) is not False,
        )

    if args.wheel_file is not None:
        validated_wheel = validated_wheel_file(args)
        if validated_wheel is not None:
            wheel_path, projects = validated_wheel
        else:
            wheel_path = args.wheel_file.expanduser().resolve()
            if not wheel_path.is_file():
                raise InstallerError(f"wheel file does not exist: {wheel_path}")
            projects = read_pypi_projects(args, wheel_path, None)
        return install_projects_for_targets(
            projects,
            args,
            pypi_wheel_path=wheel_path,
        )

    if args.github_url is not None:
        source = parse_github_url(
            args.github_url,
            ref=args.github_ref,
            path=args.github_path,
        )
        validated_download = validated_github_download(args, source)
        if validated_download is None:
            validate_github_skill_source(args)
            validated_download = validated_github_download(args, source)
        if validated_download is None:
            raise InstallerError("GitHub download is unavailable")
        archive_path, projects = validated_download
        results = install_projects_for_targets(
            projects,
            args,
            github_source=source,
            github_archive_path=archive_path,
        )
        remember_recent_github_url(args.github_url, home=args.home)
        return results

    assert args.pypi_package is not None
    package_name = pypi_package_name(args)
    validated_download = validated_pypi_download(args)
    if validated_download is not None:
        wheel_path, projects = validated_download
        version = validated_pypi_version(args)
        if version is None:
            raise InstallerError("validated PyPI wheel did not record a version")
        results = install_projects_for_targets(
            projects,
            args,
            pypi_version=version,
            pypi_wheel_path=wheel_path,
        )
    else:
        requirement = pypi_package_requirement(args)
        with tempfile.TemporaryDirectory(
            prefix="agent-skill-installer-pypi-"
        ) as temp_dir:
            wheel_path, version = build_pypi_wheel(
                package=requirement,
                wheel_dir=Path(temp_dir),
            )
            projects = read_pypi_projects(
                args,
                wheel_path,
                version,
                pypi_project_name=package_name,
            )
            results = install_projects_for_targets(
                projects,
                args,
                pypi_version=version,
                pypi_wheel_path=wheel_path,
            )
    remember_recent_pypi_package(package_name, home=args.home)
    return results


def run_uninstall(args: argparse.Namespace) -> list[InstallResult]:
    selected_statuses = getattr(args, "uninstall_statuses", None)
    if selected_statuses:
        results: list[InstallResult] = []
        for status in selected_statuses:
            target_args = copy_args(args)
            target_args.uninstall_statuses = None
            apply_uninstall_status(target_args, status)
            results.extend(run_uninstall(target_args))
        return results

    skill_name = normalize_skill_name(args.skill_name)
    package_name = getattr(args, "package_name", None) or skill_name
    project = SkillProject(
        package_name=package_name,
        import_name=GENERIC_IMPORT_NAME,
        version="0",
        skill_name=skill_name,
        cli_name=CLI_NAME,
        description=f"Use the {skill_name} agent skill.",
        installer_config=InstallerConfig(),
    )
    return Installer(project).uninstall(
        [args.agent],
        args.scope,
        repo_target=args.repo_target,
        repo=args.repo if args.scope == "dir" else None,
        home=args.home,
        codex_home=args.codex_home,
        claude_home=args.claude_home,
        gemini_home=getattr(args, "gemini_home", None),
        antigravity_home=getattr(args, "antigravity_home", None),
    )


def run(args: argparse.Namespace) -> list[InstallResult]:
    normalize_args_scope(args)
    if args.command == "install":
        return run_install(args)
    if args.command == "uninstall":
        return run_uninstall(args)
    raise InstallerError(f"unknown command: {args.command}")


def prepare_source(args: argparse.Namespace) -> None:
    source = getattr(args, "source", None)
    if source is None:
        return
    if not source.strip():
        raise UsageError("SOURCE must not be empty")

    if source.startswith(("github://", "git@github.com:")) or source.lower().startswith(
        ("https://", "http://")
    ):
        args.github_url = source
    elif source.startswith("pypi://"):
        package, version = split_source_url(source, "version")
        if version is not None:
            parse_pypi_package_spec(package, version)
        args.pypi_package = package if version in (None, "latest") else f"{package}=={version}"
    else:
        explicit_file = source.startswith("file:")
        if explicit_file:
            source = source.removeprefix("file:").removeprefix("//")
            if not source.strip():
                raise UsageError("file: requires a local path")
        path = Path(source)
        if source.endswith(".whl"):
            args.wheel_file = path
        elif explicit_file or path.is_absolute() or source.startswith((".", "~/", "~\\")):
            args.skill_path = path
        else:
            raise UsageError(
                f"Skill lookup by name is not yet supported. Use ./{source} for a local "
                "path, github://OWNER/REPO for GitHub, or pypi://PACKAGE for PyPI."
            )


def prepare_revision(args: argparse.Namespace) -> None:
    if args.rev is not None:
        if args.skill_path is None or not args.rev.strip():
            raise UsageError("--rev requires a local repository and a non-empty revision")
        if args.editable:
            raise UsageError("--editable cannot be combined with --rev")
        args.editable = False
        args._revision_temp = tempfile.TemporaryDirectory(prefix="agent-skill-installer-rev-")
        args._local_revision = local_revision(
            args.skill_path.expanduser(), args.rev, Path(args._revision_temp.name),
            build=args.build_from_source,
        )
    elif args.build_from_source and args.github_url is None:
        raise UsageError("--build-from-source requires a GitHub source or --rev")
    if args.github_url is not None and args.editable is not None:
        flag = "--editable" if args.editable else "--copy"
        raise UsageError(f"{flag} requires a local directory")


def main(argv: list[str] | None = None) -> int:
    return run_cli(build_parser(), argv)


def run_cli(parser: argparse.ArgumentParser, argv: list[str] | None) -> int:
    args = parser.parse_args(argv)
    try:
        ensure_arg_defaults(args)
        if args.command == "list":
            list_installations(args)
            return 0
        prepare_source(args)
        if args.github_ref is not None and not args.github_ref.strip():
            raise UsageError("--github-ref must not be empty")
        validate_preview_source(args)
        prepare_revision(args)
        normalize_pypi_package_args(args)
        if not args.no_ui and running_on_tty() and needs_ui(args):
            complete_with_ui(args)
        else:
            require_noninteractive_args(args)
        results = run(args)
    except (KeyboardInterrupt, BackRequested):
        print("\nCancelled.", file=sys.stderr)
        return 130
    except (UsageError, CliUsageError) as error:
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 2
    except (InstallerError, InstallerConfigError) as error:
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 1
    finally:
        if hasattr(args, "_revision_temp"):
            args._revision_temp.cleanup()
        cleanup_validated_pypi_download(args)
        cleanup_validated_wheel_file(args)
        cleanup_validated_github_download(args)

    print_results(results, verbose=bool(getattr(args, "verbose", False)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
