#!/usr/bin/env python3
"""Fix FAIL_TO_PASS / PASS_TO_PASS so gold eval can resolve instances.

Problems fixed:
  1. F2P names prefixed with common_utils:: (cargo logs omit package root)
  2. PASS_TO_PASS lists corrupted names (nocapture debug lines, parser glitches)
  3. P2P rebuilt from validation pre-gold logs when available

Usage:
  python scripts/fix_eval_test_lists.py log/hyperswitch_pr_mirror_merged__ig_v1__v5_tests.json \\
      --validation-p2p --validation-f2p \\
      --eval-run v5_ig_v1_gold -o log/hyperswitch_pr_mirror_merged__ig_v1__v5_tests.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swebench.harness.constants import (
    KEY_INSTANCE_ID,
    KEY_PREDICTION,
    LOG_REPORT,
    LOG_TEST_OUTPUT,
    RUN_EVALUATION_LOG_DIR,
    TestStatus,
)
from swesmith.constants import LOG_DIR_RUN_VALIDATION, LOG_TEST_OUTPUT_PRE_GOLD
from swesmith.harness.grading import get_eval_report, read_test_output
from swesmith.harness.test_names import (
    build_p2p_from_status_map,
    filter_test_names,
    normalize_pilot_test_name,
)
from swesmith.profiles import registry


def _normalize_f2p(names: list[str]) -> list[str]:
    return filter_test_names(names, for_f2p=True)


def sync_from_eval_log(inst: dict, eval_log: Path, rp) -> bool:
    content, found = read_test_output(str(eval_log))
    if not found:
        return False
    sm = rp.log_parser(content)
    f2p = set(_normalize_f2p(inst.get("FAIL_TO_PASS", [])))
    # Keep F2P that passed under gold; do not drop F2P if eval log omits them.
    passed_f2p = [n for n in f2p if sm.get(n) == TestStatus.PASSED.value]
    if passed_f2p:
        inst["FAIL_TO_PASS"] = passed_f2p
    elif f2p:
        inst["FAIL_TO_PASS"] = sorted(f2p)
    inst["PASS_TO_PASS"] = build_p2p_from_status_map(sm, set(inst["FAIL_TO_PASS"]))
    _update_metrics(inst)
    return True


def sync_f2p_from_validation(inst: dict, val_report: Path) -> None:
    if not val_report.exists():
        return
    report = json.loads(val_report.read_text())
    f2p = _normalize_f2p(report.get("FAIL_TO_PASS", []))
    if f2p:
        inst["FAIL_TO_PASS"] = f2p


def sync_p2p_from_validation_pregold(inst: dict, pregold_log: Path, rp) -> bool:
    """Rebuild P2P from clean+test-patch run (test_output_pre_gold.txt)."""
    content, found = read_test_output(str(pregold_log))
    if not found:
        return False
    sm = rp.log_parser(content)
    f2p = set(_normalize_f2p(inst.get("FAIL_TO_PASS", [])))
    inst["PASS_TO_PASS"] = build_p2p_from_status_map(sm, f2p)
    _update_metrics(inst)
    return True


def _count_bad_p2p(names: list[str]) -> int:
    clean = filter_test_names(names, for_f2p=False)
    return len(names) - len(clean)


def _update_metrics(inst: dict) -> None:
    inst["metrics"] = {
        "FAIL_TO_PASS": len(inst.get("FAIL_TO_PASS", [])),
        "PASS_TO_PASS": len(inst.get("PASS_TO_PASS", [])),
        "FAIL_TO_FAIL": inst.get("metrics", {}).get("FAIL_TO_FAIL", 0),
        "PASS_TO_FAIL": inst.get("metrics", {}).get("PASS_TO_FAIL", 0),
    }


def fix_dataset(
    instances: list[dict],
    eval_run: str | None,
    validation_f2p: bool,
    validation_p2p: bool,
) -> tuple[int, int, int]:
    eval_dir = RUN_EVALUATION_LOG_DIR / eval_run if eval_run else None
    fixed_f2p = 0
    fixed_p2p = 0
    stripped_bad = 0
    for inst in instances:
        iid = inst["instance_id"]
        rp = registry.get_from_inst(inst)
        old_f2p = list(inst.get("FAIL_TO_PASS", []))
        inst["FAIL_TO_PASS"] = _normalize_f2p(old_f2p)
        if inst["FAIL_TO_PASS"] != old_f2p:
            fixed_f2p += 1

        bad_before = _count_bad_p2p(inst.get("PASS_TO_PASS", []))

        if validation_f2p:
            val_report = LOG_DIR_RUN_VALIDATION / inst["repo"] / iid / "report.json"
            sync_f2p_from_validation(inst, val_report)

        synced = False
        if validation_p2p:
            pregold = (
                LOG_DIR_RUN_VALIDATION
                / inst["repo"]
                / iid
                / LOG_TEST_OUTPUT_PRE_GOLD
            )
            if sync_p2p_from_validation_pregold(inst, pregold, rp):
                fixed_p2p += 1
                synced = True

        # Prefer gold-eval logs when present: same grading path, avoids nocapture
        # lines in pregold that break the parser on eval reruns.
        if eval_dir:
            log = eval_dir / iid / "test_output.txt"
            if sync_from_eval_log(inst, log, rp):
                fixed_p2p += 1
                synced = True

        if not synced:
            old_p2p = list(inst.get("PASS_TO_PASS", []))
            inst["PASS_TO_PASS"] = filter_test_names(old_p2p)
            if inst["PASS_TO_PASS"] != old_p2p:
                fixed_p2p += 1
            _update_metrics(inst)

        stripped_bad += bad_before

    return fixed_f2p, fixed_p2p, stripped_bad


def regrade_eval_reports(instances: list[dict], eval_run: str) -> tuple[int, int]:
    """Recompute per-instance report.json from saved test_output (no Docker)."""
    log_dir = RUN_EVALUATION_LOG_DIR / eval_run
    resolved = 0
    missing = 0
    for inst in instances:
        iid = inst[KEY_INSTANCE_ID]
        test_log = log_dir / iid / LOG_TEST_OUTPUT
        report_path = log_dir / iid / LOG_REPORT
        if not test_log.exists():
            missing += 1
            continue
        pred = {KEY_INSTANCE_ID: iid, KEY_PREDICTION: inst.get("patch")}
        report = get_eval_report(pred, inst, str(test_log))
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=4) + "\n")
        if report.get("resolved"):
            resolved += 1
    summary = {
        "resolved": resolved,
        "unresolved": len(instances) - resolved - missing,
        "missing_logs": missing,
        "total": len(instances),
        "ids_resolved": [
            inst[KEY_INSTANCE_ID]
            for inst in instances
            if (log_dir / inst[KEY_INSTANCE_ID] / LOG_REPORT).exists()
            and json.loads(
                (log_dir / inst[KEY_INSTANCE_ID] / LOG_REPORT).read_text()
            ).get("resolved")
        ],
        "ids_unresolved": [
            inst[KEY_INSTANCE_ID]
            for inst in instances
            if (log_dir / inst[KEY_INSTANCE_ID] / LOG_REPORT).exists()
            and not json.loads(
                (log_dir / inst[KEY_INSTANCE_ID] / LOG_REPORT).read_text()
            ).get("resolved")
        ],
    }
    (log_dir / LOG_REPORT).write_text(json.dumps(summary, indent=4) + "\n")
    return resolved, missing


def main() -> None:
    p = argparse.ArgumentParser(description="Fix F2P/P2P lists for gold eval")
    p.add_argument("dataset", type=Path)
    p.add_argument("-o", "--output", type=Path, default=None)
    p.add_argument(
        "--eval-run",
        default="hyperswitch_merged_gold",
        help="Run id under logs/run_evaluation/ (set '' to skip P2P sync)",
    )
    p.add_argument(
        "--validation-f2p",
        action="store_true",
        help="Overwrite F2P from logs/run_validation report.json when present",
    )
    p.add_argument(
        "--validation-p2p",
        action="store_true",
        default=True,
        help="Rebuild P2P from validation test_output_pre_gold.txt (default: on)",
    )
    p.add_argument(
        "--no-validation-p2p",
        action="store_false",
        dest="validation_p2p",
        help="Only filter bad P2P names; do not rebuild from validation logs",
    )
    p.add_argument(
        "--regrade-only",
        action="store_true",
        help="Only regrade report.json from existing test_output (no dataset write)",
    )
    args = p.parse_args()
    instances = json.loads(args.dataset.read_text())
    eval_run = args.eval_run or None
    if args.regrade_only:
        if not eval_run:
            p.error("--regrade-only requires --eval-run")
        resolved, missing = regrade_eval_reports(instances, eval_run)
        print(f"Regraded {len(instances) - missing} instances: {resolved} resolved, {missing} missing logs")
        return
    out = args.output or args.dataset
    n_f2p, n_p2p, n_bad = fix_dataset(
        instances,
        eval_run,
        args.validation_f2p,
        args.validation_p2p,
    )
    out.write_text(json.dumps(instances, indent=2) + "\n")
    print(f"Wrote {len(instances)} instances -> {out}")
    print(f"  Normalized F2P names: {n_f2p}")
    print(f"  Rebuilt/filtered P2P lists: {n_p2p}")
    print(f"  Stripped invalid P2P name slots (before fix): {n_bad}")
    if eval_run:
        resolved, missing = regrade_eval_reports(instances, eval_run)
        print(f"  Regraded reports: {resolved} resolved ({missing} missing test logs)")


if __name__ == "__main__":
    main()
