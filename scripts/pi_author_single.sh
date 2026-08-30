#!/usr/bin/env bash
# Run Self-Bench Pi authoring for ONE candidate (no Temporal, no discovery wave).
#
# Features:
#   - Host-mounted /tmp/task-* worktrees survive container exit
#   - Periodic checkpoint snapshots of tests + patches
#   - Submit-only Pi retry if primary run fails after preflight
#
# Usage:
#   ./scripts/pi_author_single.sh \
#     --candidate logs/pi_test_poc/pr_1225/candidate.json \
#     --output   logs/pi_test_poc/pr_1225/pi_run_retry
#
# Options:
#   --checkpoint-interval SEC   Snapshot interval (default: 180)
#   --submit-only               Skip primary Pi; only run submit-only recovery
#   --no-submit-retry           Disable submit-only retry on failure

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SELFBENCH_ROOT="${SELFBENCH_ROOT:-/Users/aditya.singh.001/Desktop/self-bench}"
XYNE_REPO="${XYNE_REPO:-/Users/aditya.singh.001/Desktop/xyne}"
CANDIDATE_JSON=""
OUTPUT_DIR=""
MODEL=""
SOURCE_COMMIT=""
CHECKPOINT_INTERVAL="${CHECKPOINT_INTERVAL:-180}"
SUBMIT_ONLY=false
NO_SUBMIT_RETRY=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --candidate) CANDIDATE_JSON="$2"; shift 2 ;;
    --output) OUTPUT_DIR="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --source-commit) SOURCE_COMMIT="$2"; shift 2 ;;
    --checkpoint-interval) CHECKPOINT_INTERVAL="$2"; shift 2 ;;
    --submit-only) SUBMIT_ONLY=true; shift ;;
    --no-submit-retry) NO_SUBMIT_RETRY=true; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$CANDIDATE_JSON" || -z "$OUTPUT_DIR" ]]; then
  echo "Usage: $0 --candidate <candidate.json> --output <dir> [--model open-fast]" >&2
  exit 1
fi

