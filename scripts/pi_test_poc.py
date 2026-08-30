#!/usr/bin/env python3
"""
Pi test-quality PoC — compare Self-Bench/Pi tests vs existing SWE-bench tests.

Goal: keep instances unchanged; evaluate Pi tests independently before replacing.

Phases (manual Pi run + automated comparison):
  1. select-sample   — pick 10–20 diverse baseline instances (copies preserved)
  2. validate        — empirical check on baseline tests (base fail / fixed pass)
  3. record-pi       — ingest Pi output (test.patch + definition.json) per instance
  4. compare         — side-by-side metrics table
  5. accept-pi       — strict gate: replace test fields only if Pi passes validation

Pi authoring (run separately in self-bench):
  cd /path/to/self-bench
  ./scripts/run-xyne-50-easy.sh   # or author one candidate manually
  node scripts/selfbench-to-swe-json.mjs --export export.tar.gz --output pi_tests.json

Usage:
  python3 scripts/pi_test_poc.py select-sample --count 15
  python3 scripts/pi_test_poc.py validate
  python3 scripts/pi_test_poc.py record-pi --instance-id <id> --task-dir /path/to/taskId/
  python3 scripts/pi_test_poc.py compare
  python3 scripts/pi_test_poc.py accept-pi --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.xyne_pr_mirror_scale import (  # noqa: E402
    expand_test_selection,
    normalize_test_patch,
    resolve_test_patch_paths,
    validate_instance,
)

POC_DIR = ROOT / "logs/pi_test_poc"
BASELINE_JSON = POC_DIR / "baseline_sample.json"
PI_CANDIDATES_JSON = POC_DIR / "pi_candidates.json"
COMPARISON_JSON = POC_DIR / "comparison_report.json"
ACCEPTED_JSON = POC_DIR / "accepted_pi_tests.json"
BATCH_MANIFEST_JSON = POC_DIR / "batch_manifest.json"
PI_REJECTED_JSON = POC_DIR / "pi_rejected.json"
CANDIDATES_DIR = POC_DIR / "candidates"
RUNS_DIR = POC_DIR / "runs"
PR1225_DIR = POC_DIR / "pr_1225"
PR1225_CANDIDATE = PR1225_DIR / "candidate.json"
SCALE_150_DATASET = (
    ROOT / "logs/bug_gen/xynehq__xyne.e1c2e69e/pr_mirror/scale_150/pr_mirror_dataset.json"
)
SCALE_150_CANDIDATES = (
    ROOT / "logs/bug_gen/xynehq__xyne.e1c2e69e/pr_mirror/scale_150/pr_candidates.json"
)

DEFAULT_SOURCE = Path("/Users/aditya.singh.001/Downloads/xyne_dataset_merged_vpro.json")
TARGET_INSTANCE_COUNT = 200


def _load_json(path: Path) -> dict | list:
    return json.loads(path.read_text())


def _save_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _instances_from(path: Path) -> list[dict]:
    raw = _load_json(path)
    if isinstance(raw, dict):
        return raw.get("instances", [])
    return raw


def _pr_from_instance(inst: dict) -> int | None:
    pr = inst.get("pull_number") or inst.get("sourcePr")
    if pr:
        return int(pr)
    m = re.search(r"\.pr_(\d+)", inst.get("instance_id", ""))
    return int(m.group(1)) if m else None


def _reserved_vpro() -> tuple[set[str], set[int]]:
    """Instance IDs and PR numbers already in production vpro dataset."""
    ids: set[str] = set()
    prs: set[int] = set()
    if not DEFAULT_SOURCE.exists():
        return ids, prs
    for inst in _instances_from(DEFAULT_SOURCE):
        ids.add(inst["instance_id"])
        pr = _pr_from_instance(inst)
        if pr:
            prs.add(pr)
    return ids, prs


def _pi_export_ready(iid: str) -> bool:
    """True when instance has empirically verified F2P>=2 and P2P>=MIN."""
    validated_path = SCALE_150_DATASET.parent / "pi_validated.json"
    if validated_path.exists():
        for inst in _load_json(validated_path).get("instances", []):
            if inst.get("instance_id") == iid:
                return (
                    len(inst.get("FAIL_TO_PASS", [])) >= 2
                    and len(inst.get("PASS_TO_PASS", [])) >= MIN_P2P_CASES
                )
    if PI_CANDIDATES_JSON.exists():
        entry = _load_json(PI_CANDIDATES_JSON).get(iid, {})
        if entry:
            report = entry.get("empirical_report") or {}
            return (
                report.get("ok") is True
                and len(entry.get("FAIL_TO_PASS", [])) >= 2
                and len(entry.get("PASS_TO_PASS", [])) >= MIN_P2P_CASES
            )
    return False


def _pi_done_prs() -> set[int]:
    done: set[int] = set()
    if PI_CANDIDATES_JSON.exists():
        pi_raw = _load_json(PI_CANDIDATES_JSON)
        for iid in pi_raw:
            if _pi_export_ready(iid):
                pr = _pr_from_instance({"instance_id": iid, **pi_raw[iid]})
                if pr:
                    done.add(pr)
    return done


def _candidate_dir(pr: int) -> Path:
    return CANDIDATES_DIR / f"pr_{pr}"


def _readiness_path(inst: dict, pr: int | None) -> Path:
    if pr:
        return _candidate_dir(pr) / "readiness.json"
    return POC_DIR / f"{inst['instance_id']}_readiness.json"


def _candidate_path(pr: int) -> Path:
    return _candidate_dir(pr) / "candidate.json"


def _needs_pi_tests(inst: dict) -> bool:
    iid = inst.get("instance_id", "")
    if iid and not _pi_export_ready(iid):
        # Re-author until empirically export-ready (F2P≥2 and P2P≥2)
        if iid in (
            set(_load_json(PI_CANDIDATES_JSON).keys()) if PI_CANDIDATES_JSON.exists() else set()
        ):
            return True
    tp = inst.get("test_patch", "")
    if not tp.strip():
        return True
    if len(inst.get("FAIL_TO_PASS", [])) < MIN_F2P_CASES:
        return True
    if len(inst.get("PASS_TO_PASS", [])) < MIN_P2P_CASES:
        return True
    if "readFileSync" in tp or "fix_marker" in tp or "source_marker" in tp:
        return True
    if inst.get("test_generation") == "source_marker_pr_mirror":
        return True
    if inst.get("test_generation") == "static_behavioral_pr_mirror" and len(inst.get("FAIL_TO_PASS", [])) < 2:
        return True
    if inst.get("test_generation") == "behavioral_pi_poc" and not _pi_export_ready(iid):
        return True
    return False


def _xyne_repo() -> Path:
    return Path(os.getenv("XYNE_REPO_PATH", "/Users/aditya.singh.001/Desktop/xyne"))


def _is_non_implementation_path(path: str) -> bool:
    p = path.replace("\\", "/").lower()
    if any(
        token in p
        for token in ("/test/", "/tests/", "__tests__", ".test.", ".spec.", "/fixtures/", "/__mocks__/")
    ):
        return True
    if p.endswith((".md", ".snap", ".lock")):
        return True
    if p.startswith(("docs/", ".github/", "changelog")):
        return True
    return False


def _impl_diff_stats(base: str, completed: str, repo: Path | None = None) -> dict:
    import subprocess

    repo = repo or _xyne_repo()
    if not base or not completed:
        return {"implementation_files": 0, "implementation_lines": 0, "files": []}
    out = subprocess.run(
        ["git", "diff", "--numstat", base, completed],
        cwd=repo,
        capture_output=True,
        text=True,
    ).stdout
    files: list[dict] = []
    total = 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, path = parts[0], parts[1], parts[2]
        if _is_non_implementation_path(path):
            continue
        try:
            lines = int(add_s) + int(del_s)
        except ValueError:
            lines = 0
        if lines == 0:
            continue
        files.append({"path": path, "lines": lines})
        total += lines
    return {
        "implementation_files": len(files),
        "implementation_lines": total,
        "files": files,
    }


def _infer_pi_difficulty(stats: dict) -> str | None:
    files = stats["implementation_files"]
    lines = stats["implementation_lines"]
    if files >= 3 and lines >= 100:
        return "hard"
    if files >= 2 and lines >= 50:
        return "medium"
    if files >= 1 and lines >= 10:
        return "easy"
    return None


def _resolve_difficulty(requested: str, base: str, completed: str) -> tuple[str | None, dict]:
    stats = _impl_diff_stats(base, completed)
    if requested == "auto":
        return _infer_pi_difficulty(stats), stats
    return requested, stats


MIN_P2P_CASES = int(os.getenv("PI_MIN_P2P_CASES", "2"))
MIN_F2P_CASES = int(os.getenv("PI_MIN_F2P_CASES", "2"))
PI_MAX_AUTHOR_FAILURES = int(os.getenv("PI_MAX_AUTHOR_FAILURES", "2"))
PI_MIN_QUALITY_SCORE = int(os.getenv("PI_MIN_QUALITY_SCORE", "60"))

_LOW_QUALITY_TITLE_RE = re.compile(
    r"\b(refactor|debug\s*log|logging\s*only|chore|move\s+constant|relocate|rename\s+only|bump|ci)\b",
    re.I,
)
_AGENT_REJECT_LOG_RE = re.compile(
    r"(pure refactor|pure debug|no functional behavior|standalone migration|"
    r"standalone script|no stable public seam|cannot find a stable public seam|"
    r"failing medium difficulty threshold|candidate rejected)",
    re.I,
)


def _pi_candidates_raw() -> dict:
    if PI_CANDIDATES_JSON.exists():
        return _load_json(PI_CANDIDATES_JSON)
    return {}


def _load_pi_rejected() -> dict[str, dict]:
    if PI_REJECTED_JSON.exists():
        raw = _load_json(PI_REJECTED_JSON)
        return raw.get("instances", raw) if isinstance(raw, dict) else {}
    return {}


def _save_pi_rejected(rejected: dict[str, dict]) -> None:
    _save_json(
        PI_REJECTED_JSON,
        {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "count": len(rejected),
            "instances": rejected,
        },
    )


def _pi_run_dir(pr: int | None) -> Path | None:
    if not pr:
        return None
    return RUNS_DIR / f"pr_{pr}"


def _pi_run_metrics(pr: int | None) -> dict:
    run_dir = _pi_run_dir(pr)
    if not run_dir:
        return {}
    metrics_path = run_dir / "run_metrics.json"
    return _load_json(metrics_path) if metrics_path.exists() else {}


def _pi_log_excerpt(pr: int | None, limit: int = 120_000) -> str:
    run_dir = _pi_run_dir(pr)
    if not run_dir:
        return ""
    chunks: list[str] = []
    for rel in ("artifacts/pi_output.jsonl", "artifacts/pi_output_submit_only.jsonl", "pi_run.log"):
        path = run_dir / rel
        if path.exists():
            chunks.append(path.read_text(errors="replace")[:limit])
    return "\n".join(chunks)


def _is_connection_error_failure(pr: int | None) -> bool:
    """Infra failure — safe to retry (not a bad PR)."""
    metrics = _pi_run_metrics(pr)
    if not metrics or metrics.get("success"):
        return False
    primary = metrics.get("primary_log", {})
    conn = primary.get("connection_errors", 0)
    if conn < 5:
        return False
    if primary.get("submit_task_starts", 0) > 0:
        return False
    if metrics.get("rejected"):
        return False
    return conn >= 10 or primary.get("lines", 0) < 2500


def _is_agent_rejected_pr(pr: int | None) -> bool:
    """Pi explicitly rejected — do not retry."""
    metrics = _pi_run_metrics(pr)
    primary = metrics.get("primary_log", {})
    if (
        primary.get("connection_errors", 0) >= 5
        and primary.get("submit_task_starts", 0) == 0
        and primary.get("lines", 0) < 3000
    ):
        return False
    if metrics.get("rejected"):
        return True
    run_dir = _pi_run_dir(pr)
    if run_dir:
        for tp in run_dir.rglob("test.patch"):
            text = tp.read_text(errors="replace")[:800]
            if "REJECTED" in text and "Candidate rejected" in text:
                return True
        for dp in run_dir.rglob("definition.json"):
            defn = _load_json(dp)
            if str(defn.get("prompt", "")).upper().startswith("CANDIDATE REJECTED"):
                return True
    primary = metrics.get("primary_log", {})
    if primary.get("connection_errors", 0) >= 10 and primary.get("lines", 0) < 2500:
        return False
    text = _pi_log_excerpt(pr)
    if not text:
        return False
    if primary.get("submit_task_starts", 0) == 0 and _AGENT_REJECT_LOG_RE.search(text):
        return True
    return False


def _score_pi_candidate_quality(inst: dict, diff_stats: dict) -> tuple[int, list[str]]:
    """Heuristic 0–100; higher = more likely to yield strong F2P/P2P tests."""
    score = 50
    tags: list[str] = []
    paths = [str(f.get("path", "")) for f in diff_stats.get("files", [])]
    impl_lines = int(diff_stats.get("implementation_lines", 0))
    impl_files = int(diff_stats.get("implementation_files", 0))
    title = inst.get("problem_statement", "")

    if _LOW_QUALITY_TITLE_RE.search(title):
        score -= 30
        tags.append("low_title")
    if any("server/scripts/" in p for p in paths):
        score -= 45
        tags.append("script")
    impl_paths = [p for p in paths if "/tests/" not in p and ".test." not in p]
    if impl_paths and all(
        any(x in p for x in ("config.ts", "prompts.ts", "types.ts", ".d.ts")) for p in impl_paths
    ):
        score -= 40
        tags.append("config_types_only")
    if impl_lines < 15:
        score -= 25
        tags.append("tiny_change")
    elif 25 <= impl_lines <= 350:
        score += 20
        tags.append("sweet_spot_lines")
    elif impl_lines > 500:
        score -= 15
        tags.append("large_change")
    if impl_files >= 2:
        score += 15
        tags.append("multi_file")
    high_prefixes = (
        "server/api/",
        "server/controllers/",
        "server/services/",
        "server/db/",
        "server/routes",
    )
    if any(p.startswith(high_prefixes) for p in paths):
        score += 15
        tags.append("api_layer")
    if any(".test." in p or "/tests/" in p for p in paths) and not impl_paths:
        score -= 25
        tags.append("test_only_pr")
    pr = _pr_from_instance(inst)
    if pr and _is_agent_rejected_pr(pr):
        score -= 50
        tags.append("prior_agent_reject")
    return max(0, min(100, score)), tags


def _pi_author_failure_count(pr: int | None) -> int:
    run_dir = _pi_run_dir(pr)
    if not run_dir or not run_dir.exists():
        return 0
    failures = 0
    for metrics_path in run_dir.rglob("run_metrics.json"):
        metrics = _load_json(metrics_path)
        if metrics.get("rejected") or not metrics.get("success"):
            failures += 1
    if failures == 0 and run_dir.exists() and not (run_dir / "run_metrics.json").exists():
        task_dir = run_dir / "tasks"
        if task_dir.exists() and not any(task_dir.glob("*/definition.json")):
            failures = 1
    return failures


def _auto_reject_reason(iid: str, pr: int | None) -> str | None:
    """Permanent skip when Pi repeatedly fails or records unusable tests."""
    if _is_connection_error_failure(pr):
        return None
    if _is_agent_rejected_pr(pr):
        return "pi_agent_rejected_no_seam"
    failures = _pi_author_failure_count(pr)
    if failures >= PI_MAX_AUTHOR_FAILURES and not _is_connection_error_failure(pr):
        return f"pi_author_failed_{failures}x"

    entry = _pi_candidates_raw().get(iid, {})
    if not entry:
        return None

    f2p = len(entry.get("FAIL_TO_PASS", []))
    p2p = len(entry.get("PASS_TO_PASS", []))
    has_patch = bool(str(entry.get("test_patch", "")).strip())
    er = entry.get("empirical_report") or {}

    if f2p == 0 and (has_patch or er or entry.get("test_generation") == "behavioral_pi_poc"):
        if failures >= 1 or er:
            return "recorded_no_f2p"
    if f2p > 0 and f2p < MIN_F2P_CASES and failures >= 1:
        return f"recorded_weak_f2p_{f2p}"
    if f2p >= MIN_F2P_CASES and p2p == 0 and er.get("ok") and failures >= 1:
        # Validated once with zero P2P and re-author failed — stop burning cycles.
        return "validated_p2p_zero_after_retry"
    return None


def _refresh_pi_rejected() -> dict[str, dict]:
    rejected = _load_pi_rejected()
    changed = False
    for iid in list(_pi_candidates_raw()):
        pr = _pr_from_instance({"instance_id": iid})
        reason = _auto_reject_reason(iid, pr)
        if reason and iid not in rejected:
            rejected[iid] = {
                "instance_id": iid,
                "pr": pr,
                "reason": reason,
                "rejected_at": datetime.now(timezone.utc).isoformat(),
            }
            changed = True
    for run_dir in RUNS_DIR.glob("pr_*"):
        if not run_dir.is_dir():
            continue
        pr = int(run_dir.name.split("_", 1)[1])
        iid = next(
            (
                inst["instance_id"]
                for inst in _instances_from(SCALE_150_DATASET)
                if _pr_from_instance(inst) == pr
            ),
            f"xynehq__xyne.e1c2e69e.pr_{pr}",
        )
        if iid in rejected or iid in _pi_candidates_raw():
            if iid not in rejected and _is_agent_rejected_pr(pr):
                rejected[iid] = {
                    "instance_id": iid,
                    "pr": pr,
                    "reason": "pi_agent_rejected_no_seam",
                    "rejected_at": datetime.now(timezone.utc).isoformat(),
                }
                changed = True
            continue
        reason = _auto_reject_reason(iid, pr)
        if reason:
            rejected[iid] = {
                "instance_id": iid,
                "pr": pr,
                "reason": reason,
                "rejected_at": datetime.now(timezone.utc).isoformat(),
            }
            changed = True
    if changed:
        _save_pi_rejected(rejected)
    return rejected


def _is_pi_weak(iid: str) -> bool:
    if _pi_export_ready(iid):
        return False
    entry = _pi_candidates_raw().get(iid, {})
    if not entry:
        return False
    f2p = len(entry.get("FAIL_TO_PASS", []))
    p2p = len(entry.get("PASS_TO_PASS", []))
    if f2p >= MIN_F2P_CASES and p2p < MIN_P2P_CASES:
        return True
    if f2p >= MIN_F2P_CASES and not _pi_export_ready(iid):
        return True
    return False


def _has_pi_run(pr: int | None) -> bool:
    run_dir = _pi_run_dir(pr)
    return bool(run_dir and run_dir.exists() and (run_dir / "run_metrics.json").exists())


def _pi_queue_priority(inst: dict, quality_score: int = 50) -> tuple[int, int, int]:
    """Lower sorts first. Within tier, higher quality_score first."""
    iid = inst["instance_id"]
    pr = _pr_from_instance(inst) or 0
    q = -quality_score
    if _is_connection_error_failure(pr):
        return (-1, q, pr)
    if _is_pi_weak(iid):
        return (0, q, pr)
    failures = _pi_author_failure_count(pr)
    if failures == 1 and not _is_agent_rejected_pr(pr):
        return (1, q, pr)
    if pr and not _has_pi_run(pr):
        return (2, q, pr)
    if iid in _pi_candidates_raw():
        return (3, q, pr)
    return (4, q, pr)


def _normalize_test_file_path(path: str) -> str:
    p = path.strip().lstrip("./")
    if p.startswith("server/"):
        p = p[len("server/") :]
    return p


def _test_file_paths_from_selection(entries: list[str]) -> set[str]:
  paths: set[str] = set()
  for entry in entries:
      entry = str(entry).strip()
      if entry.endswith(".ts"):
          paths.add(_normalize_test_file_path(entry))
  return paths


def definition_meets_p2p_requirement(
    definition: dict | None,
    test_patch: str,
    *,
    min_p2p: int | None = None,
    min_f2p: int | None = None,
) -> tuple[bool, str]:
    """Require ≥2 F2P and ≥2 P2P cases in disjoint files."""
    if min_p2p is None:
        min_p2p = MIN_P2P_CASES
    if min_f2p is None:
        min_f2p = MIN_F2P_CASES
    if not definition:
        return False, "missing definition.json"
    f2p_files = _test_file_paths_from_selection(definition.get("failToPass", []))
    p2p_files = _test_file_paths_from_selection(definition.get("passToPass", []))
    if not f2p_files:
        return False, "failToPass must list at least one held-out test file"
    if not p2p_files:
        return False, "passToPass must list at least one separate regression test file"
    overlap = f2p_files & p2p_files
    if overlap:
        return False, f"passToPass files must be disjoint from failToPass (overlap: {sorted(overlap)})"
    expanded_f2p = expand_test_selection(definition.get("failToPass", []), test_patch)
    expanded_p2p = expand_test_selection(definition.get("passToPass", []), test_patch)
    if len(expanded_f2p) < min_f2p:
        return (
            False,
            f"need at least {min_f2p} failToPass test cases, got {len(expanded_f2p)}",
        )
    if len(expanded_p2p) < min_p2p:
        return (
            False,
            f"need at least {min_p2p} passToPass test cases, got {len(expanded_p2p)}",
        )
    return True, ""


def _is_pi_rejection(definition: dict | None, test_patch: str) -> bool:
    if "REJECTED" in test_patch and "Candidate rejected" in test_patch:
        return True
    if definition:
        for key in ("failToPass", "passToPass", "testPaths"):
            if any("REJECTED" in str(item) for item in definition.get(key, [])):
                return True
        prompt = str(definition.get("prompt", "")).strip()
        if prompt.upper().startswith("CANDIDATE REJECTED"):
            return True
    return False


def _is_valid_pi_task_dir(task_dir: Path) -> bool:
    test_patch_path = task_dir / "test.patch"
    if not test_patch_path.exists():
        return False
    test_patch = test_patch_path.read_text(errors="replace")
    definition: dict | None = None
    def_path = task_dir / "definition.json"
    if def_path.exists():
        definition = json.loads(def_path.read_text())
    if _is_pi_rejection(definition, test_patch):
        return False
    if not (".test." in test_patch or "/tests/" in test_patch or "server/tests" in test_patch):
        return False
    if definition:
        ok, _reason = definition_meets_p2p_requirement(definition, test_patch)
        if not ok:
            return False
    return True


def _find_valid_pi_task_dir(run_dir: Path) -> Path | None:
    if (run_dir / "artifacts" / "test.patch").exists() and _is_valid_pi_task_dir(run_dir / "artifacts"):
        return run_dir / "artifacts"
    for task_dir in sorted((run_dir / "tasks").glob("*/")):
        if _is_valid_pi_task_dir(task_dir):
            return task_dir
    return None


def _pi_authoring_succeeded(run_dir: Path) -> bool:
    """True when Pi produced a valid held-out test split (authoring gate)."""
    metrics_path = run_dir / "run_metrics.json"
    if metrics_path.exists():
        metrics = _load_json(metrics_path)
        if metrics.get("rejected"):
            return False
        if not metrics.get("success"):
            return False
    return _find_valid_pi_task_dir(run_dir) is not None


def _pi_run_successful(run_dir: Path, instance_id: str | None = None) -> bool:
    """True when run is export-ready; authoring-only success is not enough."""
    if instance_id and _pi_export_ready(instance_id):
        return True
    return False


def _compute_readiness(inst: dict) -> dict:
    import subprocess

    repo = Path(os.getenv("XYNE_REPO_PATH", "/Users/aditya.singh.001/Desktop/xyne"))
    pr = _pr_from_instance(inst)
    completed = ""
    pr_base = ""
    if pr:
        show = subprocess.run(
            ["git", "log", "--oneline", "--grep", f"(#{pr})", "-1", "--format=%H"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        completed = show.stdout.strip()
        if completed:
            parent = subprocess.run(
                ["git", "rev-parse", f"{completed}^"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            pr_base = parent.stdout.strip() if parent.returncode == 0 else ""

    # Fallback for older PRs not found via commit message grep: use dataset merge SHA
    if (not completed or not pr_base) and inst.get("base_commit"):
        merge = inst["base_commit"]
        ok = (
            subprocess.run(
                ["git", "cat-file", "-e", merge],
                cwd=repo,
                capture_output=True,
            ).returncode
            == 0
        )
        if ok:
            completed = completed or merge
            if not pr_base:
                parent = subprocess.run(
                    ["git", "rev-parse", f"{merge}^"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                )
                if parent.returncode == 0:
                    pr_base = parent.stdout.strip()

    val_commit, warnings = _resolve_validation_base_commit(inst)
    checks = {
        "instance_id": inst["instance_id"],
        "problem_statement": bool(inst.get("problem_statement", "").strip()),
        "problem_statement_len": len(inst.get("problem_statement", "")),
        "bug_patch": bool(inst.get("patch", "").strip()),
        "existing_test_patch": bool(inst.get("test_patch", "").strip()),
        "existing_f2p": len(inst.get("FAIL_TO_PASS", [])),
        "existing_p2p": len(inst.get("PASS_TO_PASS", [])),
        "needs_pi_tests": _needs_pi_tests(inst),
        "dataset_base_commit": inst.get("base_commit"),
        "validation_base_commit": val_commit,
        "pi_pr_number": pr,
        "pi_completed_commit": completed or None,
        "pi_pr_base_commit": pr_base or None,
        "reference_fix": bool(inst.get("reference_fix", "").strip()),
    }
    checks["ready_for_pi_single_run"] = all(
        [
            checks["problem_statement"],
            checks["bug_patch"],
            checks["pi_completed_commit"],
            checks["pi_pr_base_commit"],
        ]
    )
    checks["warnings"] = warnings
    return checks


def _classify(inst: dict) -> set[str]:
    tp = inst.get("test_patch", "")
    tags: set[str] = set()
    if "testgen_regression" in tp:
        tags.add("existing_good")
    if "readFileSync" in tp or "fix_marker" in tp:
        tags.add("weak_source_grep")
    if "mock.module" in tp or "mock(" in tp:
        tags.add("behavioral_mocked")
    if inst.get("behavioral_primary_fn"):
        tags.add("behavioral_api")
    if "compound" in inst.get("instance_id", ""):
        tags.add("compound_edge")
    if len(inst.get("FAIL_TO_PASS", [])) <= 2:
        tags.add("low_f2p")
    if len(inst.get("FAIL_TO_PASS", [])) >= 8:
        tags.add("rich_f2p")
    patch_lines = sum(
        1
        for line in inst.get("patch", "").splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )
    if patch_lines > 60:
        tags.add("large_patch")
    if not tags:
        tags.add("other")
    return tags


def _score_report(report: dict) -> tuple[int, dict]:
    """Higher is better. Primary metric: true F2P count."""
    f2p = len(report.get("FAIL_TO_PASS", []))
    p2p = len(report.get("PASS_TO_PASS", []))
    ftf = len(report.get("FAIL_TO_FAIL", []))
    ptf = len(report.get("PASS_TO_FAIL", []))
    ok = bool(report.get("ok"))
    compiles = report.get("error") not in ("missing tests", "test_patch does not apply on clean tree")
    base_fails = f2p > 0 and ftf == 0
    fixed_passes = ok or (f2p > 0 and ptf == 0)
    behavioral = not report.get("source_grep", False)
    return (
        (1000 if ok else 0)
        + f2p * 10
        + p2p * 3
        - ftf * 50
        - ptf * 50,
        {
            "compiles": compiles,
            "base_fails_f2p": base_fails,
            "fixed_passes": fixed_passes,
            "true_f2p": ok
            or (
                len(report.get("FAIL_TO_PASS", [])) >= 2
                and len(report.get("PASS_TO_FAIL", [])) == 0
                and len(report.get("FAIL_TO_FAIL", [])) == 0
                and len(report.get("FALSE_F2P", [])) == 0
            ),
            "f2p_count": f2p,
            "p2p_count": p2p,
            "fail_to_fail": ftf,
            "pass_to_fail": ptf,
            "behavioral": behavioral,
            "error": report.get("error", ""),
        },
    )


def _enrich_report(inst: dict, report: dict) -> dict:
    tp = inst.get("test_patch", "")
    report = dict(report)
    report["source_grep"] = "readFileSync" in tp or "fix_marker" in tp
    report["has_mock"] = "mock.module" in tp or "mock(" in tp
    report["test_file_count"] = len(re.findall(r"diff --git a/", tp))
    return report


def cmd_select_sample(args: argparse.Namespace) -> None:
    source = Path(args.source)
    all_instances = _instances_from(source)
    if not all_instances:
        print(f"No instances in {source}")
        sys.exit(1)

    buckets: dict[str, list[dict]] = {
        "existing_good": [],
        "weak_or_low": [],
        "behavioral": [],
        "edge_case": [],
    }
    for inst in all_instances:
        tags = _classify(inst)
        if "existing_good" in tags or "rich_f2p" in tags:
            buckets["existing_good"].append(inst)
        elif "weak_source_grep" in tags or "low_f2p" in tags:
            buckets["weak_or_low"].append(inst)
        elif "behavioral_mocked" in tags or "behavioral_api" in tags:
            buckets["behavioral"].append(inst)
        elif "compound_edge" in tags or "large_patch" in tags:
            buckets["edge_case"].append(inst)

    per_bucket = max(1, args.count // 4)
    selected: list[dict] = []
    seen: set[str] = set()

    def take(bucket: str, n: int) -> None:
        for inst in buckets[bucket]:
            if len(selected) >= args.count:
                return
            iid = inst["instance_id"]
            if iid in seen:
                continue
            copy = deepcopy(inst)
            copy["_poc_bucket"] = bucket
            copy["_poc_tags"] = sorted(_classify(inst))
            copy["_poc_baseline_test_patch"] = inst.get("test_patch", "")
            selected.append(copy)
            seen.add(iid)
            if sum(1 for s in selected if s["_poc_bucket"] == bucket) >= n:
                return

    take("existing_good", per_bucket + 1)
    take("weak_or_low", per_bucket + 1)
    take("behavioral", per_bucket + 1)
    take("edge_case", per_bucket + 1)

    # Fill remainder from anything not yet selected
    for inst in all_instances:
        if len(selected) >= args.count:
            break
        if inst["instance_id"] in seen:
            continue
        copy = deepcopy(inst)
        copy["_poc_bucket"] = "fill"
        copy["_poc_tags"] = sorted(_classify(inst))
        copy["_poc_baseline_test_patch"] = inst.get("test_patch", "")
        selected.append(copy)
        seen.add(inst["instance_id"])

    payload = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": str(source),
        "description": "PoC baseline — instances preserved; only test fields may be replaced after accept-pi",
        "instances": selected,
    }
    _save_json(BASELINE_JSON, payload)
    print(f"Selected {len(selected)} instances -> {BASELINE_JSON}")
    for bucket in ("existing_good", "weak_or_low", "behavioral", "edge_case", "fill"):
        n = sum(1 for i in selected if i.get("_poc_bucket") == bucket)
        if n:
            print(f"  {bucket}: {n}")


def cmd_validate(args: argparse.Namespace) -> None:
    path = Path(args.input)
    instances = _instances_from(path)
    results = []
    for i, inst in enumerate(instances):
        print(f"[{i+1}/{len(instances)}] {inst['instance_id']}", end=" ")
        report = _enrich_report(inst, validate_instance(inst, timeout=args.timeout))
        score, metrics = _score_report(report)
        results.append(
            {
                "instance_id": inst["instance_id"],
                "label": args.label,
                "report": report,
                "metrics": metrics,
                "score": score,
            }
        )
        status = "✓" if report.get("ok") else "✗"
        print(f"{status} F2P={metrics['f2p_count']} true_f2p={metrics['true_f2p']}")

    out = {
        "validated_at": datetime.now(timezone.utc).isoformat(),
        "input": str(path),
        "label": args.label,
        "results": results,
    }
    out_path = POC_DIR / f"validation_{args.label}.json"
    _save_json(out_path, out)
    print(f"\nWrote {out_path}")


def _test_files_from_definition(definition: dict) -> list[str]:
    paths = definition.get("testPaths")
    if paths:
        return list(dict.fromkeys(paths))
    files = [
        p
        for p in definition.get("failToPass", []) + definition.get("passToPass", [])
        if str(p).endswith(".ts")
    ]
    return list(dict.fromkeys(files))


def _build_test_cmd(definition: dict) -> str:
    test_files = _test_files_from_definition(definition)
    test_cmd = definition.get("testCommand", "").replace("{tests}", " ".join(test_files))
    if "bun test" in test_cmd and "ENCRYPTION_KEY" not in test_cmd:
        env = (
            "ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= "
            "SERVICE_ACCOUNT_ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= "
        )
        test_cmd = env + test_cmd
    return test_cmd


def _empirical_pi_lists(
    inst: dict,
    test_patch: str,
    definition: dict,
    *,
    filter_false_f2p: bool = True,
) -> dict:
    """Expand file-path F2P/P2P to bun labels; optionally keep only empirically verified F2P."""
    expanded_f2p = expand_test_selection(definition.get("failToPass", []), test_patch)
    expanded_p2p = expand_test_selection(definition.get("passToPass", []), test_patch)
    val_inst = deepcopy(inst)
    commit, _warnings = _resolve_validation_base_commit(val_inst)
    val_inst["base_commit"] = commit
    val_inst.update(
        {
            "test_patch": test_patch,
            "FAIL_TO_PASS": expanded_f2p,
            "PASS_TO_PASS": expanded_p2p,
            "test_cmd": _build_test_cmd(definition),
        }
    )
    report = validate_instance(val_inst, timeout=180)
    recorded_f2p = list(report.get("FAIL_TO_PASS", []))
    recorded_p2p = list(report.get("PASS_TO_PASS", []))
    excluded_f2p = [t for t in expanded_f2p if t not in recorded_f2p]
    if filter_false_f2p:
        excluded_f2p.extend(report.get("PASS_TO_FAIL", []))
        excluded_f2p.extend(report.get("FALSE_F2P", []))
        excluded_f2p = list(dict.fromkeys(excluded_f2p))
    return {
        "FAIL_TO_PASS": recorded_f2p if filter_false_f2p else expanded_f2p,
        "PASS_TO_PASS": recorded_p2p if filter_false_f2p else expanded_p2p,
        "FAIL_TO_PASS_declared": expanded_f2p,
        "PASS_TO_PASS_declared": expanded_p2p,
        "excluded_f2p": excluded_f2p,
        "empirical_report": report,
    }


def _pi_from_task_dir(task_dir: Path, run_dir: Path | None = None, inst: dict | None = None) -> dict:
    definition = json.loads((task_dir / "definition.json").read_text())
    fallbacks: list[Path] = []
    if run_dir:
        fallbacks.append(run_dir / "checkpoint" / "patches" / "test-patch.diff")
    test_patch = resolve_test_patch_paths((task_dir / "test.patch").read_text(), *fallbacks)
    test_cmd = _build_test_cmd(definition)

    lists = {"FAIL_TO_PASS": [], "PASS_TO_PASS": []}
    empirical_meta: dict = {}
    if inst and inst.get("patch"):
        empirical = _empirical_pi_lists(inst, test_patch, definition)
        lists["FAIL_TO_PASS"] = empirical["FAIL_TO_PASS"]
        lists["PASS_TO_PASS"] = empirical["PASS_TO_PASS"]
        empirical_meta = {
            "FAIL_TO_PASS_declared": empirical["FAIL_TO_PASS_declared"],
            "PASS_TO_PASS_declared": empirical["PASS_TO_PASS_declared"],
            "excluded_f2p": empirical["excluded_f2p"],
            "empirical_report": empirical["empirical_report"],
        }
    else:
        lists["FAIL_TO_PASS"] = expand_test_selection(definition.get("failToPass", []), test_patch)
        lists["PASS_TO_PASS"] = expand_test_selection(definition.get("passToPass", []), test_patch)

    return {
        "test_patch": test_patch,
        "FAIL_TO_PASS": lists["FAIL_TO_PASS"],
        "PASS_TO_PASS": lists["PASS_TO_PASS"],
        "test_cmd": test_cmd,
        "test_generation": "behavioral_pi_poc",
        "pi_definition": definition,
        **empirical_meta,
    }


def _record_pi_candidate(args: argparse.Namespace, task_dir: Path, run_dir: Path | None, metrics: dict | None) -> None:
    inst = _get_instance(args.instance_id)
    pi_fields = _pi_from_task_dir(task_dir, run_dir=run_dir, inst=inst)
    candidates: dict = {}
    if PI_CANDIDATES_JSON.exists():
        candidates = _load_json(PI_CANDIDATES_JSON)

    entry = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "task_dir": str(task_dir),
        "run_dir": str(run_dir) if run_dir else None,
        "source_pr": pi_fields["pi_definition"].get("sourcePr"),
        **{
            k: pi_fields[k]
            for k in (
                "test_patch",
                "FAIL_TO_PASS",
                "PASS_TO_PASS",
                "test_cmd",
                "test_generation",
                "FAIL_TO_PASS_declared",
                "PASS_TO_PASS_declared",
                "excluded_f2p",
                "empirical_report",
            )
            if k in pi_fields
        },
    }
    if metrics:
        entry["run_metrics"] = metrics
    candidates[args.instance_id] = entry
    _save_json(PI_CANDIDATES_JSON, candidates)

    f2p_n = len(entry.get("FAIL_TO_PASS", []))
    p2p_n = len(entry.get("PASS_TO_PASS", []))
    excl = len(entry.get("excluded_f2p", []))
    print(f"Recorded Pi tests for {args.instance_id} -> {PI_CANDIDATES_JSON}")
    print(f"  F2P={f2p_n} P2P={p2p_n} excluded_false_f2p={excl}")
    if entry.get("empirical_report"):
        er = entry["empirical_report"]
        print(f"  empirical ok={er.get('ok')} error={er.get('error', '')}")


def cmd_record_pi(args: argparse.Namespace) -> None:
    task_dir = Path(args.task_dir) if args.task_dir else None
    run_dir = Path(args.run_dir) if args.run_dir else None
    metrics: dict | None = None
    if run_dir:
        metrics_path = run_dir / "run_metrics.json"
        if metrics_path.exists():
            metrics = _load_json(metrics_path)
        valid_task_dir = _find_valid_pi_task_dir(run_dir)
        if not valid_task_dir:
            print(f"SKIP: no valid Pi test output in {run_dir} (missing or rejected)")
            sys.exit(1)
        task_dir = valid_task_dir

    if not task_dir or not _is_valid_pi_task_dir(task_dir):
        print("Missing valid test.patch — pass --task-dir or --run-dir with Pi output")
        sys.exit(1)

    definition = json.loads((task_dir / "definition.json").read_text()) if (task_dir / "definition.json").exists() else None
    test_patch = (task_dir / "test.patch").read_text(errors="replace")
    ok, reason = definition_meets_p2p_requirement(definition, test_patch)
    if not ok:
        print(f"SKIP: P2P requirement not met — {reason}")
        sys.exit(1)

    _record_pi_candidate(args, task_dir, run_dir, metrics)


def _get_instance(instance_id: str, path: Path | None = None) -> dict | None:
    sources: list[Path] = []
    if path:
        sources.append(Path(path))
    sources.extend([SCALE_150_DATASET, BASELINE_JSON])
    seen: set[str] = set()
    for source in sources:
        if not source.exists() or str(source) in seen:
            continue
        seen.add(str(source))
        for inst in _instances_from(source):
            if inst["instance_id"] == instance_id:
                return inst
    return None


def _resolve_validation_base_commit(inst: dict) -> tuple[str, list[str]]:
    """Return (commit, warnings). Use local checkout override when dataset pin is missing."""
    import subprocess

    repo = Path(os.getenv("XYNE_REPO_PATH", "/Users/aditya.singh.001/Desktop/xyne"))
    warnings: list[str] = []
    base = inst.get("base_commit", "")
    if base:
        ok = (
            subprocess.run(
                ["git", "cat-file", "-e", base],
                cwd=repo,
                capture_output=True,
            ).returncode
            == 0
        )
        if ok:
            return base, warnings
        warnings.append(f"base_commit {base[:12]} missing locally")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
    ).stdout.strip()
    # Verify bug patch applies at HEAD before overriding
    import tempfile

    wt = tempfile.mkdtemp()
    try:
        subprocess.run(
            ["git", "worktree", "add", "--detach", wt, head],
            cwd=repo,
            capture_output=True,
            check=True,
        )
        applies = (
            subprocess.run(
                ["patch", "-p1", "-f"],
                cwd=wt,
                input=inst.get("patch", ""),
                capture_output=True,
                text=True,
            ).returncode
            == 0
        )
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=repo, capture_output=True)
    if applies:
        warnings.append(f"using local HEAD {head[:12]} for validation (dataset base missing)")
        return head, warnings
    warnings.append("could not resolve a local commit where bug patch applies")
    return base or head, warnings


def cmd_check_readiness(args: argparse.Namespace) -> None:
    inst = _get_instance(args.instance_id, Path(args.input) if args.input else None)
    if not inst:
        print(f"Instance not found: {args.instance_id}")
        sys.exit(1)

    checks = _compute_readiness(inst)
    pr = checks.get("pi_pr_number")
    out = _readiness_path(inst, pr)
    _save_json(out, checks)
    print(json.dumps(checks, indent=2))
    if not checks["ready_for_pi_single_run"]:
        print("\nNOT READY — fix missing fields before Pi run")
        sys.exit(1)
    print(f"\nREADY for single-instance Pi run -> {out}")


def cmd_prepare_candidate(args: argparse.Namespace) -> None:
    inst = _get_instance(args.instance_id, Path(args.input) if args.input else None)
    if not inst:
        print(f"Instance not found: {args.instance_id}")
        sys.exit(1)

    checks = _compute_readiness(inst)
    pr = checks.get("pi_pr_number")
    if not pr:
        print("Cannot prepare candidate without PR number")
        sys.exit(1)
    out = _readiness_path(inst, pr)
    _save_json(out, checks)
    if not checks["ready_for_pi_single_run"]:
        print(json.dumps(checks, indent=2))
        sys.exit(1)

    candidate = {
        "candidateId": f"xyne-pr-{pr}",
        "difficulty": args.difficulty,
        "sourcePr": pr,
        "sourceUrl": f"https://github.com/xynehq/xyne/pull/{pr}",
        "baseCommit": checks["pi_pr_base_commit"],
        "completedCommit": checks["pi_completed_commit"],
        "request": inst.get("problem_statement", "").strip(),
        "swe_instance_id": inst["instance_id"],
        "swe_validation_base_commit": checks["validation_base_commit"],
        "note": "Pi uses PR base/completed commits. SWE-smith validation uses swe_validation_base_commit.",
    }
    difficulty, diff_stats = _resolve_difficulty(
        args.difficulty, checks["pi_pr_base_commit"], checks["pi_completed_commit"]
    )
    candidate["diff_stats"] = diff_stats
    if args.difficulty == "auto":
        if not difficulty:
            print(json.dumps(checks, indent=2))
            print(
                f"\nNOT READY — PR diff below easy threshold "
                f"({diff_stats['implementation_lines']} lines / {diff_stats['implementation_files']} files)"
            )
            sys.exit(1)
        candidate["difficulty"] = difficulty
        candidate["difficulty_auto"] = True
    cand_path = _candidate_path(pr)
    _save_json(cand_path, candidate)
    print(json.dumps(candidate, indent=2))
    print(f"\nWrote {cand_path}")


def cmd_validate_single(args: argparse.Namespace) -> None:
    inst = _get_instance(args.instance_id)
    if not inst:
        print(f"Instance not found: {args.instance_id}")
        sys.exit(1)
    val_inst = deepcopy(inst)
    commit, warnings = _resolve_validation_base_commit(val_inst)
    val_inst["base_commit"] = commit
    print(f"Validating {args.instance_id} at {commit[:12]} ({args.label})")
    for w in warnings:
        print(f"  warning: {w}")
    report = _enrich_report(val_inst, validate_instance(val_inst, timeout=args.timeout))
    score, metrics = _score_report(report)
    out = {
        "instance_id": args.instance_id,
        "label": args.label,
        "validation_base_commit": commit,
        "warnings": warnings,
        "report": report,
        "metrics": metrics,
        "score": score,
    }
    path = POC_DIR / f"validation_{args.label}_{args.instance_id.split('.')[-1]}.json"
    _save_json(path, out)
    print(json.dumps(metrics, indent=2))
    print(f"-> {path}")


def _validate_with_local_base(inst: dict, timeout: int) -> tuple[dict, list[str]]:
    val_inst = deepcopy(inst)
    commit, warnings = _resolve_validation_base_commit(val_inst)
    val_inst["base_commit"] = commit
    report = _enrich_report(val_inst, validate_instance(val_inst, timeout=timeout))
    return report, warnings


def cmd_compare(args: argparse.Namespace) -> None:
    baseline = {i["instance_id"]: i for i in _instances_from(BASELINE_JSON)}
    pi_raw = _load_json(PI_CANDIDATES_JSON) if PI_CANDIDATES_JSON.exists() else {}

    rows = []
    for iid, inst in baseline.items():
        if args.instance_id and iid != args.instance_id:
            continue
        row = {
            "instance_id": iid,
            "bucket": inst.get("_poc_bucket"),
            "tags": inst.get("_poc_tags", []),
            "baseline": None,
            "pi": None,
            "winner": "baseline",
        }

        base_report, base_warnings = _validate_with_local_base(inst, args.timeout)
        base_score, base_metrics = _score_report(base_report)
        row["baseline"] = {
            "metrics": base_metrics,
            "score": base_score,
            "report": base_report,
            "warnings": base_warnings,
        }

        if iid in pi_raw:
            pi_inst = deepcopy(inst)
            for key in ("test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "test_cmd", "test_generation"):
                if key in pi_raw[iid]:
                    pi_inst[key] = pi_raw[iid][key]
            pi_report, pi_warnings = _validate_with_local_base(pi_inst, args.timeout)
            pi_score, pi_metrics = _score_report(pi_report)
            row["pi"] = {
                "metrics": pi_metrics,
                "score": pi_score,
                "report": pi_report,
                "warnings": pi_warnings,
                "run_metrics": pi_raw[iid].get("run_metrics"),
            }
            if pi_score > base_score:
                row["winner"] = "pi"
            elif pi_score == base_score and pi_metrics.get("true_f2p") and not base_metrics.get("true_f2p"):
                row["winner"] = "pi"

        rows.append(row)

    summary = {
        "total": len(rows),
        "pi_recorded": sum(1 for r in rows if r["pi"]),
        "pi_better": sum(1 for r in rows if r["winner"] == "pi"),
        "baseline_good": sum(1 for r in rows if r["baseline"]["metrics"]["true_f2p"]),
        "pi_true_f2p": sum(1 for r in rows if r.get("pi") and r["pi"]["metrics"]["true_f2p"]),
    }

    payload = {
        "compared_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "rows": rows,
    }
    _save_json(COMPARISON_JSON, payload)

    print("\nComparison summary:")
    for k, v in summary.items():
        print(f"  {k}: {v}")
    print(f"\n{'instance_id':<55} {'bucket':<14} {'base F2P':<10} {'pi F2P':<10} winner")
    for row in rows:
        b = row["baseline"]["metrics"]
        p = row["pi"]["metrics"] if row["pi"] else {}
        print(
            f"{row['instance_id'][:54]:<55} "
            f"{(row.get('bucket') or '-'):<14} "
            f"{'Y' if b.get('true_f2p') else 'N':<10} "
            f"{'Y' if p.get('true_f2p') else ('-' if not row['pi'] else 'N'):<10} "
            f"{row['winner']}"
        )
    print(f"\nFull report -> {COMPARISON_JSON}")


def _is_coupled(inst: dict) -> bool:
    tp = inst.get("test_patch", "")
    patch = inst.get("patch", "")
    # Light coupling heuristic (full coupling review is in self-bench)
    removed = [ln[1:].strip() for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---")]
    hits = sum(1 for ln in removed[:20] if ln and ln in tp)
    return hits >= 3


def cmd_accept_pi(args: argparse.Namespace) -> None:
    if not COMPARISON_JSON.exists():
        print("Run compare first")
        sys.exit(1)

    comparison = _load_json(COMPARISON_JSON)
    baseline = {i["instance_id"]: i for i in _instances_from(BASELINE_JSON)}
    accepted = []

    for row in comparison["rows"]:
        iid = row["instance_id"]
        if not row.get("pi"):
            continue
        if row["winner"] != "pi":
            print(f"SKIP {iid}: baseline wins or tie")
            continue

        pi_metrics = row["pi"]["metrics"]
        if not pi_metrics.get("true_f2p"):
            print(f"REJECT {iid}: Pi test did not achieve true F2P")
            continue
        if not pi_metrics.get("base_fails_f2p"):
            print(f"REJECT {iid}: Pi test does not fail on base")
            continue
        if not pi_metrics.get("fixed_passes"):
            print(f"REJECT {iid}: Pi test does not pass on fixed")
            continue

        inst = deepcopy(baseline[iid])
        pi_raw = _load_json(PI_CANDIDATES_JSON)[iid]
        for key in ("test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "test_cmd", "test_generation"):
            inst[key] = pi_raw[key]
        inst["_poc_accepted_at"] = datetime.now(timezone.utc).isoformat()
        inst["_poc_replaced_baseline_test"] = True

        if _is_coupled(inst):
            print(f"REJECT {iid}: light coupling check failed")
            continue

        if args.dry_run:
            print(f"WOULD ACCEPT {iid}")
        else:
            accepted.append(inst)
            print(f"ACCEPT {iid}")

    if not args.dry_run:
        _save_json(
            ACCEPTED_JSON,
            {
                "accepted_at": datetime.now(timezone.utc).isoformat(),
                "count": len(accepted),
                "instances": accepted,
            },
        )
        print(f"\nAccepted {len(accepted)} Pi test replacements -> {ACCEPTED_JSON}")


def cmd_prepare_candidates_batch(args: argparse.Namespace) -> None:
    input_path = Path(args.input)
    instances = _instances_from(input_path)
    vpro_ids, vpro_prs = _reserved_vpro()
    pi_done = _pi_done_prs() if args.exclude_pi_done else set()
    rejected = _refresh_pi_rejected()

    if args.offset:
        instances = instances[args.offset :]

    ready: list[dict] = []
    skipped: list[dict] = []
    for inst in instances:
        iid = inst["instance_id"]
        pr = _pr_from_instance(inst)
        if args.exclude_vpro and (iid in vpro_ids or (pr and pr in vpro_prs)):
            skipped.append({"instance_id": iid, "reason": "in_vpro", "pr": pr})
            continue
        if iid in rejected:
            skipped.append(
                {
                    "instance_id": iid,
                    "reason": "pi_rejected",
                    "pr": pr,
                    "reject_reason": rejected[iid].get("reason"),
                }
            )
            continue
        if args.exclude_pi_done and pr and pr in pi_done:
            skipped.append({"instance_id": iid, "reason": "pi_already_done", "pr": pr})
            continue
        if args.exclude_recorded and _pi_export_ready(iid):
            skipped.append({"instance_id": iid, "reason": "pi_export_ready", "pr": pr})
            continue
        if args.only_needs_pi and not args.all_instances and not _needs_pi_tests(inst):
            skipped.append({"instance_id": inst["instance_id"], "reason": "has_good_tests"})
            continue
        checks = _compute_readiness(inst)
        pr = checks.get("pi_pr_number")
        if not checks["ready_for_pi_single_run"] or not pr:
            skipped.append(
                {
                    "instance_id": inst["instance_id"],
                    "reason": "not_ready",
                    "checks": checks,
                }
            )
            continue
        difficulty, diff_stats = _resolve_difficulty(
            args.difficulty, checks["pi_pr_base_commit"], checks["pi_completed_commit"]
        )
        if args.difficulty == "auto" and not difficulty:
            skipped.append(
                {
                    "instance_id": inst["instance_id"],
                    "reason": "below_easy_threshold",
                    "diff_stats": diff_stats,
                }
            )
            continue
        quality_score, quality_tags = _score_pi_candidate_quality(inst, diff_stats)
        min_quality = getattr(args, "min_quality_score", PI_MIN_QUALITY_SCORE)
        conn_retry = pr and _is_connection_error_failure(pr)
        weak_retry = _is_pi_weak(iid)
        if quality_score < min_quality and not conn_retry and not weak_retry:
            skipped.append(
                {
                    "instance_id": iid,
                    "reason": "low_quality_score",
                    "pr": pr,
                    "quality_score": quality_score,
                    "quality_tags": quality_tags,
                    "diff_stats": diff_stats,
                }
            )
            continue
        candidate = {
            "candidateId": f"xyne-pr-{pr}",
            "difficulty": difficulty or args.difficulty,
            "sourcePr": pr,
            "sourceUrl": f"https://github.com/xynehq/xyne/pull/{pr}",
            "baseCommit": checks["pi_pr_base_commit"],
            "completedCommit": checks["pi_completed_commit"],
            "request": inst.get("problem_statement", "").strip(),
            "swe_instance_id": inst["instance_id"],
            "swe_validation_base_commit": checks["validation_base_commit"],
            "diff_stats": diff_stats,
        }
        if args.difficulty == "auto":
            candidate["difficulty_auto"] = True
        _save_json(_readiness_path(inst, pr), checks)
        _save_json(_candidate_path(pr), candidate)
        queue_tier, _, _ = _pi_queue_priority(inst, quality_score)
        ready.append(
            {
                "instance_id": inst["instance_id"],
                "pr": pr,
                "candidate": str(_candidate_path(pr)),
                "run_dir": str(RUNS_DIR / f"pr_{pr}"),
                "needs_pi_tests": checks["needs_pi_tests"],
                "difficulty": candidate["difficulty"],
                "diff_stats": diff_stats,
                "queue_tier": queue_tier,
                "quality_score": quality_score,
                "quality_tags": quality_tags,
                "connection_retry": conn_retry,
                "weak_retry": weak_retry,
                "author_failures": _pi_author_failure_count(pr),
            }
        )

    ready.sort(key=lambda row: (row["queue_tier"], -row.get("quality_score", 0), row["pr"]))
    weak_count = sum(1 for row in ready if row.get("weak_retry"))
    conn_count = sum(1 for row in ready if row.get("connection_retry"))
    if args.limit:
        ready = ready[: args.limit]

    manifest = {
        "prepared_at": datetime.now(timezone.utc).isoformat(),
        "input": str(input_path),
        "exclude_vpro": args.exclude_vpro,
        "vpro_reserved_prs": len(vpro_prs),
        "min_quality_score": getattr(args, "min_quality_score", PI_MIN_QUALITY_SCORE),
        "rejected_count": len(rejected),
        "weak_retry_count": weak_count,
        "connection_retry_count": conn_count,
        "ready_count": len(ready),
        "skipped_count": len(skipped),
        "ready": ready,
        "skipped": skipped,
    }
    _save_json(BATCH_MANIFEST_JSON, manifest)
    avg_q = sum(r.get("quality_score", 0) for r in ready) / len(ready) if ready else 0
    print(f"Prepared {len(ready)} Pi candidates -> {BATCH_MANIFEST_JSON}")
    print(
        f"Skipped {len(skipped)} instances ({len(rejected)} rejected, "
        f"{weak_count} weak, {conn_count} connection retries; avg quality={avg_q:.0f})"
    )
    if ready:
        print(
            "Queue head:",
            ", ".join(
                f"{r['instance_id']}(t{r['queue_tier']},q{r['quality_score']})" for r in ready[:5]
            ),
        )
        print("Next: ./scripts/pi_author_batch.sh")


def cmd_record_pi_batch(args: argparse.Namespace) -> None:
    manifest = _load_json(BATCH_MANIFEST_JSON) if BATCH_MANIFEST_JSON.exists() else {"ready": []}
    entries = manifest.get("ready", [])
    if args.limit:
        entries = entries[: args.limit]

    recorded = 0
    failed = 0
    for entry in entries:
        iid = entry["instance_id"]
        run_dir = Path(entry["run_dir"])
        if not run_dir.exists():
            print(f"SKIP {iid}: no run dir {run_dir}")
            failed += 1
            continue
        metrics_path = run_dir / "run_metrics.json"
        if metrics_path.exists():
            metrics = _load_json(metrics_path)
            if not _pi_authoring_succeeded(run_dir):
                reason = "rejected" if metrics.get("rejected") else "did not succeed"
                print(f"SKIP {iid}: Pi run {reason}")
                failed += 1
                continue
        elif not _find_valid_pi_task_dir(run_dir):
            print(f"SKIP {iid}: no valid test.patch in {run_dir}")
            failed += 1
            continue
        ns = argparse.Namespace(instance_id=iid, task_dir="", run_dir=str(run_dir))
        try:
            cmd_record_pi(ns)
            recorded += 1
        except SystemExit:
            failed += 1

    print(f"\nRecorded {recorded}/{len(entries)} Pi outputs (failed/skipped {failed})")
    if recorded:
        print("Next: python3 scripts/pi_test_poc.py compare")


def cmd_apply_pi_tests(args: argparse.Namespace) -> None:
    if not PI_CANDIDATES_JSON.exists():
        print("No pi_candidates.json — run record-pi-batch first")
        sys.exit(1)
    dataset_path = Path(args.input)
    instances = _instances_from(dataset_path)
    pi_raw = _load_json(PI_CANDIDATES_JSON)
    vpro_ids, vpro_prs = _reserved_vpro()

    applied = 0
    skipped_vpro = 0
    for inst in instances:
        iid = inst["instance_id"]
        pr = _pr_from_instance(inst)
        if iid in vpro_ids or (pr and pr in vpro_prs):
            skipped_vpro += 1
            continue
        if iid not in pi_raw:
            continue
        entry = pi_raw[iid]
        for key in ("test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "test_cmd", "test_generation"):
            if key in entry:
                inst[key] = entry[key]
        inst["pi_applied_at"] = datetime.now(timezone.utc).isoformat()
        inst["validation_status"] = "pi_pending"
        applied += 1

    if isinstance(_load_json(dataset_path), dict):
        payload = _load_json(dataset_path)
        payload["instances"] = instances
        _save_json(dataset_path, payload)
    else:
        _save_json(dataset_path, instances)

    print(f"Applied Pi tests to {applied} instances in {dataset_path}")
    print(f"Skipped {skipped_vpro} instances already in vpro")


def cmd_validate_pi_recorded(args: argparse.Namespace) -> None:
    if not PI_CANDIDATES_JSON.exists():
        print("No pi_candidates.json")
        sys.exit(1)
    pi_raw = _load_json(PI_CANDIDATES_JSON)
    vpro_ids, _ = _reserved_vpro()
    validated_path = SCALE_150_DATASET.parent / "pi_validated.json"

    passed: list[dict] = []
    failed: list[dict] = []
    for iid, entry in pi_raw.items():
        if iid in vpro_ids:
            continue
        inst = _get_instance(iid, SCALE_150_DATASET)
        if not inst:
            print(f"SKIP {iid}: not in scale dataset")
            continue
        val_inst = deepcopy(inst)
        for key in ("test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "test_cmd", "test_generation"):
            if key in entry:
                val_inst[key] = entry[key]
        commit, warnings = _resolve_validation_base_commit(val_inst)
        val_inst["base_commit"] = commit
        report = _enrich_report(val_inst, validate_instance(val_inst, timeout=args.timeout))
        row = {
            "instance_id": iid,
            "validation_base_commit": commit,
            "warnings": warnings,
            "report": report,
            "ok": report.get("ok", False),
        }
        if report.get("ok"):
            out_inst = deepcopy(inst)
            for key in ("test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "test_cmd", "test_generation"):
                if key in entry:
                    out_inst[key] = entry[key]
            out_inst["empirical_report"] = report
            out_inst["validation_status"] = "success"
            passed.append(out_inst)
            print(f"PASS {iid}: F2P={len(report.get('FAIL_TO_PASS',[]))} P2P={len(report.get('PASS_TO_PASS',[]))}")
        else:
            failed.append(row)
            print(f"FAIL {iid}: {report.get('error','')[:100]}")

    _save_json(
        validated_path,
        {
            "validated_at": datetime.now(timezone.utc).isoformat(),
            "passed_count": len(passed),
            "failed_count": len(failed),
            "instances": passed,
            "failures": failed,
        },
    )
    print(f"\nPi validation: {len(passed)} passed, {len(failed)} failed -> {validated_path}")


def cmd_unique_status(args: argparse.Namespace) -> None:
    vpro_ids, vpro_prs = _reserved_vpro()
    scale_ids = {i["instance_id"] for i in _instances_from(SCALE_150_DATASET)} if SCALE_150_DATASET.exists() else set()
    scale_prs = {_pr_from_instance(i) for i in _instances_from(SCALE_150_DATASET)} if SCALE_150_DATASET.exists() else set()
    scale_prs.discard(None)
    pi_raw = _load_json(PI_CANDIDATES_JSON) if PI_CANDIDATES_JSON.exists() else {}
    pi_new = {k: v for k, v in pi_raw.items() if k not in vpro_ids}
    overlap = vpro_ids & scale_ids
    overlap_prs = vpro_prs & scale_prs

    print(f"vpro instances:          {len(vpro_ids)}")
    print(f"scale_150 instances:     {len(scale_ids)}")
    print(f"overlap instance_ids:    {len(overlap)}")
    print(f"overlap PR numbers:      {len(overlap_prs)}")
    print(f"pi recorded (total):     {len(pi_raw)}")
    print(f"pi recorded (new/vpro):  {len(pi_new)}")
    print(f"pi runs succeeded:       {len(_pi_done_prs())}")
    print(f"gap to 200:              {max(0, TARGET_INSTANCE_COUNT - len(vpro_ids))}")
    if overlap:
        print(f"\nWARNING overlap IDs: {sorted(overlap)[:5]}")
    else:
        print("\nOK: scale pool is disjoint from vpro (by instance_id)")


def cmd_scale_status(args: argparse.Namespace) -> None:
    vpro_ids, _ = _reserved_vpro()
    production = len(vpro_ids)
    scale_pool = len(_instances_from(SCALE_150_DATASET)) if SCALE_150_DATASET.exists() else 0
    manifest_ready = 0
    if BATCH_MANIFEST_JSON.exists():
        manifest_ready = _load_json(BATCH_MANIFEST_JSON).get("ready_count", 0)
    pi_raw = _load_json(PI_CANDIDATES_JSON) if PI_CANDIDATES_JSON.exists() else {}
    pi_new = sum(1 for k in pi_raw if k not in vpro_ids)
    pi_validated = 0
    validated_path = SCALE_150_DATASET.parent / "pi_validated.json"
    if validated_path.exists():
        pi_validated = _load_json(validated_path).get("passed_count", 0)
    runs_done = len(_pi_done_prs())
    rejected = _refresh_pi_rejected()
    weak = sum(1 for iid in _pi_candidates_raw() if _is_pi_weak(iid))

    gap = max(0, TARGET_INSTANCE_COUNT - production)
    print(f"Target instances:     {TARGET_INSTANCE_COUNT}")
    print(f"Production (vpro):    {production}")
    print(f"Gap to target:        {gap}")
    print(f"Scale_150 pool:       {scale_pool}")
    print(f"Pi candidates ready:  {manifest_ready}")
    print(f"Pi runs succeeded:    {runs_done}")
    print(f"Pi tests recorded:    {len(pi_raw)} ({pi_new} new vs vpro)")
    print(f"Pi validated (pass):  {pi_validated}")
    print(f"Pi rejected (bad):    {len(rejected)}")
    print(f"Pi weak (re-queue):   {weak}")
    if gap > 0:
        print(f"\nNeed ~{gap} more unique validated instances to reach {TARGET_INSTANCE_COUNT}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Pi vs baseline test PoC")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sel = sub.add_parser("select-sample", help="Pick diverse baseline instances")
    p_sel.add_argument("--source", default=str(DEFAULT_SOURCE))
    p_sel.add_argument("--count", type=int, default=15)
    p_sel.set_defaults(func=cmd_select_sample)

    p_val = sub.add_parser("validate", help="Validate tests empirically")
    p_val.add_argument("--input", default=str(BASELINE_JSON))
    p_val.add_argument("--label", default="baseline")
    p_val.add_argument("--timeout", type=int, default=120)
    p_val.set_defaults(func=cmd_validate)

    p_rec = sub.add_parser("record-pi", help="Record Pi test output for one instance")
    p_rec.add_argument("--instance-id", required=True)
    p_rec.add_argument("--task-dir", default="", help="self-bench task dir with test.patch + definition.json")
    p_rec.add_argument("--run-dir", default="", help="output dir from pi_author_single.sh")
    p_rec.set_defaults(func=cmd_record_pi)

    p_ready = sub.add_parser("check-readiness", help="Verify instance has fields needed for Pi run")
    p_ready.add_argument("--instance-id", default="xynehq__xyne.e1c2e69e.pr_1225")
    p_ready.add_argument("--input", default="", help="Dataset JSON (default: baseline_sample)")
    p_ready.set_defaults(func=cmd_check_readiness)

    p_prep = sub.add_parser("prepare-candidate", help="Write Self-Bench candidate JSON for Pi")
    p_prep.add_argument("--instance-id", default="xynehq__xyne.e1c2e69e.pr_1225")
    p_prep.add_argument("--input", default="", help="Dataset JSON (default: baseline_sample)")
    p_prep.add_argument("--difficulty", default="auto", choices=["auto", "easy", "medium", "hard"])
    p_prep.set_defaults(func=cmd_prepare_candidate)

    p_batch = sub.add_parser("prepare-candidates-batch", help="Prepare Pi candidates from a dataset")
    p_batch.add_argument("--input", default=str(SCALE_150_DATASET))
    p_batch.add_argument("--limit", type=int, default=0, help="Max instances to prepare (0=all)")
    p_batch.add_argument("--offset", type=int, default=0, help="Skip first N instances in input")
    p_batch.add_argument(
        "--min-quality-score",
        type=int,
        default=PI_MIN_QUALITY_SCORE,
        help=f"Min PR quality score 0-100 (default: {PI_MIN_QUALITY_SCORE})",
    )
    p_batch.add_argument("--difficulty", default="auto", choices=["auto", "easy", "medium", "hard"])
    p_batch.add_argument("--exclude-vpro", action=argparse.BooleanOptionalAction, default=True)
    p_batch.add_argument("--exclude-pi-done", action=argparse.BooleanOptionalAction, default=True)
    p_batch.add_argument("--exclude-recorded", action=argparse.BooleanOptionalAction, default=True)
    p_batch.add_argument(
        "--only-needs-pi",
        action="store_true",
        default=True,
        help="Skip instances that already have good behavioral tests (default: true)",
    )
    p_batch.add_argument("--all-instances", action="store_true", help="Prepare all instances, not only those needing Pi")
    p_batch.set_defaults(func=cmd_prepare_candidates_batch)

    p_rec_batch = sub.add_parser("record-pi-batch", help="Record Pi outputs for batch manifest entries")
    p_rec_batch.add_argument("--limit", type=int, default=0)
    p_rec_batch.set_defaults(func=cmd_record_pi_batch)

    p_apply = sub.add_parser("apply-pi-tests", help="Merge recorded Pi tests into scale dataset")
    p_apply.add_argument("--input", default=str(SCALE_150_DATASET))
    p_apply.set_defaults(func=cmd_apply_pi_tests)

    p_val_pi = sub.add_parser("validate-pi-recorded", help="Empirically validate all recorded Pi tests")
    p_val_pi.add_argument("--timeout", type=int, default=120)
    p_val_pi.set_defaults(func=cmd_validate_pi_recorded)

    p_unique = sub.add_parser("unique-status", help="Check vpro vs scale pool uniqueness")
    p_unique.set_defaults(func=cmd_unique_status)

    p_status = sub.add_parser("scale-status", help="Show progress toward 200-instance target")
    p_status.set_defaults(func=cmd_scale_status)

    p_v1 = sub.add_parser("validate-single", help="Validate one instance (baseline or after record-pi)")
    p_v1.add_argument("--instance-id", default="xynehq__xyne.e1c2e69e.pr_1225")
    p_v1.add_argument("--label", default="baseline")
    p_v1.add_argument("--timeout", type=int, default=120)
    p_v1.set_defaults(func=cmd_validate_single)

    p_cmp = sub.add_parser("compare", help="Compare baseline vs Pi tests")
    p_cmp.add_argument("--timeout", type=int, default=120)
    p_cmp.add_argument("--instance-id", default="", help="Compare only this instance")
    p_cmp.set_defaults(func=cmd_compare)

    p_acc = sub.add_parser("accept-pi", help="Accept Pi tests that pass strict gate")
    p_acc.add_argument("--dry-run", action="store_true")
    p_acc.set_defaults(func=cmd_accept_pi)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
