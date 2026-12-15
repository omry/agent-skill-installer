"""Check, stage and verify ASI release artifacts against PyPI."""

from __future__ import annotations

import argparse
from hashlib import sha256
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import shutil
import time
from urllib.error import HTTPError
import urllib.request


PROJECTS = ("asi-tool", "agent-skill-installer")


def filenames(project: str, version: str) -> set[str]:
    stem = f"{project.replace('-', '_')}-{version}"
    return {f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"}


def published(project: str, version: str, timeout: float = 30) -> list[dict]:
    url = f"https://pypi.org/pypi/{project}/{version}/json"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response).get("urls") or []


def complete(project: str, version: str) -> bool:
    try:
        files = published(project, version)
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return filenames(project, version) <= {item.get("filename") for item in files}


def missing(local: dict[str, str], files: list[dict]) -> set[str]:
    remaining = set(local)
    incomplete = not files
    for item in files:
        name = item.get("filename")
        digest = item.get("digests", {}).get("sha256")
        if name is not None and (
            name not in local or (digest is not None and digest != local[name])
        ):
            raise SystemExit(
                f"PyPI artifacts do not match the exact release build: {name}"
            )
        if not name or not digest:
            incomplete = True
        else:
            remaining.discard(name)
    if incomplete:
        raise ValueError("incomplete metadata")
    return remaining


def check(project: str, version: str, *, stage: bool = False) -> None:
    local = {
        name: sha256(Path("dist", name).read_bytes()).hexdigest()
        for name in filenames(project, version)
    }
    deadline = time.monotonic() + 600
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            files = published(project, version, min(30, remaining))
            pending = missing(local, files)
        except HTTPError as exc:
            if exc.code == 404 and stage:
                pending = set(local)
                break
            if exc.code not in (404, 408, 429) and not 500 <= exc.code < 600:
                raise
            reason = f"HTTP {exc.code}"
        except json.JSONDecodeError:
            reason = "incomplete JSON response"
        except (ValueError, OSError, IncompleteRead) as exc:
            reason = str(exc)
        else:
            if stage or not pending:
                break
            reason = f"missing files: {sorted(pending)}"
        print(f"Waiting for PyPI {project} {version}: {reason}", flush=True)
        time.sleep(max(0, min(10, deadline - time.monotonic())))
    else:
        raise SystemExit(
            f"Timed out verifying PyPI {project} {version} after 10 minutes ({reason}). "
            f"Resume with: python tools/release.py version={version} "
            f"commit={os.environ['COMMIT']} publish=true"
        )

    if stage:
        upload = Path("upload", project)
        upload.mkdir(parents=True)
        for name in pending:
            shutil.copyfile(Path("dist", name), upload / name)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"upload={'true' if pending else 'false'}", file=output)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "stage", "verify"))
    parser.add_argument("project", nargs="?", choices=PROJECTS)
    args = parser.parse_args()
    version = os.environ["VERSION"]
    if args.action == "status":
        ready = all(complete(project, version) for project in PROJECTS)
        print(f"already_published={str(ready).lower()}")
    elif args.action == "stage":
        if not args.project:
            parser.error("stage requires a project")
        check(args.project, version, stage=True)
    else:
        for project in (args.project,) if args.project else PROJECTS:
            check(project, version)


if __name__ == "__main__":
    main()
