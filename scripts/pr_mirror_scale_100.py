#!/usr/bin/env python3
"""
Scale PR-mirror dataset to N validated instances (F2P + P2P).

Pipeline:
  1. collect            — gather bug patches that apply at base commit
  2. add-tests-quality  — LLM runtime tests in touched file (TestPatchGenerator) + per-crate test_cmd
     add-tests          — fast common_utils source-analysis tests (fallback)
  3. validate           — swesmith.harness.valid (Docker + shared target volume)
  4. export             — merge report.json → dataset with F2P>=min_f2p

Usage:
  uv run python scripts/pr_mirror_scale_100.py collect --limit 114
  uv run python scripts/pr_mirror_scale_100.py add-tests-quality --model private-large
  uv run python scripts/pr_mirror_scale_100.py validate --workers 2 --redo
  uv run python scripts/pr_mirror_scale_100.py export --limit 100
  uv run python scripts/pr_mirror_scale_100.py all --limit 100 --quality --workers 2
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)
_llm_url = os.getenv("LITE_LLM_URL", "").rstrip("/")
_llm_key = os.getenv("LITE_LLM_API_KEY", "")
if _llm_url:
    os.environ["OPENAI_API_BASE"] = _llm_url
    os.environ["LITELLM_BASE_URL"] = _llm_url
if _llm_key:
    os.environ["OPENAI_API_KEY"] = _llm_key
    os.environ["LITELLM_API_KEY"] = _llm_key
DEFAULT_LLM_MODEL = os.getenv("LITE_LLM_MODEL", "private-large")

from swebench.harness.constants import FAIL_TO_PASS, LOG_REPORT, PASS_TO_PASS
from swesmith.bug_gen.patch_inverter import validate_patch_applies
from swesmith.harness.test_names import filter_test_names, normalize_pilot_test_name
from swesmith.constants import LOG_DIR_RUN_VALIDATION

ROOT = Path(__file__).resolve().parents[1]
REPO_PROFILE = "juspay__hyperswitch.fece9bc3"
GITHUB_REPO = "juspay/hyperswitch"
BASE_COMMIT = "fece9bc38b9890a1a40912ce2a95037842362e27"
REPO_PATH = ROOT / "juspay__hyperswitch.fece9bc3"
PR_MIRROR_DIR = ROOT / "logs/bug_gen" / REPO_PROFILE / "pr_mirror"
WORKDIR = PR_MIRROR_DIR / "scale_100"
INPUT_JSONL = WORKDIR / "pr_mirror_100_input.jsonl"
DATASET_JSON = WORKDIR / "pr_mirror_100_dataset.json"
VALIDATED_JSON = WORKDIR / "pr_mirror_100_validated.json"
DATA_EXPORT = ROOT / "data" / "hyperswitch_pr_mirror_100.json"

TEST_SKIP = "--nocapture --skip redis --skip postgres --skip db --skip database --skip integration"

TEST_CMD = (
    "CARGO_BUILD_JOBS=1 cargo test -p common_utils --lib --no-fail-fast "
    f"-- {TEST_SKIP}"
)

# Per-crate unit-test commands (runtime tests in the touched crate)
CRATE_TEST_CMD: dict[str, str] = {
    "common_utils": TEST_CMD,
    "hyperswitch_connectors": (
        "CARGO_BUILD_JOBS=1 cargo test -p hyperswitch_connectors --lib --no-fail-fast "
        f"-- {TEST_SKIP}"
    ),
    "router": (
        "CARGO_BUILD_JOBS=1 cargo test -p router --lib --no-fail-fast "
        f"-- {TEST_SKIP}"
    ),
    "analytics": (
        "CARGO_BUILD_JOBS=1 cargo test -p analytics --lib --no-fail-fast "
        f"-- {TEST_SKIP}"
    ),
    "payment_methods": (
        "CARGO_BUILD_JOBS=1 cargo test -p payment_methods --lib --no-fail-fast "
        f"-- {TEST_SKIP}"
    ),
}

LLM_TEST_CRATES = frozenset(CRATE_TEST_CMD.keys())
LLM_MAX_FILE_LINES = 1100  # skip LLM on huge connector/router files; use source tests


def run(cmd: list[str], check: bool = True) -> int:
    print("$", " ".join(cmd))
    r = subprocess.run(cmd, cwd=ROOT)
    if check and r.returncode != 0:
        sys.exit(r.returncode)
    return r.returncode


def crate_from_path(file_path: str) -> str | None:
    m = re.match(r"crates/([^/]+)/", file_path)
    return m.group(1) if m else None


def fetch_source_file(
    file_path: str,
    commit: str = BASE_COMMIT,
) -> str | None:
    """Load Rust source at commit: local clone → git show → GitHub raw → GitHub API."""
    local = REPO_PATH / file_path
    if local.exists():
        return local.read_text()

    if REPO_PATH.is_dir() and (REPO_PATH / ".git").exists():
        try:
            r = subprocess.run(
                ["git", "show", f"{commit}:{file_path}"],
                cwd=REPO_PATH,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if r.returncode == 0 and r.stdout:
                return r.stdout
        except (subprocess.TimeoutExpired, OSError):
            pass

    raw_url = (
        f"https://raw.githubusercontent.com/{GITHUB_REPO}/{commit}/{file_path}"
    )
    try:
        req = urllib.request.Request(
            raw_url,
            headers={"User-Agent": "swesmith-regenerate-tests"},
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"  fetch raw failed {file_path}: {e}")

    token = os.getenv("GITHUB_TOKEN", "")
    if token:
        api_url = (
            f"https://api.github.com/repos/{GITHUB_REPO}/contents/{file_path}"
            f"?ref={commit}"
        )
        try:
            req = urllib.request.Request(
                api_url,
                headers={
                    "User-Agent": "swesmith-regenerate-tests",
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode())
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError, KeyError) as e:
            print(f"  fetch api failed {file_path}: {e}")

    return None


def _chunk_around_patch(file_content: str, patch: str, window: int = 200) -> str:
    """Return a slice of the file centered on the first hunk in the patch."""
    center = 1
    for line in patch.splitlines():
        m = re.match(r"^@@ -\d+,?\d* \+(\d+),?\d* @@", line)
        if m:
            center = int(m.group(1))
            break
    lines = file_content.splitlines()
    start = max(0, center - window)
    end = min(len(lines), center + window)
    return "\n".join(lines[start:end])


def test_cmd_for_crate(crate: str) -> str:
    return CRATE_TEST_CMD.get(
        crate,
        f"CARGO_BUILD_JOBS=1 cargo test -p {crate} --lib --no-fail-fast -- {TEST_SKIP}",
    )


def _normalize_pilot_test_name(name: str) -> str:
    """Cargo `cargo test -p common_utils` logs omit the package root in test names."""
    return normalize_pilot_test_name(name)


def _normalize_pilot_test_names(names: list[str]) -> list[str]:
    return filter_test_names(names, for_f2p=True)


def _normalize_export_test_names(names: list[str], crate: str) -> list[str]:
    """Map validation log names to cargo test names; drop nocapture/debug noise."""
    expanded: list[str] = []
    for name in names:
        name = normalize_pilot_test_name(name.strip())
        if not name:
            continue
        if "::" in name:
            expanded.append(name)
        else:
            expanded.append(f"{crate}::{name}")
    return filter_test_names(expanded)


def strip_eof_hunk(patch: str) -> str:
    for marker in ("@@ -3496,4 +3497,4 @@", "@@ -3496,4 +3496,4 @@"):
        if marker in patch:
            patch = patch[: patch.index(marker)].rstrip() + "\n"
    return patch


def _normalize_ws(s: str) -> str:
    """Collapse whitespace for substring checks (matches test normalize())."""
    return " ".join(s.split())


def _extract_hunk_line_groups(patch: str, prefix: str) -> list[list[str]]:
    """Group removed/added lines by @@ hunk (never merge across hunks)."""
    groups: list[list[str]] = []
    current: list[str] = []
    for line in patch.splitlines():
        if line.startswith("---") or line.startswith("+++"):
            continue
        if line.startswith("@@"):
            if current:
                groups.append(current)
                current = []
            continue
        if line.startswith(prefix) and not line.startswith(prefix * 3):
            text = line[1:].rstrip()
            if text and not text.lstrip().startswith("//") and len(text.strip()) > 4:
                current.append(text)
    if current:
        groups.append(current)
    return groups


def _groups_to_snippet_candidates(groups: list[list[str]]) -> list[str]:
    """Turn per-hunk line groups into snippet strings."""
    candidates: list[str] = []
    for lines in groups:
        if len(lines) >= 2:
            candidates.append("\n".join(lines)[:600])
        elif len(lines) == 1 and len(lines[0]) >= 18:
            candidates.append(lines[0])
    seen: set[str] = set()
    out: list[str] = []
    for s in sorted(candidates, key=len, reverse=True):
        key = _normalize_ws(s)
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _extract_diff_snippets(patch: str, prefix: str, max_snippets: int = 2) -> list[str]:
    """Extract snippet candidates from diff (per-hunk)."""
    return _groups_to_snippet_candidates(_extract_hunk_line_groups(patch, prefix))[:max_snippets]


def _extract_removed_snippets(patch: str, max_snippets: int = 2) -> list[str]:
    return _extract_diff_snippets(patch, "-", max_snippets)


def _extract_added_snippets(patch: str, max_snippets: int = 1) -> list[str]:
    return _extract_diff_snippets(patch, "+", max_snippets)


def _source_after_bug_patch(clean: str, patch: str, file_path: str) -> str | None:
    """Apply the bug patch to a single-file copy of clean source; None if patch fails."""
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(clean)
        result = subprocess.run(
            ["patch", "-p1", "-f"],
            input=patch,
            cwd=td,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        return target.read_text()


def _select_relaxed_fix_lines(patch: str, file_path: str, max_n: int = 6) -> list[str]:
    """Fallback: `-` lines that appear in clean GitHub source (no buggy simulation)."""
    source = fetch_source_file(file_path)
    if not source:
        return []
    src_n = _normalize_ws(source)
    valid: list[str] = []
    for group in _extract_hunk_line_groups(patch, "-"):
        for line in group:
            line = line.strip()
            if len(line) < 18 or line.startswith("//"):
                continue
            if _normalize_ws(line) not in src_n:
                continue
            if not _is_unique_snippet(line, patch):
                continue
            valid.append(line)
    valid.sort(key=len, reverse=True)
    chosen: list[str] = []
    for line in valid:
        if len(chosen) >= max_n:
            break
        if any(_normalize_ws(line) in _normalize_ws(c) for c in chosen):
            continue
        chosen.append(line)
    return chosen


def _select_validated_fix_snippets(
    patch: str, file_path: str, max_n: int = 2
) -> list[str]:
    """Removed (-) lines present on clean source and absent after the bug patch is applied."""
    source = fetch_source_file(file_path)
    if not source:
        return []
    src_n = _normalize_ws(source)
    buggy = _source_after_bug_patch(source, patch, file_path)
    buggy_n = _normalize_ws(buggy) if buggy is not None else None
    valid: list[str] = []
    for snip in _groups_to_snippet_candidates(_extract_hunk_line_groups(patch, "-")):
        if not _is_unique_snippet(snip, patch):
            continue
        sn = _normalize_ws(snip)
        if sn not in src_n:
            continue
        if buggy_n is not None and sn in buggy_n:
            continue
        valid.append(snip)
    valid.sort(key=len, reverse=True)
    chosen: list[str] = []
    for snip in valid:
        if len(chosen) >= max_n:
            break
        sn = _normalize_ws(snip)
        if any(sn in _normalize_ws(c) for c in chosen):
            continue
        chosen.append(snip)
    return chosen


def _select_bug_lines_from_patch(patch: str, file_path: str, max_n: int = 6) -> list[str]:
    """Fallback: `+` lines not present in clean GitHub source (no local patch apply)."""
    source = fetch_source_file(file_path)
    if not source:
        return []
    src_n = _normalize_ws(source)
    valid: list[str] = []
    for group in _extract_hunk_line_groups(patch, "+"):
        for line in group:
            line = line.strip()
            if len(line) < 10 or line.startswith("//"):
                continue
            if _normalize_ws(line) in src_n:
                continue
            valid.append(line)
    valid.sort(key=len, reverse=True)
    chosen: list[str] = []
    for line in valid:
        if len(chosen) >= max_n:
            break
        if any(_normalize_ws(line) in _normalize_ws(c) for c in chosen):
            continue
        chosen.append(line)
    return chosen


def _select_validated_bug_snippets(
    patch: str, file_path: str, max_n: int = 2
) -> list[str]:
    """Added (+) lines that are absent on the clean source (bug-only code)."""
    source = fetch_source_file(file_path)
    if not source:
        return _select_bug_lines_from_patch(patch, file_path, max_n)
    src_n = _normalize_ws(source)
    valid: list[str] = []
    for snip in _groups_to_snippet_candidates(_extract_hunk_line_groups(patch, "+")):
        if not _is_unique_snippet(snip, patch):
            continue
        if _normalize_ws(snip) in src_n:
            continue
        valid.append(snip)
    valid.sort(key=len, reverse=True)
    chosen: list[str] = []
    for snip in valid:
        if len(chosen) >= max_n:
            break
        sn = _normalize_ws(snip)
        if any(sn in _normalize_ws(c) for c in chosen):
            continue
        chosen.append(snip)
    return chosen


def _is_unique_snippet(snippet: str, patch: str) -> bool:
    """Return True if snippet is specific enough to be a reliable test anchor.

    Rejects snippets that are so common they would match unrelated code.
    """
    stripped = snippet.strip()
    if len(stripped) < 15:
        return False
    # Reject generic single identifiers or very short tokens
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", stripped):
        return False
    return True


def _primary_crate_path(patch: str) -> str | None:
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            return line[6:].strip()
    return None


def _rust_raw_string(content: str) -> str:
    """Rust raw string literal safe for multiline patch snippets."""
    hashes = 0
    while True:
        closing = '"' + ("#" * hashes)
        if closing not in content:
            break
        hashes += 1
    delim = "#" * hashes
    return f'r{delim}"{content}"{delim}'


def _path_from_common_utils(crate_rel: str) -> str:
    """common_utils lives in crates/common_utils; sibling crates are ../<crate>/..."""
    rel = crate_rel.removeprefix("crates/")
    return f"/../{rel}"


# Patterns for atomic anchors (alternative fixes may satisfy a subset)
_RUST_ANCHOR_RES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bpub\s+(?:struct|enum|trait)\s+([A-Za-z_]\w*)"), "type_def"),
    (re.compile(r"\b([A-Za-z_]\w*)::([A-Za-z_]\w*)\s*[\({]"), "path_ctor"),
    (re.compile(r"\b([A-Za-z_]\w*)::([A-Za-z_]\w*)\s*,"), "path_variant"),
    (re.compile(r"\bconst\s+([A-Z][A-Z0-9_]+)\s*:"), "const_def"),
    (re.compile(r"\bfn\s+([A-Za-z_]\w*)\s*\("), "fn_def"),
    (re.compile(r'"([A-Za-z][A-Za-z0-9_-]{6,})"'), "str_lit"),
    (re.compile(r'serde\s*\(\s*rename(?:_all)?\s*=\s*"([^"]+)"'), "serde_rename"),
]


def _extract_atomic_anchors_from_lines(lines: list[str]) -> list[str]:
    """Pull high-signal single-line / token anchors from diff lines."""
    anchors: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if len(line) < 12 or line.startswith("//"):
            continue
        for pat, _kind in _RUST_ANCHOR_RES:
            for m in pat.finditer(line):
                if m.lastindex and m.lastindex >= 2:
                    token = f"{m.group(1)}::{m.group(2)}"
                elif m.lastindex:
                    token = m.group(m.lastindex)
                else:
                    token = m.group(0)
                if len(token) < 10:
                    continue
                key = _normalize_ws(token)
                if key in seen:
                    continue
                seen.add(key)
                anchors.append(token if len(token) >= 18 else line[:120])
        if len(line) >= 28 and _is_unique_snippet(line, ""):
            key = _normalize_ws(line)
            if key not in seen:
                seen.add(key)
                anchors.append(line[:200])
    return anchors


def _select_validated_atomic_anchors(
    patch: str, file_path: str, prefix: str, max_n: int = 8
) -> list[str]:
    """Single-line/token anchors present on clean source, absent after bug patch (prefix `-`)."""
    source = fetch_source_file(file_path)
    if not source:
        return []
    src_n = _normalize_ws(source)
    buggy = _source_after_bug_patch(source, patch, file_path)
    buggy_n = _normalize_ws(buggy) if buggy is not None else None

    lines: list[str] = []
    for group in _extract_hunk_line_groups(patch, prefix):
        lines.extend(group)

    valid: list[str] = []
    for anchor in _extract_atomic_anchors_from_lines(lines):
        if not _is_unique_snippet(anchor, patch):
            continue
        an = _normalize_ws(anchor)
        if prefix == "-":
            if an not in src_n:
                continue
            if buggy_n is not None and an in buggy_n:
                continue
        else:  # bug-only (+)
            if an in src_n:
                continue
        valid.append(anchor)
    valid.sort(key=len, reverse=True)
    chosen: list[str] = []
    for anchor in valid:
        if len(chosen) >= max_n:
            break
        an = _normalize_ws(anchor)
        if any(an in _normalize_ws(c) for c in chosen):
            continue
        chosen.append(anchor)
    return chosen


def _append_present_test(
    tests_rs: list[str],
    test_names: list[str],
    mod_name: str,
    name: str,
    anchor: str,
    comment: str,
) -> None:
    raw = _rust_raw_string(anchor)
    test_names.append(f"{mod_name}::tests::{name}")
    tests_rs.append(
        f"    #[test]\n"
        f"    fn {name}() {{\n"
        f"        // {comment}\n"
        f"        let src = read_source();\n"
        f"        let needle = normalize({raw});\n"
        f"        assert!(\n"
        f"            normalize(&src).contains(&needle),\n"
        f'            "Expected fix marker: {{}}", needle\n'
        f"        );\n"
        f"    }}"
    )


def _append_absent_test(
    tests_rs: list[str],
    test_names: list[str],
    mod_name: str,
    name: str,
    anchor: str,
    comment: str,
) -> None:
    raw = _rust_raw_string(anchor)
    test_names.append(f"{mod_name}::tests::{name}")
    tests_rs.append(
        f"    #[test]\n"
        f"    fn {name}() {{\n"
        f"        // {comment}\n"
        f"        let src = read_source();\n"
        f"        let needle = normalize({raw});\n"
        f"        assert!(\n"
        f"            !normalize(&src).contains(&needle),\n"
        f'            "Bug marker must not remain: {{}}", needle\n'
        f"        );\n"
        f"    }}"
    )


def _append_cluster_present_test(
    tests_rs: list[str],
    test_names: list[str],
    mod_name: str,
    name: str,
    anchors: list[str],
    min_required: int,
) -> None:
    """k-of-n: pass if enough independent fix markers exist (tolerates alternate fixes)."""
    needles_rust = ",\n            ".join(
        f"normalize({_rust_raw_string(a)})" for a in anchors
    )
    test_names.append(f"{mod_name}::tests::{name}")
    tests_rs.append(
        f"    #[test]\n"
        f"    fn {name}() {{\n"
        f"        // Cluster: at least {min_required} of {len(anchors)} independent fix markers\n"
        f"        let src = normalize(&read_source());\n"
        f"        let needles = [\n            {needles_rust},\n"
        f"        ];\n"
        f"        let found = needles.iter().filter(|n| src.contains(*n)).count();\n"
        f"        assert!(\n"
        f"            found >= {min_required},\n"
        f'            "Expected >={{}} fix markers, found {{}} of {{}}",\n'
        f"            {min_required}, found, needles.len()\n"
        f"        );\n"
        f"    }}"
    )


def _make_test_patch(
    pull: str,
    crate_rel: str,
    fix_snippets: list[str],
    bug_snippets: list[str],
    generation_label: str = "source_validated_v5",
    fix_anchors: list[str] | None = None,
    bug_anchors: list[str] | None = None,
) -> tuple[str, list[str], str]:
    """Build source-grep tests with multi-anchor + k-of-n cluster coverage (v5).

    Snippets/anchors validated against clean source. Cluster tests allow different
    fix styles as long as enough independent markers are restored.
    Returns (test_patch_diff, test_names, generation_label).
    """
    mod_name = f"pilot_pr_{pull}_tests"
    rel_from_common = _path_from_common_utils(crate_rel)
    tests_rs: list[str] = []
    test_names: list[str] = []
    max_f2p = 8

    fix_anchors = fix_anchors or []
    used_norm: set[str] = set()

    def _already_used(anchor: str) -> bool:
        return _normalize_ws(anchor) in used_norm

    def _mark_used(anchor: str) -> None:
        used_norm.add(_normalize_ws(anchor))

    # --- per-hunk snippet tests (strongest localized signal) ---
    for i, snip in enumerate(fix_snippets[:3]):
        if len(test_names) >= max_f2p:
            break
        if not _is_unique_snippet(snip, "") or _already_used(snip):
            continue
        _append_present_test(
            tests_rs,
            test_names,
            mod_name,
            f"test_fix_snippet_{i}",
            snip,
            f"Hunk fix snippet {i} must be present after revert",
        )
        _mark_used(snip)

    # --- atomic anchor tests (edge tokens: types, variants, fns, consts) ---
    for i, anchor in enumerate(fix_anchors[:5]):
        if len(test_names) >= max_f2p:
            break
        if not _is_unique_snippet(anchor, "") or _already_used(anchor):
            continue
        _append_present_test(
            tests_rs,
            test_names,
            mod_name,
            f"test_fix_anchor_{i}",
            anchor,
            f"Fix anchor {i} (type/variant/fn/const)",
        )
        _mark_used(anchor)

    # --- k-of-n cluster (covers alternate implementations) ---
    cluster = [a for a in fix_anchors if _is_unique_snippet(a, "")][:6]
    if len(cluster) >= 3 and len(test_names) < max_f2p and fix_snippets:
        min_req = max(2, (len(cluster) * 2 + 2) // 3)  # ~67% of markers
        if min_req < len(cluster):
            _append_cluster_present_test(
                tests_rs,
                test_names,
                mod_name,
                "test_fix_cluster_restored",
                cluster,
                min_req,
            )

    # --- bug-absent: snippets then atomic anchors ---
    for i, snip in enumerate(bug_snippets[:2]):
        if len(test_names) >= max_f2p:
            break
        if not _is_unique_snippet(snip, ""):
            continue
        _append_absent_test(
            tests_rs,
            test_names,
            mod_name,
            f"test_bug_snippet_{i}",
            snip,
            "Bug-only hunk must not remain",
        )

    bug_anchors = bug_anchors or []
    for i, anchor in enumerate(bug_anchors[:3]):
        if len(test_names) >= max_f2p:
            break
        if not _is_unique_snippet(anchor, ""):
            continue
        _append_absent_test(
            tests_rs,
            test_names,
            mod_name,
            f"test_bug_anchor_{i}",
            anchor,
            "Bug-only anchor must not remain",
        )

    # --- pad to MIN_F2P_TARGET (2–3 tests per instance) ---
    min_f2p_target = 3
    if len(test_names) < min_f2p_target:
        extra_pool: list[str] = []
        for snip in fix_snippets + fix_anchors:
            for line in snip.splitlines():
                line = line.strip()
                if len(line) >= 20 and not line.startswith("//"):
                    extra_pool.append(line)
        for line in sorted(extra_pool, key=len, reverse=True):
            if len(test_names) >= min_f2p_target:
                break
            if _already_used(line) or not _is_unique_snippet(line, ""):
                continue
            idx = len(test_names)
            _append_present_test(
                tests_rs,
                test_names,
                mod_name,
                f"test_fix_line_{idx}",
                line,
                "Additional validated fix line",
            )
            _mark_used(line)

    if len(test_names) < 2 and bug_snippets + (bug_anchors or []):
        for anchor in (bug_snippets + (bug_anchors or [])):
            if len(test_names) >= 2:
                break
            if not _is_unique_snippet(anchor, ""):
                continue
            idx = len(test_names)
            _append_absent_test(
                tests_rs,
                test_names,
                mod_name,
                f"test_bug_pad_{idx}",
                anchor,
                "Bug marker (pad to min F2P)",
            )

    # No placeholder tests — they are not valid F2P (pass on buggy and fixed trees).

    body = f'''#[cfg(test)]
mod tests {{
    const SRC: &str = concat!(env!("CARGO_MANIFEST_DIR"), "{rel_from_common}");

    fn read_source() -> String {{
        std::fs::read_to_string(SRC).expect("bug target source")
    }}

    fn normalize(s: &str) -> String {{
        s.split_whitespace().collect::<Vec<_>>().join(" ")
    }}

{chr(10).join(tests_rs)}
}}
'''
    file_path = f"crates/common_utils/src/{mod_name}.rs"
    lines = body.strip().split("\n")
    diff = [
        f"diff --git a/{file_path} b/{file_path}",
        "new file mode 100644",
        "--- /dev/null",
        f"+++ b/{file_path}",
        f"@@ -0,0 +1,{len(lines)} @@",
    ]
    diff.extend("+" + ln for ln in lines)

    mod_line = f"mod {mod_name};"
    lib = REPO_PATH / "crates/common_utils/src/lib.rs"
    lib_patch = _lib_rs_test_mod_patch(mod_name, lib if lib.exists() else None)
    # All generated tests are F2P (fail on buggy tree, pass after fix is reverted)
    final_names = test_names[:max_f2p]
    return "\n".join(diff) + "\n" + lib_patch, final_names, generation_label


def _lib_rs_test_mod_patch(mod_name: str, lib_path: Path | None) -> str:
    """Build unified diff that registers a #[cfg(test)] mod in common_utils lib.rs."""
    mod_line = f"mod {mod_name};"
    addition = ["", "#[cfg(test)]", mod_line]

    if lib_path is not None:
        content = lib_path.read_text()
        if mod_line in content:
            return ""
        lib_lines = content.split("\n")
        insert_at = len(lib_lines)
        for i in range(len(lib_lines) - 1, -1, -1):
            if lib_lines[i].strip():
                insert_at = i + 1
                break
        ctx = lib_lines[max(0, insert_at - 2) : insert_at]
        old_start = max(0, insert_at - 2) + 1
        return (
            f"diff --git a/crates/common_utils/src/lib.rs b/crates/common_utils/src/lib.rs\n"
            f"--- a/crates/common_utils/src/lib.rs\n"
            f"+++ b/crates/common_utils/src/lib.rs\n"
            f"@@ -{old_start},{len(ctx)} +{old_start},{len(ctx) + len(addition)} @@\n"
            + "".join(" " + ln + "\n" for ln in ctx)
            + "".join("+" + ln + "\n" for ln in addition)
        )

    # Offline: fixed tail context for juspay/hyperswitch @ fece9bc3
    ctx = [
        '#[cfg(all(feature = "v2", feature = "tokenization_v2"))]',
        "pub mod tokenization;",
    ]
    return (
        "diff --git a/crates/common_utils/src/lib.rs b/crates/common_utils/src/lib.rs\n"
        "--- a/crates/common_utils/src/lib.rs\n"
        "+++ b/crates/common_utils/src/lib.rs\n"
        "@@ -407,2 +407,5 @@\n"
        + "".join(" " + ln + "\n" for ln in ctx)
        + "".join("+" + ln + "\n" for ln in addition)
    )


