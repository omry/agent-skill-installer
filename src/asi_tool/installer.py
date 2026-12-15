from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import shlex
import stat
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from importlib import resources
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Iterable
from uuid import uuid4

from json5.dumper import ModelDumper as Json5ModelDumper
from json5.dumper import dumps as json5_dumps
from json5.loader import ModelLoader as Json5ModelLoader
from json5.loader import loads as json5_loads
from json5.model import Comment as Json5Comment
from json5.model import LineComment as Json5LineComment
from json5.model import JSONArray as Json5Array
from json5.model import JSONObject as Json5Object
from json5.model import String as Json5String
from json5.model import walk as json5_walk
from json5.tokenizer import JSON5DecodeError, tokenize as json5_tokenize
from omegaconf import OmegaConf
from omegaconf.errors import OmegaConfBaseException
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    parse_sdist_filename,
    parse_wheel_filename,
)
from yaml import YAMLError

from .config import (
    CONFIG_FILE_NAME,
    AgentInstructions,
    ExternalWheelCopy,
    InstallerConfig,
    PayloadFiles,
    load_installer_config_text,
)


MANIFEST_VERSION = 1
PYPI_BASE_URL = "https://pypi.org/pypi"
PYPI_METADATA_TIMEOUT_SECONDS = 2.0
PYPI_DOWNLOAD_TIMEOUT_SECONDS = 10.0
GITHUB_DOWNLOAD_TIMEOUT_SECONDS = 10.0
DEFAULT_GITHUB_REF = "main"
AGENTS = ("codex", "claude", "gemini", "antigravity")
SCOPES = ("dir", "global")
INSTALLER_METADATA_FILE_NAMES = frozenset({CONFIG_FILE_NAME})


class InstallerError(Exception):
    pass


@dataclass(frozen=True)
class Revision:
    ref: str
    commit: str
    root: Path
    build_from_source: bool


@dataclass(frozen=True)
class SkillProject:
    package_name: str
    import_name: str
    version: str
    skill_name: str
    description: str
    installer_config: InstallerConfig | None = None
    bundled_skill_path: str | None = None
    bundled_skill_source: Path | None = None
    pypi_project_name: str | None = None
    cli_name: str | None = None
    pypi_base_url: str = PYPI_BASE_URL
    manifest_package_aliases: frozenset[str] = field(default_factory=frozenset)
    marker_slug_override: str | None = None
    source_skill_name: str | None = None
    source_skill_path: str | None = None
    declared_skill_name: str | None = None
    revision: Revision | None = None

    @property
    def marker_slug(self) -> str:
        if self.marker_slug_override is not None:
            return self.marker_slug_override
        return "".join(
            character.upper() if character.isalnum() else "-"
            for character in self.skill_name
        ).strip("-")

    @property
    def marker_start(self) -> str:
        return f"<!-- {self.marker_slug}-DISCOVERABILITY-START -->"

    @property
    def marker_end(self) -> str:
        return f"<!-- {self.marker_slug}-DISCOVERABILITY-END -->"

    @property
    def manifest_relative_path(self) -> Path:
        return Path(f".{self.skill_name}-install.json")

    @property
    def sidecar_manifest_name(self) -> str:
        return f".{self.skill_name}-install.json"

    @property
    def pypi_name(self) -> str:
        return self.pypi_project_name or self.package_name

    @property
    def command_name(self) -> str:
        return self.cli_name or self.package_name

    @property
    def wheel_skill_prefix(self) -> PurePosixPath:
        return PurePosixPath(self.import_name, self.required_bundled_skill_path())

    def required_bundled_skill_path(self) -> str:
        if self.bundled_skill_path is not None:
            return self.bundled_skill_path
        raise InstallerError(
            "bundled_skill_path is required for packaged skill resources"
        )

    def config_instructions(self, agent: str) -> AgentInstructions | None:
        agent_config = self.agent_config(agent)
        return None if agent_config is None else agent_config.instructions

    def agent_config(self, agent: str):
        config = self.installer_config
        if config is None:
            config = load_packaged_installer_config(self)
        if config is None:
            return None
        agents = config.installer.agents
        if agent == "codex":
            return agents.codex
        if agent == "claude":
            return agents.claude
        if agent == "gemini":
            return agents.gemini
        if agent == "antigravity":
            return agents.antigravity
        raise InstallerError(f"unknown agent target: {agent}")

    def hook_block(self, agent: str) -> str:
        instructions = self.config_instructions(agent)
        if instructions is not None:
            return (
                f"{self.marker_start}\n"
                f"## {instructions.title}\n\n"
                f"{instructions.body.rstrip()}\n"
                f"{self.marker_end}\n"
            )
        return ""


def load_packaged_installer_config(project: SkillProject) -> InstallerConfig | None:
    if project.bundled_skill_source is not None:
        source = project.bundled_skill_source / CONFIG_FILE_NAME
        if source.is_file():
            return load_installer_config_text(
                source.read_text(),
                source=source,
                package_version=project.version,
            )
        return None

    bundled_skill_path = project.required_bundled_skill_path()
    config = resources.files(project.import_name).joinpath(
        bundled_skill_path,
        CONFIG_FILE_NAME,
    )
    if not config.is_file():
        return None
    return load_installer_config_text(
        config.read_text(),
        source=f"{project.import_name}/{bundled_skill_path}/{CONFIG_FILE_NAME}",
        package_version=project.version,
    )


def declared_skill_name(skill_text: str) -> str | None:
    """The frontmatter ``name`` as YAML parses it, or None.

    The line-oriented metadata reader keeps trailing inline comments, so
    ``name: my-skill # public`` would otherwise read as a different name than
    the one the agent sees.
    """
    try:
        parsed = validate_skill_frontmatter_text(skill_text, "SKILL.md")
    except InstallerError:
        return None
    name = parsed.get("name")
    if not isinstance(name, str):
        return None
    return name.strip() or None


def bundled_declared_skill_name(project: SkillProject) -> str | None:
    """The declared name read from the bundled SKILL.md, or None.

    Wrapper CLIs build their own SkillProject and do not fill in
    ``declared_skill_name``, so read it from the payload rather than making
    every wrapper author set a field by hand.
    """
    try:
        root = bundled_skill_root(project)
        return declared_skill_name(root.joinpath("SKILL.md").read_text())
    except (InstallerError, OSError, ImportError, TypeError, ValueError):
        # Reading the payload is best effort; a warning must never break an
        # install that would otherwise succeed.
        return None


def checkout_declared_skill_name(project: SkillProject) -> str | None:
    """The declared name read from the checkout an editable install links to."""
    try:
        root = local_checkout_skill_root(project)
        return declared_skill_name(root.joinpath("SKILL.md").read_text())
    except (InstallerError, OSError, TypeError, ValueError):
        return None


def skill_name_mismatch_warning(
    project: SkillProject,
    *,
    editable: bool = False,
) -> str | None:
    # An editable install links the checkout, not the bundled artifact.
    declared = (
        checkout_declared_skill_name(project)
        if editable
        else project.declared_skill_name or bundled_declared_skill_name(project)
    ) or ""
    declared = declared.strip()
    if not declared or declared == project.skill_name:
        return None
    return (
        f"installing into skill directory {project.skill_name} but SKILL.md "
        f"frontmatter declares name: {declared}; the installer copies frontmatter "
        f"as-is, so the installed skill keeps the declared name"
    )


def install_warnings(
    project: SkillProject,
    *,
    editable: bool = False,
) -> list[str]:
    name_warning = skill_name_mismatch_warning(project, editable=editable)
    return [] if name_warning is None else [name_warning]


def emit_warnings(messages: Iterable[str], *, prefix: str, stream=None) -> None:
    output = sys.stderr if stream is None else stream
    for message in messages:
        print(f"{prefix}: warning: {message}", file=output)


@dataclass(frozen=True)
class TargetSpec:
    agent: str
    scope: str
    repo_target: bool
    skill_dir: Path
    hook_path: Path
    runtime_hook_path: Path | None
    hook_block: str
    marker_start: str
    marker_end: str
    hook_frontmatter: str | None = None


@dataclass(frozen=True)
class InstallResult:
    action: str
    agent: str
    scope: str
    repo_target: bool
    skill_dir: Path
    hook_path: Path
    status: str
    version: str | None = None
    previous_version: str | None = None
    version_change: str | None = None
    install_mode: str = "copy"
    source_dir: Path | None = None
    source_url: str | None = None
    source_ref: str | None = None
    source_path: str | None = None
    runtime_hook_path: Path | None = None
    source_commit: str | None = None


@dataclass(frozen=True)
class InstallSourceMetadata:
    packaged_version: str
    editable_available: bool
    local_version: str | None = None
    source_dir: Path | None = None
    repo_root: Path | None = None
    vcs: str | None = None
    commit: str | None = None
    dirty: bool | None = None


@dataclass(frozen=True)
class WheelFileCopyRecord:
    wheel_path: str
    skill_path: str
    executable: bool
    replace: bool


@dataclass(frozen=True)
class ExternalWheelInstallRecord:
    package: str
    editable: str | None
    wheelhouse: str | None
    distribution: str
    version: str
    filename: str
    sha256: str
    copies: tuple[WheelFileCopyRecord, ...]


@dataclass(frozen=True)
class PreparedExternalWheel:
    external_wheel: object
    wheel_path: Path
    digest: str
    distribution: str
    version: str
    editable: str | None
    wheelhouse: str | None


@dataclass
class StagedInstall:
    project: SkillProject
    spec: TargetSpec
    staging_root: Path
    staged_skill_dir: Path
    staged_sidecar_manifest_path: Path | None
    sidecar_manifest_path: Path
    previous_manifest_file: Path | None
    runtime_hooks: RuntimeHookPlan | None
    skill_exists: bool
    result: InstallResult
    created_hook_file: bool = False
    replacement: tuple[TargetSpec, dict[str, object], Path] | None = None
    metadata_warning: str | None = None


@dataclass(frozen=True)
class RuntimeHookPlan:
    path: Path
    desired_entries: dict[str, list[dict[str, object]]]
    owned_entries: dict[str, list[dict[str, object]]]
    previous_owned_entries: dict[str, list[dict[str, object]]]
    created_file: bool
    format: str = "codex-hooks-json"
    hook_name: str | None = None


@dataclass(frozen=True)
class GithubSource:
    url: str
    owner: str
    repo: str
    ref: str = DEFAULT_GITHUB_REF
    path: PurePosixPath | None = None

    @property
    def version_label(self) -> str:
        return self.ref


@dataclass(frozen=True)
class InstallationStatus:
    agent: str
    scope: str
    skill_dir: Path | None
    status: str
    version: str | None = None
    install_mode: str | None = None
    skill_name: str | None = None
    package_name: str | None = None
    manifest_path: Path | None = None
    hook_path: Path | None = None
    source_url: str | None = None
    source_ref: str | None = None
    source_path: str | None = None
    repo_target: bool = False
    error: str | None = None
    source_dir: str | None = None
    source_commit: str | None = None


class Installer:
    def __init__(self, project: SkillProject) -> None:
        self.project = project

    def install(
        self,
        agents: Iterable[str],
        scope: str,
        *,
        repo_target: bool = False,
        repo: Path | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        claude_home: Path | None = None,
        gemini_home: Path | None = None,
        antigravity_home: Path | None = None,
        force: bool = False,
        editable: bool = False,
        pypi: bool = False,
        pypi_version: str | None = None,
        github_url: str | None = None,
        github_ref: str | None = None,
        github_path: str | None = None,
        replace_skill: str | None = None,
        enable_codex_hooks: bool = False,
        enable_gemini_hooks: bool = False,
        enable_antigravity_hooks: bool = False,
    ) -> list[InstallResult]:
        return install(
            self.project,
            agents,
            scope,
            repo_target=repo_target,
            repo=repo,
            home=home,
            codex_home=codex_home,
            claude_home=claude_home,
            gemini_home=gemini_home,
            antigravity_home=antigravity_home,
            force=force,
            editable=editable,
            pypi=pypi,
            pypi_version=pypi_version,
            github_url=github_url,
            github_ref=github_ref,
            github_path=github_path,
            replace_skill=replace_skill,
            enable_codex_hooks=enable_codex_hooks,
            enable_gemini_hooks=enable_gemini_hooks,
            enable_antigravity_hooks=enable_antigravity_hooks,
        )

    def uninstall(
        self,
        agents: Iterable[str],
        scope: str,
        *,
        repo_target: bool = False,
        repo: Path | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        claude_home: Path | None = None,
        gemini_home: Path | None = None,
        antigravity_home: Path | None = None,
    ) -> list[InstallResult]:
        return uninstall(
            self.project,
            agents,
            scope,
            repo_target=repo_target,
            repo=repo,
            home=home,
            codex_home=codex_home,
            claude_home=claude_home,
            gemini_home=gemini_home,
            antigravity_home=antigravity_home,
        )

    def discover_managed_installations(
        self,
        *,
        repo: Path | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        claude_home: Path | None = None,
        gemini_home: Path | None = None,
        antigravity_home: Path | None = None,
    ) -> list[InstallationStatus]:
        return discover_managed_installations(
            self.project,
            repo=repo,
            home=home,
            codex_home=codex_home,
            claude_home=claude_home,
            gemini_home=gemini_home,
            antigravity_home=antigravity_home,
        )

    def inspect_installations(
        self,
        *,
        repo: Path | None = None,
        home: Path | None = None,
        codex_home: Path | None = None,
        claude_home: Path | None = None,
        gemini_home: Path | None = None,
        antigravity_home: Path | None = None,
    ) -> list[InstallationStatus]:
        return inspect_installations(
            self.project,
            repo=repo,
            home=home,
            codex_home=codex_home,
            claude_home=claude_home,
            gemini_home=gemini_home,
            antigravity_home=antigravity_home,
        )

    def published_pypi_versions(
        self,
        *,
        limit: int = 20,
        timeout: float = PYPI_METADATA_TIMEOUT_SECONDS,
    ) -> list[str]:
        return published_pypi_versions(self.project, limit=limit, timeout=timeout)


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def manifest_package_version(manifest: dict[str, object] | None) -> str | None:
    if manifest is None:
        return None
    version = manifest.get("package_version")
    if isinstance(version, str) and version:
        return version
    legacy_version = manifest.get("installed_version")
    if isinstance(legacy_version, str) and legacy_version:
        return legacy_version
    return None


def version_key(version: str) -> tuple[tuple[tuple[int, int | str], ...], str]:
    parts: list[tuple[int, int | str]] = []
    for raw_part in version.replace("-", ".").split("."):
        if not raw_part:
            continue
        if raw_part.isdigit():
            parts.append((0, int(raw_part)))
        else:
            parts.append((1, raw_part))
    return tuple(parts), version


def compare_versions(left: str, right: str) -> int:
    left_key = version_key(left)
    right_key = version_key(right)
    if left_key == right_key:
        return 0
    return 1 if left_key > right_key else -1


def version_change(previous_version: str | None, new_version: str) -> str | None:
    if previous_version is None:
        return None
    comparison = compare_versions(new_version, previous_version)
    if comparison > 0:
        return "upgrade"
    if comparison < 0:
        return "downgrade"
    return "same"


def normalize_agents(agents: Iterable[str]) -> list[str]:
    selected: list[str] = []
    for raw_agent in agents:
        agent_values = [item.strip() for item in raw_agent.split(",")]
        if any(not item for item in agent_values):
            raise InstallerError(f"unknown agent target: {raw_agent}")
        if "all" in agent_values:
            if len(agent_values) > 1:
                raise InstallerError(
                    "agent target 'all' cannot be combined with explicit agents"
                )
            for item in AGENTS:
                if item not in selected:
                    selected.append(item)
            continue
        for agent in agent_values:
            if agent not in AGENTS:
                raise InstallerError(f"unknown agent target: {agent}")
            if agent not in selected:
                selected.append(agent)
    if not selected:
        raise InstallerError("at least one agent target is required")
    return selected


def validate_scope(scope: str) -> None:
    if scope not in SCOPES:
        joined = ", ".join(SCOPES)
        raise InstallerError(f"scope must be one of: {joined}")


def normalize_scope_and_repo_target(scope: str, repo_target: bool) -> tuple[str, bool]:
    if scope == "repo":
        return "dir", True
    validate_scope(scope)
    return scope, repo_target


def normalize_manifest_target(
    scope: str,
    *,
    target_type: object | None,
    repo_target: object | None,
) -> tuple[str, bool]:
    if scope == "repo":
        if target_type == "free":
            return "dir", False
        return "dir", True
    if scope == "dir":
        if isinstance(repo_target, bool):
            return scope, repo_target
        if target_type == "repo":
            return scope, True
        return scope, False
    return scope, False


def bundled_skill_root(project: SkillProject):
    if project.bundled_skill_source is not None:
        root = project.bundled_skill_source
        if root.joinpath("SKILL.md").is_file():
            return root
        raise InstallerError(f"bundled skill source does not contain SKILL.md: {root}")

    packaged = resources.files(project.import_name).joinpath(
        project.required_bundled_skill_path()
    )
    if packaged.joinpath("SKILL.md").is_file():
        return packaged
    raise InstallerError(
        f"bundled skill files were not found for package {project.import_name}"
    )


def skill_frontmatter(skill_text: str, source: Path | PurePosixPath | str) -> str | None:
    lines = skill_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[1:index]) + "\n"
    raise InstallerError(
        f"invalid SKILL.md YAML frontmatter in {source}: missing closing ---"
    )


def validate_skill_frontmatter_text(
    skill_text: str,
    source: Path | PurePosixPath | str,
) -> dict[str, object]:
    frontmatter = skill_frontmatter(skill_text, source)
    if frontmatter is None:
        return {}
    try:
        loaded = OmegaConf.create(frontmatter)
        parsed = OmegaConf.to_container(loaded, resolve=False)
    except (OmegaConfBaseException, YAMLError) as error:
        raise InstallerError(
            f"invalid SKILL.md YAML frontmatter in {source}: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise InstallerError(
            f"invalid SKILL.md YAML frontmatter in {source}: expected a mapping"
        )
    return parsed