[[ "$CANDIDATE_JSON" != /* ]] && CANDIDATE_JSON="$ROOT/$CANDIDATE_JSON"
[[ "$OUTPUT_DIR" != /* ]] && OUTPUT_DIR="$ROOT/$OUTPUT_DIR"
CANDIDATE_JSON="$(cd "$(dirname "$CANDIDATE_JSON")" && pwd)/$(basename "$CANDIDATE_JSON")"
OUTPUT_DIR="$(mkdir -p "$OUTPUT_DIR" && cd "$OUTPUT_DIR" && pwd)"

if [[ -f "${ROOT}/.env" ]]; then
  set -a; source "${ROOT}/.env"; set +a
fi
if [[ -f "${SELFBENCH_ROOT}/.env" ]]; then
  set -a; source "${SELFBENCH_ROOT}/.env"; set +a
fi

export OPENAI_API_KEY="${OPENAI_API_KEY:-${LITE_LLM_API_KEY:-}}"
export OPENAI_BASE_URL="${OPENAI_BASE_URL:-${LITE_LLM_URL:-}}"
MODEL="${MODEL:-${LITE_LLM_MODEL:-open-fast}}"
export AUTHOR_MODEL="$MODEL"

if [[ -z "${OPENAI_API_KEY:-}" ]]; then
  echo "Set OPENAI_API_KEY or LITE_LLM_API_KEY" >&2
  exit 1
fi

if [[ -z "${GH_TOKEN:-}" ]]; then
  GH_TOKEN="$(gh auth token 2>/dev/null || true)"
  export GH_TOKEN
fi

SOURCE_COMMIT="${SOURCE_COMMIT:-$(cd "$XYNE_REPO" && git rev-parse HEAD)}"
SOURCE_REPO_URL="${SOURCE_REPO_URL:-https://github.com/xynehq/xyne.git}"
export SOURCE_COMMIT SOURCE_REPO_URL

WORK="$OUTPUT_DIR/work"
CHECKPOINT="$OUTPUT_DIR/checkpoint"
RUN_LOG="$OUTPUT_DIR/pi_run.log"
METRICS="$OUTPUT_DIR/run_metrics.json"

mkdir -p "$WORK" "$OUTPUT_DIR/tasks" "$OUTPUT_DIR/artifacts"
mkdir -p "$CHECKPOINT"/{task-base,task-completed,gold-tree,patches,snapshots}
cp "$CANDIDATE_JSON" "$CHECKPOINT/candidate.json"

python3 - "$CANDIDATE_JSON" "$WORK/prompt.txt" "$WORK/prompt-submit-only.txt" "$WORK/provenance.json" <<'PY'
import json, sys
from pathlib import Path

candidate = json.loads(Path(sys.argv[1]).read_text())
difficulty = candidate.get("difficulty", "medium")
p2p_req = (
    "at least 2 fail-to-pass behavioral test cases AND at least 2 pass-to-pass regression "
    "test cases in a SEPARATE held-out test file (disjoint from every fail-to-pass file)"
)
tier = {
    "easy": f"at least 20 changed implementation lines across at least 1 implementation file, and {p2p_req}",
    "medium": f"at least 50 changed implementation lines across at least 2 implementation files, and {p2p_req}",
    "hard": f"at least 100 changed implementation lines across at least 3 implementation files, and {p2p_req}",
}[difficulty]

context_probe = """Repository context probe (required before writing tests — treat this like an AST walk, not a skim):
1. Diff base→completed. List every changed .ts implementation file under server/ (ignore tests/docs).
2. For each changed file, identify exported functions/classes/types that the change touches. Read their signatures, return types, and nearby helpers.
3. Trace call sites / importers of those exports (grep/read) so you know the public seam an agent would exercise.
4. Identify at least one adjacent sibling export in the same module or closely related module whose behavior is UNCHANGED by the fix — that sibling is the passToPass target.
5. Prefer exercising public APIs (exported functions, Hono routes, DB helpers with injectable trx/mocks) over private internals. Mock only I/O (fetch, db, env); assert observable outcomes (return values, status codes, updated state).
Reject the candidate if you cannot find a stable public seam for failToPass OR a stable adjacent sibling for passToPass."""

p2p_split = """Test authoring requirements (reject if any unmet):
- TWO held-out test files minimum:
  * failToPass file: ≥2 behavioral cases that FAIL on base+tests and PASS on completed+tests. Cover the changed behavior PLUS at least one edge/error path (empty input, missing config, invalid id, permission denied, timeout/retry branch, etc.) that the fix also affects.
  * passToPass file: ≥2 regression cases on adjacent STABLE public behavior in the same domain, in a SEPARATE file. These MUST pass on base+tests AND completed+tests. Never put them in the failToPass file.
- Tests must be behavioral (call the real export/API with mocks), not string/source-marker checks.
- Preflight (mandatory, local):
  * base + held-out patch → every failToPass case fails; every passToPass case passes
  * completed + held-out patch → all failToPass and passToPass cases pass
- If a declared failToPass case passes on base, it is NOT failToPass — rewrite or drop it. If a declared passToPass case fails on base, it is NOT passToPass — move/rewrite it.
- List repository-relative paths in definition.json failToPass, passToPass, and testPaths (e.g. server/tests/featureBehavior.test.ts)."""

candidate_block = json.dumps({
    "sourcePr": candidate["sourcePr"],
    "sourceUrl": candidate["sourceUrl"],
    "baseCommit": candidate["baseCommit"],
    "completedCommit": candidate["completedCommit"],
    "request": candidate["request"],
}, indent=2)

full_prompt = f"""Author exactly one {difficulty} SelfBench task for this assigned candidate:

{candidate_block}

Use only this candidate. Do not discover alternatives and do not run Harbor. Read /work/provenance.json only to verify the supplied authentic request. Inspect the base and completed commits. Split the completed change into a non-test gold patch and a held-out test patch. The task must meet {difficulty} mode: {tier}.

Use these persistent work directories (they survive restarts):
- /tmp/task-base        — clean base commit worktree + test patch only (preflight state A)
- /tmp/task-completed   — completed commit worktree + held-out tests
- /tmp/gold-tree        — base commit + gold implementation files
- /tmp/patches/         — store test-patch.diff and gold-patch.diff here

{context_probe}

Held-out tests must verify public behavior through an existing API, command, persistence boundary, or extension seam. Do not import gold-specific private helpers/modules or assert exact internal SQL, query counts, schema/index names, object identity, telemetry layout, error wording, endpoint/response shapes, or UI copy/order unless the authentic request explicitly makes that artifact public. Assert requested semantic values rather than larger retained/raw payloads that happen to contain them, and preserve valid adjacent input content unless the request says to discard it. Cover every material behavior in the prompt, including central authorization, error, and UI states. A different correct implementation with different helpers, file boundaries, API presentation, and UI composition must be able to pass; reject the candidate when no stable public seam exists.

{p2p_split}

Call submit_task exactly once. Its definition must use schemaVersion 1 and difficulty "{difficulty}". testCommand must contain the literal {{tests}} exactly once as an unquoted shell argument list, and every selected test path must be supplied only through that placeholder—never quote the whole placeholder, assign it to one scalar, or hard-code a fail-to-pass or pass-to-pass path elsewhere in the command. Use one repository-native test mode and bundler per command rather than chaining equivalent suites or bypassing repository wrappers with a generic runner. The prompt must not mention the PR, commits, patches, test names, or implementation. Use repository-native frozen setup commands with the package manager version declared by the repository and only required toolchains. setupCommand must fully prepare the pinned checkout to run testCommand, including any repository build, test-fixture generation, native compiler, or browser/runtime installation required after dependency installation; inspect the repository's CI and test scripts rather than assuming install-only setup is sufficient.

Before submission, run the full preflight above. Reject if failToPass has fewer than 2 cases, passToPass has fewer than 2 cases, files overlap, any failToPass passes on base, or any passToPass fails on base. If setup or focused tests cannot be run within the authoring sandbox, reject the candidate instead of guessing a testCommand. Default resources are 4 CPU, 8192 MB memory, 20480 MB storage; default timeouts are 900 setup, 2400 agent, 900 tests. Do not return prose after the tool call.
"""
Path(sys.argv[2]).write_text(full_prompt)

submit_only = f"""SUBMIT-ONLY RECOVERY MODE — do not re-explore the repository.

Preflight has already passed. Held-out tests and gold patch work are on disk. Your only job is to call submit_task exactly once.

Candidate metadata:
{candidate_block}

On-disk artifacts (read these; do not rewrite tests unless a patch file is missing):
- Held-out test files: /tmp/task-completed/server/tests/*.test.ts
- Test patch (generate with git diff if missing): save to /tmp/patches/test-patch.diff
- Gold patch: /tmp/gold-patch.diff OR `cd /tmp/gold-tree && git diff`
- Preflight notes: /work/checkpoint/preflight_status.json (if present)

Requirements:
1. Read existing test files and any patch files under /tmp/patches/ and /tmp/gold-tree.
2. Build testPatch from the held-out tests (git diff from base tree if needed).
3. Build goldPatch from /tmp/gold-tree git diff (implementation only, disjoint from test paths).
4. Derive failToPass and passToPass from the last successful preflight runs documented in /work/checkpoint/preflight_status.json, or re-run ONLY the held-out test files (not the full suite) to confirm selectors. failToPass MUST have ≥2 cases that fail on base; passToPass MUST list a separate file with ≥2 regression cases that pass on both base and completed.
5. Write a history-free prompt in the engineer's voice (no PR/commits/patch/test-name leakage).
6. Call submit_task exactly once with schemaVersion 1 and difficulty "{difficulty}".

{p2p_split}

testCommand must be `ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= SERVICE_ACCOUNT_ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= bun test --force {{tests}}` with workdir `server` unless the repo requires otherwise. Paths in failToPass/passToPass/testPaths must be repository-relative (e.g. server/tests/foo.test.ts).

Do not run discovery, do not reinstall dependencies, do not run the full test suite. Do not return prose after submit_task.
"""
Path(sys.argv[3]).write_text(submit_only)

provenance = {
    "sourceType": "github-pull-request",
    "sessionId": f"github:xynehq/xyne#{candidate['sourcePr']}",
    "messageIndex": 0,
    "content": candidate["request"],
    "sourcePr": candidate["sourcePr"],
    "sourceUrl": candidate["sourceUrl"],
}
Path(sys.argv[4]).write_text(json.dumps(provenance, indent=2))
PY

cp "${SELFBENCH_ROOT}/src/extensions/authoring.ts" "$WORK/authoring.ts"
mkdir -p "$WORK/selfbench-skill"
cp "${SELFBENCH_ROOT}/src/skills/selfbench/SKILL.md" "$WORK/selfbench-skill/SKILL.md"
cp "${SELFBENCH_ROOT}/dist/sandbox-author.bundle.js" "$WORK/sandbox-author.js"

run_docker_authoring() {
  local mode="$1"  # full | submit-only
  local prompt_file="$2"
  local log_name="$3"

  docker run --rm \
    -e OPENAI_API_KEY \
    -e OPENAI_BASE_URL \
    -e AUTHOR_MODEL \
    -e GH_TOKEN \
    -e SOURCE_REPO_URL \
    -e SOURCE_COMMIT \
    -e CHECKPOINT_INTERVAL="$CHECKPOINT_INTERVAL" \
    -e PI_MODE="$mode" \
    -e PI_LOG_NAME="$log_name" \
    -e SELFBENCH_TASK_OUTPUT=/work/tasks \
    -v "$WORK/authoring.ts:/work/authoring.ts:ro" \
    -v "$WORK/selfbench-skill:/work/selfbench-skill:ro" \
    -v "$WORK/sandbox-author.js:/work/sandbox-author.js:ro" \
    -v "$prompt_file:/work/prompt.txt:ro" \
    -v "$WORK/provenance.json:/work/provenance.json:ro" \
    -v "$OUTPUT_DIR/tasks:/work/tasks" \
    -v "$OUTPUT_DIR/artifacts:/work/artifacts" \
    -v "$CHECKPOINT:/work/checkpoint" \
    -v "$CHECKPOINT/task-base:/tmp/task-base" \
    -v "$CHECKPOINT/task-completed:/tmp/task-completed" \
    -v "$CHECKPOINT/gold-tree:/tmp/gold-tree" \
    -v "$CHECKPOINT/patches:/tmp/patches" \
    selfbench-sandbox:local \
    bash -lc "$(docker_inner_script)"
}

docker_inner_script() {
  cat <<'INNER'
set -uo pipefail

mkdir -p "$HOME/.pi/agent" /work/tasks /work/artifacts /tmp/patches
checkpoint_take() {
  local ts
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  local snap="/work/checkpoint/snapshots/${ts}"
  mkdir -p "$snap"
  if [ -d /tmp/task-completed/server/tests ]; then
    mkdir -p "$snap/tests"
    cp -a /tmp/task-completed/server/tests/*.test.ts "$snap/tests/" 2>/dev/null || true
  fi
  for f in /tmp/patches/* /tmp/test-patch.diff /tmp/gold-patch.diff; do
    [ -f "$f" ] && cp "$f" "$snap/" 2>/dev/null || true
  done
  for f in /work/tasks/*/test.patch /work/tasks/*/definition.json /work/tasks/*/gold.patch; do
    [ -f "$f" ] && cp "$f" "$snap/" 2>/dev/null || true
  done
  echo "$ts" >> /work/checkpoint/snapshots.log
}

checkpoint_loop() {
  while true; do
    sleep "${CHECKPOINT_INTERVAL:-180}"
    checkpoint_take
  done
}

if [ -n "${OPENAI_API_KEY:-}" ]; then
  node -e 'const fs=require("fs");const key=process.env.OPENAI_API_KEY;const base=process.env.OPENAI_BASE_URL;const model=process.env.AUTHOR_MODEL;const auth={openai:{type:"api_key",key}};fs.writeFileSync(process.env.HOME+"/.pi/agent/auth.json",JSON.stringify(auth));if(base){const providers={openai:{baseUrl:base,api:"openai-completions",compat:{supportsDeveloperRole:false,supportsReasoningEffort:false},models:[{id:model}]}};fs.writeFileSync(process.env.HOME+"/.pi/agent/models.json",JSON.stringify({providers}))}'
fi
printf '%s\n' '{"transport":"auto"}' > "$HOME/.pi/agent/settings.json"
model_provider() { printf openai; }
pi_api_key_flag() { printf -- '--api-key %s' "$OPENAI_API_KEY"; }

if [ -n "${GH_TOKEN:-}" ]; then
  git config --global credential.helper store
  printf 'https://x-access-token:%s@github.com\n' "$GH_TOKEN" > "$HOME/.git-credentials"
  chmod 600 "$HOME/.git-credentials"
fi

checkpoint_loop &
CHECKPOINT_PID=$!
trap 'kill "$CHECKPOINT_PID" 2>/dev/null || true; checkpoint_take' EXIT

if [ ! -d /work/repo/.git ]; then
  git clone --quiet "$SOURCE_REPO_URL" /work/repo
  cd /work/repo
  git checkout --quiet "$SOURCE_COMMIT"
else
  cd /work/repo
  git checkout --quiet "$SOURCE_COMMIT" 2>/dev/null || true
fi

run_pi() {
  local log_path="/work/artifacts/${PI_LOG_NAME:-pi_output.jsonl}"
  local start end
  start=$(date +%s)
  pi --print --mode json --no-session --no-approve --no-prompt-templates --no-context-files --no-extensions \
    $(pi_api_key_flag) --skill /work/selfbench-skill --extension /work/authoring.ts \
    --provider "$(model_provider)" --model "$AUTHOR_MODEL" --thinking high \
    --tools read,bash,grep,find,ls,submit_task "$(cat /work/prompt.txt)" \
    | tee -a "$log_path"
  local rc=${PIPESTATUS[0]}
  end=$(date +%s)
  echo "$((end-start))" >> /work/artifacts/pi_elapsed_seconds.txt
  checkpoint_take
  return "$rc"
}

PI_EXIT=0
run_pi || PI_EXIT=$?

# Record preflight marker if Pi logged it
if grep -q "Preflight is fully verified" "/work/artifacts/${PI_LOG_NAME:-pi_output.jsonl}" 2>/dev/null; then
  date -u +%Y-%m-%dT%H:%M:%SZ > /work/checkpoint/preflight_passed_at.txt
fi

has_task() {
  compgen -G "/work/tasks/*/test.patch" > /dev/null
}

if ! has_task; then
  echo "No submit_task output after Pi run (exit=$PI_EXIT)" >> /work/artifacts/recovery.log
fi

if has_task; then
  node /work/sandbox-author.js /work/tasks /work/repo /work/harbor-task || true
  cp /work/tasks/*/definition.json /work/artifacts/definition.json 2>/dev/null || true
  cp /work/tasks/*/test.patch /work/artifacts/test.patch 2>/dev/null || true
  cp /work/tasks/*/gold.patch /work/artifacts/gold.patch 2>/dev/null || true
  python3 - <<'PY' || true
from pathlib import Path
import re

def normalize(patch: str) -> str:
    lines = patch.splitlines()
    out = []
    for line in lines:
        if line.startswith("diff --git") and out and out[-1].startswith("+") and not out[-1].startswith("+++ "):
            out.append("")
        out.append(line)
    text = "\n".join(out)
    if patch.endswith("\n"):
        text += "\n"
    return text

for path in list(Path("/work/tasks").glob("*/test.patch")) + [Path("/work/artifacts/test.patch")]:
    if path.is_file():
        path.write_text(normalize(path.read_text()))
PY
  tar -czf /work/artifacts/harbor-task.tar.gz -C /work harbor-task 2>/dev/null || true
fi

exit "$PI_EXIT"
INNER
}

