#!/usr/bin/env bash
# Run Pi authoring in parallel for batch_manifest.json entries.
#
# Usage:
#   python3 scripts/pi_test_poc.py prepare-candidates-batch --limit 20
#   ./scripts/pi_author_batch.sh --concurrency 2 --limit 5
#   python3 scripts/pi_test_poc.py record-pi-batch

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MANIFEST="${ROOT}/logs/pi_test_poc/batch_manifest.json"
CONCURRENCY=2
LIMIT=0
OFFSET=0
DRY_RUN=false
SKIP_DONE=true

while [[ $# -gt 0 ]]; do
  case "$1" in
    --manifest) MANIFEST="$2"; shift 2 ;;
    --concurrency) CONCURRENCY="$2"; shift 2 ;;
    --limit) LIMIT="$2"; shift 2 ;;
    --offset) OFFSET="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    --rerun) SKIP_DONE=false; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if [[ ! -f "$MANIFEST" ]]; then
  echo "Missing manifest: $MANIFEST" >&2
  echo "Run: python3 scripts/pi_test_poc.py prepare-candidates-batch" >&2
  exit 1
fi

JOBS=()
while IFS= read -r line; do
  [[ -n "$line" ]] && JOBS+=("$line")
done < <(python3 - "$MANIFEST" "$LIMIT" "$OFFSET" "$SKIP_DONE" "$ROOT" <<'PY'
import importlib.util, json, sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text())
limit = int(sys.argv[2])
offset = int(sys.argv[3])
skip_done = sys.argv[4].lower() == "true"
root = Path(sys.argv[5])
spec = importlib.util.spec_from_file_location("pi_test_poc", root / "scripts/pi_test_poc.py")
ptp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ptp)

entries = manifest.get("ready", [])
if offset > 0:
    entries = entries[offset:]
if limit > 0:
    entries = entries[:limit]

for e in entries:
    run_dir = Path(e["run_dir"])
    if skip_done and ptp._pi_export_ready(e["instance_id"]):
        continue
    rejected = ptp._load_pi_rejected()
    if e["instance_id"] in rejected:
        continue
    print(f"{e['candidate']}|{e['run_dir']}|{e['instance_id']}")
PY
)

if [[ ${#JOBS[@]} -eq 0 ]]; then
  echo "No Pi jobs to run (all done or manifest empty)."
  exit 0
fi

echo "Starting ${#JOBS[@]} Pi jobs (concurrency=$CONCURRENCY)"
BATCH_LOG="${ROOT}/logs/pi_test_poc/batch_run.log"
: > "$BATCH_LOG"

run_one() {
  local candidate="$1"
  local output="$2"
  local iid="$3"
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] START $iid" | tee -a "$BATCH_LOG"
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  would run: pi_author_single.sh --candidate $candidate --output $output"
    return 0
  fi
  mkdir -p "$output"
  if "${ROOT}/scripts/pi_author_single.sh" \
    --candidate "$candidate" \
    --output "$output" \
  >> "$BATCH_LOG" 2>&1; then
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] DONE  $iid" | tee -a "$BATCH_LOG"
  else
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] FAIL  $iid" | tee -a "$BATCH_LOG"
    return 1
  fi
}

ACTIVE=0
FAILURES=0
PIDS=()

wait_for_slot() {
  while (( ACTIVE >= CONCURRENCY )); do
    local i pid still_running=()
    for i in "${!PIDS[@]}"; do
      pid="${PIDS[$i]}"
      if kill -0 "$pid" 2>/dev/null; then
        still_running+=("$pid")
      else
        if ! wait "$pid"; then
          ((FAILURES++)) || true
        fi
        ((ACTIVE--)) || true
      fi
    done
    if (( ${#still_running[@]} > 0 )); then
      PIDS=("${still_running[@]}")
    else
      PIDS=()
    fi
    sleep 1
  done
}

for job in "${JOBS[@]}"; do
  IFS='|' read -r candidate output iid <<< "$job"
  wait_for_slot
  run_one "$candidate" "$output" "$iid" &
  PIDS+=("$!")
  ((ACTIVE++)) || true
done

for pid in "${PIDS[@]}"; do
  if ! wait "$pid"; then
    ((FAILURES++)) || true
  fi
done

echo "Batch complete. failures=$FAILURES log=$BATCH_LOG"
echo "Next: python3 scripts/pi_test_poc.py record-pi-batch"
exit "$FAILURES"
