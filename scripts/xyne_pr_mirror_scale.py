#!/usr/bin/env python3
"""
Scale xyne PR-mirror dataset to 150+ instances with behavioral tests.

Pipeline:
  1. collect        — fetch merged PRs, invert fix→bug, filter applicable patches
  2. generate-tests — LLM behavioral bun:test generation
  3. validate       — empirical F2P/P2P validation (local bun test)
  4. export         — merge validated instances into dataset
  5. all            — run full pipeline

Usage:
  python scripts/xyne_pr_mirror_scale.py collect --limit 80
  python scripts/xyne_pr_mirror_scale.py generate-tests --model private-large
  python scripts/xyne_pr_mirror_scale.py validate
  python scripts/xyne_pr_mirror_scale.py export --min-f2p 3
  python scripts/xyne_pr_mirror_scale.py all --limit 80 --target 50
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=True)
except ImportError:
    pass

from swesmith.bug_gen.patch_inverter import invert_unified_diff, validate_patch_applies
from swesmith.bug_gen.xyne.test_patch_generator import XyneTestPatchGenerator
from swesmith.bug_gen.xyne.static_test_generator import generate_runtime_tests

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

REPO_PROFILE = "xynehq__xyne.e1c2e69e"
GITHUB_OWNER = "xynehq"
GITHUB_REPO = "xyne"
REPO_PATH = Path(os.getenv("XYNE_REPO_PATH", "/Users/aditya.singh.001/Desktop/xyne"))
WORKDIR = ROOT / "logs/bug_gen" / REPO_PROFILE / "pr_mirror" / "scale_150"
CANDIDATES_JSON = WORKDIR / "pr_candidates.json"
DATASET_JSON = WORKDIR / "pr_mirror_dataset.json"
VALIDATED_JSON = WORKDIR / "pr_mirror_validated.json"
VALIDATED_41_JSON = WORKDIR / "pr_mirror_41_validated.json"
EXPORT_JSON = WORKDIR / "pr_mirror_export.json"

EXISTING_PRS = {1099, 1156, 1218, 1225, 1262, 1279}
VPRO_DATASET = Path(
    os.getenv(
        "XYNE_VPRO_DATASET",
        "/Users/aditya.singh.001/Downloads/xyne_dataset_merged_vpro.json",
    )
)
SKIP_TITLE_RE = re.compile(
    r"^(chore|release|bump|ci|docs|renovate|dependabot)\b", re.I
)

MAX_FILES = int(os.getenv("XYNE_MAX_FILES", "40"))
MAX_LINES_CHANGED = int(os.getenv("XYNE_MAX_LINES", "800"))
MAX_FILE_LINES = int(os.getenv("XYNE_MAX_FILE_LINES", "0"))  # 0 = no limit


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------


def _gh_headers() -> dict[str, str]:
    headers = {"User-Agent": "xyne-pr-mirror-scale", "Accept": "application/vnd.github+json"}
    token = os.getenv("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_json(url: str) -> object:
    req = urllib.request.Request(url, headers=_gh_headers())
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.load(resp)


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers=_gh_headers())
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_pr_diff(pull_number: int, merge_sha: str) -> str | None:
    """Fetch PR diff: prefer local git, fall back to GitHub."""
    # Try local git first (avoids rate limits)
    result = subprocess.run(
        ["git", "show", merge_sha, "--format=", "--no-color"],
        cwd=REPO_PATH,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout

    # Try merge commit vs parent
    parents = subprocess.run(
        ["git", "rev-parse", f"{merge_sha}^"],
        cwd=REPO_PATH,
        capture_output=True,
        text=True,
    )
    if parents.returncode == 0:
        parent = parents.stdout.strip()
        diff_result = subprocess.run(
            ["git", "diff", parent, merge_sha],
            cwd=REPO_PATH,
            capture_output=True,
            text=True,
        )
        if diff_result.returncode == 0 and diff_result.stdout.strip():
            return diff_result.stdout

    # GitHub fallback with retry
    url = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/pull/{pull_number}.diff"
    for attempt in range(4):
        try:
            return fetch_text(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 3:
                wait = 30 * (attempt + 1)
                print(f"    rate limited, waiting {wait}s...")
                time.sleep(wait)
                continue
            raise
    return None


def _pr_from_instance_id(instance_id: str) -> int | None:
    m = re.search(r"\.pr_(\d+)", instance_id)
    return int(m.group(1)) if m else None


def load_reserved_prs() -> set[int]:
    """PR numbers already used in vpro production or collected scale pool."""
    reserved = set(EXISTING_PRS)
    for path in (VPRO_DATASET, DATASET_JSON, CANDIDATES_JSON):
        if not path.exists():
            continue
        for inst in _load_instances(path):
            pr = inst.get("pull_number") or _pr_from_instance_id(inst.get("instance_id", ""))
            if pr:
                reserved.add(int(pr))
    return reserved


def list_merged_prs(limit: int = 200, reserved: set[int] | None = None) -> list[dict]:
    if reserved is None:
        reserved = load_reserved_prs()
    prs: list[dict] = []
    page = 1
    max_pages = int(os.getenv("XYNE_PR_MAX_PAGES", "50"))
    while len(prs) < limit and page <= max_pages:
        url = (
            f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/pulls"
            f"?state=closed&per_page=100&page={page}&sort=updated&direction=desc"
        )
        batch = fetch_json(url)
        if not isinstance(batch, list) or not batch:
            break
        for pr in batch:
            if pr.get("merged_at") and pr["number"] not in reserved:
                title = pr.get("title", "")
                if SKIP_TITLE_RE.match(title):
                    continue
                prs.append(pr)
                if len(prs) >= limit:
                    break
        page += 1
        time.sleep(0.3)
    return prs


def count_patch_stats(diff: str) -> tuple[int, int, list[str]]:
    files: list[str] = []
    lines_changed = 0
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:].split("\t")[0]
            if path.endswith(".ts") and path.startswith("server/"):
                files.append(path)
        if line.startswith("+") and not line.startswith("+++"):
            lines_changed += 1
        elif line.startswith("-") and not line.startswith("---"):
            lines_changed += 1
    return len(files), lines_changed, files


def patch_collect_quality_ok(title: str, ts_files: list[str], n_lines: int) -> tuple[bool, str]:
    """Skip PRs unlikely to yield strong Pi F2P/P2P tests."""
    impl = [f for f in ts_files if "/tests/" not in f and ".test." not in f]
    if any("server/scripts/" in f for f in impl):
        return False, "script_only"
    if impl and all(
        any(x in f for x in ("config.ts", "prompts.ts", "types.ts", ".d.ts")) for f in impl
    ):
        return False, "config_types_only"
    if re.search(r"\b(refactor|debug\s*log|chore|move\s+constant)\b", title, re.I) and n_lines < 60:
        return False, "refactor_debug_title"
    if n_lines < 12:
        return False, "too_few_lines"
    return True, ""


def archive_commit(commit: str, dest: Path) -> bool:
    result = subprocess.run(
        ["git", "archive", commit, "--", "server/"],
        cwd=REPO_PATH,
        capture_output=True,
    )
    if result.returncode != 0:
        return False
    with tarfile.open(fileobj=BytesIO(result.stdout)) as tar:
        tar.extractall(dest)
    return True


def fetch_file_at_commit(commit: str, file_path: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"{commit}:{file_path}"],
        cwd=REPO_PATH,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0 and result.stdout:
        return result.stdout
    raw_url = (
        f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/{commit}/{file_path}"
    )
    try:
        return fetch_text(raw_url)
    except (urllib.error.URLError, TimeoutError):
        return None


# ---------------------------------------------------------------------------
# Phase 1: Collect
# ---------------------------------------------------------------------------


def cmd_collect(args: argparse.Namespace) -> None:
    WORKDIR.mkdir(parents=True, exist_ok=True)
    reserved = load_reserved_prs()
    print(f"Fetching up to {args.limit} merged PR candidates (excluding {len(reserved)} reserved PRs)...")
    prs = list_merged_prs(limit=max(args.limit * 10, 200), reserved=reserved)

    existing: list[dict] = []
    if DATASET_JSON.exists() and not args.replace:
        existing = _load_instances(DATASET_JSON)
        existing_ids = {i["instance_id"] for i in existing}
    else:
        existing_ids = set()

    candidates: list[dict] = list(existing)
    skipped: dict[str, int] = {}

    for pr in prs:
        if len(candidates) - len(existing) >= args.limit:
            break
        num = pr["number"]
        if num in reserved:
            skipped["reserved_pr"] = skipped.get("reserved_pr", 0) + 1
            continue
        title = pr.get("title", "")
        merge_sha = pr.get("merge_commit_sha", "")
        if not merge_sha:
            skipped["no_merge_sha"] = skipped.get("no_merge_sha", 0) + 1
            continue

        try:
            fix_diff = fetch_pr_diff(num, merge_sha)
        except (urllib.error.URLError, TimeoutError) as exc:
            skipped["fetch_failed"] = skipped.get("fetch_failed", 0) + 1
            print(f"  skip #{num}: fetch failed ({exc})")
            continue
        if not fix_diff:
            skipped["fetch_failed"] = skipped.get("fetch_failed", 0) + 1
            continue

        n_files, n_lines, ts_files = count_patch_stats(fix_diff)
        if not ts_files:
            skipped["no_server_ts"] = skipped.get("no_server_ts", 0) + 1
            continue
        if n_files > MAX_FILES:
            skipped["too_many_files"] = skipped.get("too_many_files", 0) + 1
            continue
        if n_lines > MAX_LINES_CHANGED:
            skipped["too_many_lines"] = skipped.get("too_many_lines", 0) + 1
            continue
        ok_quality, qreason = patch_collect_quality_ok(title, ts_files, n_lines)
        if not ok_quality:
            skipped[qreason] = skipped.get(qreason, 0) + 1
            continue

        bug_patch = invert_unified_diff(fix_diff)
        if not bug_patch.strip():
            skipped["empty_bug_patch"] = skipped.get("empty_bug_patch", 0) + 1
            continue

        with tempfile.TemporaryDirectory() as td:
            if not archive_commit(merge_sha, Path(td)):
                skipped["archive_failed"] = skipped.get("archive_failed", 0) + 1
                continue
            apply_result = validate_patch_applies(Path(td), bug_patch)
            if not apply_result.success:
                skipped["patch_no_apply"] = skipped.get("patch_no_apply", 0) + 1
                continue

        primary = ts_files[0]
        file_content = fetch_file_at_commit(merge_sha, primary)
        if not file_content:
            skipped["file_fetch_failed"] = skipped.get("file_fetch_failed", 0) + 1
            continue
        if MAX_FILE_LINES > 0 and len(file_content.splitlines()) > MAX_FILE_LINES:
            skipped["file_too_large"] = skipped.get("file_too_large", 0) + 1
            continue

        suffix = Path(primary).stem
        inst_id = f"{REPO_PROFILE}.pr_{num}__{suffix}"
        if inst_id in existing_ids:
            skipped["duplicate_instance"] = skipped.get("duplicate_instance", 0) + 1
            continue
        candidates.append(
            {
                "instance_id": inst_id,
                "repo": REPO_PROFILE,
                "base_commit": merge_sha,
                "pull_number": num,
                "patch": bug_patch,
                "test_patch": "",
                "FAIL_TO_PASS": [],
                "PASS_TO_PASS": [],
                "test_cmd": "",
                "problem_statement": title,
                "language": "typescript",
                "bug_family": "pr_mirror",
                "bug_type": "pr_mirror",
                "target_file": primary.removeprefix("server/"),
                "image_name": f"swebench/swesmith.arm64.{REPO_PROFILE.replace('__', '_')}",
                "harness_instance_id": f"pr_{num}__{suffix}",
            }
        )
        reserved.add(num)
        existing_ids.add(inst_id)
        print(f"  ✓ #{num}: {title[:60]} ({n_files} files, {n_lines} lines)")

    new_count = len(candidates) - len(existing)
    with open(CANDIDATES_JSON, "w") as f:
        json.dump(candidates, f, indent=2)

    with open(DATASET_JSON, "w") as f:
        json.dump(candidates, f, indent=2)

    print(f"\nCollected {new_count} new candidates ({len(candidates)} total) -> {DATASET_JSON}")
    print(f"Reserved PRs blocked: {len(reserved)}")
    print(f"Skipped: {skipped}")


# ---------------------------------------------------------------------------
# Pi / self-bench test injection
# ---------------------------------------------------------------------------


_PI_TESTS_CACHE: dict[int, dict] | None = None


def _load_pi_tests_index(pi_path: Path) -> dict[int, dict]:
    """Load test metadata from self-bench SWE JSON (selfbench-to-swe-json.mjs output)."""
    global _PI_TESTS_CACHE
    if _PI_TESTS_CACHE is not None:
        return _PI_TESTS_CACHE

    raw = json.loads(pi_path.read_text())
    instances = raw.get("instances", raw) if isinstance(raw, dict) else raw
    index: dict[int, dict] = {}
    for inst in instances:
        pr = (
            inst.get("pull_number")
            or inst.get("selfbench", {}).get("source_pr")
            or inst.get("source_pr")
        )
        if not pr:
            continue
        index[int(pr)] = {
            "test_patch": inst.get("test_patch", ""),
            "FAIL_TO_PASS": inst.get("FAIL_TO_PASS", []),
            "PASS_TO_PASS": inst.get("PASS_TO_PASS", []),
            "test_cmd": inst.get("test_cmd", ""),
        }
    _PI_TESTS_CACHE = index
    return index


def _load_pi_tests_for_pr(pi_path: str, pull_number: int | None) -> dict | None:
    if not pull_number:
        return None
    index = _load_pi_tests_index(Path(pi_path))
    return index.get(int(pull_number))


# ---------------------------------------------------------------------------
# Phase 2: Generate tests
# ---------------------------------------------------------------------------


def _load_instances(path: Path) -> list[dict]:
    raw = json.loads(path.read_text())
    if isinstance(raw, dict):
        return raw.get("instances", [])
    return raw


def _save_instances(path: Path, instances: list[dict], description: str | None = None) -> None:
    if path.name == VALIDATED_41_JSON.name:
        payload = {
            "version": 1,
            "description": description or "PR-mirror validated instances",
            "instances": instances,
        }
    else:
        payload = instances
    path.write_text(json.dumps(payload, indent=2))


def _should_regenerate_tests(inst: dict, args: argparse.Namespace) -> bool:
    if args.replace_tests or args.redo:
        return True
    tg = inst.get("test_generation", "")
    if tg == "source_marker_pr_mirror":
        return True
    if "readFileSync" in inst.get("test_patch", ""):
        return True
    return not inst.get("test_patch")


def cmd_generate_tests(args: argparse.Namespace) -> None:
    input_path = Path(args.input) if args.input else DATASET_JSON
    output_path = Path(args.output) if args.output else input_path

    if not input_path.exists():
        print(f"No dataset at {input_path}. Run collect first.")
        sys.exit(1)

    has_llm = bool(
        os.getenv("LITE_LLM_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("ANTHROPIC_API_KEY")
    )
    if not has_llm and not args.allow_static_fallback and not args.from_pi:
        print(
            "ERROR: Runtime behavioral tests require an LLM API key.\n"
            "Set LITE_LLM_API_KEY or OPENAI_API_KEY (and LITE_LLM_URL).\n"
            "Or pass --allow-static-fallback for a weaker non-LLM runtime fallback.\n"
            "Or pass --from-pi to inject tests from a self-bench export."
        )
        sys.exit(1)

    instances = _load_instances(input_path)
    gen = XyneTestPatchGenerator(model=args.model)
    ok, fail, skip = 0, 0, 0

    for i, inst in enumerate(instances):
        if not _should_regenerate_tests(inst, args):
            print(f"[{i+1}/{len(instances)}] {inst['instance_id']} (existing)")
            skip += 1
            continue

        print(f"[{i+1}/{len(instances)}] {inst['instance_id']}", end=" ")
        primary = f"server/{inst['target_file']}"
        content = fetch_file_at_commit(inst["base_commit"], primary)
        if not content:
            print("✗ no source")
            fail += 1
            continue

        test_patch, f2p, p2p, test_cmd = None, [], [], None
        label = "behavioral_llm_pr_mirror"

        if args.from_pi:
            pi_tests = _load_pi_tests_for_pr(args.from_pi, inst.get("pull_number"))
            if pi_tests:
                test_patch = pi_tests["test_patch"]
                f2p = pi_tests["FAIL_TO_PASS"]
                p2p = pi_tests["PASS_TO_PASS"]
                test_cmd = pi_tests["test_cmd"]
                label = "behavioral_pi_pr_mirror"

        if not test_patch and has_llm:
            test_patch, f2p, p2p, test_cmd = gen.generate(
                inst["patch"],
                content,
                inst["pull_number"],
                inst.get("problem_statement", ""),
            )

        if (not test_patch or len(f2p) < 2) and args.allow_static_fallback:
            test_patch, f2p, p2p, test_cmd = generate_runtime_tests(
                inst["patch"],
                content,
                inst["pull_number"],
                inst.get("problem_statement", ""),
            )
            label = "behavioral_runtime_fallback"

        if not test_patch or len(f2p) < 2:
            print("✗ behavioral test gen failed (instance kept)")
            fail += 1
            continue

        # Replace test fields only — preserve patch, commits, problem_statement, etc.
        inst["test_patch"] = test_patch
        inst["FAIL_TO_PASS"] = f2p
        inst["PASS_TO_PASS"] = p2p
        inst["test_cmd"] = test_cmd
        inst["test_generation"] = label
        inst.pop("empirical_report", None)
        inst.pop("validation_status", None)
        print(f"✓ [{label}] F2P={len(f2p)} P2P={len(p2p)}")
        ok += 1
        time.sleep(0.3 if has_llm and not args.from_pi else 0.1)

        if (i + 1) % 5 == 0:
            _save_instances(output_path, instances)

    _save_instances(output_path, instances)
    print(f"\nTest generation: ok={ok}, fail={fail}, skip={skip} -> {output_path}")


# ---------------------------------------------------------------------------
# Phase 3: Validate
# ---------------------------------------------------------------------------


def _apply_patch(repo_dir: Path, patch: str) -> bool:
    if not patch.strip():
        return True
    result = subprocess.run(
        ["patch", "-p1", "-f"],
        cwd=repo_dir,
        input=patch,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _run_bun_tests(repo_dir: Path, test_cmd: str, timeout: int = 120) -> tuple[int, str]:
    server_dir = repo_dir / "server"
    bun_bin = os.getenv("BUN_BIN", shutil.which("bun") or str(Path.home() / ".bun/bin/bun"))

    # Pi definitions use tests/foo.test.ts (cwd=server); scale pipeline uses server/tests/foo.test.ts
    test_files = re.findall(r"(?:server/)?tests/\S+\.test\.ts", test_cmd)
    if not test_files:
        return 1, "no test files in test_cmd"

    env = {
        **os.environ,
        "NODE_ENV": "test",
        "ENCRYPTION_KEY": "A" * 43 + "=",
        "SERVICE_ACCOUNT_ENCRYPTION_KEY": "A" * 43 + "=",
    }
    cmd = [bun_bin, "test", "--force", *[f.removeprefix("server/") for f in test_files]]

    result = subprocess.run(
        cmd,
        cwd=server_dir,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output


def _prepare_repo_at_commit(commit: str, dest: Path) -> bool:
    """Materialize full xyne repo at commit for testing (with node_modules)."""
    if not REPO_PATH.is_dir():
        return False

    # Use git worktree for clean checkout
    wt = dest / "worktree"
    if wt.exists():
        shutil.rmtree(wt)
    result = subprocess.run(
        ["git", "worktree", "add", "--detach", str(wt), commit],
        cwd=REPO_PATH,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False

    # Symlink node_modules from main checkout if present
    src_modules = REPO_PATH / "server" / "node_modules"
    dst_modules = wt / "server" / "node_modules"
    if src_modules.is_dir() and not dst_modules.exists():
        os.symlink(src_modules, dst_modules)

    return True


def _cleanup_worktree(dest: Path) -> None:
    wt = dest / "worktree"
    if wt.exists():
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt)],
            cwd=REPO_PATH,
            capture_output=True,
        )
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)


def normalize_test_patch(patch: str) -> str:
    """Repair common multi-file patch formatting issues (e.g. missing hunk separator)."""
    if not patch:
        return patch
    lines = patch.splitlines()
    out: list[str] = []
    for line in lines:
        if (
            line.startswith("diff --git")
            and out
            and out[-1].startswith("+")
            and not out[-1].startswith("+++ ")
        ):
            out.append("")
        out.append(line)
    text = "\n".join(out)
    if patch.endswith("\n"):
        text += "\n"
    return text


def extract_added_files_from_patch(test_patch: str) -> dict[str, str]:
    """Return map of repo-relative path -> added file body from a unified diff."""
    files: dict[str, str] = {}
    current: str | None = None
    body: list[str] = []
    for line in test_patch.splitlines():
        if line.startswith("+++ b/"):
            if current is not None:
                files[current] = "\n".join(body)
            current = line[6:].strip()
            if current == "/dev/null":
                current = None
                body = []
            else:
                body = []
            continue
        if current is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            body.append(line[1:])
        elif line.startswith(" ") and not line.startswith("--- "):
            body.append(line[1:])
    if current is not None:
        files[current] = "\n".join(body)
    return files


def parse_bun_test_names(source: str) -> list[str]:
    """Parse bun:test describe/test pairs as 'describe > test' labels."""
    names: list[str] = []
    describe_stack: list[str] = []
    for line in source.splitlines():
        stripped = line.strip()
        dm = re.search(r"""describe\s*\(\s*"([^"]*)"|describe\s*\(\s*'([^']*)'""", stripped)
        if dm:
            describe_stack.append(dm.group(1) or dm.group(2) or "")
        tm = re.search(r"""\btest\s*\(\s*"([^"]*)"|test\s*\(\s*'([^']*)'""", stripped)
        if tm and describe_stack:
            test_name = tm.group(1) or tm.group(2) or ""
            names.append(f"{describe_stack[-1]} > {test_name}")
    return names


