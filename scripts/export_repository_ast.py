#!/usr/bin/env python3
"""Parse a Rust repo with RepositoryParser and export AST JSON.

Example:
  uv run python scripts/export_repository_ast.py \\
    --repo juspay__hyperswitch.fece9bc3 \\
    --output logs/bug_gen/juspay__hyperswitch.fece9bc3/repository_ast.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swesmith.bug_gen.rust_grounded.parser.repository_parser import RepositoryParser


def main() -> None:
    parser = argparse.ArgumentParser(description="Export repository AST via RepositoryParser")
    parser.add_argument(
        "--repo",
        type=str,
        default="juspay__hyperswitch.fece9bc3",
        help="Repo directory name under swe_smith root, or absolute path",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Output JSON path (default: logs/bug_gen/<repo>/repository_ast.json)",
    )
    parser.add_argument(
        "--include-bodies",
        action="store_true",
        help="Include full function bodies (much larger file)",
    )
    args = parser.parse_args()

    repo_path = Path(args.repo)
    if not repo_path.is_absolute():
        repo_path = ROOT / repo_path
    if not repo_path.exists():
        raise SystemExit(f"Repository not found: {repo_path}")

    out = Path(args.output) if args.output else (
        ROOT / "logs" / "bug_gen" / repo_path.name / "repository_ast.json"
    )

    print(f"Parsing {repo_path} ...")
    rp = RepositoryParser(str(repo_path))
    rp.parse_full_repository()

    if rp.workspace:
        print(f"  Workspace crates: {len(rp.workspace.members)}")

    rp.export_ast(out, include_bodies=args.include_bodies)
    print("Done.")


if __name__ == "__main__":
    main()