preflight_ready() {
  [[ -f "$CHECKPOINT/preflight_passed_at.txt" ]] && return 0
  [[ -d "$CHECKPOINT/task-completed/server/tests" ]] && compgen -G "$CHECKPOINT/task-completed/server/tests/*.test.ts" > /dev/null && return 0
  if [[ -f "$OUTPUT_DIR/artifacts/pi_output.jsonl" ]]; then
    grep -q "Preflight is fully verified" "$OUTPUT_DIR/artifacts/pi_output.jsonl" 2>/dev/null && return 0
  fi
  return 1
}

is_valid_pi_output() {
  python3 - "$OUTPUT_DIR" "$ROOT" <<'PY'
import importlib.util, json, sys
from pathlib import Path

out = Path(sys.argv[1])
root = Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("pi_test_poc", root / "scripts/pi_test_poc.py")
ptp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ptp)

def rejected(defn, text):
    if "REJECTED" in text and "Candidate rejected" in text:
        return True
    if defn:
        for key in ("failToPass", "passToPass", "testPaths"):
            if any("REJECTED" in str(item) for item in defn.get(key, [])):
                return True
        if str(defn.get("prompt", "")).strip().upper().startswith("CANDIDATE REJECTED"):
            return True
    return False

candidates = [out / "artifacts"] + sorted((out / "tasks").glob("*/"))
for td in candidates:
    tp = td / "test.patch"
    if not tp.exists():
        continue
    text = tp.read_text(errors="replace")
    defn = None
    if (td / "definition.json").exists():
        defn = json.loads((td / "definition.json").read_text())
    if rejected(defn, text):
        continue
    if not (".test." in text or "/tests/" in text or "server/tests" in text):
        continue
    ok, _reason = ptp.definition_meets_p2p_requirement(defn, text)
    if ok:
        sys.exit(0)
