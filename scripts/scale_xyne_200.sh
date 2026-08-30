#!/usr/bin/env bash
# Scale xyne PR-mirror dataset toward 200 unique instances (disjoint from vpro).
#
# Phases:
#   unique-status — verify scale pool does not overlap vpro (85)
#   collect       — fetch NEW PRs only (auto-excludes vpro + existing scale PRs)
#   prepare       — build Pi candidate manifest (excludes vpro + pi-done)
#   author        — parallel Pi test authoring (~20min/instance)
#   record        — ingest Pi outputs
#   apply-pi      — merge Pi tests into scale_150 dataset
#   validate-pi   — empirical F2P/P2P gate on recorded Pi tests
#   export        — merge validated unique instances into vpro dataset
#   batch         — run one full cycle: collect → prepare → author → record → apply → validate
#
# Usage:
#   ./scripts/scale_xyne_200.sh status
#   ./scripts/scale_xyne_200.sh unique
#   ./scripts/scale_xyne_200.sh collect [--limit 50]
#   ./scripts/scale_xyne_200.sh prepare [--limit 40]
#   ./scripts/scale_xyne_200.sh author --concurrency 2 --author-limit 10
#   ./scripts/scale_xyne_200.sh record
#   ./scripts/scale_xyne_200.sh apply-pi
#   ./scripts/scale_xyne_200.sh validate-pi
#   ./scripts/scale_xyne_200.sh export
#   ./scripts/scale_xyne_200.sh batch --author-limit 10

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PHASE="${1:-status}"
shift || true

LIMIT=0
OFFSET=0
CONCURRENCY=2
AUTHOR_LIMIT=0
COLLECT_LIMIT=80
MIN_QUALITY_SCORE=60
AUTHOR_RERUN=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --limit) LIMIT="$2"; shift 2 ;;
    --offset) OFFSET="$2"; shift 2 ;;
    --concurrency) CONCURRENCY="$2"; shift 2 ;;
    --author-limit) AUTHOR_LIMIT="$2"; shift 2 ;;
    --collect-limit) COLLECT_LIMIT="$2"; shift 2 ;;
    --min-quality-score) MIN_QUALITY_SCORE="$2"; shift 2 ;;
    --rerun) AUTHOR_RERUN=true; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

run_unique() {
  python3 scripts/pi_test_poc.py unique-status
}

run_collect() {
  echo "=== Phase: collect NEW PR mirrors (unique vs vpro) ==="
  CL="${COLLECT_LIMIT}"
  [[ "$LIMIT" -gt 0 ]] && CL="$LIMIT"
  python3 scripts/xyne_pr_mirror_scale.py collect --limit "$CL"
}

run_prepare() {
  echo "=== Phase: prepare Pi candidates (quality-filtered, exclude vpro + pi-done) ==="
  ARGS=(--input logs/bug_gen/xynehq__xyne.e1c2e69e/pr_mirror/scale_150/pr_mirror_dataset.json)
  ARGS+=(--min-quality-score "$MIN_QUALITY_SCORE")
  [[ "$OFFSET" -gt 0 ]] && ARGS+=(--offset "$OFFSET")
  [[ "$LIMIT" -gt 0 ]] && ARGS+=(--limit "$LIMIT")
  python3 scripts/pi_test_poc.py prepare-candidates-batch "${ARGS[@]}"
}

run_author() {
  echo "=== Phase: Pi authoring (parallel, P2P-required) ==="
  ARGS=(--concurrency "$CONCURRENCY")
  AL="${AUTHOR_LIMIT:-$LIMIT}"
  [[ "$AL" -gt 0 ]] && ARGS+=(--limit "$AL")
  [[ "$OFFSET" -gt 0 ]] && ARGS+=(--offset "$OFFSET")
  [[ "$AUTHOR_RERUN" == "true" ]] && ARGS+=(--rerun)
  ./scripts/pi_author_batch.sh "${ARGS[@]}"
}

run_record() {
  echo "=== Phase: record Pi tests ==="
  python3 scripts/pi_test_poc.py record-pi-batch
}

run_apply_pi() {
  echo "=== Phase: apply Pi tests to scale dataset ==="
  python3 scripts/pi_test_poc.py apply-pi-tests
}

run_validate_pi() {
  echo "=== Phase: validate recorded Pi tests ==="
  python3 scripts/pi_test_poc.py validate-pi-recorded --timeout 120
}

run_export() {
  echo "=== Phase: export merged dataset (vpro + validated Pi) ==="
  PI_VAL="logs/bug_gen/xynehq__xyne.e1c2e69e/pr_mirror/scale_150/pi_validated.json"
  if [[ -f "$PI_VAL" ]]; then
    python3 scripts/xyne_pr_mirror_scale.py export \
      --limit 200 \
      --min-f2p 2 \
      --merge-with /Users/aditya.singh.001/Downloads/xyne_dataset_merged_vpro.json \
      --source "$PI_VAL"
  else
    python3 scripts/xyne_pr_mirror_scale.py export \
      --limit 120 \
      --min-f2p 2 \
      --merge-with /Users/aditya.singh.001/Downloads/xyne_dataset_merged_vpro.json
  fi
}

run_batch() {
  run_unique
  run_collect
  run_prepare
  run_author
  run_record
  run_apply_pi
  run_validate_pi
  python3 scripts/pi_test_poc.py scale-status
}

case "$PHASE" in
  status) python3 scripts/pi_test_poc.py scale-status ;;
  unique) run_unique ;;
  collect) run_collect ;;
  prepare) run_prepare ;;
  author) run_author ;;
  record) run_record ;;
  apply-pi) run_apply_pi ;;
  validate-pi) run_validate_pi ;;
  export) run_export ;;
  batch) run_batch ;;
  all)
    run_batch
    run_export
    python3 scripts/pi_test_poc.py scale-status
    ;;
  *)
    echo "Usage: $0 {status|unique|collect|prepare|author|record|apply-pi|validate-pi|export|batch|all} [options]"
    exit 1
    ;;
esac
