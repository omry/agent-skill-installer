"""Resolve repository revisions and materialize a private, unversioned snapshot."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess
import zipfile
import zlib

from .installer import (
    GithubSource,
    InstallerError,
    Revision,
    chmod_from_zip_info,
    repo_vcs_kind,
    resolve_repo_root,
)


def vcs_output(command: list[str], *, cwd: Path | None = None) -> str:
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    if command[0] == "git":
        env["GIT_NO_REPLACE_OBJECTS"] = "1"
    # Git hooks export repository-local variables that take precedence over cwd.
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    ):
        env.pop(key, None)
    try:
        result = subprocess.run(
            command, cwd=cwd, text=True, capture_output=True, env=env,
        )
    except OSError as error:
        raise InstallerError(f"cannot run {command[0]}: {error}") from error
    # Git can successfully resolve an ambiguous shorthand, emitting only a warning.
    if result.returncode or "ambiguous" in result.stderr.lower():
        raise InstallerError(f"{command[0]} {command[-1]}: {result.stderr.strip()}")
    return result.stdout.rstrip("\r\n")


def github_commit(source: GithubSource) -> str:
    ref = source.ref
    if "\x00" in ref:
        raise InstallerError("GitHub ref must not contain a NUL byte")
    if re.fullmatch("[0-9a-fA-F]{40}", ref):
        return ref.lower()
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
               for part in (source.owner, source.repo)):
        raise InstallerError("invalid GitHub owner or repository")
    url = f"https://github.com/{source.owner}/{source.repo}.git"
    names = [ref] if ref.startswith("refs/") else [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    # One advertisement includes annotated tags and their peeled commit IDs.
    output = vcs_output(["git", "ls-remote", url, *names, *(name + "^{}" for name in names)])
    refs = {}
    lines = output.split("\n") if output else []
    for line in lines:
        fields = line.removesuffix("\r").split("\t")
        if len(fields) != 2 or not all(fields):
            raise InstallerError("malformed GitHub ref advertisement")
        oid, name = fields
        refs[name] = oid
    matches = [name for name in names if name in refs]
    if len(matches) != 1:
        raise InstallerError(f"missing or ambiguous GitHub revision: {ref}")
    name = matches[0]
    return refs.get(name + "^{}", refs[name])


def local_revision(path: Path, ref: str, temp: Path, *, build: bool) -> Revision:
    repo = resolve_repo_root(path)
    archive = temp / "source.zip"
    if repo_vcs_kind(repo) == "sl":
        node = vcs_output(
            ["sl", "log", "--limit", "2", "-T", "{node}\\n", "--rev", ref], cwd=repo
        )
        command = [
            "sl", "archive", "-t", "zip", "-p", "snapshot", "-I", "glob:**",
            "-r", node, str(archive),
        ]
    else:
        node = vcs_output(
            ["git", "-c", "core.warnAmbiguousRefs=true", "rev-parse", "--verify",
             "--end-of-options", ref + "^{commit}"], cwd=repo
        )
        command = [
            "git", "archive", "--format=zip", "--prefix=snapshot/",
            f"--output={archive}", node,
        ]
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", node) or not node.strip("0"):
        raise InstallerError(f"missing or ambiguous local revision: {ref}")
    vcs_output(command, cwd=repo)
    return Revision(ref, node, extract_snapshot(archive), build)


def extract_snapshot(archive: Path) -> Path:
    """Strip the single archive prefix, preserving executable bits and layout."""
    root = archive.parent / "snapshot"
    prefix = None
    try:
        root.mkdir()
        with zipfile.ZipFile(archive) as source:
            for info in source.infolist():
                name = info.filename
                path = PurePosixPath(name)
                if (
                    not path.parts or path.is_absolute() or ".." in path.parts
                    or "\\" in name or any(PureWindowsPath(p).drive for p in path.parts)
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or (prefix is not None and path.parts[0] != prefix)
                ):
                    raise InstallerError(f"unsafe snapshot entry: {name}")
                prefix = path.parts[0]
                if info.is_dir():
                    continue
                target = root.joinpath(*path.parts[1:])
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(info) as src, target.open("xb") as dest:
                    shutil.copyfileobj(src, dest)
                chmod_from_zip_info(target, info)
    except (OSError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
        raise InstallerError(f"cannot extract revision snapshot: {error}") from error
    return root