sys.exit(1)
PY
}

has_submitted_task() {
  is_valid_pi_output
}

echo "Starting Pi authoring at $(date -u +%Y-%m-%dT%H:%M:%SZ)" | tee "$RUN_LOG"
echo "  candidate:  $CANDIDATE_JSON" | tee -a "$RUN_LOG"
echo "  model:      $MODEL" | tee -a "$RUN_LOG"
echo "  source:     $SOURCE_COMMIT" | tee -a "$RUN_LOG"
echo "  checkpoint: $CHECKPOINT (interval=${CHECKPOINT_INTERVAL}s)" | tee -a "$RUN_LOG"

START_TS=$(date +%s)
PRIMARY_EXIT=0

if [[ "$SUBMIT_ONLY" == "false" ]]; then
  echo "=== Phase 1: Full Pi authoring ===" | tee -a "$RUN_LOG"
  run_docker_authoring full "$WORK/prompt.txt" "pi_output.jsonl" 2>&1 | tee -a "$RUN_LOG" || PRIMARY_EXIT=$?
else
  echo "=== Skipping Phase 1 (--submit-only) ===" | tee -a "$RUN_LOG"
  PRIMARY_EXIT=1
fi

RECOVERY_EXIT=0
if [[ "$NO_SUBMIT_RETRY" == "false" ]] && ! has_submitted_task; then
  if preflight_ready; then
    echo "=== Phase 2: Submit-only Pi recovery ===" | tee -a "$RUN_LOG"
    python3 - "$CHECKPOINT/preflight_status.json" "$CHECKPOINT" <<'PY' || true
