"""Build sanitized, accurate LLM context for synthetic GitHub issue generation."""

from __future__ import annotations

import re
from pathlib import Path

from swebench.harness.constants import FAIL_TO_PASS

# Synthetic PR-mirror regression tests — never show to issue LLM
_SYNTHETIC_TEST_MARKERS = (
    "pilot_pr_",
    "test_fix_present",
    "test_bug_absent",
    "test_fix_anchor",
    "test_regression_snippet",
    "test_source_file_readable",
    "Expected fix code present",
    "Bug-only code must not appear",
)

# Unrelated flaky/unit failures in common_utils harness runs
_UNRELATED_FAILURE_MARKERS = (
    "test_rsa_pss_sha256",
    "Failed to read private key",
    "crypto::crypto_tests",
)


def _domain_from_path(file_path: str) -> str:
    """Human-readable domain hint without exposing full paths in the issue output."""
    p = file_path.replace("\\", "/")
    if "/connectors/" in p:
        m = re.search(r"/connectors/([^/]+)/", p)
        name = m.group(1) if m else "payment connector"
        return f"payment connector integration ({name})"
    if "/router/" in p:
        return "payment router / orchestration"
    if "/analytics/" in p:
        return "analytics / reporting"
    if "/payment_methods/" in p:
        return "payment methods configuration"
    if "unified_connector" in p:
        return "unified connector service / payment method mapping"
    crate = re.search(r"crates/([^/]+)/", p)
    if crate:
        return f"{crate.group(1).replace('_', ' ')} module"
    return "payment processing core"


def build_bug_patch_summary(patch: str, max_items: int = 12) -> str:
    """
    Summarize what the BUG PATCH does when applied to the clean repository.

    In SWE-smith PR-mirror instances the patch INTRODUCES the bug:
      '-' lines = removed from clean → missing/broken in buggy build
      '+' lines = added in buggy build → incorrect behavior introduced
    """
    if not patch or not patch.strip():
        return "No patch content available."

    removed: list[str] = []
    added: list[str] = []
    files: list[str] = []

    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            files.append(line[6:].strip())
        elif line.startswith("-") and not line.startswith("---"):
            text = line[1:].strip()
            if text and not text.startswith("//") and len(text) >= 8:
                removed.append(text)
        elif line.startswith("+") and not line.startswith("+++"):
            text = line[1:].strip()
            if text and not text.startswith("//") and len(text) >= 8:
                added.append(text)

    lines = [
        "## Bug Patch Summary (for your understanding only — do NOT quote file paths or identifiers in the issue)",
        "",
        "The following diff is applied to the **clean** repository to **introduce** the bug.",
        "",
    ]
    if files:
        domains = sorted({_domain_from_path(f) for f in files})
        lines.append(f"**Affected areas:** {', '.join(domains)}")
        lines.append("")

    if removed:
        lines.append(
            "### Removed from correct code (broken / missing after bug — likely user-visible regressions)"
        )
        for item in removed[:max_items]:
            lines.append(f"- `{item[:200]}{'...' if len(item) > 200 else ''}`")
        if len(removed) > max_items:
            lines.append(f"- ... and {len(removed) - max_items} more removed lines")
        lines.append("")

    if added:
        lines.append(
            "### Introduced in buggy code (incorrect behavior — may cause wrong API/connector responses)"
        )
        for item in added[:max_items]:
            lines.append(f"- `{item[:200]}{'...' if len(item) > 200 else ''}`")
        if len(added) > max_items:
            lines.append(f"- ... and {len(added) - max_items} more added lines")
        lines.append("")

    if not removed and not added:
        lines.append("No substantive line changes detected in patch hunks.")

    return "\n".join(lines)


