#!/usr/bin/env python3
"""Merge logs/issue_gen problem statements into a dataset JSON export."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from swesmith.constants import LOG_DIR_ISSUE_GEN

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "-d",
        "--dataset",
        type=Path,
        default=ROOT / "data/hyperswitch_pr_mirror_100.json",
    )
    ap.add_argument("-o", "--output", type=Path, default=None)
    ap.add_argument("--repo", default="juspay__hyperswitch.fece9bc3")
    ap.add_argument("--model", default=None, help="Response key (default: first in file)")
    args = ap.parse_args()

    ds = json.loads(args.dataset.read_text())
    ig_dir = LOG_DIR_ISSUE_GEN / args.repo
    merged = 0
    for inst in ds:
        ig_file = ig_dir / f"{inst['instance_id']}.json"
        if not ig_file.exists():
            continue
        meta = json.loads(ig_file.read_text())
        model = args.model or next(iter(meta.get("responses", {})), None)
        if not model or not meta.get("responses", {}).get(model):
            continue
        ps = meta["responses"][model][0].strip()
        if ps:
            inst["problem_statement"] = ps
            inst["issue_gen_model"] = model
            inst["issue_prompt_version"] = meta.get("prompt_version")
            merged += 1

    out = args.output or args.dataset
    out.write_text(json.dumps(ds, indent=2))
    print(f"Merged {merged}/{len(ds)} problem statements -> {out}")


if __name__ == "__main__":
    main()