import json, sys
from pathlib import Path
from datetime import datetime, timezone

ckpt = Path(sys.argv[2])
tests = sorted((ckpt / "task-completed/server/tests").glob("*.test.ts")) if (ckpt / "task-completed/server/tests").is_dir() else []
status = {
    "recorded_at": datetime.now(timezone.utc).isoformat(),
    "preflight_passed_at": (ckpt / "preflight_passed_at.txt").read_text().strip() if (ckpt / "preflight_passed_at.txt").exists() else None,
    "test_files": [str(t.relative_to(ckpt / "task-completed")) for t in tests],
    "has_gold_tree": (ckpt / "gold-tree").is_dir() and any((ckpt / "gold-tree").rglob("*")),
    "patch_files": [p.name for p in (ckpt / "patches").glob("*") if p.is_file()],
}
Path(sys.argv[1]).write_text(json.dumps(status, indent=2) + "\n")
print(json.dumps(status, indent=2))
PY
    run_docker_authoring submit-only "$WORK/prompt-submit-only.txt" "pi_output_submit_only.jsonl" 2>&1 | tee -a "$RUN_LOG" || RECOVERY_EXIT=$?
  else
    echo "=== Phase 2 skipped: no preflight checkpoint found ===" | tee -a "$RUN_LOG"
  fi