def skill_metadata_warning(skill_name: str, metadata: dict[str, object]) -> str | None:
    invalid = []
    for field_name in ("name", "description"):
        value = metadata.get(field_name)
        if not isinstance(value, str) or not value.strip():
            invalid.append(field_name)
    if not invalid:
        return None
    return (
        f"SKILL.md for {skill_name!r} has missing or invalid metadata ({', '.join(invalid)}). "
        "Use non-empty strings so agents can discover the skill."
    )


def validate_skill_frontmatter_file(skill_file) -> dict[str, object]:
    try:
        skill_text = skill_file.read_text()
    except OSError as error:
        raise InstallerError(f"failed to read SKILL.md: {skill_file}") from error
    return validate_skill_frontmatter_text(skill_text, skill_file)


def payload_files(project: SkillProject) -> PayloadFiles:
    config = project.installer_config or load_packaged_installer_config(project)
    if config is None:
        return PayloadFiles()
    return config.installer.payload


def payload_path_text(relative_path: Path | PurePosixPath) -> str:
    return PurePosixPath(*relative_path.parts).as_posix()


def payload_pattern_matches(pattern: str, relative_path: Path | PurePosixPath) -> bool:
    text = payload_path_text(relative_path)
    return fnmatch.fnmatchcase(text, pattern)


def is_payload_path_selected(
    project: SkillProject,
    relative_path: Path | PurePosixPath,
) -> bool:
    payload = payload_files(project)
    return any(
        payload_pattern_matches(pattern, relative_path)
        for pattern in payload.include
    ) and not any(
        payload_pattern_matches(pattern, relative_path)
        for pattern in payload.exclude
    )


def validate_selected_skill_payload(project: SkillProject, copied: list[str]) -> None:
    if "SKILL.md" not in copied:
        raise InstallerError(
            f"installer payload selection for {project.skill_name} did not include "
            "SKILL.md"
        )


def zip_relative_path(filename: str) -> PurePosixPath | None:
    path = PurePosixPath(filename)
    if path.is_absolute() or ".." in path.parts:
        raise InstallerError(f"unsafe path in zip archive: {filename}")
    if not path.parts:
        return None
    return path


def validate_zip_skill_frontmatter(
    archive: zipfile.ZipFile,
    skill_path: PurePosixPath,
    *,
    relative_path_for: Callable[[str], PurePosixPath | None] = zip_relative_path,
    source: Path | PurePosixPath | str,
) -> dict[str, object]:
    selected_info = None
    for info in sorted(archive.infolist(), key=lambda item: item.filename):
        if info.is_dir():
            continue
        relative_path = relative_path_for(info.filename)
        if relative_path != skill_path:
            continue
        selected_info = info
    if selected_info is None:
        raise InstallerError(f"archive did not contain {skill_path.as_posix()}")
    try:
        skill_text = archive.read(selected_info).decode("utf-8")
    except UnicodeDecodeError as error:
        raise InstallerError(f"SKILL.md is not valid UTF-8 in {source}") from error
    return validate_skill_frontmatter_text(skill_text, source)


def validate_install_skill_source(
    project: SkillProject,
    *,
    source_dir: Path | None = None,
    pypi_wheel_path: Path | None = None,
    github_archive_path: Path | None = None,
    github_source: GithubSource | None = None,
) -> dict[str, object]:
    if pypi_wheel_path is not None:
        try:
            with zipfile.ZipFile(pypi_wheel_path) as wheel:
                skill_path = project.wheel_skill_prefix / "SKILL.md"
                return validate_zip_skill_frontmatter(
                    wheel,
                    skill_path,
                    source=f"{pypi_wheel_path}:{skill_path.as_posix()}",
                )
        except (zipfile.BadZipFile, zlib.error, EOFError) as error:
            raise InstallerError(
                f"PyPI wheel is not a valid zip file: {pypi_wheel_path}"
            ) from error

    if github_source is not None:
        if github_archive_path is None:
            raise InstallerError("missing GitHub archive for requested install source")
        try:
            with zipfile.ZipFile(github_archive_path) as archive:
                skill_prefix = github_archive_skill_prefix(
                    archive,
                    github_source.path,
                )
                skill_path = prefixed_skill_file(skill_prefix)
                return validate_zip_skill_frontmatter(
                    archive,
                    skill_path,
                    relative_path_for=github_archive_relative_path,
                    source=f"{github_source.url}:{skill_path.as_posix()}",
                )
        except (zipfile.BadZipFile, zlib.error, EOFError) as error:
            raise InstallerError(
                f"GitHub archive is not a valid zip file: {github_archive_path}"
            ) from error

    root = source_dir or bundled_skill_root(project)
    return validate_skill_frontmatter_file(root.joinpath("SKILL.md"))


def iter_bundled_skill_files(project: SkillProject):
    root = bundled_skill_root(project)

    def walk(node, prefix: Path):
        for child in sorted(node.iterdir(), key=lambda item: item.name):
            relative_path = prefix / child.name
            if child.is_dir():
                if child.name == "__pycache__":
                    continue
                yield from walk(child, relative_path)
            elif child.is_file():
                if child.suffix == ".pyc":
                    continue
                if is_installer_metadata_path(relative_path):
                    continue
                if not is_payload_path_selected(project, relative_path):
                    continue
                yield relative_path, child

    yield from walk(root, Path())


def local_skill_source_for_candidate(path: Path) -> tuple[Path, Path] | None:
    nested_skill = path / "skill" / "SKILL.md"
    if nested_skill.is_file():
        return path, path / "skill"
    root_skill = path / "SKILL.md"
    if root_skill.is_file():
        return path, path
    return None


def find_local_checkout_skill_source(
    start: Path | None = None,
) -> tuple[Path, Path] | None:
    current = (start or Path.cwd()).expanduser().resolve()
    if current.is_file():
        current = current.parent
    root_skill_source: tuple[Path, Path] | None = None
    for candidate in (current, *current.parents):
        nested_skill = candidate / "skill" / "SKILL.md"
        if nested_skill.is_file():
            return candidate, candidate / "skill"
        if root_skill_source is None and (candidate / "SKILL.md").is_file():
            root_skill_source = candidate, candidate
    return root_skill_source


def run_vcs_command(args: list[str], cwd: Path) -> str | None:
    try:
        completed = subprocess.run(
            args,
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def repo_vcs_kind(repo_root: Path) -> str | None:
    if (repo_root / ".sl").exists():
        return "sl"
    if (repo_root / ".git").exists():
        return "git"
    return None


def repo_commit(repo_root: Path, vcs: str) -> str | None:
    if vcs == "sl":
        return run_vcs_command(["sl", "log", "-r", ".", "-T", "{node|short}"], repo_root)
    if vcs == "git":
        return run_vcs_command(["git", "rev-parse", "--short", "HEAD"], repo_root)
    return None


def repo_dirty(repo_root: Path, vcs: str) -> bool | None:
    if vcs == "sl":
        output = run_vcs_command(["sl", "status"], repo_root)
    elif vcs == "git":
        output = run_vcs_command(["git", "status", "--porcelain"], repo_root)
    else:
        return None
    return None if output is None else bool(output)


def local_checkout_version(root: Path, fallback_version: str) -> str:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return fallback_version
    for line in pyproject.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("version"):
            _, _, value = stripped.partition("=")
            version = value.strip().strip('"')
            if version:
                return version
    return fallback_version


def install_source_metadata(
    project: SkillProject,
    start: Path | None = None,
) -> InstallSourceMetadata:
    source = find_local_checkout_skill_source(start)
    if source is None:
        return InstallSourceMetadata(
            packaged_version=project.version,
            editable_available=False,
        )

    local_root, source_dir = source
    repo_root = find_repo_root(source_dir)
    if repo_root is None:
        return InstallSourceMetadata(
            packaged_version=project.version,
            editable_available=False,
        )

    vcs = repo_vcs_kind(repo_root)
    if vcs is None:
        return InstallSourceMetadata(
            packaged_version=project.version,
            editable_available=False,
        )

    return InstallSourceMetadata(
        packaged_version=project.version,
        editable_available=True,
        local_version=local_checkout_version(local_root, project.version),
        source_dir=source_dir,
        repo_root=repo_root,
        vcs=vcs,
        commit=repo_commit(repo_root, vcs),
        dirty=repo_dirty(repo_root, vcs),
    )


def local_checkout_skill_root(
    project: SkillProject,
    start: Path | None = None,
) -> Path:
    metadata = install_source_metadata(project, start)
    if metadata.source_dir is None or not metadata.editable_available:
        raise InstallerError(
            "--editable requires running from a git or sl checkout with "
            "SKILL.md or skill/SKILL.md"
        )
    return metadata.source_dir


def normalize_github_skill_path(value: str | None) -> PurePosixPath | None:
    if value is None:
        return None
    text = value.strip().strip("/")
    if not text or text == ".":
        return None
    path = PurePosixPath(urllib.parse.unquote(text))
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise InstallerError(f"unsafe GitHub skill path: {value}")
    if path.name == "SKILL.md":
        path = path.parent
    return None if path == PurePosixPath(".") else path


def strip_dot_git(repo: str) -> str:
    return repo[:-4] if repo.endswith(".git") else repo


def split_source_url(url: str, parameter: str) -> tuple[str, str | None]:
    scheme, _, rest = url.partition("://")
    location, _, query = rest.partition("?")
    if not location or "#" in rest:
        raise InstallerError(f"Invalid {scheme} source URL")
    if not query:
        return location, None
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    if len(pairs) != 1 or pairs[0][0] != parameter or not pairs[0][1].strip():
        raise InstallerError(f"Expected one non-empty ?{parameter}= value for {scheme}://")
    return location, pairs[0][1]


def parse_github_url(
    url: str,
    *,
    ref: str | None = None,
    path: str | None = None,
) -> GithubSource:
    text = url.strip(" \t\r\n")
    if not text:
        raise InstallerError("GitHub URL must not be empty")

    owner: str
    repo: str
    url_ref: str | None = None
    url_path: str | None = None

    if text.startswith("git@github.com:"):
        rest = text.removeprefix("git@github.com:").strip("/")
        parts = [part for part in rest.split("/") if part]
        if len(parts) != 2:
            raise InstallerError("GitHub SSH URL must look like git@github.com:OWNER/REPO.git")
        owner, repo = parts
        repo = strip_dot_git(repo)
    elif text.startswith("github://"):
        location, url_ref = split_source_url(text, "ref")
        owner, _, rest = location.partition("/")
        repo, _, url_path = rest.partition("/")
        repo = strip_dot_git(repo)
        if (not re.fullmatch(r"[A-Za-z0-9-]+", owner)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo) or repo in {".", ".."}):
            raise InstallerError("Expected github://OWNER/REPO[/PATH]?ref=REF")
        if ref is not None and url_ref is not None:
            raise InstallerError("Use either ?ref= or --github-ref")
        if path is not None and url_path:
            raise InstallerError("Specify the GitHub path only once")
        text = f"https://github.com/{owner}/{repo}"
    else:
        parsed = urllib.parse.urlparse(text)
        host = parsed.netloc.lower()
        if parsed.scheme not in {"http", "https"} or host not in {
            "github.com",
            "www.github.com",
        }:
            raise InstallerError("GitHub URL must use https://github.com/OWNER/REPO")
        parts = [
            urllib.parse.unquote(part)
            for part in parsed.path.split("/")
            if part
        ]
        if len(parts) < 2:
            raise InstallerError("GitHub URL must include OWNER/REPO")
        owner, repo = parts[:2]
        repo = strip_dot_git(repo)
        remaining = parts[2:]
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        url_path = query.get("path", [None])[0]
        if remaining:
            kind = remaining[0]
            if kind not in {"tree", "blob"} or len(remaining) < 2:
                raise InstallerError(
                    "GitHub URL path must be a repository root or "
                    "/tree/REF/SKILL_PATH"
                )
            url_ref = remaining[1]
            if len(remaining) > 2:
                url_path = "/".join(remaining[2:])
        elif ref is None:
            query_refs = query.get("ref", [])
            if any(not value.strip() for value in query_refs):
                raise InstallerError("GitHub ref query value must not be empty")
            if len(set(query_refs)) > 1:
                raise InstallerError("GitHub URL has conflicting ref query values")
            if query_refs:
                url_ref = query_refs[0]

    owner = owner.strip()
    repo = repo.strip()
    if not owner or not repo:
        raise InstallerError("GitHub URL must include OWNER/REPO")

    # A valid Git ref can end in Unicode whitespace. Only test for blank input.
    selected_ref = ref if ref is not None else url_ref
    if selected_ref is None:
        selected_ref = DEFAULT_GITHUB_REF
    if not selected_ref.strip():
        raise InstallerError("GitHub ref must not be empty")
    selected_path = normalize_github_skill_path(path if path is not None else url_path)
    return GithubSource(
        url=text,
        owner=owner,
        repo=repo,
        ref=selected_ref,
        path=selected_path,
    )


def is_repo_root(path: Path) -> bool:
    return (path / ".sl").exists() or (path / ".git").exists()