def expand_test_selection(entries: list[str], test_patch: str) -> list[str]:
    """Expand test file paths to bun 'describe > test' names when needed."""
    if not entries:
        return []
    file_bodies = extract_added_files_from_patch(test_patch)
    by_basename = {Path(path).name: path for path in file_bodies}
    expanded: list[str] = []
    for entry in entries:
        if " > " in entry:
            expanded.append(entry)
            continue
        path = entry.lstrip("./")
        candidates = [path]
        if not path.startswith("server/"):
            candidates.append(f"server/{path}")
        names: list[str] = []
        for candidate in candidates:
            if candidate in file_bodies:
                names = parse_bun_test_names(file_bodies[candidate])
                break
            base = Path(candidate).name
            if base in by_basename:
                names = parse_bun_test_names(file_bodies[by_basename[base]])
                break
        if names:
            expanded.extend(names)
        else:
            expanded.append(entry)
    # Preserve order, drop duplicates.
    return list(dict.fromkeys(expanded))


def resolve_test_patch_paths(test_patch: str, *fallbacks: Path) -> str:
    """Normalize patch text; prefer a fallback when the primary patch does not apply."""
    candidates: list[str] = []
    seen: set[str] = set()

    def add_candidate(text: str) -> None:
        normalized = normalize_test_patch(text)
        if normalized and normalized not in seen:
            seen.add(normalized)
            candidates.append(normalized)

    add_candidate(test_patch)
    for path in fallbacks:
        if path.is_file():
            add_candidate(path.read_text())

    for patch in candidates:
        if _patch_applies_cleanly(patch):
            return patch
    return candidates[0] if candidates else normalize_test_patch(test_patch)