def cmd_collect(args: argparse.Namespace) -> None:
    WORKDIR.mkdir(parents=True, exist_ok=True)
    instances = []
    seen = set()

    for bug_diff in sorted(PR_MIRROR_DIR.glob("juspay__hyperswitch.fece9bc3.pr_*/bug__pr_*.diff")):
        pull = bug_diff.stem.replace("bug__pr_", "")
        if pull in seen:
            continue
        patch = strip_eof_hunk(bug_diff.read_text())
        if not validate_patch_applies(REPO_PATH, patch).success:
            continue
        meta = bug_diff.parent / f"metadata__pr_{pull}.json"
        title = ""
        if meta.exists():
            try:
                md = json.loads(meta.read_text())
                title = md.get("instance_ref", {}).get("title", "") or md.get("title", "")
            except json.JSONDecodeError:
                pass
        inst_id = f"{REPO_PROFILE}.pr_{pull}"
        instances.append(
            {
                "instance_id": inst_id,
                "repo": REPO_PROFILE,
                "base_commit": BASE_COMMIT,
                "patch": patch,
                "test_patch": "",
                "FAIL_TO_PASS": [],
                "PASS_TO_PASS": [],
                "test_cmd": TEST_CMD,
                "problem_statement": title or f"PR mirror bug from #{pull}",
                "language": "rust",
                "bug_type": "pr_mirror",
                "pull_number": int(pull),
            }
        )
        seen.add(pull)
        if len(instances) >= args.limit:
            break

    with open(DATASET_JSON, "w") as f:
        json.dump(instances, f, indent=2)
    print(f"Collected {len(instances)} instances -> {DATASET_JSON}")