def find_repo_root(start: Path | None = None) -> Path | None:
    current = (start or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if is_repo_root(candidate):
            return candidate
    return None


def resolve_repo_root(repo: Path | None) -> Path:
    root = find_repo_root(repo)
    if root is None:
        location = str((repo or Path.cwd()).expanduser().resolve())
        raise InstallerError(
            f"--repo requires a .git or .sl repository above {location}"
        )
    return root


def resolve_target_directory(repo: Path | None) -> Path:
    target = (repo or Path.cwd()).expanduser().resolve()
    if target.is_file():
        target = target.parent
    return target


def resolve_home(home: Path | None = None) -> Path:
    return (home or Path.home()).expanduser().resolve()


def resolve_agent_home(
    agent_home: Path | None,
    *,
    default_user_home: Path | None,
    default_name: str,
) -> Path:
    if agent_home is not None:
        return agent_home.expanduser().resolve()
    return resolve_home(default_user_home) / default_name


ANTIGRAVITY_RULE_FRONTMATTER = "---\ntrigger: always_on\n---"


def target_spec(
    project: SkillProject,
    agent: str,
    scope: str,
    *,
    repo_target: bool = False,
    repo: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    gemini_home: Path | None = None,
    antigravity_home: Path | None = None,
) -> TargetSpec:
    if agent not in AGENTS:
        raise InstallerError(f"unknown agent target: {agent}")
    scope, repo_target = normalize_scope_and_repo_target(scope, repo_target)
    if scope == "global" and repo_target:
        raise InstallerError("--repo can only be used with dir scope")

    home_path = resolve_home(home)
    if scope == "dir" and repo_target:
        repo_root = resolve_repo_root(repo)
    elif scope == "dir":
        repo_root = resolve_target_directory(repo)
    else:
        repo_root = None

    layouts: dict[str, dict[str, str | None]] = {
        "codex": {
            "default_home": ".codex",
            "repo_dir": ".codex",
            "hook_file": "AGENTS.md",
            "runtime_hook_file": "hooks.json",
        },
        "claude": {
            "default_home": ".claude",
            "repo_dir": ".claude",
            "hook_file": "CLAUDE.md",
            "runtime_hook_file": None,
        },
        "gemini": {
            "default_home": ".gemini",
            "repo_dir": ".gemini",
            "hook_file": "GEMINI.md",
            "runtime_hook_file": "settings.json",
        },
        "antigravity": {
            "default_home": ".gemini/config",
            "repo_dir": ".agents",
            "hook_file": None,
            "runtime_hook_file": "hooks.json",
        },
    }
    layout = layouts[agent]
    override_homes = {
        "codex": codex_home,
        "claude": claude_home,
        "gemini": gemini_home,
        "antigravity": antigravity_home,
    }
    override_home = override_homes[agent]
    runtime_hook_file = layout["runtime_hook_file"]
    default_home = layout["default_home"]
    repo_dir = layout["repo_dir"]
    hook_file = layout["hook_file"]
    assert default_home is not None and repo_dir is not None

    hook_frontmatter = (
        ANTIGRAVITY_RULE_FRONTMATTER if agent == "antigravity" else None
    )

    if scope == "global":
        agent_dir = resolve_agent_home(
            override_home,
            default_user_home=home_path,
            default_name=default_home,
        )
        skill_dir = agent_dir / "skills" / project.skill_name
        hook_path = (
            agent_dir / "rules" / f"{project.skill_name}.md"
            if agent == "antigravity"
            else agent_dir / (hook_file or "")
        )
        runtime_hook_path = (
            agent_dir / runtime_hook_file if runtime_hook_file is not None else None
        )
    else:
        assert repo_root is not None
        skill_dir = repo_root / repo_dir / "skills" / project.skill_name
        hook_path = (
            repo_root / repo_dir / "rules" / f"{project.skill_name}.md"
            if agent == "antigravity"
            else repo_root / (hook_file or "")
        )
        runtime_hook_path = (
            repo_root / repo_dir / runtime_hook_file
            if runtime_hook_file is not None
            else None
        )

    return TargetSpec(
        agent=agent,
        scope=scope,
        repo_target=repo_target,
        skill_dir=skill_dir,
        hook_path=hook_path,
        runtime_hook_path=runtime_hook_path,
        hook_block=project.hook_block(agent),
        marker_start=project.marker_start,
        marker_end=project.marker_end,
        hook_frontmatter=hook_frontmatter,
    )


def manifest_path(project: SkillProject, skill_dir: Path) -> Path:
    if skill_dir.is_symlink():
        return skill_dir.parent / project.sidecar_manifest_name
    return skill_dir / project.manifest_relative_path


def manifest_path_candidates(project: SkillProject, skill_dir: Path) -> list[Path]:
    candidates = [manifest_path(project, skill_dir)]
    if not skill_dir.is_symlink():
        # Temporary compatibility for very early installs. Remove no earlier
        # than 2027-01-01.
        candidates.append(skill_dir / "scripts" / project.sidecar_manifest_name)
    return candidates


def read_manifest_with_path(
    project: SkillProject,
    skill_dir: Path,
) -> tuple[dict[str, object], Path] | None:
    path = next(
        (
            candidate
            for candidate in manifest_path_candidates(project, skill_dir)
            if candidate.exists()
        ),
        None,
    )
    if path is None:
        return None
    data = read_manifest_file(path)
    accepted_packages = {project.package_name, *project.manifest_package_aliases}
    if data.get("package") not in accepted_packages:
        raise InstallerError(
            f"install manifest is not for {project.package_name}: {path}"
        )
    return data, path


def read_manifest(
    project: SkillProject,
    skill_dir: Path,
) -> dict[str, object] | None:
    found = read_manifest_with_path(project, skill_dir)
    return None if found is None else found[0]


def read_manifest_file(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise InstallerError(f"invalid install manifest: {path}") from error
    if not isinstance(data, dict):
        raise InstallerError(f"install manifest must be a JSON object: {path}")
    if data.get("version") != MANIFEST_VERSION:
        raise InstallerError(f"unsupported install manifest version: {path}")
    for field_name in ("agent", "scope", "skill_dir", "hook_path"):
        if not isinstance(data.get(field_name), str):
            raise InstallerError(f"install manifest missing {field_name}: {path}")
    return data


def manifest_str(manifest: dict[str, object], key: str, path: Path) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not value:
        raise InstallerError(f"install manifest missing {key}: {path}")
    return value


def status_from_manifest(
    manifest: dict[str, object],
    manifest_file: Path,
) -> InstallationStatus:
    agent = manifest_str(manifest, "agent", manifest_file)
    raw_scope = manifest_str(manifest, "scope", manifest_file)
    target_type = manifest.get("target_type")
    scope, repo_target = normalize_manifest_target(
        raw_scope,
        target_type=target_type,
        repo_target=manifest.get("repo_target"),
    )
    skill_dir = Path(manifest_str(manifest, "skill_dir", manifest_file))
    hook_path = Path(manifest_str(manifest, "hook_path", manifest_file))
    install_mode = manifest.get("install_mode")
    skill_name = manifest.get("skill_name")
    package_name = manifest.get("package")
    source_url = manifest.get("source_url")
    source_ref = manifest.get("source_ref")
    source_path = manifest.get("source_path")
    source_dir = manifest.get("source_dir")
    source_commit = manifest.get("source_commit")
    return InstallationStatus(
        agent=agent,
        scope=scope,
        repo_target=repo_target,
        skill_dir=skill_dir,
        status="installed",
        version=manifest_package_version(manifest),
        install_mode=install_mode if isinstance(install_mode, str) else None,
        skill_name=skill_name if isinstance(skill_name, str) else skill_dir.name,
        package_name=package_name if isinstance(package_name, str) else None,
        manifest_path=manifest_file,
        hook_path=hook_path,
        source_url=source_url if isinstance(source_url, str) else None,
        source_ref=source_ref if isinstance(source_ref, str) else None,
        source_path=source_path if isinstance(source_path, str) else None,
        source_dir=source_dir if isinstance(source_dir, str) else None,
        source_commit=source_commit if isinstance(source_commit, str) else None,
    )


def iter_managed_manifest_paths(skills_dir: Path):
    if not skills_dir.is_dir():
        return
    seen: set[Path] = set()
    patterns = (
        "*/.*-install.json",
        # Temporary compatibility for very early installs. Remove no earlier
        # than 2027-01-01.
        "*/scripts/.*-install.json",
        ".*-install.json",
    )
    for pattern in patterns:
        for path in sorted(skills_dir.glob(pattern)):
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            yield path


def managed_manifest_location_matches(
    skills_dir: Path,
    status: InstallationStatus,
    manifest_path: Path,
) -> bool:
    skill_dir = status.skill_dir
    if skill_dir is None or skill_dir.parent != skills_dir:
        return False
    manifest_name = f".{skill_dir.name}-install.json"
    if skill_dir.is_symlink():
        return manifest_path.parent == skills_dir and manifest_path.name == manifest_name
    current_manifest = skill_dir / manifest_name
    return manifest_path == current_manifest or (
        manifest_path == skill_dir / "scripts" / manifest_name
        and not current_manifest.exists()
    )


def discover_managed_installations_for_target(
    spec: TargetSpec,
    *,
    for_list: bool = False,
) -> list[InstallationStatus]:
    statuses: list[InstallationStatus] = []
    skills_dir = spec.skill_dir.parent
    for path in iter_managed_manifest_paths(skills_dir) or ():
        try:
            manifest = read_manifest_file(path)
            status = status_from_manifest(manifest, path)
        except FileNotFoundError:
            if for_list:
                continue
            raise
        except OSError as error:
            if for_list:
                reason = error.strerror or str(error)
                raise InstallerError(
                    f"could not read install manifest: {path}: {reason}"
                ) from error
            raise
        except (InstallerError, UnicodeDecodeError):
            continue
        if for_list and not managed_manifest_location_matches(
            skills_dir, status, path
        ):
            continue
        if (
            status.agent != spec.agent
            or status.scope != spec.scope
            or (not for_list and status.repo_target != spec.repo_target)
        ):
            continue
        statuses.append(status)
    return statuses


def discover_managed_installations(
    project: SkillProject,
    *,
    repo: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    gemini_home: Path | None = None,
    antigravity_home: Path | None = None,
) -> list[InstallationStatus]:
    statuses: list[InstallationStatus] = []
    seen: set[Path] = set()
    for agent in AGENTS:
        for scope in SCOPES:
            repo_targets = (False, True) if scope == "dir" else (False,)
            for repo_target in repo_targets:
                try:
                    spec = target_spec(
                        project,
                        agent,
                        scope,
                        repo_target=repo_target,
                        repo=repo,
                        home=home,
                        codex_home=codex_home,
                        claude_home=claude_home,
                        gemini_home=gemini_home,
                        antigravity_home=antigravity_home,
                    )
                except InstallerError:
                    continue
                for status in discover_managed_installations_for_target(spec):
                    if status.manifest_path is None or status.manifest_path in seen:
                        continue
                    seen.add(status.manifest_path)
                    statuses.append(status)
    return statuses


def inspect_installation(
    project: SkillProject,
    agent: str,
    scope: str,
    *,
    repo_target: bool = False,
    repo: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    gemini_home: Path | None = None,
    antigravity_home: Path | None = None,
) -> InstallationStatus:
    try:
        spec = target_spec(
            project,
            agent,
            scope,
            repo_target=repo_target,
            repo=repo,
            home=home,
            codex_home=codex_home,
            claude_home=claude_home,
            gemini_home=gemini_home,
            antigravity_home=antigravity_home,
        )
    except InstallerError as error:
        return InstallationStatus(
            agent=agent,
            scope=scope,
            repo_target=repo_target,
            skill_dir=None,
            status="unavailable",
            error=str(error),
        )

    if not (spec.skill_dir.exists() or spec.skill_dir.is_symlink()):
        return InstallationStatus(
            agent=agent,
            scope=scope,
            repo_target=spec.repo_target,
            skill_dir=spec.skill_dir,
            status="not-installed",
        )

    try:
        manifest = read_manifest(project, spec.skill_dir)
    except InstallerError as error:
        return InstallationStatus(
            agent=agent,
            scope=scope,
            repo_target=spec.repo_target,
            skill_dir=spec.skill_dir,
            status="unowned",
            error=str(error),
        )

    if manifest is None:
        return InstallationStatus(
            agent=agent,
            scope=scope,
            repo_target=spec.repo_target,
            skill_dir=spec.skill_dir,
            status="unowned",
        )

    install_mode = manifest.get("install_mode")
    return InstallationStatus(
        agent=agent,
        scope=scope,
        repo_target=spec.repo_target,
        skill_dir=spec.skill_dir,
        status="installed",
        version=manifest_package_version(manifest),
        install_mode=install_mode if isinstance(install_mode, str) else None,
    )


def inspect_installations(
    project: SkillProject,
    *,
    repo: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    gemini_home: Path | None = None,
    antigravity_home: Path | None = None,
) -> list[InstallationStatus]:
    return [
        inspect_installation(
            project,
            agent,
            scope,
            repo_target=repo_target,
            repo=repo,
            home=home,
            codex_home=codex_home,
            claude_home=claude_home,
            gemini_home=gemini_home,
            antigravity_home=antigravity_home,
        )
        for agent in AGENTS
        for scope in SCOPES
        for repo_target in ((False, True) if scope == "dir" else (False,))
    ]


def missing_parent_dirs(path: Path) -> list[Path]:
    missing: list[Path] = []
    current = path.parent
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    return missing


def remember_created_dirs(created_dirs: list[Path], path: Path) -> None:
    for directory in missing_parent_dirs(path):
        if directory not in created_dirs:
            created_dirs.append(directory)
    path.parent.mkdir(parents=True, exist_ok=True)


def remove_existing_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def unique_sibling_path(path: Path, label: str) -> Path:
    return path.parent / f".{path.name}.{label}-{uuid4().hex}"


def copy_bundled_skill(project: SkillProject, skill_dir: Path) -> list[str]:
    copied: list[str] = []
    for relative_path, source in iter_bundled_skill_files(project):
        target = skill_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_skill_file(source, target)
        copied.append(relative_path.as_posix())
    validate_selected_skill_payload(project, copied)
    return copied


def fetch_json_url(
    url: str,
    *,
    timeout: float = PYPI_METADATA_TIMEOUT_SECONDS,
) -> dict[str, object]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = response.read()
    except (TimeoutError, urllib.error.URLError) as error:
        raise InstallerError(f"failed to fetch PyPI metadata: {error}") from error

    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise InstallerError("PyPI metadata response was not valid JSON") from error
    if not isinstance(data, dict):
        raise InstallerError("PyPI metadata response was not a JSON object")
    return data


def published_pypi_versions(
    project: SkillProject,
    *,
    limit: int = 20,
    timeout: float = PYPI_METADATA_TIMEOUT_SECONDS,
) -> list[str]:
    metadata = fetch_json_url(
        f"{project.pypi_base_url}/{project.pypi_name}/json",
        timeout=timeout,
    )
    releases = metadata.get("releases")
    if not isinstance(releases, dict):
        raise InstallerError("PyPI metadata did not contain releases")

    versions = [
        version
        for version, files in releases.items()
        if isinstance(version, str)
        and isinstance(files, list)
        and any(
            isinstance(item, dict) and item.get("packagetype") == "bdist_wheel"
            for item in files
        )
    ]
    return sorted(versions, key=version_key, reverse=True)[:limit]


def download_url(
    url: str,
    target: Path,
    *,
    timeout: float = PYPI_DOWNLOAD_TIMEOUT_SECONDS,
    description: str = "download",
) -> Path:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response, target.open(
            "wb"
        ) as output:
            shutil.copyfileobj(response, output)
    except (TimeoutError, urllib.error.URLError) as error:
        raise InstallerError(f"failed to download {description}: {error}") from error
    except OSError as error:
        raise InstallerError(f"failed to write {description}: {target}") from error
    return target


def file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wheel_distribution_version(wheel_path: Path) -> tuple[str, str]:
    try:
        distribution, version, _build, _tags = parse_wheel_filename(wheel_path.name)
    except InvalidWheelFilename as error:
        raise InstallerError(f"pip produced invalid wheel filename: {wheel_path}") from error
    return str(distribution), str(version)


def require_distribution_requirement(
    package: str,
    find_links: Path | None,
    *,
    display: str | None = None,
) -> None:
    location = str(find_links) if find_links is not None else "the package index"
    shown_package = package if display is None else display
    direct_url = None
    try:
        requirement = Requirement(package)
    except InvalidRequirement as error:
        if package.strip().lower().startswith(("https://", "http://")):
            direct_url = package.strip()
        else:
            raise InstallerError(
                "external wheel package must be a name and version requirement "
                f"to resolve from {location}: {shown_package}"
            ) from error
    else:
        direct_url = requirement.url
    if direct_url is not None:
        if find_links is not None:
            raise InstallerError(
                "external wheel package must not use a direct reference "
                f"to resolve from {location}: {shown_package}"
            )
        try:
            url = urllib.parse.urlsplit(direct_url)
        except ValueError as error:
            raise InstallerError(
                f"external wheel package has an invalid direct reference URL: {shown_package}"
            ) from error
        if (
            url.scheme in {"https", "http"}
            and url.netloc
            and url.path.lower().endswith(".whl")
        ):
            return
        raise InstallerError(
            "external wheel package must not use a direct reference "
            f"to resolve from {location}: {shown_package}"
        )
    if is_distribution_archive_filename(package):
        raise InstallerError(
            "external wheel package must be a distribution name, not a filename, "
            f"to resolve from {location}: {shown_package}"
        )


def is_distribution_archive_filename(value: str) -> bool:
    try:
        parse_wheel_filename(value.strip())
    except InvalidWheelFilename:
        pass
    else:
        return True
    try:
        parse_sdist_filename(value.strip())
    except InvalidSdistFilename:
        return False
    return True


def wheelhouse_pip_environment() -> dict[str, str]:
    return {**os.environ, "PIP_CONFIG_FILE": os.devnull}


def run_pip_wheel(
    *,
    package: str,
    wheel_dir: Path,
    editable: str | None = None,
    cwd: Path | None = None,
    find_links: Path | None = None,
) -> Path:
    target = editable if editable is not None else package
    if target is None or not target.strip():
        raise InstallerError("external wheel package must not be empty")
    wheel_dir.mkdir(parents=True, exist_ok=True)
    before = set(wheel_dir.glob("*.whl"))
    command = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--disable-pip-version-check",
        "--no-input",
        "--no-deps",
        "--wheel-dir",
        str(wheel_dir),
    ]
    if find_links is not None:
        require_distribution_requirement(package, find_links)
        command.extend(
            [
                "--isolated",
                "--no-index",
                "--only-binary=:all:",
                "--find-links",
                str(find_links),
            ]
        )
    command.append(target)
    try:
        if find_links is None:
            completed = subprocess.run(
                command,
                cwd=cwd,
                text=True,
                capture_output=True,
                check=False,
            )
        else:
            with tempfile.TemporaryDirectory(
                prefix="agent-skill-installer-pip-cwd-"
            ) as isolated_cwd:
                completed = subprocess.run(
                    command,
                    cwd=isolated_cwd,
                    text=True,
                    capture_output=True,
                    check=False,
                    env=wheelhouse_pip_environment(),
                )
    except OSError as error:
        raise InstallerError(f"failed to run pip wheel for {package}: {error}") from error
    if completed.returncode != 0:
        output = (completed.stderr or completed.stdout).strip()
        detail = f": {output}" if output else ""
        if find_links is not None:
            raise InstallerError(
                f"pip wheel failed for {package} resolving from {find_links}{detail}"
            )
        raise InstallerError(f"pip wheel failed for {package}{detail}")
    wheels = sorted(set(wheel_dir.glob("*.whl")) - before)
    if len(wheels) != 1:
        raise InstallerError(
            f"pip wheel for {package} produced {len(wheels)} wheels; expected 1"
        )
    return wheels[0]


def build_pypi_wheel(
    *,
    package: str,
    wheel_dir: Path,
) -> tuple[Path, str]:
    wheel_path = run_pip_wheel(package=package, wheel_dir=wheel_dir)
    _distribution, version = wheel_distribution_version(wheel_path)
    return wheel_path, version


def download_pypi_wheel(
    project: SkillProject,
    version: str,
    download_dir: Path,
) -> Path:
    version = version.strip()
    if not version:
        raise InstallerError("PyPI version must not be empty")
    wheel_path, _resolved_version = build_pypi_wheel(
        package=f"{project.pypi_name}=={version}",
        wheel_dir=download_dir,
    )
    return wheel_path


def build_external_wheel(
    *,
    package: str,
    wheel_dir: Path,
    editable: str | None = None,
    cwd: Path | None = None,
    find_links: Path | None = None,
) -> tuple[Path, str, str, str]:
    wheel_path = run_pip_wheel(
        package=package,
        wheel_dir=wheel_dir,
        editable=editable,
        cwd=cwd,
        find_links=find_links,
    )
    distribution, version = wheel_distribution_version(wheel_path)
    return wheel_path, file_sha256(wheel_path), distribution, version


def github_archive_url(source: GithubSource) -> str:
    owner = urllib.parse.quote(source.owner, safe="")
    repo = urllib.parse.quote(source.repo, safe="")
    ref = urllib.parse.quote(source.ref, safe="/")
    return f"https://codeload.github.com/{owner}/{repo}/zip/{ref}"


def download_github_archive(source: GithubSource, download_dir: Path) -> Path:
    return download_url(
        github_archive_url(source),
        download_dir / "github-source.zip",
        timeout=GITHUB_DOWNLOAD_TIMEOUT_SECONDS,
        description="GitHub archive",
    )


def github_archive_relative_path(filename: str) -> PurePosixPath | None:
    path = PurePosixPath(filename)
    if path.is_absolute() or ".." in path.parts:
        raise InstallerError(f"unsafe path in GitHub archive: {filename}")
    if len(path.parts) < 2:
        return None
    relative = PurePosixPath(*path.parts[1:])
    if not relative.parts:
        return None
    if "__pycache__" in relative.parts or relative.suffix == ".pyc":
        return None
    return relative


def prefixed_skill_file(prefix: PurePosixPath) -> PurePosixPath:
    return prefix / "SKILL.md" if prefix.parts else PurePosixPath("SKILL.md")


def is_installer_metadata_path(relative_path: Path | PurePosixPath) -> bool:
    return (
        len(relative_path.parts) == 1
        and relative_path.name in INSTALLER_METADATA_FILE_NAMES
    )


def copy_skill_file(source, target: Path) -> None:
    target.write_bytes(source.read_bytes())
    try:
        mode = source.stat().st_mode
    except (AttributeError, OSError):
        return
    chmod_if_executable(target, mode & 0o777)


def zip_info_mode(info: zipfile.ZipInfo) -> int | None:
    mode = info.external_attr >> 16
    if mode == 0:
        return None
    return mode & 0o777


def chmod_if_executable(target: Path, mode: int) -> None:
    if mode & 0o111:
        target.chmod(mode)


def chmod_from_zip_info(target: Path, info: zipfile.ZipInfo) -> None:
    mode = zip_info_mode(info)
    if mode is not None:
        chmod_if_executable(target, mode)


def github_archive_skill_prefix(
    archive: zipfile.ZipFile,
    source_path: PurePosixPath | None,
) -> PurePosixPath:
    files = {
        relative
        for info in archive.infolist()
        if not info.is_dir()
        for relative in [github_archive_relative_path(info.filename)]
        if relative is not None
    }
    candidates = (
        [source_path]
        if source_path is not None
        else [PurePosixPath("skill"), PurePosixPath(".")]
    )
    for candidate in candidates:
        assert candidate is not None
        if prefixed_skill_file(candidate) in files:
            return candidate
    if source_path is not None:
        raise InstallerError(
            "GitHub archive did not contain "
            f"{prefixed_skill_file(source_path).as_posix()}"
        )
    raise InstallerError("GitHub archive did not contain SKILL.md or skill/SKILL.md")


def github_archive_skill_relative_path(
    project: SkillProject,
    filename: str,
    skill_prefix: PurePosixPath,
) -> Path | None:
    relative = github_archive_relative_path(filename)
    if relative is None:
        return None
    if skill_prefix.parts:
        if relative.parts[: len(skill_prefix.parts)] != skill_prefix.parts:
            return None
        relative = PurePosixPath(*relative.parts[len(skill_prefix.parts) :])
    if not relative.parts:
        return None
    if is_installer_metadata_path(relative):
        return None
    if relative == PurePosixPath(project.manifest_relative_path.as_posix()):
        return None
    if not is_payload_path_selected(project, relative):
        return None
    return Path(*relative.parts)


def copy_zip_skill_files(
    archive: zipfile.ZipFile,
    skill_dir: Path,
    relative_path_for: Callable[[str], Path | None],
) -> list[str]:
    copied: list[str] = []
    for info in sorted(archive.infolist(), key=lambda item: item.filename):
        if info.is_dir():
            continue
        relative_path = relative_path_for(info.filename)
        if relative_path is None:
            continue
        target = skill_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive.read(info))
        chmod_from_zip_info(target, info)
        copied.append(relative_path.as_posix())
    return copied