def _patch_applies_cleanly(patch: str) -> bool:
    if not patch or not REPO_PATH.is_dir():
        return False
    with tempfile.NamedTemporaryFile(mode="w", suffix=".patch", delete=False) as handle:
        handle.write(patch)
        patch_path = handle.name
    try:
        return (
            subprocess.run(
                ["git", "apply", "--check", patch_path],
                cwd=REPO_PATH,
                capture_output=True,
                text=True,
            ).returncode
            == 0
        )
    finally:
        Path(patch_path).unlink(missing_ok=True)


def _parse_bun_results(output: str, expected_tests: list[str]) -> dict[str, str]:
    """Map expected test names to pass/fail based on bun output."""
    results: dict[str, str] = {}
    for name in expected_tests:
        short = name.split(" > ")[-1] if " > " in name else name
        passed = (
            f"✓ {short}" in output
            or f"✓ {name}" in output
            or f"(pass) {short}" in output
            or re.search(rf"\(pass\).*{re.escape(short)}", output)
        )
        failed = (
            f"✗ {short}" in output
            or f"✗ {name}" in output
            or f"(fail) {short}" in output
            or re.search(rf"\(fail\).*{re.escape(short)}", output)
        )
        if passed:
            results[name] = "pass"
        elif failed:
            results[name] = "fail"
        else:
            results[name] = "unknown"
    return results