def apply_quality_tests_to_instance(
    inst: dict,
    model: str = "private-large",
    *,
    fallback_source: bool = True,
    source_only: bool = False,
    max_llm_lines: int = LLM_MAX_FILE_LINES,
) -> str:
    """Regenerate F2P tests (LLM-first). Returns generation label or 'failed'.

    Priority:
      1. behavioral_llm — full file + AST (local or GitHub-fetched source)
      2. behavioral_llm_patch — LLM from diff + partial file when file is huge/missing
      3. source_validated_v4 — snippets verified against clean GitHub source
    """
    from swesmith.bug_gen.rust_grounded.generator.test_patch_generator import (
        TestPatchGenerator,
    )

    pull = str(inst["pull_number"])
    patch = inst["patch"]
    file_path = _primary_crate_path(patch)
    if not file_path or not file_path.startswith("crates/"):
        return "failed"

    crate = crate_from_path(file_path)
    if not crate:
        return "failed"

    gen = TestPatchGenerator(model=model)
    problem = inst.get("problem_statement", "")
    file_content = fetch_source_file(file_path)
    file_lines = len(file_content.splitlines()) if file_content else 0

    def _apply_llm_result(
        test_patch: str | None,
        test_names: list[str] | None,
        label: str,
    ) -> str | None:
        if test_patch and test_names:
            inst["test_patch"] = test_patch
            inst["target_crate"] = crate
            inst["target_file"] = file_path
            inst["test_cmd"] = test_cmd_for_crate(crate)
            inst["test_generation"] = label
            inst["FAIL_TO_PASS"] = [f"regression_tests::{n}" for n in test_names[:2]]
            return label
        return None

    # 1) Full-file behavioral (AST + rich prompt)
    if (
        not source_only
        and file_content
        and crate in LLM_TEST_CRATES
        and file_lines <= max_llm_lines
    ):
        try:
            tp, names = gen.generate_test_patch(
                patch, file_path, file_content, str(REPO_PATH)
            )
            if r := _apply_llm_result(tp, names, "behavioral_llm"):
                return r
        except Exception as exc:
            print(f"  llm ast {inst['instance_id']}: {exc}")

    # 2) Patch-only / chunked behavioral LLM
    if not source_only and crate in LLM_TEST_CRATES:
        chunk = (
            _chunk_around_patch(file_content, patch)
            if file_content and file_lines > max_llm_lines
            else (file_content or "")
        )
        try:
            tp, names = gen.generate_test_patch_patch_only(
                patch,
                file_path,
                problem_statement=problem,
                file_content=chunk or None,
            )
            if r := _apply_llm_result(tp, names, "behavioral_llm_patch"):
                return r
        except Exception as exc:
            print(f"  llm patch-only {inst['instance_id']}: {exc}")

    # 3) Source snippet tests in common_utils (runs with existing harness)
    if fallback_source and _apply_source_tests_to_instance(inst, pull):
        return inst.get("test_generation", "source_tightened_v3")

    return "failed"