def safe_external_wheel_path(value: str) -> PurePosixPath:
    text = value.strip()
    if not text:
        raise InstallerError("external wheel path must not be empty")
    path = PurePosixPath(text)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise InstallerError(f"unsafe external wheel path: {value}")
    return path


def safe_external_wheel_skill_path(project: SkillProject, value: str) -> Path:
    text = value.strip()
    if not text:
        raise InstallerError("external wheel skill path must not be empty")
    posix_path = PurePosixPath(text)
    if not posix_path.parts or posix_path.is_absolute() or any(
        part in {"", ".", ".."} for part in posix_path.parts
    ):
        raise InstallerError(f"unsafe external wheel skill path: {value}")
    path = Path(*posix_path.parts)
    if is_installer_metadata_path(path) or path == project.manifest_relative_path:
        raise InstallerError(f"external wheel skill path is reserved: {value}")
    return path


def external_copy_paths(
    project: SkillProject,
    rule: ExternalWheelCopy,
    reserved_paths: set[str],
    copied_paths: set[str],
) -> tuple[PurePosixPath, Path]:
    source = safe_external_wheel_path(rule.wheel_path)
    target = safe_external_wheel_skill_path(project, rule.skill_path)
    key = target.as_posix()
    if key in copied_paths or (key in reserved_paths and not rule.replace):
        raise InstallerError(
            f"external wheel copy would overwrite installed skill file: {key}"
        )
    if any(
        key.startswith(path + "/") or path.startswith(key + "/")
        for path in reserved_paths
    ):
        raise InstallerError(
            f"external wheel copy would overlap installed skill file: {key}"
        )
    copied_paths.add(key)
    reserved_paths.add(key)
    return source, target


def copy_external_wheel_files(
    project: SkillProject,
    wheel_path: Path,
    skill_dir: Path,
    copies,
    reserved_paths: set[str],
    copied_paths: set[str],
) -> list[WheelFileCopyRecord]:
    copied: list[WheelFileCopyRecord] = []
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            names = {PurePosixPath(info.filename): info for info in archive.infolist()}
            for rule in copies:
                source, target_relative = external_copy_paths(
                    project, rule, reserved_paths, copied_paths
                )
                info = names.get(source)
                if info is None or info.is_dir():
                    raise InstallerError(
                        f"external wheel did not contain declared file: "
                        f"{source.as_posix()}"
                    )
                target = skill_dir / target_relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(info))
                chmod_from_zip_info(target, info)
                if rule.executable:
                    target.chmod((target.stat().st_mode & 0o777) | 0o755)
                copied.append(
                    WheelFileCopyRecord(
                        wheel_path=source.as_posix(),
                        skill_path=target_relative.as_posix(),
                        executable=bool(rule.executable),
                        replace=bool(rule.replace),
                    )
                )
    except (zipfile.BadZipFile, zlib.error, EOFError) as error:
        raise InstallerError(
            f"external wheel is not a valid zip file: {wheel_path}"
        ) from error
    return copied


def validate_external_wheel_files(
    project: SkillProject,
    wheel_path: Path,
    copies,
) -> None:
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            names = {PurePosixPath(info.filename): info for info in archive.infolist()}
            for rule in copies:
                source = safe_external_wheel_path(rule.wheel_path)
                safe_external_wheel_skill_path(project, rule.skill_path)
                info = names.get(source)
                if info is None or info.is_dir():
                    raise InstallerError(
                        f"external wheel did not contain declared file: "
                        f"{source.as_posix()}"
                    )
    except zipfile.BadZipFile as error:
        raise InstallerError(
            f"external wheel is not a valid zip file: {wheel_path}"
        ) from error


def external_wheel_sources(project: SkillProject):
    config = project.installer_config
    if config is None:
        config = load_packaged_installer_config(project)
    return [] if config is None else config.installer.external_wheels


def prepare_external_wheels(
    project: SkillProject,
    download_dir: Path,
    *,
    source_dir: Path | None = None,
    wheelhouse: Path | None = None,
    github: bool = False,
) -> list[PreparedExternalWheel]:
    external_wheels = external_wheel_sources(project)
    if not external_wheels:
        return []

    revision = project.revision
    if revision is not None:
        source_dir = (
            revision.root / (project.source_skill_path or ".")
            if revision.build_from_source else None
        )

    build_paths: list[str | None] = []
    for external_wheel in external_wheels:
        package = external_wheel.package.strip()
        if not package:
            raise InstallerError("external wheel package must not be empty")
        editable = (
            external_wheel.editable.strip()
            if source_dir is not None
            and external_wheel.editable is not None
            else None
        )
        if editable == "":
            raise InstallerError(
                f"external wheel editable path must not be empty for {package}"
            )
        if editable is not None and revision is not None:
            assert source_dir is not None
            if "\x00" in editable:
                raise InstallerError(f"invalid companion build path: {editable!r}")
            try:
                path = (source_dir / editable).resolve()
            except (OSError, RuntimeError, ValueError) as error:
                raise InstallerError(
                    f"invalid companion build path: {editable}"
                ) from error
            if (
                PureWindowsPath(editable).anchor
                or Path(editable).is_absolute()
                or not path.is_relative_to(revision.root.resolve())
            ):
                raise InstallerError(
                    f"companion build path escapes the snapshot: {editable}"
                )
            if not path.is_dir():
                raise InstallerError(f"missing companion build directory: {editable}")
        build_paths.append(editable)

    prepared: list[PreparedExternalWheel] = []
    for external_wheel, editable in zip(external_wheels, build_paths):
        package = external_wheel.package.strip()
        build_path = editable
        cwd = source_dir
        build_temp = None
        find_links = None if editable is not None else wheelhouse
        try:
            if editable is not None and revision is not None:
                # A build backend can write into its working tree, so each build
                # receives a fresh copy of the selected revision.
                build_temp = tempfile.TemporaryDirectory(
                    prefix="agent-skill-installer-source-build-",
                    dir=download_dir,
                )
                root = Path(build_temp.name) / "snapshot"
                shutil.copytree(revision.root, root)
                cwd = (root / (project.source_skill_path or ".") / editable).resolve()
                # A file URI keeps pip from interpreting brackets as extras.
                build_path = cwd.as_uri()
            if editable is None and (github or revision is not None):
                require_distribution_requirement(package, None)
                cwd = download_dir / "pip-cwd"
                cwd.mkdir(exist_ok=True)
            wheel_path, digest, distribution, version = build_external_wheel(
                package=package,
                wheel_dir=download_dir,
                editable=build_path,
                cwd=cwd,
                find_links=find_links,
            )
        finally:
            if build_temp is not None:
                build_temp.cleanup()
        validate_external_wheel_files(project, wheel_path, external_wheel.copies)
        prepared.append(
            PreparedExternalWheel(
                external_wheel=external_wheel,
                wheel_path=wheel_path,
                digest=digest,
                distribution=distribution,
                version=version,
                editable=editable,
                wheelhouse=None if find_links is None else str(find_links),
            )
        )
    return prepared


def copy_prepared_external_wheels(
    project: SkillProject,
    skill_dir: Path,
    prepared_external_wheels: list[PreparedExternalWheel],
    existing_skill_files: Iterable[str],
) -> tuple[list[str], list[ExternalWheelInstallRecord]]:
    copied_files: list[str] = []
    records: list[ExternalWheelInstallRecord] = []
    reserved_paths = set(existing_skill_files)
    copied_paths: set[str] = set()
    for prepared in prepared_external_wheels:
        external_wheel = prepared.external_wheel
        files = copy_external_wheel_files(
            project,
            prepared.wheel_path,
            skill_dir,
            external_wheel.copies,
            reserved_paths,
            copied_paths,
        )
        copied_files.extend(file.skill_path for file in files)
        records.append(
            ExternalWheelInstallRecord(
                package=external_wheel.package.strip(),
                editable=prepared.editable,
                wheelhouse=prepared.wheelhouse,
                distribution=prepared.distribution,
                version=prepared.version,
                filename=prepared.wheel_path.name,
                sha256=prepared.digest,
                copies=tuple(files),
            )
        )
    return copied_files, records


def copy_github_archive_skill(
    project: SkillProject,
    archive_path: Path,
    skill_dir: Path,
    source_path: PurePosixPath | None = None,
) -> list[str]:
    try:
        with zipfile.ZipFile(archive_path) as archive:
            skill_prefix = github_archive_skill_prefix(archive, source_path)
            copied = copy_zip_skill_files(
                archive,
                skill_dir,
                lambda filename: github_archive_skill_relative_path(
                    project,
                    filename,
                    skill_prefix,
                ),
            )
    except (zipfile.BadZipFile, zlib.error, EOFError) as error:
        raise InstallerError(
            f"GitHub archive is not a valid zip file: {archive_path}"
        ) from error

    validate_selected_skill_payload(project, copied)
    return copied


def wheel_metadata_entry(archive: zipfile.ZipFile) -> zipfile.ZipInfo | None:
    for info in archive.infolist():
        if info.is_dir():
            continue
        path = PurePosixPath(info.filename)
        if len(path.parts) != 2:
            continue
        if not path.parts[0].endswith(".dist-info") or path.name != "METADATA":
            continue
        return info
    return None


def wheel_skill_relative_path(
    project: SkillProject,
    filename: str,
) -> Path | None:
    path = PurePosixPath(filename)
    if path.is_absolute() or ".." in path.parts:
        raise InstallerError(f"unsafe path in PyPI wheel: {filename}")
    prefix = project.wheel_skill_prefix
    if path.parts[: len(prefix.parts)] != prefix.parts:
        return None

    relative = PurePosixPath(*path.parts[len(prefix.parts) :])
    if not relative.parts:
        return None
    if "__pycache__" in relative.parts or relative.suffix == ".pyc":
        return None
    if is_installer_metadata_path(relative):
        return None
    if relative == PurePosixPath(project.manifest_relative_path.as_posix()):
        return None
    if not is_payload_path_selected(project, relative):
        return None
    return Path(*relative.parts)


def copy_pypi_wheel_skill(
    project: SkillProject,
    wheel_path: Path,
    skill_dir: Path,
) -> list[str]:
    try:
        with zipfile.ZipFile(wheel_path) as wheel:
            skill_path = project.wheel_skill_prefix / "SKILL.md"
            validate_zip_skill_frontmatter(
                wheel,
                skill_path,
                source=f"{wheel_path}:{skill_path.as_posix()}",
            )
            copied = copy_zip_skill_files(
                wheel,
                skill_dir,
                lambda filename: wheel_skill_relative_path(project, filename),
            )
    except (zipfile.BadZipFile, zlib.error, EOFError) as error:
        raise InstallerError(
            f"PyPI wheel is not a valid zip file: {wheel_path}"
        ) from error

    validate_selected_skill_payload(project, copied)
    return copied


def iter_local_skill_files(
    project: SkillProject,
    root: Path,
    *,
    apply_payload_filter: bool = True,
):
    for source in sorted(root.rglob("*")):
        relative_path = source.relative_to(root)
        if "__pycache__" in relative_path.parts:
            continue
        if source.is_dir():
            continue
        if source.suffix == ".pyc":
            continue
        if is_installer_metadata_path(relative_path):
            continue
        if relative_path == project.manifest_relative_path:
            continue
        if apply_payload_filter and not is_payload_path_selected(
            project,
            relative_path,
        ):
            continue
        yield relative_path, source


def symlink_local_skill(
    project: SkillProject,
    skill_dir: Path,
    source_root: Path,
) -> list[str]:
    skill_dir.symlink_to(source_root, target_is_directory=True)
    return [
        relative_path.as_posix()
        for relative_path, _source in iter_local_skill_files(
            project,
            source_root,
            apply_payload_filter=False,
        )
    ]


def normalize_block_text(text: str) -> str:
    return text.rstrip() + "\n"


def replace_marked_block(
    text: str,
    block: str,
    *,
    start_marker: str,
    end_marker: str,
) -> str:
    block = normalize_block_text(block)
    start = text.find(start_marker)
    if start == -1:
        prefix = text.rstrip()
        if not prefix:
            return block
        return prefix + "\n\n" + block

    end = text.find(end_marker, start)
    if end == -1:
        raise InstallerError(f"found {start_marker!r} without matching {end_marker!r}")
    end += len(end_marker)
    while end < len(text) and text[end] in " \t":
        end += 1
    if end < len(text) and text[end] == "\n":
        end += 1

    before = text[:start].rstrip()
    after = text[end:].lstrip("\n").rstrip()
    parts = [part for part in (before, block.rstrip(), after) if part]
    return "\n\n".join(parts) + "\n"


def remove_marked_block(
    text: str,
    *,
    start_marker: str,
    end_marker: str,
) -> tuple[str, bool]:
    start = text.find(start_marker)
    if start == -1:
        return text, False
    end = text.find(end_marker, start)
    if end == -1:
        raise InstallerError(f"found {start_marker!r} without matching {end_marker!r}")
    end += len(end_marker)
    while end < len(text) and text[end] in " \t":
        end += 1
    if end < len(text) and text[end] == "\n":
        end += 1

    before = text[:start].rstrip()
    after = text[end:].lstrip("\n").rstrip()
    parts = [part for part in (before, after) if part]
    if not parts:
        return "", True
    return "\n\n".join(parts) + "\n", True


def is_empty_hook_content(
    text: str,
    *,
    hook_frontmatter: str | None = None,
) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if (
        hook_frontmatter is not None
        and stripped.splitlines() == hook_frontmatter.strip().splitlines()
    ):
        return True
    return False


def updated_hook_content(spec: TargetSpec) -> str:
    if spec.hook_path.exists():
        try:
            existing = (
                spec.hook_path.read_bytes().decode("utf-8")
                if spec.agent == "antigravity"
                else spec.hook_path.read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError) as error:
            raise InstallerError(
                f"failed to read discoverability file {spec.hook_path}: {error}"
            ) from error
    else:
        existing = ""
    if not existing.strip() and spec.hook_frontmatter:
        existing = spec.hook_frontmatter.rstrip() + "\n"
    return replace_marked_block(
        existing,
        spec.hook_block,
        start_marker=spec.marker_start,
        end_marker=spec.marker_end,
    )


def install_hook(spec: TargetSpec) -> None:
    updated = updated_hook_content(spec)
    spec.hook_path.parent.mkdir(parents=True, exist_ok=True)
    if spec.agent == "antigravity":
        spec.hook_path.write_bytes(updated.encode("utf-8"))
    else:
        spec.hook_path.write_text(updated, encoding="utf-8")


def validate_antigravity_rule_activation(spec: TargetSpec) -> None:
    if spec.agent != "antigravity" or not spec.hook_path.exists():
        return
    try:
        existing = spec.hook_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise InstallerError(
            f"failed to read Antigravity rule file {spec.hook_path}: {error}"
        ) from error
    if is_empty_hook_content(existing, hook_frontmatter=spec.hook_frontmatter):
        return
    frontmatter = skill_frontmatter(existing, spec.hook_path)
    if frontmatter is None:
        raise InstallerError(
            "existing Antigravity rule must declare trigger: always_on: "
            f"{spec.hook_path}"
        )
    try:
        loaded = OmegaConf.create(frontmatter)
        parsed = OmegaConf.to_container(loaded, resolve=False)
    except (OmegaConfBaseException, YAMLError) as error:
        raise InstallerError(
            f"invalid Antigravity rule YAML frontmatter: {spec.hook_path}"
        ) from error
    if not isinstance(parsed, dict) or parsed.get("trigger") != "always_on":
        trigger = parsed.get("trigger") if isinstance(parsed, dict) else None
        raise InstallerError(
            "existing Antigravity rule has incompatible trigger; "
            f"expected always_on, found {trigger!r}: {spec.hook_path}"
        )


def plan_uninstall_hook(
    spec: TargetSpec,
    *,
    start_marker: str | None = None,
    end_marker: str | None = None,
) -> tuple[str, bool] | None:
    if not spec.hook_path.exists():
        return None
    try:
        existing = (
            spec.hook_path.read_bytes().decode("utf-8")
            if spec.agent == "antigravity"
            else spec.hook_path.read_text(encoding="utf-8")
        )
    except UnicodeDecodeError as error:
        raise InstallerError(
            f"failed to read rule file as UTF-8: {spec.hook_path}"
        ) from error
    return remove_marked_block(
        existing,
        start_marker=start_marker or spec.marker_start,
        end_marker=end_marker or spec.marker_end,
    )


def apply_uninstall_hook(
    spec: TargetSpec,
    plan: tuple[str, bool] | None,
    *,
    delete_if_empty: bool,
) -> bool:
    if plan is None:
        return False
    updated, changed = plan
    if not changed:
        return False
    if delete_if_empty and is_empty_hook_content(
        updated,
        hook_frontmatter=spec.hook_frontmatter,
    ):
        spec.hook_path.unlink()
    else:
        if spec.agent == "antigravity":
            spec.hook_path.write_bytes(updated.encode("utf-8"))
        else:
            spec.hook_path.write_text(updated, encoding="utf-8")
    return True


