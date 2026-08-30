"""Generate runtime behavioral bun:test patches for xyne PR-mirror instances.

Design rule (same as rust TestPatchGenerator):
- Tests MUST call real exported functions and assert runtime outputs/errors.
- NEVER read source files as text (no readFileSync source-grep, no .includes on source).
- Tests FAIL on buggy tree (base + bug patch), PASS on clean tree (base only).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import requests

from swesmith.bug_gen.xyne.test_patch_generator_utils import (
    ENV_PREFIX,
    build_test_cmd,
    changed_functions,
    create_unified_diff,
    extract_exported_functions,
    extract_hunk_context,
    make_test_path,
    primary_file,
    slugify,
)


@dataclass
class BugAnalysis:
    affected_function: str
    removed_lines: list[str] = field(default_factory=list)
    added_lines: list[str] = field(default_factory=list)
    bug_type: str = "logic_changed"
    description: str = ""


def call_llm(prompt: str, model: str | None = None, max_retries: int = 3) -> str:
    lite_llm_url = os.getenv("LITE_LLM_URL", "http://localhost:4000").rstrip("/")
    api_key = (
        os.getenv("LITE_LLM_API_KEY")
        or os.getenv("ANTHROPIC_API_KEY")
        or os.getenv("OPENAI_API_KEY")
    )
    if not api_key:
        raise ValueError("No LLM API key found (LITE_LLM_API_KEY / OPENAI_API_KEY)")

    model = model or os.getenv("LITE_LLM_MODEL", "private-large")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = requests.post(
                f"{lite_llm_url}/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "max_tokens": 8000,
                    "temperature": 0.1,
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=180,
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"LLM call failed after {max_retries} attempts: {last_err}")


def analyze_bug_patch(bug_patch: str, file_content: str) -> BugAnalysis | None:
    removed: list[str] = []
    added: list[str] = []
    for line in bug_patch.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            text = line[1:].strip()
            if text and not text.startswith("//") and len(text) > 4:
                removed.append(text)
        elif line.startswith("+") and not line.startswith("+++"):
            text = line[1:].strip()
            if text and not text.startswith("//") and len(text) > 4:
                added.append(text)

    funcs = changed_functions(bug_patch)
    exports = extract_exported_functions(file_content)
    affected = funcs[0] if funcs else (exports[0] if exports else Path(primary_file(bug_patch) or "m").stem)

    removed_text = " ".join(removed)
    if any("export" in r and "function" in r for r in removed):
        bug_type = "function_deleted"
    elif "throw " in removed_text or "?." in removed_text:
        bug_type = "error_handling_removed"
    elif re.search(r"\bif\s*\(", removed_text):
        bug_type = "guard_removed"
    elif "return " in removed_text:
        bug_type = "return_changed"
    else:
        bug_type = "logic_changed"

    return BugAnalysis(
        affected_function=affected,
        removed_lines=removed[:12],
        added_lines=added[:8],
        bug_type=bug_type,
        description=f"{bug_type} in {affected}",
    )


def _format_diff_lines(lines: list[str], label: str) -> str:
    if not lines:
        return f"(none)"
    return "\n".join(f"  - {ln}" for ln in lines[:10])


def build_prompt(
    bug_patch: str,
    file_path: str,
    file_content: str,
    analysis: BugAnalysis,
    pr_title: str,
) -> str:
    rel_path = file_path.removeprefix("server/")
    hunk_context = extract_hunk_context(file_content, bug_patch, window=80)
    exports = extract_exported_functions(file_content)[:8]
    test_path = make_test_path(file_path, analysis.affected_function, 0)
    import_hint = Path(test_path).parent

    return f"""You are a TypeScript testing expert for the xyne server (Bun runtime).

## CRITICAL DIRECTION
The BUG PATCH *introduces* a bug when applied to clean code.
- Your tests must **PASS** on the original (clean) code.
- Your tests must **FAIL** after the bug patch is applied.
- Exercise **runtime behavior** by calling real exported functions.

## FORBIDDEN (instant rejection)
- Reading source files with readFileSync/fs to grep for strings
- Asserting source code contains specific lines from the patch
- Tests that only check `typeof fn === "function"` or export existence
- Network calls without mocking fetch

## PR TITLE
{pr_title}

## TARGET
- File: `{file_path}`
- Primary function: `{analysis.affected_function}`
- Bug type: `{analysis.bug_type}`
- Other exports in file: {", ".join(exports) or "(none)"}

## LINES REMOVED BY BUG PATCH (present in clean code, absent after bug)
{_format_diff_lines(analysis.removed_lines, "removed")}

## LINES ADDED BY BUG PATCH (only in buggy code)
{_format_diff_lines(analysis.added_lines, "added")}

## CODE CONTEXT (around the change)
```typescript
{hunk_context}
```

## BUG PATCH
```diff
{chr(10).join(bug_patch.splitlines()[:100])}
```