def validate_instance(inst: dict, timeout: int = 120) -> dict:
    """Run empirical validation: buggy fails F2P, fixed passes all."""
    test_patch = normalize_test_patch(inst.get("test_patch", ""))
    f2p = expand_test_selection(inst.get("FAIL_TO_PASS", []), test_patch)
    p2p = expand_test_selection(inst.get("PASS_TO_PASS", []), test_patch)
    all_tests = f2p + p2p

    report: dict = {
        "ok": False,
        "FAIL_TO_PASS": [],
        "PASS_TO_PASS": [],
        "FAIL_TO_FAIL": [],
        "PASS_TO_FAIL": [],
        "FALSE_F2P": [],
        "error": "",
        "buggy_exit": None,
        "fixed_exit": None,
    }

    if not test_patch or len(f2p) < 2:
        report["error"] = "missing tests"
        return report

    inst = {**inst, "test_patch": test_patch, "FAIL_TO_PASS": f2p, "PASS_TO_PASS": p2p}

    commit = inst["base_commit"]
    work_base = Path(tempfile.mkdtemp(prefix="xyne_val_"))
    try:
        if not _prepare_repo_at_commit(commit, work_base):
            report["error"] = f"cannot checkout {commit[:12]}"
            return report

        wt = work_base / "worktree"

        # --- Fixed tree: test_patch only (all should pass) ---
        fixed_dir = work_base / "fixed"
        shutil.copytree(wt, fixed_dir, symlinks=True)
        if not _apply_patch(fixed_dir, inst["test_patch"]):
            report["error"] = "test_patch does not apply on clean tree"
            return report

        fixed_exit, fixed_out = _run_bun_tests(fixed_dir, inst["test_cmd"], timeout)
        report["fixed_exit"] = fixed_exit
        fixed_results = _parse_bun_results(fixed_out, all_tests)

        # --- Buggy tree: bug_patch + test_patch ---
        buggy_dir = work_base / "buggy"
        shutil.copytree(wt, buggy_dir, symlinks=True)
        if not _apply_patch(buggy_dir, inst["patch"]):
            report["error"] = "bug patch does not apply"
            return report
        if not _apply_patch(buggy_dir, inst["test_patch"]):
            report["error"] = "test_patch does not apply on buggy tree"
            return report

        buggy_exit, buggy_out = _run_bun_tests(buggy_dir, inst["test_cmd"], timeout)
        report["buggy_exit"] = buggy_exit
        buggy_results = _parse_bun_results(buggy_out, all_tests)
    finally:
        _cleanup_worktree(work_base)

    for t in f2p:
        b = buggy_results.get(t, "unknown")
        f = fixed_results.get(t, "unknown")
        if b == "fail" and f == "pass":
            report["FAIL_TO_PASS"].append(t)
        elif b == "fail" and f == "fail":
            report["FAIL_TO_FAIL"].append(t)
        elif b == "pass" and f == "pass":
            report["PASS_TO_FAIL"].append(t)
        elif b == "pass" and f == "fail":
            report["FALSE_F2P"].append(t)

    for t in p2p:
        b = buggy_results.get(t, "unknown")
        f = fixed_results.get(t, "unknown")
        if b == "pass" and f == "pass":
            report["PASS_TO_PASS"].append(t)
        elif b == "pass" and f == "fail":
            report["PASS_TO_FAIL"].append(t)
        elif b == "fail" and f == "fail":
            report["FAIL_TO_FAIL"].append(t)

    report["ok"] = (
        len(report["FAIL_TO_PASS"]) >= 2
        and len(report["PASS_TO_FAIL"]) == 0
        and len(report["FAIL_TO_FAIL"]) == 0
        and len(report["FALSE_F2P"]) == 0
    )
    if not report["ok"] and not report["error"]:
        report["error"] = (
            f"F2P={len(report['FAIL_TO_PASS'])}/{len(f2p)} "
            f"P2P={len(report['PASS_TO_PASS'])}/{len(p2p)} "
            f"PTF={len(report['PASS_TO_FAIL'])} FTF={len(report['FAIL_TO_FAIL'])} "
            f"FALSE_F2P={len(report['FALSE_F2P'])}"
        )
    return report