def uninstall_hook(
    spec: TargetSpec,
    *,
    delete_if_empty: bool,
    start_marker: str | None = None,
    end_marker: str | None = None,
) -> bool:
    return apply_uninstall_hook(
        spec,
        plan_uninstall_hook(
            spec,
            start_marker=start_marker,
            end_marker=end_marker,
        ),
        delete_if_empty=delete_if_empty,
    )


CODEX_RUNTIME_HOOK_FORMAT = "codex-hooks-json"
GEMINI_RUNTIME_HOOK_FORMAT = "gemini-settings-json"
ANTIGRAVITY_RUNTIME_HOOK_FORMAT = "antigravity-hooks-json"
RUNTIME_HOOK_FORMATS = {
    "codex": CODEX_RUNTIME_HOOK_FORMAT,
    "gemini": GEMINI_RUNTIME_HOOK_FORMAT,
    "antigravity": ANTIGRAVITY_RUNTIME_HOOK_FORMAT,
}
RUNTIME_HOOK_LABELS = {
    "codex": "Codex hooks",
    "gemini": "Gemini hooks",
    "antigravity": "Antigravity hooks",
}
GEMINI_HOOK_RESERVED_KEYS = frozenset({"enabled", "disabled", "notifications"})
ANTIGRAVITY_HOOK_RESERVED_KEYS = frozenset({"enabled"})
ANTIGRAVITY_GROUPED_HOOK_EVENTS = frozenset({"PreToolUse", "PostToolUse"})
ANTIGRAVITY_FLAT_HOOK_EVENTS = frozenset(
    {"SessionStart", "PreInvocation", "PostInvocation", "Stop"}
)


def _without_none(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _without_none(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list):
        return [_without_none(item) for item in value]
    return value


def _append_unique_hook_group(
    entries: dict[str, list[dict[str, object]]],
    event: str,
    group: dict[str, object],
) -> None:
    groups = entries.setdefault(event, [])
    if group not in groups:
        groups.append(group)


def _normalized_skill_executable(value: object, *, location: str) -> Path:
    if not isinstance(value, str) or not value:
        raise InstallerError(f"{location}.executable must be a non-empty string")
    if value != value.strip():
        raise InstallerError(
            f"{location}.executable must be a normalized relative path"
        )
    posix_path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if posix_path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
        raise InstallerError(
            f"{location}.executable must not be an absolute path: {value}"
        )
    parts = value.split("/")
    if ".." in parts:
        raise InstallerError(
            f"{location}.executable must not contain parent traversal: {value}"
        )
    if "\\" in value or "\0" in value or any(
        part in {"", "."} for part in parts
    ):
        raise InstallerError(
            f"{location}.executable must be a normalized relative path: {value}"
        )
    return Path(*parts)


def _native_command_line(arguments: list[str], *, os_name: str | None = None) -> str:
    if os_name is None:
        os_name = os.name
    if os_name == "nt":
        powershell_arguments = " ".join(
            "'" + argument.replace("'", "''") + "'" for argument in arguments
        )
        script = f"& {powershell_arguments}\nexit $LASTEXITCODE"
        encoded_script = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return (
            "powershell.exe -NoLogo -NoProfile -NonInteractive "
            f"-EncodedCommand {encoded_script}"
        )
    return shlex.join(arguments)


def _gemini_native_command_line(
    arguments: list[str], *, os_name: str | None = None
) -> str:
    if os_name is None:
        os_name = os.name
    if os_name == "nt":
        return _native_command_line(arguments, os_name=os_name)

    def quote_argument(argument: str) -> str:
        pieces = argument.split("$")
        command = shlex.quote(pieces[0])
        for piece in pieces[1:]:
            # Gemini expands $NAME and ${NAME} in settings before the shell
            # parses the command. Keep each dollar in a single-quoted shell
            # fragment so native settings interpolation cannot consume it.
            command += "'$'" + shlex.quote(piece)
        return command

    return " ".join(quote_argument(argument) for argument in arguments)


def validate_skill_executable(
    staged_skill_dir: Path, relative_executable: Path, location: str, *, editable: bool
) -> None:
    staged_root = staged_skill_dir.resolve(strict=True)
    staged_executable = staged_root / relative_executable
    try:
        resolved_executable = staged_executable.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError) as error:
        raise InstallerError(
            f"{location}.executable does not exist in the installed skill: "
            f"{relative_executable.as_posix()}"
        ) from error
    except (OSError, RuntimeError, ValueError) as error:
        raise InstallerError(
            f"{location}.executable could not be safely resolved in the "
            f"installed skill: {relative_executable.as_posix()}"
        ) from error
    try:
        resolved_executable.relative_to(staged_root)
    except ValueError as error:
        raise InstallerError(
            f"{location}.executable escapes the installed skill through a symlink: "
            f"{relative_executable.as_posix()}"
        ) from error
    if not resolved_executable.is_file():
        raise InstallerError(
            f"{location}.executable must resolve to a regular file: "
            f"{relative_executable.as_posix()}"
        )
    if os.name != "nt" and not os.access(resolved_executable, os.X_OK):
        if editable:
            raise InstallerError(
                f"{location}.executable must already be executable for an "
                f"editable install on POSIX: {relative_executable.as_posix()}"
            )
        resolved_executable.chmod(resolved_executable.stat().st_mode | 0o111)
        if not os.access(resolved_executable, os.X_OK):
            raise InstallerError(
                f"{location}.executable could not be made executable on POSIX: "
                f"{relative_executable.as_posix()}"
            )


def _native_skill_command(
    raw_handler: dict[str, object],
    *,
    agent: str,
    location: str,
    validate_executable: Callable[[Path, str], None],
    installed_skill_dir: Path,
) -> dict[str, object]:
    hook_type = raw_handler.get("type")
    if hook_type == "command":
        raise InstallerError(
            f"unsupported {agent} hook type at {location}: 'command'; packaged "
            "hooks must use type: skill-command with a skill-relative executable"
        )
    if hook_type != "skill-command":
        raise InstallerError(
            f"unsupported {agent} hook type at {location}: {hook_type!r}; "
            "supported types: skill-command"
        )
    relative_executable = _normalized_skill_executable(
        raw_handler.get("executable"),
        location=location,
    )
    args = raw_handler.get("args", [])
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise InstallerError(f"{location}.args must be a list of strings")
    if "command" in raw_handler and raw_handler["command"] is not None:
        raise InstallerError(
            f"{location}.command is not valid for type: skill-command"
        )
    for windows_command_field in ("commandWindows", "command_windows"):
        if windows_command_field in raw_handler:
            raise InstallerError(
                f"{location}.{windows_command_field} is not valid for "
                "type: skill-command"
            )

    validate_executable(relative_executable, location)

    final_executable = (installed_skill_dir / relative_executable).absolute()
    native = {
        key: value
        for key, value in raw_handler.items()
        if key
        not in {
            "type",
            "executable",
            "args",
            "command",
            "commandWindows",
            "command_windows",
        }
    }
    native["type"] = "command"
    arguments = [str(final_executable), *args]
    native["command"] = (
        _gemini_native_command_line(arguments)
        if agent == "gemini"
        else _native_command_line(arguments)
    )
    return native


def _validated_declared_hook_entries(
    entries: object,
    *,
    agent: str,
    field_name: str,
    validate_executable: Callable[[Path, str], None],
    installed_skill_dir: Path,
) -> dict[str, list[dict[str, object]]]:
    if not isinstance(entries, dict):
        raise InstallerError(
            f"installer.agents.{agent}.{field_name} must be an event mapping"
        )
    normalized: dict[str, list[dict[str, object]]] = {}
    for event, raw_groups in entries.items():
        if not isinstance(event, str) or not event.strip():
            raise InstallerError(
                f"installer.agents.{agent}.{field_name} event names must be "
                "non-empty strings"
            )
        if agent == "gemini" and event in GEMINI_HOOK_RESERVED_KEYS:
            raise InstallerError(
                f"installer.agents.{agent}.{field_name} cannot declare reserved "
                f"Gemini hooks key: {event}"
            )
        if agent == "antigravity" and event in ANTIGRAVITY_HOOK_RESERVED_KEYS:
            raise InstallerError(
                f"installer.agents.{agent}.{field_name} cannot declare reserved "
                f"Antigravity hooks key: {event}"
            )
        if not isinstance(raw_groups, list):
            raise InstallerError(
                f"installer.agents.{agent}.{field_name}.{event} must be a list"
            )
        for index, raw_group in enumerate(raw_groups):
            if not isinstance(raw_group, dict):
                raise InstallerError(
                    f"installer.agents.{agent}.{field_name}.{event}[{index}] "
                    "must be an object"
                )
            raw_handlers = raw_group.get("hooks")
            if not isinstance(raw_handlers, list):
                raise InstallerError(
                    f"installer.agents.{agent}.{field_name}.{event}[{index}].hooks "
                    "must be a list"
                )
            native_handlers: list[dict[str, object]] = []
            for hook_index, raw_handler in enumerate(raw_handlers):
                location = (
                    f"installer.agents.{agent}.{field_name}.{event}[{index}]"
                    f".hooks[{hook_index}]"
                )
                if not isinstance(raw_handler, dict):
                    raise InstallerError(f"{location} must be an object")
                native_handlers.append(
                    _native_skill_command(
                        raw_handler,
                        agent=agent,
                        location=location,
                        validate_executable=validate_executable,
                        installed_skill_dir=installed_skill_dir,
                    )
                )
            if agent == "antigravity":
                raw_matcher = raw_group.get("matcher")
                if event in ANTIGRAVITY_FLAT_HOOK_EVENTS:
                    if raw_matcher is not None:
                        raise InstallerError(
                            f"installer.agents.{agent}.{field_name}.{event}[{index}]"
                            f".matcher is not supported for flat Antigravity event "
                            f"{event}"
                        )
                    extra_keys = {
                        key
                        for key, value in raw_group.items()
                        if key not in {"matcher", "hooks"} and value is not None
                    }
                    if extra_keys:
                        raise InstallerError(
                            f"installer.agents.{agent}.{field_name}.{event}[{index}] "
                            f"cannot set group fields on flat Antigravity event "
                            f"{event}: {', '.join(sorted(extra_keys))}"
                        )
                    for handler in native_handlers:
                        cleaned = _without_none(handler)
                        assert isinstance(cleaned, dict)
                        try:
                            json.dumps(cleaned)
                        except (TypeError, ValueError) as error:
                            raise InstallerError(
                                f"{field_name} hook handler for {event} is not JSON "
                                "serializable"
                            ) from error
                        _append_unique_hook_group(normalized, event, cleaned)
                    continue
                if event in ANTIGRAVITY_GROUPED_HOOK_EVENTS or raw_matcher is not None:
                    matcher_value = "*" if raw_matcher is None else raw_matcher
                    native_group = {
                        **raw_group,
                        "matcher": matcher_value,
                        "hooks": native_handlers,
                    }
                    group = _without_none(native_group)
                    assert isinstance(group, dict)
                    try:
                        json.dumps(group)
                    except (TypeError, ValueError) as error:
                        raise InstallerError(
                            f"{field_name} hook group for {event} is not JSON "
                            "serializable"
                        ) from error
                    _append_unique_hook_group(normalized, event, group)
                    continue
                for handler in native_handlers:
                    cleaned = _without_none(handler)
                    assert isinstance(cleaned, dict)
                    try:
                        json.dumps(cleaned)
                    except (TypeError, ValueError) as error:
                        raise InstallerError(
                            f"{field_name} hook handler for {event} is not JSON "
                            "serializable"
                        ) from error
                    _append_unique_hook_group(normalized, event, cleaned)
                continue
            native_group = {**raw_group, "hooks": native_handlers}
            group = _without_none(native_group)
            assert isinstance(group, dict)
            try:
                json.dumps(group)
            except (TypeError, ValueError) as error:
                raise InstallerError(
                    f"{field_name} hook group for {event} is not JSON serializable"
                ) from error
            _append_unique_hook_group(normalized, event, group)
    return normalized


def declared_runtime_hook_entries(
    project: SkillProject,
    agent: str,
    *,
    validate_executable: Callable[[Path, str], None],
    installed_skill_dir: Path,
) -> dict[str, list[dict[str, object]]]:
    config = project.agent_config(agent)
    if config is None:
        return {}

    typed_hooks = getattr(config, "hooks", {})
    direct_hooks = getattr(config, "hooks_direct", {})
    has_declarations = any(typed_hooks.values()) or any(direct_hooks.values())
    if agent == "claude":
        if has_declarations:
            raise InstallerError(
                "runtime hook installation is not supported for agent target: claude"
            )
        return {}
    if agent not in RUNTIME_HOOK_FORMATS:
        raise InstallerError(f"unknown agent target: {agent}")

    typed_native = {
        event: [asdict(group) if is_dataclass(group) else group for group in groups]
        for event, groups in typed_hooks.items()
    }
    merged = _validated_declared_hook_entries(
        typed_native,
        agent=agent,
        field_name="hooks",
        validate_executable=validate_executable,
        installed_skill_dir=installed_skill_dir,
    )
    direct = _validated_declared_hook_entries(
        direct_hooks,
        agent=agent,
        field_name="hooks_direct",
        validate_executable=validate_executable,
        installed_skill_dir=installed_skill_dir,
    )
    for event, groups in direct.items():
        for group in groups:
            _append_unique_hook_group(merged, event, group)
    return merged


def _is_valid_gemini_hook_config_value(key: str, value: object) -> bool:
    if key in {"enabled", "notifications"}:
        return isinstance(value, bool)
    if key == "disabled":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    return False


def _gemini_json5_tokens(text: str) -> list[object]:
    return list(json5_tokenize(text))


def _gemini_json5_model_text(text: str) -> str:
    pieces: list[str] = []
    offset = 0
    for token in _gemini_json5_tokens(text):
        if token.type != "DOUBLE_QUOTE_STRING":
            continue
        value = text[token.index : token.end]
        escaped = value.replace("\u2028", "\\u2028").replace(
            "\u2029", "\\u2029"
        )
        if escaped == value:
            continue
        pieces.append(text[offset : token.index])
        pieces.append(escaped)
        offset = token.end
    pieces.append(text[offset:])
    return "".join(pieces)


def _gemini_json_without_comments(text: str) -> str:
    pieces: list[str] = []
    offset = 0
    for token in _gemini_json5_tokens(text):
        if token.type not in {"LINE_COMMENT", "BLOCK_COMMENT"}:
            continue
        pieces.append(text[offset : token.index])
        comment = text[token.index : token.end]
        pieces.append(
            "".join(
                "\n" if character == "\n" else "\r" if character == "\r" else " "
                for character in comment
            )
        )
        offset = token.end
    pieces.append(text[offset:])
    return "".join(pieces)


def _reject_non_json_constant(value: str) -> object:
    raise ValueError(f"not valid native JSON: {value}")


def _gemini_json_loads(text: str) -> object:
    return json.loads(
        _gemini_json_without_comments(text),
        parse_constant=_reject_non_json_constant,
    )


def _gemini_json_has_comments(text: str) -> bool:
    return any(
        token.type in {"LINE_COMMENT", "BLOCK_COMMENT"}
        for token in _gemini_json5_tokens(text)
    )


def _gemini_settings_path_has_comments(path: Path) -> bool:
    return path.exists() and _gemini_json_has_comments(
        path.read_text(encoding="utf-8")
    )


def _json5_node_comments(node: object) -> list[object]:
    comments: list[Json5Comment] = []
    for child in json5_walk(node):
        if isinstance(child, Json5Comment):
            comments.append(child)
        if isinstance(child, (Json5Array, Json5Object)):
            comments.extend(
                trivia
                for trivia in child.leading_wsc
                if isinstance(trivia, Json5Comment)
            )
    comments.sort(
        key=lambda comment: (
            comment._tok.index if comment._tok is not None else -1
        )
    )
    trivia: list[object] = []
    for comment in comments:
        trivia.append(comment)
        if isinstance(comment, Json5LineComment):
            trivia.append("\n")
    return trivia


def _json5_data_equal(left: object, right: object) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json5_data_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json5_data_equal(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )
    return left == right


def _new_json5_model_node(value: object) -> object:
    text = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    return json5_loads(text, loader=Json5ModelLoader()).value


def _json5_object_key(key: object) -> str:
    if not isinstance(key, Json5String):
        raise InstallerError("Gemini settings object keys must use native JSON strings")
    return key.characters


def _sync_json5_model_node(
    node: object,
    previous: object,
    updated: object,
) -> object:
    if _json5_data_equal(previous, updated):
        return node

    if (
        isinstance(node, Json5Object)
        and isinstance(previous, dict)
        and isinstance(updated, dict)
    ):
        keys: list[object] = []
        values: list[object] = []
        pending_comments: list[object] = []
        previous_keys: set[str] = set()
        for key_node, value_node in zip(node.keys, node.values):
            key = _json5_object_key(key_node)
            previous_keys.add(key)
            if key not in updated:
                pending_comments.extend(_json5_node_comments(key_node))
                pending_comments.extend(_json5_node_comments(value_node))
                continue
            if pending_comments:
                key_node.wsc_before = pending_comments + key_node.wsc_before
                pending_comments = []
            keys.append(key_node)
            values.append(
                _sync_json5_model_node(value_node, previous[key], updated[key])
            )

        for key, value in updated.items():
            if key in previous_keys:
                continue
            entry = _new_json5_model_node({key: value})
            assert isinstance(entry, Json5Object)
            key_node, value_node = entry.key_value_pairs[0]
            if pending_comments:
                key_node.wsc_before = pending_comments + key_node.wsc_before
                pending_comments = []
            keys.append(key_node)
            values.append(value_node)

        node.keys = keys
        node.values = values
        if pending_comments:
            node.wsc_after.extend(pending_comments)
        return node

    if (
        isinstance(node, Json5Array)
        and isinstance(previous, list)
        and isinstance(updated, list)
    ):
        old_values = list(zip(previous, node.values))
        used: set[int] = set()
        values: list[object] = []
        for new_value in updated:
            match = next(
                (
                    index
                    for index, (old_value, _) in enumerate(old_values)
                    if index not in used and _json5_data_equal(old_value, new_value)
                ),
                None,
            )
            if match is None:
                values.append(_new_json5_model_node(new_value))
            else:
                used.add(match)
                values.append(old_values[match][1])
        for index, (_, removed_node) in enumerate(old_values):
            if index not in used:
                node.wsc_after.extend(_json5_node_comments(removed_node))
        node.values = values
        return node

    replacement = _new_json5_model_node(updated)
    if hasattr(replacement, "wsc_before") and hasattr(node, "wsc_before"):
        replacement.wsc_before = node.wsc_before
        replacement.wsc_after = node.wsc_after
    return replacement


