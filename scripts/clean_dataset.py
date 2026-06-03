#!/usr/bin/env python3
"""
Clean and filter a SWE-smith PR-mirror dataset JSON file.

Quality issues addressed:
  1. Duplicate patches   — multiple instance_ids with identical `patch` content
  2. source_analysis     — test_generation type with ~6% gold resolution rate
  3. Unresolved instances — optional filter using an eval report.json
  4. F2F noise           — instances where tests fail in both buggy and fixed states
  5. Weak F2P            — instances with < min_f2p discriminating tests

Usage examples:
  # Basic dedup + remove source_analysis:
  python scripts/clean_dataset.py log/hyperswitch_pr_mirror_100.json

  # Also filter to gold-resolved only (requires eval report):
  python scripts/clean_dataset.py log/hyperswitch_pr_mirror_100.json \\
      --report log/report.json --resolved-only

  # Full quality filter:
  python scripts/clean_dataset.py log/hyperswitch_pr_mirror_100.json \\
      --report log/report.json --resolved-only --no-f2f --min-f2p 2

  # Keep unresolved too, just fix structure issues:
  python scripts/clean_dataset.py log/hyperswitch_pr_mirror_100.json \\
      --no-source-analysis --no-f2f

Output: <input_stem>_clean.json (or --output path)
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_json(path: str) -> list[dict]:
    with open(path) as f:
        data = json.load(f)
    if isinstance(data, list):
        return data
    raise ValueError(f"Expected a JSON list, got {type(data)} in {path}")


def load_report(path: str) -> tuple[set[str], set[str]]:
    """Return (resolved_ids, unresolved_ids) from an eval report.json."""
    with open(path) as f:
        report = json.load(f)
    resolved = set(report.get("ids_resolved", []))
    unresolved = set(report.get("ids_unresolved", []))
    return resolved, unresolved


def dedup_by_patch(
    instances: list[dict],
    resolved: set[str],
    unresolved: set[str],
) -> tuple[list[dict], int]:
    """Keep one instance per unique patch content.

    Selection priority within each duplicate group:
      1. Resolved (gold test passes)
      2. Unresolved (gold test fails but at least ran)
      3. Missing from report (error / timeout)
    When there are ties, keep the one with the lowest pull_number (earliest PR).
    """
    patch_groups: dict[str, list[dict]] = defaultdict(list)
    for inst in instances:
        patch_groups[inst["patch"]].append(inst)

    kept: list[dict] = []
    removed = 0
    for patch_content, group in patch_groups.items():
        if len(group) == 1:
            kept.append(group[0])
            continue

        def priority(inst: dict) -> tuple[int, int]:
            iid = inst["instance_id"]
            if iid in resolved:
                tier = 0
            elif iid in unresolved:
                tier = 1
            else:
                tier = 2
            pull = inst.get("pull_number", 999999)
            return (tier, pull)

        group.sort(key=priority)
        kept.append(group[0])
        removed += len(group) - 1
        dup_ids = [i["instance_id"] for i in group[1:]]
        print(f"  [dedup] kept {group[0]['instance_id']}, removed {dup_ids}")

    return kept, removed


def filter_source_analysis(instances: list[dict]) -> tuple[list[dict], int]:
    """Remove instances with test_generation == 'source_analysis'.

    These have ~6% gold resolution rate, meaning the tests are essentially
    always wrong or too weak to distinguish buggy from fixed code.
    """
    kept = [i for i in instances if i.get("test_generation") != "source_analysis"]
    removed = len(instances) - len(kept)
    return kept, removed


def filter_resolved_only(
    instances: list[dict], resolved: set[str]
) -> tuple[list[dict], int]:
    """Keep only instances where the gold patch resolves all F2P tests."""
    kept = [i for i in instances if i["instance_id"] in resolved]
    removed = len(instances) - len(kept)
    return kept, removed


def filter_no_f2f(instances: list[dict]) -> tuple[list[dict], int]:
    """Remove instances with FAIL_TO_FAIL > 0 (tests fail in BOTH states)."""
    kept = [i for i in instances if i.get("metrics", {}).get("FAIL_TO_FAIL", 0) == 0]
    removed = len(instances) - len(kept)
    return kept, removed


def filter_min_f2p(instances: list[dict], min_f2p: int) -> tuple[list[dict], int]:
    """Keep only instances with at least `min_f2p` FAIL_TO_PASS tests."""
    kept = [
        i for i in instances
        if i.get("metrics", {}).get("FAIL_TO_PASS", len(i.get("FAIL_TO_PASS", []))) >= min_f2p
    ]
    removed = len(instances) - len(kept)
    return kept, removed


def filter_no_p2f(instances: list[dict]) -> tuple[list[dict], int]:
    """Remove instances with PASS_TO_FAIL > 0 (tests that break when applying the fix)."""
    kept = [i for i in instances if i.get("metrics", {}).get("PASS_TO_FAIL", 0) == 0]
    removed = len(instances) - len(kept)
    return kept, removed


def compute_quality_score(inst: dict, resolved: set[str], unresolved: set[str]) -> int:
    """Composite quality score for ranking instances within the cleaned set."""
    iid = inst["instance_id"]
    metrics = inst.get("metrics", {})
    score = 0

    # Gold resolved is the single most important signal
    if iid in resolved:
        score += 10
    elif iid in unresolved:
        score += 3
    # else: missing from report → no score

    # F2P count: more discriminating tests = harder instance
    score += min(metrics.get("FAIL_TO_PASS", 0) * 2, 8)

    # Clean environment (no ambient failures)
    score += 3 if metrics.get("FAIL_TO_FAIL", 1) == 0 else 0

    # P2P stability
    score += min(metrics.get("PASS_TO_PASS", 0) // 20, 3)

    # Test generation quality
    tg_score = {
        "behavioral_llm":       6,
        "behavioral_llm_patch": 5,
        "source_validated_v4":  5,
        "source_tightened_v3":  4,
        "source_tightened_v2":  3,
        "source_confirmed":     2,
        "source_analysis":      0,
    }
    score += tg_score.get(inst.get("test_generation", ""), 1)

    return score


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Clean and filter a SWE-smith PR-mirror dataset"
    )
    parser.add_argument("dataset", help="Path to dataset JSON file")
    parser.add_argument("-o", "--output", help="Output path (default: <stem>_clean.json)")
    parser.add_argument(
        "--report",
        help="Path to eval report.json (enables --resolved-only and quality scoring)",
    )
    parser.add_argument(
        "--resolved-only",
        action="store_true",
        help="Keep only gold-resolved instances (requires --report)",
    )
    parser.add_argument(
        "--no-source-analysis",
        action="store_true",
        default=True,
        help="Remove source_analysis test_generation instances (default: on)",
    )
    parser.add_argument(
        "--keep-source-analysis",
        action="store_true",
        help="Override --no-source-analysis and keep source_analysis instances",
    )
    parser.add_argument(
        "--no-f2f",
        action="store_true",
        help="Remove instances with FAIL_TO_FAIL > 0",
    )
    parser.add_argument(
        "--no-p2f",
        action="store_true",
        default=True,
        help="Remove instances with PASS_TO_FAIL > 0 (default: on)",
    )
    parser.add_argument(
        "--min-f2p",
        type=int,
        default=2,
        help="Minimum FAIL_TO_PASS count (default: 2)",
    )
    parser.add_argument(
        "--sort-by-quality",
        action="store_true",
        default=True,
        help="Sort output by composite quality score descending (default: on)",
    )
    args = parser.parse_args()

    if args.keep_source_analysis:
        args.no_source_analysis = False

    # --- load ---
    instances = load_json(args.dataset)
    resolved: set[str] = set()
    unresolved: set[str] = set()
    if args.report:
        resolved, unresolved = load_report(args.report)
        print(f"Report: {len(resolved)} resolved, {len(unresolved)} unresolved")
    elif args.resolved_only:
        print("ERROR: --resolved-only requires --report", file=sys.stderr)
        sys.exit(1)

    print(f"\nStarting with {len(instances)} instances")
    print("=" * 60)

    # --- apply filters in order ---
    # 1. Deduplicate patches (always applied)
    instances, n = dedup_by_patch(instances, resolved, unresolved)
    print(f"[1] Dedup patches:         removed {n:3d}  → {len(instances)} remain")

    # 2. Remove PASS_TO_FAIL > 0 (broken tests)
    if args.no_p2f:
        instances, n = filter_no_p2f(instances)
        print(f"[2] Remove P2F>0:          removed {n:3d}  → {len(instances)} remain")

    # 3. Remove source_analysis (nearly always broken)
    if args.no_source_analysis:
        instances, n = filter_source_analysis(instances)
        print(f"[3] Remove source_analysis:removed {n:3d}  → {len(instances)} remain")

    # 4. Min F2P
    if args.min_f2p > 0:
        instances, n = filter_min_f2p(instances, args.min_f2p)
        print(f"[4] Min F2P>={args.min_f2p}:            removed {n:3d}  → {len(instances)} remain")

    # 5. Remove F2F noise (optional but recommended)
    if args.no_f2f:
        instances, n = filter_no_f2f(instances)
        print(f"[5] Remove F2F>0:          removed {n:3d}  → {len(instances)} remain")

    # 6. Resolved-only (optional)
    if args.resolved_only:
        instances, n = filter_resolved_only(instances, resolved)
        print(f"[6] Resolved-only:         removed {n:3d}  → {len(instances)} remain")

    print("=" * 60)
    print(f"Final: {len(instances)} instances")

    if not instances:
        print("WARNING: all instances filtered out — try relaxing constraints")

    # --- quality summary ---
    if args.report:
        tg_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"R": 0, "U": 0, "M": 0})
        for inst in instances:
            iid = inst["instance_id"]
            tg = inst.get("test_generation", "unknown")
            if iid in resolved:
                tg_counts[tg]["R"] += 1
            elif iid in unresolved:
                tg_counts[tg]["U"] += 1
            else:
                tg_counts[tg]["M"] += 1
        print("\nBreakdown by test_generation [R=resolved U=unresolved M=missing]:")
        for tg, cnts in sorted(tg_counts.items()):
            total = sum(cnts.values())
            print(f"  {tg:30s}: R={cnts['R']:2d} U={cnts['U']:2d} M={cnts['M']:2d}  (total={total})")

    # --- sort by quality score ---
    if args.sort_by_quality:
        instances.sort(
            key=lambda i: compute_quality_score(i, resolved, unresolved),
            reverse=True,
        )

    # --- write output ---
    if args.output:
        out_path = Path(args.output)
    else:
        stem = Path(args.dataset).stem
        out_path = Path(args.dataset).parent / f"{stem}_clean.json"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(instances, f, indent=2)
    print(f"\nWrote {len(instances)} instances → {out_path}")


if __name__ == "__main__":
    main()