def sanitize_test_output(raw: str, instance: dict | None = None) -> str:
    """
    Remove synthetic regression-test noise; keep only user-relevant failure signals.
    """
    if not raw or not raw.strip():
        return _fallback_validation_summary(instance)

    kept: list[str] = []
    in_failures_block = False
    failure_names: list[str] = []

    for line in raw.splitlines():
        lower = line.lower()
        if any(m in line for m in _SYNTHETIC_TEST_MARKERS):
            continue
        if any(m in line for m in _UNRELATED_FAILURE_MARKERS):
            continue
        if "panicked at crates/common_utils/src/pilot" in line:
            continue
        if re.search(r"thread 'pilot_pr_", line):
            continue
        if "cargo test -p common_utils" in line and "Compiling" not in line:
            continue

        if line.strip() == "failures:":
            in_failures_block = True
            continue
        if in_failures_block:
            name = line.strip()
            if not name:
                in_failures_block = False
            elif not any(m in name for m in _SYNTHETIC_TEST_MARKERS):
                if "::" in name:
                    failure_names.append(name.split("::")[-1])
                else:
                    failure_names.append(name)
            continue

        if "test result: FAILED" in line or "error: test failed" in lower:
            kept.append(line.strip())
        elif "error[" in line or "error:" in lower:
            if "pilot_pr" not in line:
                kept.append(line.strip()[:300])

    parts = ["## Validation signal (buggy build vs clean expectations)", ""]
    if instance:
        n_f2p = len(instance.get(FAIL_TO_PASS, []))
        target = instance.get("target_file", "")
        if target:
            parts.append(f"- **Domain:** {_domain_from_path(target)}")
        parts.append(
            f"- **Regression scope:** {n_f2p} behavioral check(s) pass on clean but fail after the bug patch."
        )
    if failure_names:
        parts.append(
            "- **Failure categories:** internal regression checks detected incorrect/missing behavior "
            f"({len(failure_names)} failing check(s))."
        )
    if kept:
        parts.append("")
        parts.append("### Relevant error excerpts")
        parts.extend(f"- {ln}" for ln in kept[:15])
    elif not failure_names:
        parts.append(
            "- Automated checks confirm behavioral divergence between clean and buggy builds "
            "(synthetic unit-test details omitted)."
        )

    return "\n".join(parts)


def _fallback_validation_summary(instance: dict | None) -> str:
    if not instance:
        return "No validation output available."
    n = len(instance.get(FAIL_TO_PASS, []))
    target = instance.get("target_file", "")
    domain = _domain_from_path(target) if target else "payment processing"
    return (
        f"## Validation signal\n\n"
        f"- **Domain:** {domain}\n"
        f"- **Regression scope:** {n} behavioral check(s) pass on clean but fail on the buggy build.\n"
        f"- Detailed test logs omitted; infer symptoms from the bug patch and semantic context."
    )


def build_regression_hints(instance: dict) -> list[str]:
    """
    High-level behavioral hints for the LLM — no test source code or identifiers.
    """
    hints: list[str] = []
    target = instance.get("target_file", "")
    if target:
        hints.append(
            f"Primary affected area: {_domain_from_path(target)} "
            f"(internal path omitted from issue text)."
        )

    f2p = instance.get(FAIL_TO_PASS, [])
    if f2p:
        hints.append(
            f"{len(f2p)} regression check(s) distinguish the buggy build from the correct build."
        )

    patch = instance.get("patch", "")
    if patch:
        removed = sum(
            1
            for ln in patch.splitlines()
            if ln.startswith("-") and not ln.startswith("---") and len(ln.strip()) > 3
        )
        added = sum(
            1
            for ln in patch.splitlines()
            if ln.startswith("+") and not ln.startswith("+++") and len(ln.strip()) > 3
        )
        if removed:
            hints.append(
                f"The bug removes or alters ~{removed} line(s) of correct logic — expect missing features or wrong branches."
            )
        if added:
            hints.append(
                f"The bug introduces ~{added} line(s) of incorrect logic — expect wrong defaults, placeholders, or bad mappings."
            )

    pr_title = instance.get("problem_statement", "")
    if pr_title and not pr_title.startswith("PR mirror bug"):
        hints.append(f"Original change context (for domain only): {pr_title[:400]}")

    pull = instance.get("pull_number")
    if pull:
        hints.append(f"Derived from merged PR #{pull} (fix inverted to synthesize bug).")

    if not hints:
        hints.append("Infer user-visible symptoms from the bug patch and semantic analysis.")

    return hints


def build_full_ast_context(patch: str, semantic_markdown: str) -> str:
    """Combine patch summary + semantic diff for maximum LLM understanding."""
    summary = build_bug_patch_summary(patch)
    return f"{summary}\n\n{semantic_markdown}"