def _gemini_settings_document_text(
    path: Path,
    document: dict[str, object],
) -> str:
    if not path.exists():
        return json.dumps(document, indent=2) + "\n"
    try:
        source = path.read_text(encoding="utf-8")
        original = _gemini_json_loads(source)
        model = json5_loads(
            _gemini_json5_model_text(source), loader=Json5ModelLoader()
        )
    except (JSON5DecodeError, json.JSONDecodeError, ValueError) as error:
        raise InstallerError(f"invalid Gemini hooks JSON: {path}") from error
    if not isinstance(original, dict) or not isinstance(model.value, Json5Object):
        raise InstallerError(f"Gemini settings file must contain a JSON object: {path}")
    model.value = _sync_json5_model_node(model.value, original, document)
    serialized = json5_dumps(model, dumper=Json5ModelDumper())
    if not _json5_data_equal(_gemini_json_loads(serialized), document):
        raise InstallerError(f"failed to preserve Gemini settings values: {path}")
    return serialized


def read_runtime_hooks_document(
    path: Path,
    *,
    agent: str = "codex",
) -> dict[str, object]:
    label = RUNTIME_HOOK_LABELS.get(agent, f"{agent} hooks")
    agent_label = label.removesuffix(" hooks")
    if not path.exists():
        return {"hooks": {}}
    try:
        text = path.read_text(encoding="utf-8" if agent == "gemini" else None)
        data = _gemini_json_loads(text) if agent == "gemini" else json.loads(text)
    except (json.JSONDecodeError, JSON5DecodeError, ValueError) as error:
        raise InstallerError(f"invalid {label} JSON: {path}") from error
    except OSError as error:
        raise InstallerError(
            f"failed to read {label} file {path}: {error}"
        ) from error
    if not isinstance(data, dict):
        raise InstallerError(f"{label} file must contain a JSON object: {path}")
    hooks = data.get("hooks")
    if hooks is None:
        data["hooks"] = {}
        return data
    if not isinstance(hooks, dict):
        raise InstallerError(f"{label} field must be a JSON object: {path}")
    for event, groups in hooks.items():
        if not isinstance(event, str):
            raise InstallerError(f"invalid {agent_label} hook event mapping in {path}")
        if agent == "gemini" and event in GEMINI_HOOK_RESERVED_KEYS:
            if not _is_valid_gemini_hook_config_value(event, groups):
                raise InstallerError(
                    f"invalid {agent_label} hook setting for {event} in {path}"
                )
            continue
        if not isinstance(groups, list):
            raise InstallerError(f"invalid {agent_label} hook event mapping in {path}")
        if any(not isinstance(group, dict) for group in groups):
            raise InstallerError(
                f"invalid {agent_label} hook matcher group for {event} in {path}"
            )
    return data