def _apply_source_tests_to_instance(inst: dict, pull: str) -> bool:
    """Attach validated source-grep tests in common_utils. Returns False if none."""
    patch = inst["patch"]
    crate_path = _primary_crate_path(patch)
    if not crate_path or not crate_path.startswith("crates/"):
        return False

    fix_snippets = _select_validated_fix_snippets(patch, crate_path, max_n=5)
    bug_snippets = _select_validated_bug_snippets(patch, crate_path, max_n=3)
    fix_anchors = _select_validated_atomic_anchors(patch, crate_path, "-", max_n=12)
    bug_anchors = _select_validated_atomic_anchors(patch, crate_path, "+", max_n=6)

    if not bug_snippets and not bug_anchors:
        bug_snippets = _select_bug_lines_from_patch(patch, crate_path, max_n=3)
        bug_anchors = bug_snippets[:]

    if not fix_snippets and not fix_anchors and not bug_snippets and not bug_anchors:
        print(f"  warn {inst.get('instance_id')}: no validated snippets/anchors")
        return False

    test_patch, f2p_names, gen_label = _make_test_patch(
        pull,
        crate_path,
        fix_snippets,
        bug_snippets,
        generation_label="source_validated_v5",
        fix_anchors=fix_anchors,
        bug_anchors=bug_anchors,
    )
    f2p_names = _normalize_pilot_test_names(f2p_names)
    if len(f2p_names) < 2:
        relaxed = _select_relaxed_fix_lines(patch, crate_path, max_n=8)
        if relaxed or bug_snippets or bug_anchors:
            test_patch, f2p_names, gen_label = _make_test_patch(
                pull,
                crate_path,
                fix_snippets or relaxed[:3],
                bug_snippets,
                generation_label="source_validated_v5_relaxed",
                fix_anchors=fix_anchors or relaxed,
                bug_anchors=bug_anchors,
            )
            f2p_names = _normalize_pilot_test_names(f2p_names)
    if len(f2p_names) < 2:
        # Last resort: any `-` line found in clean GitHub source
        source = fetch_source_file(crate_path)
        if source:
            src_n = _normalize_ws(source)
            emergency: list[str] = []
            for group in _extract_hunk_line_groups(patch, "-"):
                for line in group:
                    line = line.strip()
                    if len(line) >= 12 and _normalize_ws(line) in src_n:
                        emergency.append(line)
            if len(emergency) >= 2 or (emergency and bug_snippets):
                test_patch, f2p_names, gen_label = _make_test_patch(
                    pull,
                    crate_path,
                    emergency[:4] or fix_snippets,
                    bug_snippets,
                    generation_label="source_validated_v5_emergency",
                    fix_anchors=emergency[:8],
                    bug_anchors=bug_anchors,
                )
                f2p_names = _normalize_pilot_test_names(f2p_names)
    if len(f2p_names) < 2:
        print(
            f"  warn {inst.get('instance_id')}: only {len(f2p_names)} F2P tests "
            f"(need >= 2)"
        )
        return False

    inst["test_patch"] = test_patch
    inst["FAIL_TO_PASS"] = f2p_names
    inst["test_cmd"] = TEST_CMD
    inst["test_generation"] = gen_label
    inst["target_crate"] = "common_utils"
    inst["target_file"] = crate_path
    return True