def cmd_validate(args: argparse.Namespace) -> None:
    if not DATASET_JSON.exists():
        print(f"No dataset at {DATASET_JSON}")
        sys.exit(1)

    instances = json.loads(DATASET_JSON.read_text())
    validated: list[dict] = []
    stats = {"pass": 0, "fail": 0, "skip": 0}

    for i, inst in enumerate(instances):
        if not inst.get("test_patch"):
            stats["skip"] += 1
            continue
        print(f"[{i+1}/{len(instances)}] {inst['instance_id']}", end=" ")
        report = validate_instance(inst, timeout=args.timeout)
        inst["empirical_report"] = report
        inst["validation_status"] = "success" if report["ok"] else "failed"

        if report["ok"]:
            inst["FAIL_TO_PASS"] = report["FAIL_TO_PASS"]
            inst["PASS_TO_PASS"] = report["PASS_TO_PASS"]
            validated.append(inst)
            stats["pass"] += 1
            print(f"✓ F2P={len(report['FAIL_TO_PASS'])} P2P={len(report['PASS_TO_PASS'])}")
        elif args.relax and len(report["FAIL_TO_PASS"]) >= 2 and len(report["PASS_TO_FAIL"]) == 0:
            inst["FAIL_TO_PASS"] = report["FAIL_TO_PASS"]
            inst["PASS_TO_PASS"] = report["PASS_TO_PASS"]
            inst["validation_status"] = "relaxed_pass"
            validated.append(inst)
            stats["pass"] += 1
            print(f"~ relaxed F2P={len(report['FAIL_TO_PASS'])} P2P={len(report['PASS_TO_PASS'])}")
        else:
            stats["fail"] += 1
            print(f"✗ {report.get('error', 'unknown')[:80]}")

        if (i + 1) % 3 == 0:
            DATASET_JSON.write_text(json.dumps(instances, indent=2))

    DATASET_JSON.write_text(json.dumps(instances, indent=2))
    VALIDATED_JSON.write_text(json.dumps(validated, indent=2))
    print(f"\nValidation: pass={stats['pass']}, fail={stats['fail']}, skip={stats['skip']}")
    print(f"Validated instances -> {VALIDATED_JSON}")