def read_antigravity_hooks_document(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise InstallerError(f"invalid Antigravity hooks JSON: {path}") from error
    except OSError as error:
        raise InstallerError(
            f"failed to read Antigravity hooks file {path}: {error}"
        ) from error
    if not isinstance(data, dict):
        raise InstallerError(
            f"Antigravity hooks file must contain a JSON object: {path}"
        )
    for hook_name, spec in data.items():
        if not isinstance(hook_name, str) or not isinstance(spec, dict):
            raise InstallerError(
                f"invalid Antigravity hook entry in {path}"
            )
        for key, value in spec.items():
            if not isinstance(key, str):
                raise InstallerError(
                    f"invalid Antigravity hook event mapping for {hook_name} in {path}"
                )
            if key == "enabled":
                if not isinstance(value, bool):
                    raise InstallerError(
                        f"invalid Antigravity hook setting for {hook_name}.enabled in {path}"
                    )
                continue
            if not isinstance(value, list):
                raise InstallerError(
                    f"invalid Antigravity hook event mapping for {hook_name}.{key} in {path}"
                )
            if any(not isinstance(item, dict) for item in value):
                raise InstallerError(
                    f"invalid Antigravity hook handler for {hook_name}.{key} in {path}"
                )
    return data


def read_codex_hooks_document(path: Path) -> dict[str, object]:
    return read_runtime_hooks_document(path, agent="codex")


def write_runtime_hooks_document(
    path: Path,
    document: dict[str, object],
    *,
    agent: str = "codex",
) -> None:
    destination = path.resolve() if path.is_symlink() else path
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = (
        _gemini_settings_document_text(destination, document)
        if agent == "gemini"
        else None
    )
    existing_mode = (
        stat.S_IMODE(destination.stat().st_mode) if destination.exists() else None
    )
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            if serialized is None:
                json.dump(document, stream, indent=2)
                stream.write("\n")
            else:
                stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        if existing_mode is not None:
            temporary_path.chmod(existing_mode)
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def write_codex_hooks_document(path: Path, document: dict[str, object]) -> None:
    write_runtime_hooks_document(path, document)


def runtime_hook_manifest_record(
    manifest: dict[str, object] | None,
    *,
    source: Path | str,
) -> tuple[Path, dict[str, list[dict[str, object]]], bool, str | None] | None:
    if manifest is None or manifest.get("runtime_hooks") is None:
        return None
    record = manifest.get("runtime_hooks")
    if not isinstance(record, dict):
        raise InstallerError(
            f"invalid runtime hook ownership in manifest: {source}"
        )
    manifest_agent = manifest.get("agent")
    expected_format = (
        RUNTIME_HOOK_FORMATS.get(manifest_agent)
        if isinstance(manifest_agent, str)
        else None
    )
    record_format = record.get("format")
    if expected_format is not None:
        if record_format != expected_format:
            raise InstallerError(
                f"unsupported runtime hook format in manifest: {source}"
            )
    elif record_format not in RUNTIME_HOOK_FORMATS.values():
        raise InstallerError(f"unsupported runtime hook format in manifest: {source}")
    raw_path = record.get("path")
    raw_entries = record.get("entries")
    if not isinstance(raw_path, str) or not isinstance(raw_entries, dict):
        raise InstallerError(f"invalid runtime hook ownership in manifest: {source}")
    hook_name: str | None = None
    if record_format == ANTIGRAVITY_RUNTIME_HOOK_FORMAT:
        raw_hook_name = record.get("hook_name")
        if not isinstance(raw_hook_name, str) or not raw_hook_name:
            raise InstallerError(
                f"invalid runtime hook ownership in manifest: {source}"
            )
        hook_name = raw_hook_name
    entries: dict[str, list[dict[str, object]]] = {}
    for event, groups in raw_entries.items():
        if (
            not isinstance(event, str)
            or not isinstance(groups, list)
            or any(not isinstance(group, dict) for group in groups)
        ):
            raise InstallerError(
                f"invalid runtime hook ownership in manifest: {source}"
            )
        entries[event] = groups
    return Path(raw_path), entries, record.get("created_file") is True, hook_name


def sibling_runtime_hook_ownership(
    spec: TargetSpec,
    runtime_path: Path,
    *,
    exclude: Iterable[Path] = (),
    hook_name: str | None = None,
) -> tuple[dict[str, list[dict[str, object]]], bool]:
    excluded = set(exclude)
    entries: dict[str, list[dict[str, object]]] = {}
    created_file = False
    for candidate in sibling_manifest_candidates(spec.skill_dir.parent):
        if candidate in excluded:
            continue
        manifest = read_manifest_file(candidate)
        record = runtime_hook_manifest_record(manifest, source=candidate)
        if record is None:
            continue
        path, owned, record_created_file, record_hook_name = record
        if (
            manifest.get("agent") != spec.agent
            or manifest.get("scope") != spec.scope
            or path != runtime_path
        ):
            continue
        created_file = created_file or record_created_file
        if hook_name is not None and record_hook_name != hook_name:
            continue
        for event, groups in owned.items():
            for group in groups:
                _append_unique_hook_group(entries, event, group)
    return entries, created_file


def plan_runtime_hooks(
    project: SkillProject,
    spec: TargetSpec,
    previous_manifest: dict[str, object] | None,
    previous_manifest_file: Path | None,
    *,
    validate_executable: Callable[[Path, str], None],
    enable_hooks: bool = False,
) -> RuntimeHookPlan | None:
    desired_entries = declared_runtime_hook_entries(
        project,
        spec.agent,
        validate_executable=validate_executable,
        installed_skill_dir=spec.skill_dir,
    )
    previous_record = runtime_hook_manifest_record(
        previous_manifest,
        source=previous_manifest_file or spec.skill_dir,
    )
    if spec.agent not in RUNTIME_HOOK_FORMATS:
        return None
    runtime_path = spec.runtime_hook_path
    assert runtime_path is not None
    hook_name = project.skill_name if spec.agent == "antigravity" else None
    if previous_record is None:
        previous_owned_entries: dict[str, list[dict[str, object]]] = {}
        previous_created_file = False
    else:
        (
            previous_path,
            previous_owned_entries,
            previous_created_file,
            previous_hook_name,
        ) = previous_record
        if previous_path != runtime_path:
            raise InstallerError(
                "installed runtime hook path does not match the selected target: "
                f"{previous_path} != {runtime_path}"
            )
        if spec.agent == "antigravity" and previous_hook_name is not None:
            hook_name = previous_hook_name
    declared_entries = desired_entries
    preserve_existing_hooks = (
        not enable_hooks
        and bool(previous_owned_entries)
    )
    if not enable_hooks:
        # Preserve previously approved hooks that remain declared. A successor
        # that removes a hook must also remove its command, even when consent
        # was skipped for the upgrade.
        desired_entries = {
            event: [
                group
                for group in owned_groups
                if group in declared_entries.get(event, [])
            ]
            for event, owned_groups in previous_owned_entries.items()
        }
        desired_entries = {
            event: groups for event, groups in desired_entries.items() if groups
        }
    if not desired_entries and not previous_owned_entries:
        return None

    if spec.agent == "antigravity":
        assert hook_name is not None
        document = read_antigravity_hooks_document(runtime_path)
        existing_spec = document.get(hook_name, {})
        assert isinstance(existing_spec, dict)
        existing: dict[str, object] = existing_spec
    else:
        document = read_runtime_hooks_document(runtime_path, agent=spec.agent)
        existing_hooks = document["hooks"]
        assert isinstance(existing_hooks, dict)
        existing = existing_hooks
    if preserve_existing_hooks:
        for event, groups in declared_entries.items():
            existing_groups = existing.get(event, [])
            if not isinstance(existing_groups, list) or any(
                group not in existing_groups for group in groups
            ):
                raise InstallerError(
                    f"{spec.agent.capitalize()} runtime hooks changed; rerun with "
                    f"--enable-{spec.agent}-hooks to approve the updated hooks"
                )
    excluded = (
        manifest_path_candidates(project, spec.skill_dir)
        if previous_manifest_file is None
        else [previous_manifest_file]
    )
    sibling_owned, sibling_created_file = sibling_runtime_hook_ownership(
        spec,
        runtime_path,
        exclude=excluded,
        hook_name=hook_name,
    )
    owned_entries: dict[str, list[dict[str, object]]] = {}
    for event, groups in desired_entries.items():
        existing_groups = existing.get(event, [])
        assert isinstance(existing_groups, list)
        for group in groups:
            if (
                group not in existing_groups
                or group in previous_owned_entries.get(event, [])
                or group in sibling_owned.get(event, [])
            ):
                _append_unique_hook_group(owned_entries, event, group)
    return RuntimeHookPlan(
        path=runtime_path,
        desired_entries=desired_entries,
        owned_entries=owned_entries,
        previous_owned_entries=previous_owned_entries,
        created_file=(
            previous_created_file or sibling_created_file or not runtime_path.exists()
        ),
        format=RUNTIME_HOOK_FORMATS[spec.agent],
        hook_name=hook_name,
    )


def apply_runtime_hook_plan(
    staged: StagedInstall,
    *,
    current_manifest: Path,
) -> None:
    plan = staged.runtime_hooks
    if plan is None:
        return
    path_existed = plan.path.exists()
    sibling_owned, _ = sibling_runtime_hook_ownership(
        staged.spec,
        plan.path,
        exclude=[current_manifest],
        hook_name=plan.hook_name,
    )
    if staged.spec.agent == "antigravity":
        assert plan.hook_name is not None
        document = read_antigravity_hooks_document(plan.path)
        changed = False
        existing_spec = document.get(plan.hook_name)
        if isinstance(existing_spec, dict):
            for event, groups in plan.previous_owned_entries.items():
                event_groups = existing_spec.get(event)
                if not isinstance(event_groups, list):
                    continue
                for group in groups:
                    if (
                        group not in plan.desired_entries.get(event, [])
                        and group not in sibling_owned.get(event, [])
                        and group in event_groups
                    ):
                        event_groups.remove(group)
                        changed = True
                if not event_groups:
                    existing_spec.pop(event, None)
                    changed = True
            if not existing_spec:
                document.pop(plan.hook_name, None)
                changed = True
        if plan.desired_entries:
            hook_spec = document.setdefault(plan.hook_name, {})
            assert isinstance(hook_spec, dict)
            for event, groups in plan.desired_entries.items():
                event_groups = hook_spec.setdefault(event, [])
                assert isinstance(event_groups, list)
                for group in groups:
                    if group not in event_groups:
                        event_groups.append(group)
                        changed = True
        if plan.created_file and not document:
            if plan.path.is_symlink():
                if path_existed and changed:
                    write_runtime_hooks_document(plan.path, document)
            else:
                plan.path.unlink(missing_ok=True)
            return
        if not path_existed and not document:
            return
        if not changed:
            return
        write_runtime_hooks_document(plan.path, document)
        return

    document = read_runtime_hooks_document(plan.path, agent=staged.spec.agent)
    hooks = document["hooks"]
    assert isinstance(hooks, dict)
    changed = False
    for event, groups in plan.previous_owned_entries.items():
        event_groups = hooks.get(event)
        if not isinstance(event_groups, list):
            continue
        for group in groups:
            if (
                group not in plan.desired_entries.get(event, [])
                and group not in sibling_owned.get(event, [])
                and group in event_groups
            ):
                event_groups.remove(group)
                changed = True
        if not event_groups:
            hooks.pop(event, None)
            changed = True
    for event, groups in plan.desired_entries.items():
        event_groups = hooks.setdefault(event, [])
        assert isinstance(event_groups, list)
        for group in groups:
            if group not in event_groups:
                event_groups.append(group)
                changed = True

    if plan.created_file and not hooks and set(document) == {"hooks"}:
        if plan.path.is_symlink():
            if path_existed and changed:
                write_runtime_hooks_document(
                    plan.path, document, agent=staged.spec.agent
                )
        elif (
            staged.spec.agent == "gemini"
            and path_existed
            and _gemini_settings_path_has_comments(plan.path)
        ):
            if changed:
                write_runtime_hooks_document(
                    plan.path, document, agent=staged.spec.agent
                )
        else:
            plan.path.unlink(missing_ok=True)
        return
    if not path_existed and not hooks:
        return
    if not changed:
        return
    write_runtime_hooks_document(plan.path, document, agent=staged.spec.agent)


def uninstall_runtime_hooks(
    spec: TargetSpec,
    manifest: dict[str, object] | None,
    manifest_file: Path | None,
) -> Path | None:
    record = runtime_hook_manifest_record(
        manifest,
        source=manifest_file or spec.skill_dir,
    )
    if record is None:
        return None
    runtime_path, owned_entries, created_file, hook_name = record
    if spec.runtime_hook_path is None or runtime_path != spec.runtime_hook_path:
        raise InstallerError(
            "installed runtime hook path does not match the selected target: "
            f"{runtime_path} != {spec.runtime_hook_path}"
        )
    path_existed = runtime_path.exists()
    sibling_owned, _ = sibling_runtime_hook_ownership(
        spec,
        runtime_path,
        exclude=[] if manifest_file is None else [manifest_file],
        hook_name=hook_name,
    )
    if spec.agent == "antigravity":
        assert hook_name is not None
        document = read_antigravity_hooks_document(runtime_path)
        changed = False
        existing_spec = document.get(hook_name)
        if isinstance(existing_spec, dict):
            for event, groups in owned_entries.items():
                event_groups = existing_spec.get(event)
                if not isinstance(event_groups, list):
                    continue
                for group in groups:
                    if (
                        group not in sibling_owned.get(event, [])
                        and group in event_groups
                    ):
                        event_groups.remove(group)
                        changed = True
                if not event_groups:
                    existing_spec.pop(event, None)
                    changed = True
            if not existing_spec:
                document.pop(hook_name, None)
                changed = True
        if created_file and not document:
            if runtime_path.is_symlink():
                if path_existed and changed:
                    write_runtime_hooks_document(runtime_path, document)
            else:
                runtime_path.unlink(missing_ok=True)
        elif not path_existed and not document:
            pass
        elif not changed:
            pass
        else:
            write_runtime_hooks_document(runtime_path, document)
        return runtime_path

    document = read_runtime_hooks_document(runtime_path, agent=spec.agent)
    hooks = document["hooks"]
    assert isinstance(hooks, dict)
    changed = False
    for event, groups in owned_entries.items():
        event_groups = hooks.get(event)
        if not isinstance(event_groups, list):
            continue
        for group in groups:
            if group not in sibling_owned.get(event, []) and group in event_groups:
                event_groups.remove(group)
                changed = True
        if not event_groups:
            hooks.pop(event, None)
            changed = True

    if created_file and not hooks and set(document) == {"hooks"}:
        if runtime_path.is_symlink():
            if path_existed and changed:
                write_runtime_hooks_document(
                    runtime_path, document, agent=spec.agent
                )
        elif (
            spec.agent == "gemini"
            and path_existed
            and _gemini_settings_path_has_comments(runtime_path)
        ):
            if changed:
                write_runtime_hooks_document(
                    runtime_path, document, agent=spec.agent
                )
        else:
            runtime_path.unlink(missing_ok=True)
    elif not path_existed and not hooks:
        pass
    elif not changed:
        pass
    else:
        write_runtime_hooks_document(runtime_path, document, agent=spec.agent)
    return runtime_path


def write_manifest(
    project: SkillProject,
    spec: TargetSpec,
    *,
    files: list[str],
    created_dirs: list[Path],
    created_hook_file: bool,
    package_version: str,
    install_mode: str,
    source_dir: Path | None = None,
    source_url: str | None = None,
    source_ref: str | None = None,
    source_path: str | None = None,
    external_wheels: list[ExternalWheelInstallRecord] | None = None,
    runtime_hooks: RuntimeHookPlan | None = None,
    write_path: Path | None = None,
    manifest_path_value: Path | None = None,
    installed_is_symlink: bool | None = None,
) -> None:
    path = write_path or manifest_path(project, spec.skill_dir)
    manifest_value = manifest_path_value or path
    is_symlink = (
        spec.skill_dir.is_symlink()
        if installed_is_symlink is None
        else installed_is_symlink
    )
    manifest_files = [] if is_symlink else [
        project.manifest_relative_path.as_posix()
    ]
    data = {
        "version": MANIFEST_VERSION,
        "package": project.package_name,
        "package_version": package_version,
        "skill_name": project.skill_name,
        "agent": spec.agent,
        "scope": spec.scope,
        "repo_target": spec.repo_target,
        "installed_at": utc_now(),
        "skill_dir": str(spec.skill_dir),
        "hook_path": str(spec.hook_path),
        "hook_marker_start": spec.marker_start,
        "hook_marker_end": spec.marker_end,
        "created_hook_file": created_hook_file,
        "created_dirs": [str(path) for path in created_dirs],
        "files": sorted(set(files + manifest_files)),
        "install_mode": install_mode,
        "manifest_path": str(manifest_value),
    }
    if project.source_skill_name is not None:
        data["source_skill_name"] = project.source_skill_name
    if project.source_skill_path is not None:
        data["source_skill_path"] = project.source_skill_path
    if source_dir is not None:
        data["source_dir"] = str(source_dir)
    if source_url is not None:
        data["source_url"] = source_url
    if source_ref is not None:
        data["source_ref"] = source_ref
    if project.revision is not None:
        data["source_ref"] = project.revision.ref
        data["source_commit"] = project.revision.commit
    if source_path is not None:
        data["source_path"] = source_path
    if external_wheels:
        data["external_wheels"] = [
            {
                "source_type": (
                    "pip_wheel" if wheel.wheelhouse is None else "local_wheelhouse"
                ),
                "package": wheel.package,
                **({"editable": wheel.editable} if wheel.editable is not None else {}),
                **(
                    {"wheelhouse": wheel.wheelhouse}
                    if wheel.wheelhouse is not None
                    else {}
                ),
                "distribution": wheel.distribution,
                "version": wheel.version,
                "resolution": (
                    "python -m pip wheel"
                    if wheel.wheelhouse is None
                    else "python -m pip wheel --no-index --only-binary=:all: --find-links"
                ),
                "wheel": {
                    "filename": wheel.filename,
                    "sha256": wheel.sha256,
                },
                "copies": [
                    {
                        "wheel_path": copy.wheel_path,
                        "skill_path": copy.skill_path,
                        "executable": copy.executable,
                        "replace": copy.replace,
                    }
                    for copy in wheel.copies
                ],
            }
            for wheel in external_wheels
        ]
    if runtime_hooks is not None:
        runtime_record: dict[str, object] = {
            "format": runtime_hooks.format,
            "path": str(runtime_hooks.path),
            "created_file": runtime_hooks.created_file,
            "entries": runtime_hooks.owned_entries,
        }
        if runtime_hooks.hook_name is not None:
            runtime_record["hook_name"] = runtime_hooks.hook_name
        data["runtime_hooks"] = runtime_record
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def sibling_manifest_candidates(skill_parent: Path) -> Iterable[Path]:
    for candidate in skill_parent.glob("*/.*-install.json"):
        if not candidate.relative_to(skill_parent).parts[0].startswith("."):
            yield candidate
    # Temporary compatibility for very early installs. Remove no earlier than
    # 2027-01-01.
    for candidate in skill_parent.glob("*/scripts/.*-install.json"):
        if not candidate.relative_to(skill_parent).parts[0].startswith("."):
            yield candidate
    yield from skill_parent.glob(".*-install.json")


def sibling_created_ownership(
    spec: TargetSpec,
    *,
    skill_name: str,
) -> tuple[list[Path], bool]:
    created_dirs: list[Path] = []
    created_hook_file = False
    target_directories = set(spec.skill_dir.parents) | set(spec.hook_path.parents)
    current_manifest = spec.skill_dir / "scripts" / f".{skill_name}-install.json"
    current_sidecar = spec.skill_dir.parent / f".{skill_name}-install.json"
    for candidate in sibling_manifest_candidates(spec.skill_dir.parent):
        if candidate in {current_manifest, current_sidecar}:
            continue
        try:
            data = json.loads(candidate.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("agent") != spec.agent or data.get("scope") != spec.scope:
            continue
        sibling_skill_dir = data.get("skill_dir")
        if not isinstance(sibling_skill_dir, str):
            continue
        sibling_skill_dir = Path(sibling_skill_dir)
        if (
            sibling_skill_dir == spec.skill_dir
            or sibling_skill_dir.parent != spec.skill_dir.parent
        ):
            continue
        if (
            data.get("hook_path") == str(spec.hook_path)
            and data.get("created_hook_file") is True
        ):
            created_hook_file = True
        for path in data.get("created_dirs", []):
            if isinstance(path, str):
                directory = Path(path)
                if directory in target_directories and directory not in created_dirs:
                    created_dirs.append(directory)
    return created_dirs, created_hook_file


def validate_install_source_selection(
    *,
    editable: bool = False,
    pypi: bool = False,
    pypi_version: str | None = None,
    wheel_path: Path | None = None,
    github_source: GithubSource | None = None,
) -> None:
    selected = [
        name
        for name, enabled in (
            ("--editable", editable),
            ("--pypi", pypi),
            ("--pypi-version", pypi_version is not None),
            ("--wheel-file", wheel_path is not None),
            ("--github-url", github_source is not None),
        )
        if enabled
    ]
    if len(selected) > 1:
        raise InstallerError(f"{', '.join(selected)} cannot be combined")


def install_source_path(
    *,
    install_mode: str,
    pypi_wheel_path: Path | None,
    github_source: GithubSource | None,
) -> str | None:
    if github_source is not None and github_source.path is not None:
        return github_source.path.as_posix()
    if install_mode == "wheel" and pypi_wheel_path is not None:
        return str(pypi_wheel_path)
    return None


def replacement_installation(
    project: SkillProject,
    spec: TargetSpec,
    old_name: str | None,
    *,
    source_dir: Path | None = None,
) -> tuple[TargetSpec, dict[str, object], Path] | None:
    if old_name is None:
        return None
    if (not old_name or old_name in {".", ".."} or "/" in old_name
            or "\\" in old_name or old_name != old_name.strip()):
        raise InstallerError(f"invalid replacement skill name: {old_name!r}")
    if old_name == project.skill_name:
        raise InstallerError("replacement requires different old and new skill names")
    if spec.skill_dir.exists() or spec.skill_dir.is_symlink():
        raise InstallerError(f"replacement destination already exists: {spec.skill_dir}")
    old_project = replace(project, skill_name=old_name)
    old_spec = replace(
        spec, skill_dir=spec.skill_dir.parent / old_name,
        hook_path=(spec.hook_path.with_name(f"{old_name}.md")
                   if spec.agent == "antigravity" else spec.hook_path),
        marker_start=old_project.marker_start, marker_end=old_project.marker_end,
    )
    if not (old_spec.skill_dir.exists() or old_spec.skill_dir.is_symlink()):
        raise InstallerError(f"replacement skill is not installed: {old_spec.skill_dir}")
    if source_dir is not None:
        try:
            source_dir.resolve().relative_to(old_spec.skill_dir.resolve())
        except ValueError:
            pass
        else:
            raise InstallerError(
                "editable replacement source is inside the installation being retired; "
                "use a separate source checkout"
            )
    candidates = manifest_path_candidates(old_project, old_spec.skill_dir)
    manifest_file = next((path for path in candidates if path.is_file()), None)
    if manifest_file is None:
        raise InstallerError(f"refusing to replace unowned skill directory: {old_spec.skill_dir}")
    manifest = read_manifest_file(manifest_file)
    status = status_from_manifest(manifest, manifest_file)
    if (status.skill_dir != old_spec.skill_dir or status.hook_path != old_spec.hook_path
            or status.agent != spec.agent or status.scope != spec.scope
            or status.repo_target != spec.repo_target or status.skill_name != old_name):
        raise InstallerError(f"replacement manifest does not match selected target: {manifest_file}")
    start, end = manifest.get("hook_marker_start"), manifest.get("hook_marker_end")
    if not isinstance(start, str) or not start or not isinstance(end, str) or not end:
        raise InstallerError(f"replacement manifest is missing discoverability markers: {manifest_file}")
    old_spec = replace(old_spec, marker_start=start, marker_end=end)
    plan_uninstall_hook(old_spec)
    record = runtime_hook_manifest_record(manifest, source=manifest_file)
    if record is not None and record[0] != old_spec.runtime_hook_path:
        raise InstallerError(f"replacement runtime hook path does not match selected target: {manifest_file}")
    if record is not None:
        if spec.agent == "antigravity":
            read_antigravity_hooks_document(record[0])
        else:
            read_runtime_hooks_document(record[0], agent=spec.agent)
    return old_spec, manifest, manifest_file


def existing_installation(
    project: SkillProject, spec: TargetSpec
) -> tuple[TargetSpec, bool, dict[str, object] | None, Path | None]:
    skill_exists = spec.skill_dir.exists() or spec.skill_dir.is_symlink()
    entry = read_manifest_with_path(project, spec.skill_dir) if skill_exists else None
    if entry is None:
        return spec, skill_exists, None, None
    manifest, path = entry
    if not spec.hook_block:
        marker_start = manifest.get("hook_marker_start")
        marker_end = manifest.get("hook_marker_end")
        spec = replace(
            spec,
            marker_start=marker_start if isinstance(marker_start, str) else spec.marker_start,
            marker_end=marker_end if isinstance(marker_end, str) else spec.marker_end,
        )
    return spec, skill_exists, manifest, path


def stage_install_target(
    project: SkillProject,
    spec: TargetSpec,
    *,
    force: bool = False,
    editable: bool = False,
    editable_source_dir: Path | None = None,
    external_wheel_source_dir: Path | None = None,
    pypi_version: str | None = None,
    pypi_wheel_path: Path | None = None,
    github_source: GithubSource | None = None,
    github_archive_path: Path | None = None,
    transaction_created_dirs: Iterable[Path] = (),
    replace_skill: str | None = None,
    enable_codex_hooks: bool = False,
    enable_gemini_hooks: bool = False,
    enable_antigravity_hooks: bool = False,
) -> StagedInstall:
    effective_editable = editable or editable_source_dir is not None
    validate_install_source_selection(
        editable=effective_editable,
        pypi_version=pypi_version,
        wheel_path=pypi_wheel_path if pypi_version is None else None,
        github_source=github_source,
    )

    spec, skill_exists, previous_manifest, previous_manifest_file = existing_installation(
        project, spec
    )
    runtime_hooks: RuntimeHookPlan | None = None
    previous_version = manifest_package_version(previous_manifest)
    package_version = (
        pypi_version
        or (github_source.version_label if github_source is not None else None)
        or project.version
    )
    install_mode = (
        "pypi"
        if pypi_version is not None
        else "wheel"
        if pypi_wheel_path is not None
        else "github"
        if github_source is not None
        else "editable"
        if effective_editable
        else "copy"
    )
    source_dir = (
        editable_source_dir
        if editable_source_dir is not None
        else local_checkout_skill_root(project)
        if editable
        else None
    )
    replacement = replacement_installation(
        project,
        spec,
        replace_skill,
        source_dir=source_dir,
    )
    if pypi_version is not None and pypi_wheel_path is None:
        raise InstallerError("missing PyPI wheel for requested install source")
    if github_source is not None and github_archive_path is None:
        raise InstallerError("missing GitHub archive for requested install source")
    metadata = validate_install_skill_source(
        project,
        source_dir=source_dir,
        pypi_wheel_path=pypi_wheel_path,
        github_archive_path=github_archive_path,
        github_source=github_source,
    )
    if spec.hook_block:
        validate_antigravity_rule_activation(spec)
    else:
        plan_uninstall_hook(spec)
    if skill_exists and previous_manifest is None and not force:
        raise InstallerError(
            f"refusing to replace unowned skill directory: {spec.skill_dir}"
        )
    created_dirs = [
        Path(path)
        for path in (previous_manifest or {}).get("created_dirs", [])
        if isinstance(path, str)
    ]
    for directory in transaction_created_dirs:
        if directory not in created_dirs:
            created_dirs.append(directory)
    sibling_created_dirs, sibling_created_hook_file = sibling_created_ownership(
        spec,
        skill_name=project.skill_name,
    )
    for directory in sibling_created_dirs:
        if directory not in created_dirs:
            created_dirs.append(directory)
    previous_created_hook_file = (previous_manifest or {}).get("created_hook_file")
    created_hook_file = bool(
        previous_created_hook_file is True
        or sibling_created_hook_file
        or (spec.hook_block and not spec.hook_path.exists())
    )

    staging_created_dirs = missing_parent_dirs(spec.skill_dir)
    remember_created_dirs(created_dirs, spec.skill_dir)
    staging_root = Path(
        tempfile.mkdtemp(
            prefix=f".{spec.skill_dir.name}.install-",
            dir=spec.skill_dir.parent,
        )
    )
    staged_skill_dir = staging_root / spec.skill_dir.name
    sidecar_manifest_path = spec.skill_dir.parent / project.sidecar_manifest_name
    staged_sidecar_manifest_path: Path | None = None
    external_wheels_temp_dir = tempfile.TemporaryDirectory(
        prefix="agent-skill-installer-external-wheels-"
    )
    try:
        installed_is_symlink = source_dir is not None
        external_wheelhouse = (
            pypi_wheel_path.parent
            if install_mode == "wheel" and pypi_wheel_path is not None
            else None
        )
        prepared_external_wheels = (
            []
            if installed_is_symlink
            else prepare_external_wheels(
                project,
                Path(external_wheels_temp_dir.name),
                source_dir=external_wheel_source_dir,
                wheelhouse=external_wheelhouse,
                github=github_source is not None,
            )
        )

        if pypi_version is not None or pypi_wheel_path is not None:
            if pypi_wheel_path is None:
                raise InstallerError("missing PyPI wheel for requested install source")
            staged_skill_dir.mkdir(parents=True, exist_ok=True)
            skill_files = copy_pypi_wheel_skill(
                project,
                pypi_wheel_path,
                staged_skill_dir,
            )
        elif github_source is not None:
            staged_skill_dir.mkdir(parents=True, exist_ok=True)
            if github_archive_path is None:
                raise InstallerError("missing GitHub archive for requested install source")
            skill_files = copy_github_archive_skill(
                project,
                github_archive_path,
                staged_skill_dir,
                github_source.path,
            )
        elif source_dir is not None:
            skill_files = symlink_local_skill(project, staged_skill_dir, source_dir)
        else:
            staged_skill_dir.mkdir(parents=True, exist_ok=True)
            skill_files = copy_bundled_skill(project, staged_skill_dir)

        external_wheel_files, external_wheel_records = copy_prepared_external_wheels(
            project,
            staged_skill_dir,
            prepared_external_wheels,
            skill_files,
        )
        skill_files.extend(external_wheel_files)

        runtime_hooks = plan_runtime_hooks(
            project,
            spec,
            previous_manifest,
            previous_manifest_file,
            validate_executable=lambda path, location: validate_skill_executable(
                staged_skill_dir, path, location, editable=installed_is_symlink
            ),
            enable_hooks=(
                enable_codex_hooks
                if spec.agent == "codex"
                else enable_gemini_hooks
                if spec.agent == "gemini"
                else enable_antigravity_hooks
                if spec.agent == "antigravity"
                else False
            ),
        )

        if spec.hook_block:
            for directory in missing_parent_dirs(spec.hook_path):
                if directory not in staging_created_dirs:
                    staging_created_dirs.append(directory)
            remember_created_dirs(created_dirs, spec.hook_path)
        if installed_is_symlink:
            staged_sidecar_manifest_path = (
                staging_root / project.sidecar_manifest_name
            )
            staged_manifest_path = staged_sidecar_manifest_path
            final_manifest_path = sidecar_manifest_path
        else:
            staged_manifest_path = staged_skill_dir / project.manifest_relative_path
            final_manifest_path = spec.skill_dir / project.manifest_relative_path
        write_manifest(
            project,
            spec,
            files=skill_files,
            created_dirs=created_dirs,
            created_hook_file=created_hook_file,
            package_version=package_version,
            install_mode=install_mode,
            source_dir=source_dir,
            source_url=github_source.url if github_source is not None else None,
            source_ref=github_source.ref if github_source is not None else None,
            source_path=install_source_path(
                install_mode=install_mode,
                pypi_wheel_path=pypi_wheel_path,
                github_source=github_source,
            ),
            external_wheels=external_wheel_records,
            runtime_hooks=runtime_hooks,
            write_path=staged_manifest_path,
            manifest_path_value=final_manifest_path,
            installed_is_symlink=installed_is_symlink,
        )
    except (Exception, KeyboardInterrupt):
        remove_existing_path(staging_root)
        remove_created_dirs(staging_created_dirs)
        raise
    finally:
        external_wheels_temp_dir.cleanup()

    result = InstallResult(
        action="install",
        agent=spec.agent,
        scope=spec.scope,
        repo_target=spec.repo_target,
        skill_dir=spec.skill_dir,
        hook_path=spec.hook_path,
        status="installed",
        runtime_hook_path=(
            runtime_hooks.path
            if runtime_hooks is not None and runtime_hooks.desired_entries
            else None
        ),
        version=package_version,
        previous_version=previous_version,
        version_change=version_change(previous_version, package_version),
        install_mode=install_mode,
        source_dir=source_dir,
        source_url=github_source.url if github_source is not None else None,
        source_ref=(
            project.revision.ref if project.revision is not None
            else github_source.ref if github_source is not None else None
        ),
        source_commit=project.revision.commit if project.revision is not None else None,
        source_path=install_source_path(
            install_mode=install_mode,
            pypi_wheel_path=pypi_wheel_path,
            github_source=github_source,
        ),
    )
    return StagedInstall(
        project=project,
        spec=spec,
        staging_root=staging_root,
        staged_skill_dir=staged_skill_dir,
        staged_sidecar_manifest_path=staged_sidecar_manifest_path,
        sidecar_manifest_path=sidecar_manifest_path,
        previous_manifest_file=previous_manifest_file,
        runtime_hooks=runtime_hooks,
        skill_exists=skill_exists,
        result=result,
        created_hook_file=created_hook_file,
        replacement=replacement,
        metadata_warning=skill_metadata_warning(project.skill_name, metadata),
    )


def cleanup_staged_installs(staged_installs: Iterable[StagedInstall]) -> None:
    for staged in staged_installs:
        remove_existing_path(staged.staging_root)


def staged_install_label(staged: StagedInstall) -> str:
    scope = "repo" if staged.spec.repo_target else staged.spec.scope
    return f"{staged.project.skill_name} ({staged.spec.agent} {scope})"


def cleanup_staged_install_errors(staged_installs: Iterable[StagedInstall]) -> list[str]:
    errors: list[str] = []
    for staged in staged_installs:
        try:
            remove_existing_path(staged.staging_root)
        except Exception as error:
            errors.append(
                f"{staged_install_label(staged)}: remove staging directory "
                f"{staged.staging_root} failed: {error}"
            )
    return errors


def record_recovery_error(
    errors: list[str],
    subject: str,
    action: str,
    callback,
) -> None:
    try:
        callback()
    except Exception as error:
        errors.append(f"{subject}: {action} failed: {error}")


def recovery_error_details(errors: list[str]) -> str:
    if len(errors) == 1:
        return errors[0]
    return "\n" + "\n".join(f"- {error}" for error in errors)


def commit_staged_installs(staged_installs: Iterable[StagedInstall]) -> list[InstallResult]:
    staged_list = list(staged_installs)
    claimed_paths = [item.spec.skill_dir for item in staged_list]
    claimed_paths.extend(item.replacement[0].skill_dir for item in staged_list if item.replacement)
    backup_skill_dirs: dict[Path, Path] = {}
    backup_sidecar_manifest_paths: dict[Path, Path] = {}
    skill_swapped: set[Path] = set()
    sidecar_swapped: set[Path] = set()
    hook_snapshots: dict[Path, tuple[bytes, int] | None] = {}
    staged_by_skill_dir = {staged.spec.skill_dir: staged for staged in staged_list}
    staged_by_sidecar = {staged.sidecar_manifest_path: staged for staged in staged_list}

    for staged in staged_list:
        snapshot_paths = [staged.spec.hook_path]
        if staged.replacement is not None:
            old_spec, _, _ = staged.replacement
            snapshot_paths.append(old_spec.hook_path)
            if old_spec.runtime_hook_path is not None:
                snapshot_paths.append(old_spec.runtime_hook_path)
        if staged.runtime_hooks is not None:
            snapshot_paths.append(staged.runtime_hooks.path)
        for hook_path in snapshot_paths:
            if hook_path not in hook_snapshots:
                hook_snapshots[hook_path] = (
                    (hook_path.read_bytes(), stat.S_IMODE(hook_path.stat().st_mode))
                    if hook_path.exists()
                    else None
                )

    try:
        if len(claimed_paths) != len(set(claimed_paths)):
            raise InstallerError("replacement overlaps another install target")
        # One skill can be staged for multiple agents and scopes.
        warned: set[str] = set()
        for staged in staged_list:
            warning = staged.metadata_warning
            if warning and warning not in warned:
                emit_warnings([warning], prefix=staged.project.command_name)
                warned.add(warning)
        for staged in staged_list:
            if staged.skill_exists:
                backup = unique_sibling_path(staged.spec.skill_dir, "previous")
                staged.spec.skill_dir.rename(backup)
                backup_skill_dirs[staged.spec.skill_dir] = backup
            if (
                staged.staged_sidecar_manifest_path is not None
                or staged.previous_manifest_file == staged.sidecar_manifest_path
            ) and staged.sidecar_manifest_path.exists():
                backup = unique_sibling_path(staged.sidecar_manifest_path, "previous")
                staged.sidecar_manifest_path.rename(backup)
                backup_sidecar_manifest_paths[staged.sidecar_manifest_path] = backup

        for staged in staged_list:
            staged.staged_skill_dir.rename(staged.spec.skill_dir)
            skill_swapped.add(staged.spec.skill_dir)
            if staged.staged_sidecar_manifest_path is not None:
                staged.staged_sidecar_manifest_path.rename(staged.sidecar_manifest_path)
                sidecar_swapped.add(staged.sidecar_manifest_path)

        for staged in staged_list:
            if staged.spec.hook_block:
                install_hook(staged.spec)
            else:
                uninstall_hook(staged.spec, delete_if_empty=staged.created_hook_file)
            current_manifest = (
                staged.sidecar_manifest_path
                if staged.staged_sidecar_manifest_path is not None
                else staged.spec.skill_dir / staged.project.manifest_relative_path
            )
            apply_runtime_hook_plan(staged, current_manifest=current_manifest)

        for staged in staged_list:
            if staged.replacement is None:
                continue
            old_spec, old_manifest, old_manifest_file = staged.replacement
            uninstall_runtime_hooks(old_spec, old_manifest, old_manifest_file)
            if (old_spec.hook_path != staged.spec.hook_path
                    or old_spec.marker_start != staged.spec.marker_start):
                uninstall_hook(old_spec, delete_if_empty=bool(old_manifest.get("created_hook_file")))
            backup = unique_sibling_path(old_spec.skill_dir, "previous")
            old_spec.skill_dir.rename(backup)
            backup_skill_dirs[old_spec.skill_dir] = backup
            if old_manifest_file.parent == old_spec.skill_dir.parent:
                backup = unique_sibling_path(old_manifest_file, "previous")
                old_manifest_file.rename(backup)
                backup_sidecar_manifest_paths[old_manifest_file] = backup
    except (Exception, KeyboardInterrupt) as install_error:
        rollback_errors: list[str] = []
        for hook_path, hook_text in hook_snapshots.items():
            def restore_hook(
                hook_path: Path = hook_path,
                hook_text: tuple[bytes, int] | None = hook_text,
            ) -> None:
                if hook_text is None:
                    if hook_path.exists():
                        hook_path.unlink()
                else:
                    hook_path.parent.mkdir(parents=True, exist_ok=True)
                    hook_path.write_bytes(hook_text[0])
                    hook_path.chmod(hook_text[1])

            record_recovery_error(
                rollback_errors,
                f"hook {hook_path}",
                "restore hook",
                restore_hook,
            )
        for sidecar_path in sidecar_swapped:
            staged = staged_by_sidecar.get(sidecar_path)
            subject = staged_install_label(staged) if staged else str(sidecar_path)

            def remove_sidecar(sidecar_path: Path = sidecar_path) -> None:
                if sidecar_path.exists():
                    sidecar_path.unlink()

            record_recovery_error(
                rollback_errors,
                subject,
                f"remove new sidecar manifest {sidecar_path}",
                remove_sidecar,
            )
        for skill_dir in skill_swapped:
            staged = staged_by_skill_dir.get(skill_dir)
            subject = staged_install_label(staged) if staged else str(skill_dir)

            def remove_skill(skill_dir: Path = skill_dir) -> None:
                if skill_dir.exists() or skill_dir.is_symlink():
                    remove_existing_path(skill_dir)

            record_recovery_error(
                rollback_errors,
                subject,
                f"remove new skill directory {skill_dir}",
                remove_skill,
            )
        for skill_dir, backup in backup_skill_dirs.items():
            staged = staged_by_skill_dir.get(skill_dir)
            subject = staged_install_label(staged) if staged else str(skill_dir)

            def restore_skill(
                skill_dir: Path = skill_dir,
                backup: Path = backup,
            ) -> None:
                if backup.exists() or backup.is_symlink():
                    backup.rename(skill_dir)

            record_recovery_error(
                rollback_errors,
                subject,
                f"restore previous skill directory from {backup}",
                restore_skill,
            )
        for sidecar_path, backup in backup_sidecar_manifest_paths.items():
            staged = staged_by_sidecar.get(sidecar_path)
            subject = staged_install_label(staged) if staged else str(sidecar_path)

            def restore_sidecar(
                sidecar_path: Path = sidecar_path,
                backup: Path = backup,
            ) -> None:
                if backup.exists():
                    backup.rename(sidecar_path)

            record_recovery_error(
                rollback_errors,
                subject,
                f"restore previous sidecar manifest from {backup}",
                restore_sidecar,
            )
        rollback_errors.extend(cleanup_staged_install_errors(staged_list))
        if rollback_errors:
            raise InstallerError(
                "install failed and rollback was incomplete: "
                f"{recovery_error_details(rollback_errors)}. "
                f"Original error: {install_error}"
            ) from install_error
        if isinstance(install_error, KeyboardInterrupt):
            raise
        raise InstallerError(
            f"install failed; rolled back changes: {install_error}"
        ) from install_error

    post_cleanup_errors: list[str] = []
    for skill_dir, backup in backup_skill_dirs.items():
        staged = staged_by_skill_dir.get(skill_dir)
        subject = staged_install_label(staged) if staged else str(skill_dir)
        record_recovery_error(
            post_cleanup_errors,
            subject,
            f"remove previous skill backup {backup}",
            lambda backup=backup: remove_existing_path(backup),
        )
    for sidecar_path, backup in backup_sidecar_manifest_paths.items():
        staged = staged_by_sidecar.get(sidecar_path)
        subject = staged_install_label(staged) if staged else str(sidecar_path)
        record_recovery_error(
            post_cleanup_errors,
            subject,
            f"remove previous sidecar manifest backup {backup}",
            lambda backup=backup: backup.unlink(missing_ok=True),
        )
    post_cleanup_errors.extend(cleanup_staged_install_errors(staged_list))
    if post_cleanup_errors:
        subject = "skill is" if len(staged_list) == 1 else "skills are"
        raise InstallerError(
            f"{subject} live, but post-install cleanup failed: "
            f"{recovery_error_details(post_cleanup_errors)}"
        )

    return [staged.result for staged in staged_list]


def install_target(
    project: SkillProject,
    spec: TargetSpec,
    *,
    force: bool = False,
    editable: bool = False,
    editable_source_dir: Path | None = None,
    external_wheel_source_dir: Path | None = None,
    pypi_version: str | None = None,
    pypi_wheel_path: Path | None = None,
    github_source: GithubSource | None = None,
    github_archive_path: Path | None = None,
    replace_skill: str | None = None,
    enable_codex_hooks: bool = False,
    enable_gemini_hooks: bool = False,
    enable_antigravity_hooks: bool = False,
) -> InstallResult:
    staged = stage_install_target(
        project,
        spec,
        force=force,
        editable=editable,
        editable_source_dir=editable_source_dir,
        external_wheel_source_dir=external_wheel_source_dir,
        pypi_version=pypi_version,
        pypi_wheel_path=pypi_wheel_path,
        github_source=github_source,
        github_archive_path=github_archive_path,
        replace_skill=replace_skill,
        enable_codex_hooks=enable_codex_hooks,
        enable_gemini_hooks=enable_gemini_hooks,
        enable_antigravity_hooks=enable_antigravity_hooks,
    )
    return commit_staged_installs([staged])[0]


def remove_created_dirs(paths: Iterable[object]) -> None:
    directories = [
        Path(path)
        for path in paths
        if isinstance(path, str | Path)
    ]
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        try:
            directory.rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            continue


def uninstall_target(project: SkillProject, spec: TargetSpec) -> InstallResult:
    skill_exists = spec.skill_dir.exists() or spec.skill_dir.is_symlink()
    manifest_entry = (
        read_manifest_with_path(project, spec.skill_dir) if skill_exists else None
    )
    manifest = None if manifest_entry is None else manifest_entry[0]
    manifest_file = None if manifest_entry is None else manifest_entry[1]
    package_version = manifest_package_version(manifest)
    if skill_exists and manifest is None:
        raise InstallerError(
            f"refusing to remove unowned skill directory: {spec.skill_dir}"
        )

    delete_hook_if_empty = bool((manifest or {}).get("created_hook_file", False))
    marker_start = (manifest or {}).get("hook_marker_start")
    marker_end = (manifest or {}).get("hook_marker_end")
    instruction_hook_plan = plan_uninstall_hook(
        spec,
        start_marker=marker_start if isinstance(marker_start, str) else None,
        end_marker=marker_end if isinstance(marker_end, str) else None,
    )
    runtime_hook_path = uninstall_runtime_hooks(spec, manifest, manifest_file)
    apply_uninstall_hook(
        spec,
        instruction_hook_plan,
        delete_if_empty=delete_hook_if_empty,
    )

    if manifest_file is not None:
        manifest_file.unlink(missing_ok=True)
    if skill_exists:
        remove_existing_path(spec.skill_dir)
    if manifest is not None:
        remove_created_dirs(manifest.get("created_dirs", []))

    return InstallResult(
        action="uninstall",
        agent=spec.agent,
        scope=spec.scope,
        repo_target=spec.repo_target,
        skill_dir=spec.skill_dir,
        hook_path=spec.hook_path,
        status="removed",
        runtime_hook_path=runtime_hook_path,
        version=package_version,
    )


def install(
    project: SkillProject,
    agents: Iterable[str],
    scope: str,
    *,
    repo_target: bool = False,
    repo: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    gemini_home: Path | None = None,
    antigravity_home: Path | None = None,
    force: bool = False,
    editable: bool = False,
    pypi: bool = False,
    pypi_version: str | None = None,
    github_url: str | None = None,
    github_ref: str | None = None,
    github_path: str | None = None,
    replace_skill: str | None = None,
    enable_codex_hooks: bool = False,
    enable_gemini_hooks: bool = False,
    enable_antigravity_hooks: bool = False,
) -> list[InstallResult]:
    if github_url is None and (github_ref is not None or github_path is not None):
        raise InstallerError("--github-ref and --github-path require --github-url")
    github_source = (
        parse_github_url(github_url, ref=github_ref, path=github_path)
        if github_url is not None
        else None
    )
    validate_install_source_selection(
        editable=editable,
        pypi=pypi,
        pypi_version=pypi_version,
        github_source=github_source,
    )

    selected_agents = normalize_agents(agents)

    def install_targets(
        pypi_wheel_path: Path | None = None,
        pypi_version_override: str | None = None,
        github_archive_path: Path | None = None,
    ) -> list[InstallResult]:
        staged_installs: list[StagedInstall] = []
        commit_started = False
        created_dirs: list[Path] = []
        for agent in selected_agents:
            spec = target_spec(
                project,
                agent,
                scope,
                repo_target=repo_target,
                repo=repo,
                home=home,
                codex_home=codex_home,
                claude_home=claude_home,
                gemini_home=gemini_home,
                antigravity_home=antigravity_home,
            )
            for path in (spec.skill_dir, spec.hook_path):
                for directory in missing_parent_dirs(path):
                    if directory not in created_dirs:
                        created_dirs.append(directory)
        try:
            for agent in selected_agents:
                staged_installs.append(
                    stage_install_target(
                        project,
                        target_spec(
                            project,
                            agent,
                            scope,
                            repo_target=repo_target,
                            repo=repo,
                            home=home,
                            codex_home=codex_home,
                            claude_home=claude_home,
                            gemini_home=gemini_home,
                            antigravity_home=antigravity_home,
                        ),
                        force=force,
                        editable=editable,
                        pypi_version=pypi_version_override or pypi_version,
                        pypi_wheel_path=pypi_wheel_path,
                        github_source=github_source,
                        replace_skill=replace_skill,
                        enable_codex_hooks=enable_codex_hooks,
                        enable_gemini_hooks=enable_gemini_hooks,
                        enable_antigravity_hooks=enable_antigravity_hooks,
                        github_archive_path=github_archive_path,
                        transaction_created_dirs=created_dirs,
                    )
                )
            commit_started = True
            return commit_staged_installs(staged_installs)
        except Exception:
            if not commit_started:
                cleanup_staged_installs(staged_installs)
                remove_created_dirs(created_dirs)
            raise

    if not pypi and pypi_version is None and github_source is None:
        return install_targets()

    if pypi or pypi_version is not None:
        with tempfile.TemporaryDirectory(
            prefix="agent-skill-installer-pypi-"
        ) as temp_dir:
            if pypi_version is not None:
                wheel_path = download_pypi_wheel(
                    project,
                    pypi_version,
                    Path(temp_dir),
                )
                resolved_version = pypi_version
            else:
                wheel_path, resolved_version = build_pypi_wheel(
                    package=project.pypi_name,
                    wheel_dir=Path(temp_dir),
                )
            return install_targets(
                pypi_wheel_path=wheel_path,
                pypi_version_override=resolved_version,
            )

    assert github_source is not None
    with tempfile.TemporaryDirectory(prefix="agent-skill-installer-github-") as temp_dir:
        archive_path = download_github_archive(github_source, Path(temp_dir))
        return install_targets(github_archive_path=archive_path)


def uninstall(
    project: SkillProject,
    agents: Iterable[str],
    scope: str,
    *,
    repo_target: bool = False,
    repo: Path | None = None,
    home: Path | None = None,
    codex_home: Path | None = None,
    claude_home: Path | None = None,
    gemini_home: Path | None = None,
    antigravity_home: Path | None = None,
) -> list[InstallResult]:
    return [
        uninstall_target(
            project,
            target_spec(
                project,
                agent,
                scope,
                repo_target=repo_target,
                repo=repo,
                home=home,
                codex_home=codex_home,
                claude_home=claude_home,
                gemini_home=gemini_home,
                antigravity_home=antigravity_home,
            ),
        )
        for agent in normalize_agents(agents)
    ]


def default_repo_path() -> Path:
    return Path.cwd()


def describe_target(agent: str, scope: str) -> str:
    return f"{agent}/{scope}"


def running_on_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()