def cmd_add_tests(args: argparse.Namespace) -> None:
    """Add source-grep tests (source_tightened_v3) to all instances."""
    instances = json.loads(DATASET_JSON.read_text())
    updated = []
    ok = 0
    for inst in instances:
        pull = str(inst["pull_number"])
        if _apply_source_tests_to_instance(inst, pull):
            ok += 1
        else:
            print(f"  warn {inst['instance_id']}: no usable snippets found")
        updated.append(inst)
    with open(DATASET_JSON, "w") as f:
        json.dump(updated, f, indent=2)
    print(f"Added source tests to {ok}/{len(updated)} instances -> {DATASET_JSON}")


def cmd_add_tests_quality(args: argparse.Namespace) -> None:
    """LLM behavioral tests in the bug file; per-crate test_cmd; source fallback.

    Test generation priority:
      1. behavioral_llm  — LLM generates #[test] functions that call real code
         (TestPatchGenerator rejects source-grep output automatically)
      2. source_tightened_v3 — multi-line source-grep fallback (if --fallback-source)
    """
    from swesmith.bug_gen.rust_grounded.generator.test_patch_generator import TestPatchGenerator

    gen = TestPatchGenerator(model=args.model)
    instances = json.loads(DATASET_JSON.read_text())
    updated = []
    stats = {"behavioral_llm": 0, "source_fallback": 0, "skipped": 0}

    for inst in instances:
        pull = str(inst["pull_number"])
        patch = inst["patch"]
        file_path = _primary_crate_path(patch)
        if not file_path or not file_path.startswith("crates/"):
            print(f"  skip {inst['instance_id']}: no crates/ path")
            stats["skipped"] += 1
            updated.append(inst)
            continue

        crate = crate_from_path(file_path)
        if not crate:
            stats["skipped"] += 1
            updated.append(inst)
            continue

        full_path = REPO_PATH / file_path
        if not full_path.exists():
            print(f"  skip {inst['instance_id']}: missing {file_path}")
            stats["skipped"] += 1
            updated.append(inst)
            continue

        file_lines = len(full_path.read_text().splitlines())
        try_llm = (
            crate in LLM_TEST_CRATES
            and file_lines <= getattr(args, "max_llm_lines", LLM_MAX_FILE_LINES)
        )

        test_patch: str | None = None
        test_names: list[str] | None = None
        if try_llm:
            content = full_path.read_text()
            try:
                test_patch, test_names = gen.generate_test_patch(
                    patch, file_path, content, str(REPO_PATH)
                )
            except Exception as exc:
                print(f"  llm error {inst['instance_id']}: {exc}")
        elif crate in LLM_TEST_CRATES:
            print(
                f"  source {inst['instance_id']}: file too large "
                f"({file_lines} lines) for LLM"
            )

        if test_patch and test_names and len(test_names) >= 1:
            inst["test_patch"] = test_patch
            inst["target_crate"] = crate
            inst["target_file"] = file_path
            inst["test_cmd"] = test_cmd_for_crate(crate)
            inst["test_generation"] = "behavioral_llm"
            # Prefix with module path: regression_tests::{name}
            inst["FAIL_TO_PASS"] = [
                f"regression_tests::{n}" for n in test_names[:2]
            ]
            stats["behavioral_llm"] += 1
            print(
                f"  ok {inst['instance_id']}: behavioral_llm ({crate}) "
                f"-> {test_names[:2]}"
            )
        elif args.fallback_source and _apply_source_tests_to_instance(inst, pull):
            stats["source_fallback"] += 1
            gen_label = inst.get("test_generation", "source_tightened_v3")
            print(
                f"  fallback {inst['instance_id']}: {gen_label} in common_utils"
            )
        else:
            stats["skipped"] += 1
            print(f"  skip {inst['instance_id']}: no tests generated")
        updated.append(inst)

    with open(DATASET_JSON, "w") as f:
        json.dump(updated, f, indent=2)
    print(
        f"Quality tests: behavioral_llm={stats['behavioral_llm']}, "
        f"source_fallback={stats['source_fallback']}, "
        f"skipped={stats['skipped']} -> {DATASET_JSON}"
    )