# ---------------------------------------------------------------------------
# Phase 4: Export
# ---------------------------------------------------------------------------


def cmd_export(args: argparse.Namespace) -> None:
    if args.source:
        source = Path(args.source)
    else:
        source = VALIDATED_JSON if VALIDATED_JSON.exists() else DATASET_JSON
    if not source.exists():
        print("No dataset to export")
        sys.exit(1)

    new_instances = json.loads(source.read_text())
    if isinstance(new_instances, dict):
        new_instances = new_instances.get("instances", [])

    new_instances = [
        inst
        for inst in new_instances
        if len(inst.get("FAIL_TO_PASS", [])) >= args.min_f2p
        and inst.get("validation_status") in ("success", "relaxed_pass")
        and inst.get("test_generation") != "source_marker_pr_mirror"
        and "readFileSync" not in inst.get("test_patch", "")
    ][: args.limit]

    existing_path = Path(args.merge_with) if args.merge_with else None
    merged: list[dict] = []
    seen_ids: set[str] = set()

    if existing_path and existing_path.exists():
        raw = json.loads(existing_path.read_text())
        existing = raw.get("instances", raw) if isinstance(raw, dict) else raw
        for inst in existing:
            merged.append(inst)
            seen_ids.add(inst["instance_id"])

    added = 0
    for inst in new_instances:
        if inst["instance_id"] not in seen_ids:
            # Enrich with dataset-standard fields
            inst.setdefault("issue_gen_model", "pr_mirror_collector_v1")
            inst.setdefault("issue_prompt_version", "ig_v2_private_large.yaml")
            inst.setdefault("harness_instance_id", inst.get("harness_instance_id", f"pr_{inst['pull_number']}"))
            if not inst.get("problem_statement") or len(inst["problem_statement"]) < 50:
                title = inst.get("problem_statement", f"PR #{inst['pull_number']}")
                inst["problem_statement"] = (
                    f"{title}\n\nDescription\n\n"
                    f"A recent change has caused unexpected behavior in the server. "
                    f"Users are reporting that functionality related to this area no longer "
                    f"works as expected. The issue appeared after the latest update and is "
                    f"affecting normal operations.\n\n"
                    f"Steps to reproduce\n\n"
                    f"1. Deploy the current version.\n"
                    f"2. Exercise the affected workflow.\n"
                    f"3. Observe incorrect behavior or errors.\n\n"
                    f"Expected behavior\n\n"
                    f"The feature should work reliably without errors or data loss."
                )
            merged.append(inst)
            seen_ids.add(inst["instance_id"])
            added += 1

    out = {
        "version": 1,
        "instances": merged,
        "pr_mirror_expansion_summary": {
            "added": added,
            "total": len(merged),
            "new_pr_instances": len(new_instances),
        },
    }
    EXPORT_JSON.write_text(json.dumps(out, indent=2))
    print(f"Exported {added} new PR instances ({len(merged)} total) -> {EXPORT_JSON}")


