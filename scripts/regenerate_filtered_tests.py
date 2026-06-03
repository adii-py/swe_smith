#!/usr/bin/env python3
"""
Regenerate F2P tests for instances filtered out of the clean dataset.

Uses LLM-first generation (no local clone required — fetches source from GitHub):
  1. behavioral_llm       — AST + full file from GitHub/local
  2. behavioral_llm_patch — LLM analyzes diff + partial file
  3. source_validated_v5  — multi-anchor + k-of-n cluster tests (tolerates alternate fixes)

Regenerate all instances in a dataset: use --kept log/empty_kept.json (empty array).

Usage:
  # Regenerate all non-duplicate filtered instances
  uv run python scripts/regenerate_filtered_tests.py \\
      --original log/hyperswitch_pr_mirror_100.json \\
      --kept log/hyperswitch_pr_mirror_clean_standard.json \\
      --output log/hyperswitch_pr_mirror_retry.json \\
      --model private-large

  # Merge retry successes back into clean dataset
  uv run python scripts/regenerate_filtered_tests.py --merge \\
      --kept log/hyperswitch_pr_mirror_clean_standard.json \\
      --retry log/hyperswitch_pr_mirror_retry.json \\
      --output log/hyperswitch_pr_mirror_merged.json

  # Then validate retry set:
  uv run python -m swesmith.harness.valid log/hyperswitch_pr_mirror_retry.json -w 2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

# override=True: shell/tmux exports must not shadow .env (common cause of 401)
load_dotenv(ROOT / ".env", override=True)
_llm_url = os.getenv("LITE_LLM_URL", "").rstrip("/")
_llm_key = os.getenv("LITE_LLM_API_KEY", "")
if _llm_url:
    os.environ["OPENAI_API_BASE"] = _llm_url
    os.environ["LITELLM_BASE_URL"] = _llm_url
if _llm_key:
    os.environ["OPENAI_API_KEY"] = _llm_key
    os.environ["LITELLM_API_KEY"] = _llm_key
DEFAULT_LLM_MODEL = os.getenv("LITE_LLM_MODEL", "private-large")

import importlib.util

_pm_spec = importlib.util.spec_from_file_location(
    "pr_mirror_scale_100", ROOT / "scripts" / "pr_mirror_scale_100.py"
)
_pr_mirror = importlib.util.module_from_spec(_pm_spec)
assert _pm_spec.loader is not None
_pm_spec.loader.exec_module(_pr_mirror)
apply_quality_tests_to_instance = _pr_mirror.apply_quality_tests_to_instance


def load_list(path: Path) -> list[dict]:
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"{path} must be a JSON array")
    return data


def filtered_instances(original: list[dict], kept: list[dict]) -> list[dict]:
    kept_ids = {d["instance_id"] for d in kept}
    kept_patches = {d["patch"] for d in kept}
    out = []
    for inst in original:
        if inst["instance_id"] in kept_ids:
            continue
        if inst["patch"] in kept_patches:
            continue  # duplicate patch
        out.append(dict(inst))
    return out


def _verify_llm_config(model: str) -> None:
    """Fail fast with a clear message if LiteLLM proxy auth is misconfigured."""
    from litellm import completion

    if not os.getenv("LITE_LLM_API_KEY"):
        print("ERROR: LITE_LLM_API_KEY missing — check .env", file=sys.stderr)
        sys.exit(1)
    print(f"LiteLLM: url={_llm_url} model={model} key_set=True")
    try:
        completion(
            model=f"openai/{model}",
            messages=[{"role": "user", "content": "ok"}],
            max_tokens=3,
            api_key=_llm_key,
            base_url=_llm_url,
            timeout=60,
        )
        print("LiteLLM auth check: OK")
    except Exception as e:
        print(
            "ERROR: LiteLLM auth failed. Common causes:\n"
            "  - Stale shell env shadowing .env (unset LITE_LLM_* in tmux/shell)\n"
            "  - Key not registered on this proxy (grid.ai.juspay.net)\n"
            f"  Detail: {e}",
            file=sys.stderr,
        )
        sys.exit(1)


def cmd_regenerate(args: argparse.Namespace) -> None:
    model = args.model or DEFAULT_LLM_MODEL
    if not args.skip_auth_check:
        _verify_llm_config(model)

    original = load_list(Path(args.original))
    kept = load_list(Path(args.kept)) if args.kept else []
    targets = filtered_instances(original, kept)
    if args.limit:
        targets = targets[: args.limit]

    print(f"Regenerating tests for {len(targets)} filtered instances (LLM-first)")
    stats: Counter[str] = Counter()
    results: list[dict] = []

    for i, inst in enumerate(targets, 1):
        iid = inst["instance_id"]
        old_tg = inst.get("test_generation", "?")
        print(f"[{i}/{len(targets)}] {iid} (was {old_tg})")
        label = apply_quality_tests_to_instance(
            inst,
            model=args.model or DEFAULT_LLM_MODEL,
            fallback_source=not args.no_source_fallback,
            source_only=args.source_only,
            max_llm_lines=args.max_llm_lines,
        )
        stats[label] += 1
        f2p = inst.get("FAIL_TO_PASS", [])
        print(f"  -> {label}  F2P={len(f2p)}  {f2p[:2]}")
        results.append(inst)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w") as f:
        json.dump(results, f, indent=2)

    print("\n=== Regeneration summary ===")
    for label, count in stats.most_common():
        print(f"  {label}: {count}")
    ok = stats.get("behavioral_llm", 0) + stats.get("behavioral_llm_patch", 0)
    print(f"  LLM behavioral total: {ok}/{len(targets)}")
    with_f2p2 = sum(1 for r in results if len(r.get("FAIL_TO_PASS", [])) >= 2)
    with_f2p3 = sum(1 for r in results if len(r.get("FAIL_TO_PASS", [])) >= 3)
    failed = sum(1 for r in results if r.get("test_generation") == "failed")
    print(f"  Instances with F2P>=2: {with_f2p2}/{len(targets)}")
    print(f"  Instances with F2P>=3: {with_f2p3}/{len(targets)}")
    print(f"  Failed (no tests): {failed}/{len(targets)}")
    print(f"Wrote {out}")


def cmd_merge(args: argparse.Namespace) -> None:
    kept = load_list(Path(args.kept))
    retry = load_list(Path(args.retry))
    retry_ok = [
        r
        for r in retry
        if len(r.get("FAIL_TO_PASS", [])) >= args.min_f2p
        and r.get("test_generation") not in ("failed", "source_analysis")
    ]
    kept_ids = {d["instance_id"] for d in kept}
    kept_patches = {d["patch"] for d in kept}
    merged = list(kept)
    added = 0
    for r in retry_ok:
        if r["instance_id"] in kept_ids or r["patch"] in kept_patches:
            continue
        merged.append(r)
        kept_ids.add(r["instance_id"])
        kept_patches.add(r["patch"])
        added += 1

    out = Path(args.output)
    with open(out, "w") as f:
        json.dump(merged, f, indent=2)
    print(f"Merged {added} instances from retry -> {len(merged)} total -> {out}")


def main() -> None:
    p = argparse.ArgumentParser(description="Regenerate F2P tests for filtered instances")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("regenerate", help="LLM-first test regen for filtered-out instances")
    r.add_argument("--original", default="log/hyperswitch_pr_mirror_100.json")
    r.add_argument("--kept", default="log/hyperswitch_pr_mirror_clean_standard.json")
    r.add_argument("-o", "--output", default="log/hyperswitch_pr_mirror_retry.json")
    r.add_argument(
        "--model",
        default=None,
        help="LiteLLM model name (default: LITE_LLM_MODEL from .env)",
    )
    r.add_argument("--limit", type=int, default=0, help="Max instances to process (0=all)")
    r.add_argument("--max-llm-lines", type=int, default=1100)
    r.add_argument(
        "--no-source-fallback",
        action="store_true",
        help="Only use LLM; do not fall back to source_tightened_v3",
    )
    r.add_argument(
        "--skip-auth-check",
        action="store_true",
        help="Skip startup LiteLLM auth probe",
    )
    r.add_argument(
        "--source-only",
        action="store_true",
        help="Skip LLM; only generate source_validated_v5 tests (fast, reliable)",
    )
    r.set_defaults(func=cmd_regenerate, skip_auth_check=False, source_only=False)

    m = sub.add_parser("merge", help="Merge successful retry instances into kept dataset")
    m.add_argument("--kept", required=True)
    m.add_argument("--retry", required=True)
    m.add_argument("-o", "--output", required=True)
    m.add_argument("--min-f2p", type=int, default=2)
    m.set_defaults(func=cmd_merge)

    args = p.parse_args()
    if not getattr(args, "func", None):
        p.error("subcommand required: regenerate | merge")
    args.func(args)


if __name__ == "__main__":
    main()