fi

END_TS=$(date +%s)
ELAPSED=$((END_TS - START_TS))

python3 - "$OUTPUT_DIR" "$ELAPSED" "$MODEL" "$PRIMARY_EXIT" "$RECOVERY_EXIT" "$ROOT" <<'PY'
import importlib.util, json, re, sys
from pathlib import Path
from datetime import datetime, timezone

out = Path(sys.argv[1])
elapsed = int(sys.argv[2])
model = sys.argv[3]
primary_exit = int(sys.argv[4])
recovery_exit = int(sys.argv[5])
root = Path(sys.argv[6])
spec = importlib.util.spec_from_file_location("pi_test_poc", root / "scripts/pi_test_poc.py")
ptp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ptp)

def analyze_log(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(errors="replace")
    return {
        "lines": len(text.splitlines()),
        "submit_task_starts": len(re.findall(r'"tool_execution_start".*?"toolName"\s*:\s*"submit_task"', text)),
        "preflight_verified": "Preflight is fully verified" in text,
        "connection_errors": text.count("Connection error"),
    }

pi_log = out / "artifacts" / "pi_output.jsonl"
submit_log = out / "artifacts" / "pi_output_submit_only.jsonl"
def valid_output(td: Path) -> bool:
    tp = td / "test.patch"
    if not tp.exists():
        return False
    text = tp.read_text(errors="replace")
    defn = None
    if (td / "definition.json").exists():
        defn = json.loads((td / "definition.json").read_text())
    if "REJECTED" in text and "Candidate rejected" in text:
        return False
    if defn:
        for key in ("failToPass", "passToPass", "testPaths"):
            if any("REJECTED" in str(item) for item in defn.get(key, [])):
                return False
        if str(defn.get("prompt", "")).strip().upper().startswith("CANDIDATE REJECTED"):
            return False
    if not (".test." in text or "/tests/" in text or "server/tests" in text):
        return False
    ok, _reason = ptp.definition_meets_p2p_requirement(defn, text)
    return ok

task_dirs = [p.parent for p in (out / "tasks").glob("*/test.patch")] if (out / "tasks").exists() else []
valid_task_dirs = [p for p in task_dirs if valid_output(p)]
artifact_valid = valid_output(out / "artifacts")
rejected = bool(task_dirs or (out / "artifacts" / "test.patch").exists()) and not valid_task_dirs and not artifact_valid
success = artifact_valid or bool(valid_task_dirs)
ckpt = out / "checkpoint"
test_files = list((ckpt / "task-completed/server/tests").glob("*.test.ts")) if (ckpt / "task-completed/server/tests").is_dir() else []
snapshots = sorted((ckpt / "snapshots").glob("*")) if (ckpt / "snapshots").is_dir() else []

metrics = {
    "finished_at": datetime.now(timezone.utc).isoformat(),
    "elapsed_seconds": elapsed,
    "model": model,
    "primary_exit_code": primary_exit,
    "recovery_exit_code": recovery_exit,
    "primary_log": analyze_log(pi_log),
    "recovery_log": analyze_log(submit_log),
    "task_output_dirs": [p.name for p in valid_task_dirs],
    "checkpoint_test_files": [t.name for t in test_files],
    "checkpoint_snapshots": len(snapshots),
    "has_test_patch": success,
    "has_definition": (out / "artifacts" / "definition.json").exists() or any((p / "definition.json").exists() for p in valid_task_dirs),
    "p2p_requirement_met": success,
    "rejected": rejected,
    "success": success,
}
(out / "run_metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
print(json.dumps(metrics, indent=2))
PY

FINAL_EXIT=0
if ! python3 -c "import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get('success') else 1)" "$METRICS" 2>/dev/null; then
  FINAL_EXIT=1
fi

echo "" | tee -a "$RUN_LOG"
echo "Done in ${ELAPSED}s (primary_exit=$PRIMARY_EXIT recovery_exit=$RECOVERY_EXIT)" | tee -a "$RUN_LOG"
echo "  metrics:    $METRICS" | tee -a "$RUN_LOG"
echo "  checkpoint: $CHECKPOINT" | tee -a "$RUN_LOG"
echo "  snapshots:  $CHECKPOINT/snapshots/" | tee -a "$RUN_LOG"

if has_submitted_task; then
  echo "" | tee -a "$RUN_LOG"
  echo "Next:" | tee -a "$RUN_LOG"
  echo "  python3 scripts/pi_test_poc.py record-pi --instance-id xynehq__xyne.e1c2e69e.pr_1225 --run-dir $OUTPUT_DIR" | tee -a "$RUN_LOG"
  echo "  python3 scripts/pi_test_poc.py compare --instance-id xynehq__xyne.e1c2e69e.pr_1225" | tee -a "$RUN_LOG"
fi

exit "$FINAL_EXIT"