# ---------------------------------------------------------------------------
# All-in-one
# ---------------------------------------------------------------------------


def cmd_all(args: argparse.Namespace) -> None:
    cmd_collect(args)
    cmd_generate_tests(args)
    cmd_validate(args)
    args.limit = args.target
    cmd_export(args)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Scale xyne PR-mirror dataset")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="Collect PR candidates")
    p_collect.add_argument("--limit", type=int, default=80)
    p_collect.add_argument(
        "--replace",
        action="store_true",
        help="Replace dataset instead of merging new PRs into existing pool",
    )
    p_collect.set_defaults(func=cmd_collect)

    p_tests = sub.add_parser("generate-tests", help="Generate runtime behavioral tests (LLM or Pi)")
    p_tests.add_argument("--model", default=os.getenv("LITE_LLM_MODEL", "private-large"))
    p_tests.add_argument("--redo", action="store_true", help="Regenerate even if tests exist")
    p_tests.add_argument(
        "--replace-tests",
        action="store_true",
        help="Replace test_patch/F2P/P2P only; keep instance metadata (patch, commits, etc.)",
    )
    p_tests.add_argument(
        "--input",
        default=str(DATASET_JSON),
        help="Input dataset JSON (default: pr_mirror_dataset.json)",
    )
    p_tests.add_argument(
        "--output",
        default="",
        help="Output path (default: same as --input)",
    )
    p_tests.add_argument(
        "--from-pi",
        default="",
        help="Path to self-bench SWE JSON (from selfbench-to-swe-json.mjs); inject tests by PR number",
    )
    p_tests.add_argument(
        "--allow-static-fallback",
        action="store_true",
        help="Use non-LLM runtime fallback if LLM unavailable (lower quality)",
    )
    p_tests.set_defaults(func=cmd_generate_tests)

    p_val = sub.add_parser("validate", help="Empirical validation")
    p_val.add_argument("--timeout", type=int, default=120)
    p_val.add_argument("--relax", action="store_true", help="Accept F2P>=2 with no PTF")
    p_val.set_defaults(func=cmd_validate)

    p_export = sub.add_parser("export", help="Export validated instances")
    p_export.add_argument("--limit", type=int, default=50)
    p_export.add_argument("--min-f2p", type=int, default=3)
    p_export.add_argument(
        "--merge-with",
        default="/Users/aditya.singh.001/Downloads/xyne_dataset_merged_vpro.json",
    )
    p_export.add_argument(
        "--source",
        default="",
        help="Export from this JSON instead of pr_mirror_validated.json (e.g. pi_validated.json)",
    )
    p_export.set_defaults(func=cmd_export)

    p_all = sub.add_parser("all", help="Run full pipeline")
    p_all.add_argument("--limit", type=int, default=80, help="PRs to collect")
    p_all.add_argument("--target", type=int, default=50, help="Instances to export")
    p_all.add_argument("--model", default=os.getenv("LITE_LLM_MODEL", "private-large"))
    p_all.add_argument("--timeout", type=int, default=120)
    p_all.set_defaults(func=cmd_all)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
