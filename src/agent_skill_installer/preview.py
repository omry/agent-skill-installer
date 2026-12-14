"""Read-only install plans for local sources."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from packaging.requirements import InvalidRequirement, Requirement
import zipfile

from .cli import has_runtime_hook_declarations
from .config import CONFIG_FILE_NAME
from .installer import (
    InstallerError,
    SkillProject,
    TargetSpec,
    existing_installation,
    external_copy_paths,
    external_wheel_sources,
    iter_bundled_skill_files,
    iter_local_skill_files,
    plan_runtime_hooks,
    plan_uninstall_hook,
    replacement_installation,
    require_distribution_requirement,
    skill_metadata_warning,
    validate_antigravity_rule_activation,
    validate_install_skill_source,
    validate_selected_skill_payload,
    validate_skill_executable,
    updated_hook_content,
    wheel_metadata_entry,
    wheel_skill_relative_path,
)


def preview_payload(
    project: SkillProject, wheel: Path | None, editable: bool
) -> tuple[list[str], list[str]]:
    metadata = []
    if wheel is not None:
        with zipfile.ZipFile(wheel) as archive:
            names = sorted(info.filename for info in archive.infolist() if not info.is_dir())
            files = [
                path.as_posix()
                for name in names
                if (path := wheel_skill_relative_path(project, name)) is not None
            ]
            config_path = project.wheel_skill_prefix / CONFIG_FILE_NAME
            has_config = any(PurePosixPath(name) == config_path for name in names)
            entry = wheel_metadata_entry(archive)
            if entry and wheel_skill_relative_path(project, entry.filename) is None:
                metadata.append(f"  Wheel metadata (not copied): {entry.filename}")
    else:
        root = project.bundled_skill_source
        assert root is not None
        entries = (
            iter_local_skill_files(project, root, apply_payload_filter=False)
            if editable else iter_bundled_skill_files(project)
        )
        files = [path.as_posix() for path, _ in entries]
        has_config = (root / CONFIG_FILE_NAME).is_file()
    if not editable:
        planned = set(files)
        planned.add(project.manifest_relative_path.as_posix())
        for path in planned:
            for parent in PurePosixPath(path).parents:
                if parent.as_posix() in planned:
                    raise InstallerError(
                        f"planned skill paths conflict: {parent} and {path}"
                    )
    validate_selected_skill_payload(project, files)
    if has_config:
        note = "visible through symlink" if editable else "not copied"
        metadata.append(f"  Installer config ({note}): {CONFIG_FILE_NAME}")
    return files, metadata


def preview_companions(
    project: SkillProject,
    payload: set[str],
    editable: bool,
    *,
    wheelhouse: Path | None = None,
) -> list[str]:
    lines = []
    copied: set[str] = set()
    reserved_paths = set(payload)
    reserved_paths.add(project.manifest_relative_path.as_posix())
    for companion in external_wheel_sources(project):
        package = companion.package.strip()
        display_package = safe_companion_name(package)
        if editable:
            lines.append(f"  Companion skipped for editable install: {display_package}")
            continue
        if not package:
            raise InstallerError("external wheel package must not be empty")
        source = project.bundled_skill_source
        if source is not None and companion.editable is not None:
            path = companion.editable.strip()
            if not path:
                raise InstallerError(f"external wheel editable path must not be empty for {display_package}")
            lines.append(f"  Would build {display_package} from {(source / path).resolve()} (unverified)")
        elif wheelhouse is not None:
            require_distribution_requirement(
                package,
                wheelhouse,
                display=display_package,
            )
            lines.append(f"  Would resolve {display_package} from wheelhouse {wheelhouse} (unverified)")
        else:
            lines.append(f"  Would resolve {display_package} (unverified)")
        for rule in companion.copies:
            origin, dest = external_copy_paths(project, rule, reserved_paths, copied)
            payload.add(dest.as_posix())
            lines.append(f"    {origin} -> {dest.as_posix()}")
    return lines


def safe_companion_name(package: str) -> str:
    try:
        requirement = Requirement(package)
    except InvalidRequirement:
        if "://" in package or " @ " in package:
            return "direct reference"
        return package
    if requirement.url is None:
        return package
    return f"{requirement.name} (direct reference)"


def preview_install(
    project: SkillProject,
    targets: list[TargetSpec],
    *,
    editable: bool,
    wheel: Path | None,
    replace_skill: str | None,
    enable_hooks: set[str],
) -> list[str]:
    metadata = validate_install_skill_source(project, pypi_wheel_path=wheel)
    files, metadata_lines = preview_payload(project, wheel, editable)
    source = project.bundled_skill_source
    name = project.source_skill_name or project.skill_name
    label = name if name == project.skill_name else f"{name} -> {project.skill_name}"
    lines = ["", f"Skill: {label}"]
    if wheel is not None:
        lines.append(f"  Wheel: {wheel} ({project.pypi_name}, {project.wheel_skill_prefix})")
    else:
        lines.append(f"  Source: {source}")
    warning = skill_metadata_warning(project.skill_name, metadata)
    if warning:
        lines.append(f"  Warning: {warning}")
    lines.extend(metadata_lines)
    if editable:
        lines.append(
            "  The symlink exposes the full source tree, including caches and linked directories."
        )
        lines.append("  Files recorded in the manifest (filtered):")
    else:
        lines.append("  Files to copy:")
    lines.extend(f"    {file}" for file in files)
    payload = set(files)
    lines.extend(
        preview_companions(
            project,
            payload,
            editable,
            wheelhouse=None if wheel is None else wheel.parent,
        )
    )

    def validate_executable(path: Path, location: str) -> None:
        if editable:
            assert source is not None
            validate_skill_executable(source, path, location, editable=True)
        elif path.as_posix() not in payload:
            raise InstallerError(f"{location}.executable missing from planned files: {path}")

    for target in targets:
        spec, exists, previous, previous_file = existing_installation(project, target)
        action = "Replace" if exists else "Create"
        lines.append(f"  Target: {spec.agent} ({spec.scope})")
        replacement = replacement_installation(
            project, spec, replace_skill, source_dir=source if editable else None
        )
        if replacement:
            old, old_manifest, _ = replacement
            lines.append(f"    Remove managed skill: {old.skill_dir}")
            if old.hook_path != spec.hook_path or old.marker_start != spec.marker_start:
                removal = plan_uninstall_hook(old)
                if removal and removal[1]:
                    lines.append(f"    Remove old discoverability block: {old.hook_path}")
            if old_manifest.get("runtime_hooks"):
                lines.append(f"    Retire old runtime hooks: {old.runtime_hook_path}")
        if editable:
            assert source is not None
            lines.append(
                f"    {action} skill directory symlink: {spec.skill_dir} -> {source}"
            )
        else:
            lines.append(f"    {action} skill directory: {spec.skill_dir}")
        manifest = (
            spec.skill_dir.parent / project.sidecar_manifest_name
            if editable else spec.skill_dir / project.manifest_relative_path
        )
        lines.append(f"    Write manifest: {manifest}")
        if spec.hook_block:
            validate_antigravity_rule_activation(spec)
            updated_hook_content(spec)
            lines.append(f"    Update discoverability: {spec.hook_path}")
        else:
            removal = plan_uninstall_hook(spec)
            if removal and removal[1]:
                lines.append(f"    Remove discoverability block: {spec.hook_path}")
        hooks = plan_runtime_hooks(
            project, spec, previous, previous_file,
            validate_executable=validate_executable,
            enable_hooks=spec.agent in enable_hooks,
        )
        if hooks:
            action = (
                "Plan runtime hooks"
                if hooks.desired_entries
                else "Plan removal of managed runtime hooks"
            )
            lines.append(f"    {action}: {hooks.path}")
        elif has_runtime_hook_declarations(project, spec.agent):
            lines.append(f"    Skip new runtime hooks unless --enable-{spec.agent}-hooks is set")
    return lines