## REQUIREMENTS
1. `import {{ describe, it, expect, mock }} from "bun:test"`
2. Register `mock.module()` for heavy deps BEFORE dynamic imports:
   - `../../db` or `../db` (drizzle chain: select/from/where/limit returning [])
   - `../../logger` or nearby logger path
   - `../../config` with minimal defaults
   - mock `globalThis.fetch` if the function uses HTTP
3. Dynamic import the module under test after mocks:
   `const mod = await import("<relative_path_to_{rel_path}>");`
4. Write **3-4 F2P tests** in `describe("{rel_path}::{analysis.affected_function}", ...)`
   - Call `{analysis.affected_function}` with realistic inputs
   - Assert return values, thrown errors, or observable side effects
   - Each test must detect the specific regression from the bug type
5. Write **1-2 P2P tests** for a sibling export that is unrelated to the bug
6. Test file location: `server/tests/pr_mirror/...` — use correct relative imports
7. Async functions: use `await` and `async` test bodies

## BUG TYPE GUIDANCE
- function_deleted: call the deleted function; clean code returns/works, buggy throws or is undefined
- guard_removed: input that triggered the guard should throw/error on buggy code
- return_changed: assert concrete return shape/value that differs with the bug
- error_handling_removed: operation that should error gracefully on clean code
- logic_changed: assert output differs for an input that hits the changed branch

## OUTPUT
Return ONLY a complete TypeScript test file in a ```typescript code block.
"""


def extract_ts_from_response(response: str) -> str | None:
    for marker in ("```typescript", "```ts", "```"):
        if marker in response:
            start = response.find(marker) + len(marker)
            end = response.find("```", start)
            if end > start:
                return response[start:end].strip()
    if "describe(" in response and "it(" in response:
        return response.strip()
    return None


def is_source_grep_test(source: str) -> bool:
    """Reject tests that inspect source text instead of runtime behavior."""
    bad_patterns = [
        r"readFileSync\s*\(",
        r"readSource\s*\(",
        r"\.includes\s*\(\s*needle",
        r"fix_marker",
        r"bug_marker",
        r"normalize\s*\(\s*readSource",
        r"source\.includes",
        r"SRC\s*=\s*join",
    ]
    return any(re.search(p, source) for p in bad_patterns)


def parse_test_names_fixed(test_source: str, file_path: str, primary_fn: str) -> tuple[list[str], list[str]]:
    f2p: list[str] = []
    p2p: list[str] = []
    current_suite = ""
    rel_path = file_path.removeprefix("server/")

    for line in test_source.splitlines():
        m = re.search(r'describe\(\s*["\']([^"\']+)["\']', line)
        if m:
            current_suite = m.group(1)
            continue
        m = re.search(r'\bit\(\s*["\']([^"\']+)["\']', line)
        if not (m and current_suite):
            continue
        name = f"{current_suite} > {m.group(1)}"
        is_p2p = "module_integrity" in current_suite or (
            f"::{primary_fn}" not in current_suite and "::" in current_suite
        )
        if is_p2p and primary_fn not in current_suite:
            p2p.append(name)
        else:
            f2p.append(name)
    return f2p[:6], p2p[:4]


class XyneTestPatchGenerator:
    def __init__(self, model: str | None = None):
        self.model = model or os.getenv("LITE_LLM_MODEL", "private-large")

    def generate(
        self,
        bug_patch: str,
        file_content: str,
        pull_number: int,
        pr_title: str = "",
    ) -> tuple[str | None, list[str], list[str], str | None]:
        file_path = primary_file(bug_patch)
        if not file_path:
            return None, [], [], None

        analysis = analyze_bug_patch(bug_patch, file_content)
        if not analysis:
            return None, [], [], None

        prompt = build_prompt(bug_patch, file_path, file_content, analysis, pr_title)

        try:
            response = call_llm(prompt, model=self.model)
        except Exception:
            return None, [], [], None

        test_source = extract_ts_from_response(response)
        if not test_source or "describe(" not in test_source:
            return None, [], [], None

        if is_source_grep_test(test_source):
            return None, [], [], None

        # Reject trivial export-only tests
        if test_source.count("toBeDefined()") >= 3 and "expect(" in test_source:
            non_trivial = sum(
                1
                for pat in ("toEqual(", "toThrow", "rejects", "mock", "await fn(", "await mod.")
                if pat in test_source
            )
            if non_trivial < 1:
                return None, [], [], None

        test_path = make_test_path(file_path, analysis.affected_function, pull_number)
        test_patch = create_unified_diff(test_path, test_source)
        f2p, p2p = parse_test_names_fixed(test_source, file_path, analysis.affected_function)
        if len(f2p) < 2:
            return None, [], [], None

        test_cmd = build_test_cmd([test_path])
        return test_patch, f2p, p2p, test_cmd
