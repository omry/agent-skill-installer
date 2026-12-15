"""Compatibility entry point for the deprecated agent-skill-installer command."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from asi_tool.__main__ import command_parsers, run_cli


def build_parser() -> argparse.ArgumentParser:
    parser, install, source = command_parsers(
        "agent-skill-installer", scopes=("global", "dir", "repo")
    )
    source.add_argument("--pypi-package", metavar="REQUIREMENT")
    source.add_argument("--wheel-file", "--wheel", type=Path, metavar="PATH")
    source.add_argument("--github-url", metavar="URL")
    source.add_argument("--skill-path", "--local-repo", type=Path, metavar="PATH")
    install.add_argument("--github-ref", metavar="REF")
    install.add_argument("--github-path", metavar="PATH")
    install.add_argument("--src-skill", dest="src_skills", action="append", metavar="NAME")
    install.add_argument("--skill-name", metavar="NAME")
    return parser


def main(argv: list[str] | None = None) -> int:
    print(
        "agent-skill-installer: warning: the legacy CLI is deprecated and will be "
        "removed in a future release. Install asi-tool and use asi. See asi install --help.",
        file=sys.stderr,
    )
    return run_cli(build_parser(), argv)


if __name__ == "__main__":
    raise SystemExit(main())