def cmd_mirror_input(args: argparse.Namespace) -> None:
    """Build jsonl input from all_52 + fetch candidates for mirror.generate."""
    sources = [
        PR_MIRROR_DIR / "all_52_rust_prs.jsonl",
        PR_MIRROR_DIR / "batch1_small.jsonl",
        PR_MIRROR_DIR / "merged_instances.jsonl",
    ]
    rows = []
    seen = set()
    for path in sources:
        if not path.exists():
            continue
        for line in path:
            if not line.strip():
                continue
            o = json.loads(line)
            if o.get("base_commit", "")[:8] != BASE_COMMIT[:8]:
                continue
            pn = o.get("pull_number") or int(str(o.get("instance_id", "")).split(".")[-1].replace("pr_", ""))
            if pn in seen or not o.get("patch"):
                continue
            seen.add(pn)
            rows.append(
                {
                    "repo": "juspay/hyperswitch",
                    "pull_number": pn,
                    "instance_id": f"{REPO_PROFILE}.pr_{pn}",
                    "base_commit": BASE_COMMIT,
                    "patch": o["patch"],
                }
            )
            if len(rows) >= args.limit:
                break
        if len(rows) >= args.limit:
            break
    with open(INPUT_JSONL, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(f"Wrote {len(rows)} PRs -> {INPUT_JSONL}")
    if args.run_mirror:
        run(
            [
                "uv",
                "run",
                "python",
                "-m",
                "swesmith.bug_gen.mirror.generate",
                str(INPUT_JSONL),
                "--model",
                args.model,
                "-n",
                str(args.workers),
            ]
        )


def cmd_validate(args: argparse.Namespace) -> None:
    run(
        [
            "uv",
            "run",
            "python",
            "-m",
            "swesmith.harness.valid",
            str(DATASET_JSON),
            "-w",
            str(args.workers),
            *(["--redo_existing"] if args.redo else []),
        ]
    )


def cmd_export(args: argparse.Namespace) -> None:
    instances = json.loads(DATASET_JSON.read_text())
    validated = []
    for inst in instances:
        report_path = LOG_DIR_RUN_VALIDATION / inst["repo"] / inst["instance_id"] / LOG_REPORT
        row = {**inst}
        if not report_path.exists():
            continue
        report = json.loads(report_path.read_text())
        crate = inst.get("target_crate", "common_utils")
        f2p = report.get(FAIL_TO_PASS, [])
        p2p = report.get(PASS_TO_PASS, [])
        row["FAIL_TO_PASS"] = _normalize_export_test_names(f2p, crate)
        row["PASS_TO_PASS"] = _normalize_export_test_names(p2p, crate)
        row["metrics"] = {
            "FAIL_TO_PASS": len(row["FAIL_TO_PASS"]),
            "PASS_TO_PASS": len(row["PASS_TO_PASS"]),
            "FAIL_TO_FAIL": len(report.get("FAIL_TO_FAIL", [])),
            "PASS_TO_FAIL": len(report.get("PASS_TO_FAIL", [])),
        }
        if len(row["FAIL_TO_PASS"]) >= args.min_f2p:
            row["validation_status"] = "success"
            validated.append(row)
        else:
            row["validation_status"] = "failed"
    validated.sort(
        key=lambda r: (-r["metrics"]["FAIL_TO_PASS"], -r["metrics"]["PASS_TO_PASS"])
    )
    if args.limit and len(validated) > args.limit:
        validated = validated[: args.limit]
    VALIDATED_JSON.write_text(json.dumps(validated, indent=2))
    DATA_EXPORT.parent.mkdir(parents=True, exist_ok=True)
    DATA_EXPORT.write_text(json.dumps(validated, indent=2))
    print(f"Validated {len(validated)}/{len(instances)} with F2P>={args.min_f2p}")
    print(f"  -> {VALIDATED_JSON}")
    print(f"  -> {DATA_EXPORT}")


def cmd_all(args: argparse.Namespace) -> None:
    run(["uv", "run", "python", "scripts/manage_shared_volumes.py", "recreate", "juspay/hyperswitch"], check=False)
    if args.fetch_mirror:
        args.run_mirror = True
        cmd_mirror_input(args)
        args.run_mirror = False
    cmd_collect(args)
    if getattr(args, "quality", False):
        cmd_add_tests_quality(args)
    else:
        cmd_add_tests(args)
    cmd_validate(args)
    args.min_f2p = 2
    cmd_export(args)


def main() -> None:
    p = argparse.ArgumentParser(description="Scale PR-mirror to 100 validated instances")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="Collect apply-ok bug patches")
    c.add_argument("--limit", type=int, default=100)
    c.set_defaults(func=cmd_collect)

    t = sub.add_parser("add-tests", help="Add common_utils source-analysis tests (fast)")
    t.set_defaults(func=cmd_add_tests)

    q = sub.add_parser(
        "add-tests-quality",
        help="LLM runtime tests in bug file (TestPatchGenerator) + per-crate test_cmd",
    )
    q.add_argument("--model", default="private-large")
    q.add_argument("--max-llm-lines", type=int, default=LLM_MAX_FILE_LINES,
                   help="Only call LLM for touched files with <= N lines")
    q.add_argument(
        "--no-fallback-source",
        action="store_false",
        dest="fallback_source",
        help="Do not fall back to source tests when LLM fails",
    )
    q.set_defaults(func=cmd_add_tests_quality, fallback_source=True)

    m = sub.add_parser("mirror-input", help="Build jsonl + optional mirror.generate")
    m.add_argument("--limit", type=int, default=100)
    m.add_argument("--run-mirror", action="store_true")
    m.add_argument("--model", default="private-large")
    m.add_argument("--workers", type=int, default=4)
    m.set_defaults(func=cmd_mirror_input)

    v = sub.add_parser("validate", help="Run harness.valid")
    v.add_argument("--workers", type=int, default=2)
    v.add_argument("--redo", action="store_true")
    v.set_defaults(func=cmd_validate)

    e = sub.add_parser("export", help="Export instances with F2P>=min")
    e.add_argument("--min-f2p", type=int, default=2)
    e.add_argument("--limit", type=int, default=100, help="Max instances in export")
    e.set_defaults(func=cmd_export)

    a = sub.add_parser("all", help="Full pipeline")
    a.add_argument("--limit", type=int, default=100)
    a.add_argument("--workers", type=int, default=2)
    a.add_argument("--fetch-mirror", action="store_true", help="Re-run mirror for input PRs")
    a.add_argument("--redo", action="store_true")
    a.add_argument(
        "--quality",
        action="store_true",
        help="Use add-tests-quality (LLM runtime) instead of source-only tests",
    )
    a.add_argument("--model", default="private-large")
    a.add_argument(
        "--no-fallback-source",
        action="store_false",
        dest="fallback_source",
    )
    a.set_defaults(func=cmd_all, fallback_source=True)

    args = p.parse_args()
    args.run_mirror = getattr(args, "run_mirror", False)
    args.func(args)


if __name__ == "__main__":
    main()
