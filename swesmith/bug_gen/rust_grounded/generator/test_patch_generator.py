"""Test patch generator using AST analysis and LLM.

Generates test patches that detect introduced bugs. The key insight is that
the pipeline generates patches that INTRODUCE bugs (not fix them), so the
prompt must be explicit about direction so assertions are correct:
- Test should FAIL when the bug patch is applied
- Test should PASS on the original (unmodified) code

Design principle: tests must be BEHAVIORAL (exercise runtime logic), never
source-grep (reading source files as text to check string presence). Source-grep
tests are trivially solved by any model that reads the bug patch.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from litellm import completion

# Project .env — override=True so shell exports do not shadow .env
_env_path = Path(__file__).resolve().parents[4] / ".env"
load_dotenv(_env_path, override=True)
from tree_sitter import Language, Parser
import tree_sitter_rust
from unidiff import PatchSet


@dataclass
class FunctionInfo:
    """Information about a function extracted from AST."""
    name: str
    params: List[str]
    return_type: Optional[str]
    is_async: bool
    is_pub: bool
    start_line: int
    end_line: int
    signature: str


@dataclass
class BugPattern:
    """Detected bug pattern from a patch."""
    bug_type: str
    affected_function: str
    changed_lines: List[int]
    description: str
    original_lines: List[str]
    buggy_lines: List[str]
    # Deletion-specific metadata
    deleted_enum_variants: List[str] = field(default_factory=list)
    deleted_function_calls: List[str] = field(default_factory=list)
    is_pure_deletion: bool = False  # True when patch only removes lines


class TestPatchGenerator:
    """Generate test patches that detect bugs introduced by bug patches."""

    def __init__(self, model: str | None = None):
        self.model = model or os.getenv("LITE_LLM_MODEL", "private-large")
        self.api_key = os.getenv("LITE_LLM_API_KEY", "") or os.getenv("OPENAI_API_KEY", "")
        self.api_base = (os.getenv("LITE_LLM_URL", "") or os.getenv("OPENAI_API_BASE", "")).rstrip("/")
        self._parser = None

    @property
    def parser(self) -> Parser:
        """Lazy-initialize tree-sitter parser."""
        if self._parser is None:
            language = Language(tree_sitter_rust.language())
            self._parser = Parser(language)
        return self._parser

    def generate_test_patch(
        self,
        bug_patch: str,
        file_path: str,
        file_content: str,
        repo_path: str = "",
    ) -> Tuple[Optional[str], Optional[List[str]]]:
        """Generate a behavioral test patch for a given bug patch.

        Args:
            bug_patch: The unified diff that introduces a bug.
            file_path: Path to the file being modified (relative to repo root).
            file_content: Current content of the file.
            repo_path: Path to the repository root (unused, kept for interface compat).

        Returns:
            (test_patch, test_names) or (None, None) on failure.
            test_names are the bare function names (no module prefix).
        """
        # Parse file with tree-sitter
        functions = self._extract_functions(file_content)
        if not functions:
            return None, None

        # Analyze bug patch to detect pattern and extract original/buggy lines
        bug_pattern = self._analyze_bug_patch(bug_patch, functions)
        if not bug_pattern:
            return None, None

        # Find relevant functions near the change
        patch_line = bug_pattern.changed_lines[0] if bug_pattern.changed_lines else 1
        relevant_funcs = self._find_relevant_functions(functions, patch_line)

        # Get focused context around bug location
        file_chunk = self._chunk_file_by_context(file_content, patch_line)

        # Classify bug type for additional prompt guidance
        bug_type = self._classify_bug_type(
            bug_pattern.original_lines, bug_pattern.buggy_lines
        )

        # Build prompt — deletion vs modification diverges here
        prompt = self._build_prompt(
            bug_pattern, relevant_funcs, file_chunk, file_path, bug_patch, bug_type
        )

        # Call LLM
        test_code = self._call_llm_for_test(prompt)
        if not test_code:
            return None, None

        # Reject source-grep tests before they make it into the dataset
        if self._is_source_grep_test(test_code):
            print("  Rejected: LLM generated source-grep test (forbidden)")
            return None, None

        test_names = self._extract_test_names(test_code)
        if not test_names:
            return None, None

        # Create unified diff for test patch
        test_patch = self._create_test_patch(file_path, file_content, test_code)
        if not test_patch:
            return None, None

        return test_patch, test_names

    def generate_test_patch_patch_only(
        self,
        bug_patch: str,
        file_path: str,
        problem_statement: str = "",
        file_content: str | None = None,
    ) -> Tuple[Optional[str], Optional[List[str]]]:
        """Generate behavioral tests using only the bug patch (+ optional partial file).

        Use when the full source file is unavailable or too large for AST parsing.
        """
        bug_pattern = self._analyze_bug_patch(bug_patch, [])
        if not bug_pattern:
            bug_pattern = BugPattern(
                bug_type="unknown",
                affected_function="unknown",
                changed_lines=[1],
                description="Patch-only analysis",
                original_lines=[],
                buggy_lines=[],
            )
            for line in bug_patch.splitlines():
                if line.startswith("-") and not line.startswith("---"):
                    bug_pattern.original_lines.append(line[1:])
                elif line.startswith("+") and not line.startswith("+++"):
                    bug_pattern.buggy_lines.append(line[1:])
            bug_pattern.is_pure_deletion = (
                len(bug_pattern.original_lines) > 0 and len(bug_pattern.buggy_lines) == 0
            )
            bug_pattern.deleted_enum_variants = self._extract_deleted_enum_variants(
                bug_pattern.original_lines
            )

        chunk = ""
        if file_content:
            lines = file_content.splitlines()
            chunk = "\n".join(lines[: min(400, len(lines))])

        bug_type = self._classify_bug_type(
            bug_pattern.original_lines, bug_pattern.buggy_lines
        )
        prompt = self._build_patch_only_prompt(
            bug_pattern, file_path, bug_patch, bug_type, chunk, problem_statement
        )
        test_code = self._call_llm_for_test(prompt)
        if not test_code or self._is_source_grep_test(test_code):
            return None, None

        test_names = self._extract_test_names(test_code)
        if not test_names:
            return None, None

        # Need file_content for diff line numbers; use minimal stub if missing
        base_content = file_content or "// patch-only generation\n"
        test_patch = self._create_test_patch(file_path, base_content, test_code)
        return test_patch, test_names

    def _build_patch_only_prompt(
        self,
        bug_pattern: BugPattern,
        file_path: str,
        patch_text: str,
        bug_type: str,
        file_chunk: str,
        problem_statement: str,
    ) -> str:
        """LLM prompt when we only have the unified diff, not full AST context."""
        code_diff = self._format_original_vs_buggy(bug_pattern)
        ps = f"\n## ISSUE DESCRIPTION\n{problem_statement[:1200]}\n" if problem_statement else ""
        chunk_sec = (
            f"\n## PARTIAL FILE CONTEXT\n```rust\n{file_chunk[:2500]}\n```\n"
            if file_chunk
            else ""
        )
        variants = ""
        if bug_pattern.deleted_enum_variants:
            variants = "\nDeleted enum/match variants:\n" + "\n".join(
                f"- `{v}`" for v in bug_pattern.deleted_enum_variants
            )

        return f"""You are a Rust testing expert. Generate behavioral unit tests for a bug introduced by this patch.

**CRITICAL**: The patch INTRODUCES a bug. Tests must FAIL on buggy code and PASS on the original correct code.
File: `{file_path}`
Bug type: {bug_type}
{variants}
{ps}
{chunk_sec}
## BUG PATCH
```diff
{patch_text[:3000]}
```

{code_diff}

{self._BEHAVIORAL_RULES}

## YOUR TASK
Write TWO `#[test]` functions that:
1. Import types/functions from the module under test (`use super::*;` or explicit paths)
2. Exercise the code path affected by the patch with realistic inputs
3. Assert correct behavior (so tests fail when the bug is present)

If the bug deleted match arms, construct the deleted enum variants and call the affected function.
If the bug changed a value or condition, use inputs where the wrong branch produces a detectably wrong result.

## OUTPUT FORMAT
Return ONLY a ```rust code block with 2 `#[test]` functions (no mod wrapper).
"""

    # ------------------------------------------------------------------
    # AST parsing
    # ------------------------------------------------------------------

    def _extract_functions(self, file_content: str) -> List[FunctionInfo]:
        """Parse file with tree-sitter and extract function information."""
        try:
            tree = self.parser.parse(file_content.encode("utf-8"))
            source = file_content.encode("utf-8")
            functions: List[FunctionInfo] = []
            self._traverse_for_functions(tree.root_node, source, functions)
            return functions
        except Exception as e:
            print(f"  AST parsing failed: {e}")
            return []

    def _traverse_for_functions(self, node, source: bytes, functions: List[FunctionInfo]):
        """Recursively traverse AST to find function definitions."""
        if node.type == "function_item":
            info = self._extract_function_info(node, source)
            if info:
                functions.append(info)
        for child in node.children:
            self._traverse_for_functions(child, source, functions)

    def _extract_function_info(self, node, source: bytes) -> Optional[FunctionInfo]:
        """Extract detailed information from a function AST node."""
        name = None
        params: List[str] = []
        return_type = None
        is_async = False
        is_pub = False

        for child in node.children:
            if child.type == "visibility_modifier":
                vis_text = self._node_text(child, source)
                if "pub" in vis_text:
                    is_pub = True
            elif child.type == "function_modifiers":
                mods = self._node_text(child, source)
                if "async" in mods:
                    is_async = True
            elif child.type == "identifier":
                name = self._node_text(child, source)
            elif child.type == "parameters":
                params = self._extract_parameters(child, source)
            elif child.type == "return_type":
                return_type = self._node_text(child, source).replace("->", "").strip()

        if not name:
            return None

        signature = self._node_text(node, source).split("{")[0].strip()

        return FunctionInfo(
            name=name,
            params=params,
            return_type=return_type,
            is_async=is_async,
            is_pub=is_pub,
            start_line=node.start_point[0],
            end_line=node.end_point[0],
            signature=signature,
        )

    def _extract_parameters(self, params_node, source: bytes) -> List[str]:
        """Extract parameter strings from a parameters node."""
        params: List[str] = []
        for child in params_node.children:
            if child.type in ("parameter", "self_parameter"):
                params.append(self._node_text(child, source).strip())
        return params

    @staticmethod
    def _node_text(node, source: bytes) -> str:
        """Extract text from an AST node."""
        return source[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")

    # ------------------------------------------------------------------
    # Patch analysis
    # ------------------------------------------------------------------

    def _analyze_bug_patch(
        self, patch_text: str, functions: List[FunctionInfo]
    ) -> Optional[BugPattern]:
        """Analyze a bug patch to detect the bug pattern and extract original/buggy lines."""
        try:
            patch = PatchSet(patch_text)
        except Exception as e:
            print(f"  Patch parse failed: {e}")
            return None

        all_original: List[str] = []
        all_buggy: List[str] = []
        changed_function = None
        first_hunk_start = 1

        for file in patch:
            for hunk in file:
                original_lines: List[str] = []
                buggy_lines: List[str] = []
                added_error_handling = False
                added_validation = False
                removed_guard = False

                for line in hunk:
                    line_text = line.value
                    if line.is_removed:
                        original_lines.append(line_text)
                        all_original.append(line_text)
                        if any(
                            x in line_text
                            for x in ["if ", "guard", "check", "validate", "verify"]
                        ):
                            removed_guard = True
                    elif line.is_added:
                        buggy_lines.append(line_text)
                        all_buggy.append(line_text)
                        if any(
                            x in line_text
                            for x in [".map_err(", ".ok_or(", "?;", "change_context("]
                        ):
                            added_error_handling = True
                        if any(
                            x in line_text
                            for x in ["if let", ".is_none()", ".is_some()", ".is_empty()"]
                        ):
                            added_validation = True

                if changed_function is None:
                    first_hunk_start = hunk.source_start
                    for func in functions:
                        if func.start_line <= hunk.source_start <= func.end_line:
                            changed_function = func.name
                            break

        if not changed_function and functions:
            changed_function = functions[0].name

        # Determine bug type label
        is_pure_deletion = len(all_original) > 0 and len(all_buggy) == 0
        if removed_guard:
            bug_type = "removed_guard"
        elif is_pure_deletion:
            bug_type = "deleted_code"
        elif added_error_handling:
            bug_type = "missing_error_handling"
        elif added_validation:
            bug_type = "missing_validation"
        else:
            bug_type = "unknown"

        # Extract deleted enum variants (match arms like `Foo::Bar { } =>`)
        deleted_variants = self._extract_deleted_enum_variants(all_original)
        # Extract deleted function calls
        deleted_calls = self._extract_deleted_function_calls(all_original)

        if changed_function:
            return BugPattern(
                bug_type=bug_type,
                affected_function=changed_function,
                changed_lines=list(range(first_hunk_start, first_hunk_start + 10)),
                description=f"Bug type '{bug_type}' in {changed_function}",
                original_lines=all_original,
                buggy_lines=all_buggy,
                deleted_enum_variants=deleted_variants,
                deleted_function_calls=deleted_calls,
                is_pure_deletion=is_pure_deletion,
            )

        # Fallback: first function in file, or name from patch context
        if not changed_function:
            fn_m = re.search(r"\bfn\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", patch_text)
            changed_function = functions[0].name if functions else (fn_m.group(1) if fn_m else "unknown")

        if all_original or all_buggy:
            return BugPattern(
                bug_type=bug_type,
                affected_function=changed_function,
                changed_lines=list(range(first_hunk_start, first_hunk_start + 10)),
                description=f"Bug type '{bug_type}' in {changed_function}",
                original_lines=all_original,
                buggy_lines=all_buggy,
                deleted_enum_variants=deleted_variants,
                deleted_function_calls=deleted_calls,
                is_pure_deletion=is_pure_deletion,
            )

        return None

    def _extract_deleted_enum_variants(self, removed_lines: List[str]) -> List[str]:
        """Extract enum variant names from deleted match arms, e.g. Foo::Bar { } =>"""
        variants: List[str] = []
        variant_re = re.compile(r"([A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)+)\s*(?:\{[^}]*\})?\s*=>")
        for line in removed_lines:
            text = line.lstrip()
            for m in variant_re.finditer(text):
                v = m.group(1)
                if v not in variants:
                    variants.append(v)
        return variants[:4]

    def _extract_deleted_function_calls(self, removed_lines: List[str]) -> List[str]:
        """Extract function/method names called in deleted lines."""
        calls: List[str] = []
        call_re = re.compile(r"\b([a-z_][a-zA-Z0-9_]*)\s*\(")
        for line in removed_lines:
            text = line.lstrip()
            for m in call_re.finditer(text):
                name = m.group(1)
                if name not in ("if", "while", "for", "match", "let", "return") and name not in calls:
                    calls.append(name)
        return calls[:4]

    def _classify_bug_type(
        self, original_lines: List[str], buggy_lines: List[str]
    ) -> str:
        """Classify the type of bug based on original vs buggy line comparison.

        Returns one of: operator_change, comparison_flip, logic_swap,
        off_by_one, missing_error_handling, missing_validation,
        removed_guard, unknown.
        """
        # Join for easier scanning
        orig = " ".join(original_lines)
        buggy = " ".join(buggy_lines)

        # Comparison flips: == <-> !=, > <-> <, >= <-> <=
        comparison_pairs = [("==", "!="), (">", "<"), (">=", "<=")]
        for a, b in comparison_pairs:
            if (a in orig and b in buggy) or (b in orig and a in buggy):
                return "comparison_flip"

        # Logic swaps: && <-> ||
        if ("&&" in orig and "||" in buggy) or ("||" in orig and "&&" in buggy):
            return "logic_swap"

        # Off-by-one: < <-> <= in loop/bound contexts
        if ("<" in orig and "<=" in buggy) or ("<=" in orig and "<" in buggy):
            return "off_by_one"

        # Operator changes: + <-> -, * <-> /
        op_pairs = [("+", "-"), ("*", "/"), ("&", "|")]
        for a, b in op_pairs:
            if (a in orig and b in buggy) or (b in orig and a in buggy):
                return "operator_change"

        # Missing error handling: removed ?, .map_err, .ok_or, etc.
        if any(x in orig for x in ["?", ".map_err(", ".ok_or(", "return Err"]):
            if not any(x in buggy for x in ["?", ".map_err(", ".ok_or(", "return Err"]):
                return "missing_error_handling"

        # Missing validation: removed if/check
        if any(
            x in orig
            for x in ["if ", ".is_none()", ".is_some()", ".is_empty()", "assert"]
        ):
            if not any(
                x in buggy
                for x in ["if ", ".is_none()", ".is_some()", ".is_empty()", "assert"]
            ):
                return "missing_validation"

        # Removed guard
        if any(x in orig for x in ["if ", "guard", "check", "validate", "verify"]):
            if not any(x in buggy for x in ["if ", "guard", "check", "validate"]):
                return "removed_guard"

        return "unknown"

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    def _build_prompt(
        self,
        bug_pattern: BugPattern,
        functions: List[FunctionInfo],
        file_chunk: str,
        file_path: str,
        patch_text: str,
        bug_type: str,
    ) -> str:
        """Build the LLM prompt for behavioral test generation.

        Critically:
        - Tells the model the patch INTRODUCES a bug.
        - Explicitly forbids source-grep tests.
        - Uses deletion-specific prompt when the bug is a pure code deletion.
        """
        if bug_pattern.is_pure_deletion and bug_pattern.deleted_enum_variants:
            return self._build_deletion_match_prompt(
                bug_pattern, functions, file_chunk, file_path, patch_text
            )
        if bug_pattern.is_pure_deletion:
            return self._build_deletion_prompt(
                bug_pattern, functions, file_chunk, file_path, patch_text
            )
        return self._build_modification_prompt(
            bug_pattern, functions, file_chunk, file_path, patch_text, bug_type
        )

    def _format_func_signatures(self, functions: List[FunctionInfo]) -> str:
        lines = []
        for func in functions:
            params_str = ", ".join(func.params[:4])
            ret = f" -> {func.return_type}" if func.return_type else ""
            async_str = "async " if func.is_async else ""
            pub_str = "pub " if func.is_pub else ""
            lines.append(f"{pub_str}{async_str}fn {func.name}({params_str}){ret}")
        return "\n".join(lines)

    def _format_original_vs_buggy(self, bug_pattern: BugPattern) -> str:
        parts = []
        if bug_pattern.original_lines:
            parts.append("### ORIGINAL (correct) code — was DELETED by the bug patch:")
            parts.append("```rust")
            parts.extend(l.rstrip() for l in bug_pattern.original_lines[:40])
            parts.append("```")
        if bug_pattern.buggy_lines:
            parts.append("### BUGGY (patched) code — was ADDED by the bug patch:")
            parts.append("```rust")
            parts.extend(l.rstrip() for l in bug_pattern.buggy_lines[:20])
            parts.append("```")
        return "\n".join(parts)

    _BEHAVIORAL_RULES = """\
## ABSOLUTE RULES — MUST FOLLOW
1. ❌ NEVER read source files as text (`std::fs::read_to_string`, `include_str!`, etc.)
2. ❌ NEVER assert that source code contains a string (`src.contains(...)`)
3. ❌ NEVER import or use `std::fs` in tests
4. ✅ CALL real functions/methods from the module with actual arguments
5. ✅ ASSERT on return values, errors, or side effects
6. ✅ Use `use super::*;` to access module items
7. ✅ Tests must COMPILE — only reference types and functions that actually exist
8. ✅ Tests must FAIL on the buggy (patched) code and PASS on the original"""

    def _build_deletion_match_prompt(
        self,
        bug_pattern: BugPattern,
        functions: List[FunctionInfo],
        file_chunk: str,
        file_path: str,
        patch_text: str,
    ) -> str:
        """Prompt specialised for deletion of match arms (most common PR-mirror bug)."""
        variants_list = "\n".join(f"  - `{v}`" for v in bug_pattern.deleted_enum_variants)
        func_sigs = self._format_func_signatures(functions)
        code_diff = self._format_original_vs_buggy(bug_pattern)

        return f"""You are a Rust testing expert. A bug was introduced by DELETING match arms from function `{bug_pattern.affected_function}`.

**BUG SUMMARY**: The following enum variants were removed from a `match` expression inside `{bug_pattern.affected_function}`.
After the bug is applied, calling the function with any of these variants will cause a compile error OR return a wrong/unexpected result.

## DELETED MATCH ARM VARIANTS
{variants_list}

## FUNCTION SIGNATURES (call only these)
```rust
{func_sigs}
```

## CODE CONTEXT (around the match expression)
```rust
{file_chunk[:2000]}
```

## WHAT WAS DELETED
{code_diff}

## BUG PATCH (for reference)
```diff
{patch_text[:1000]}
```

{self._BEHAVIORAL_RULES}

## YOUR TASK
Write TWO `#[test]` functions that each:
1. Construct one of the DELETED enum variants (pick from the list above)
2. Call `{bug_pattern.affected_function}` (or the nearest testable wrapper) with that variant
3. Assert the result is `Ok(...)` / `Some(...)` / the expected non-error value

The tests must FAIL when the match arm is absent (buggy) and PASS when the arm is present (original).

If `{bug_pattern.affected_function}` is async, use `#[tokio::test]` and `.await`.
If it requires complex setup you cannot build in a unit test, test the match arm logic
directly by calling a simpler helper or constructing the enum and asserting on pattern matches.

## OUTPUT FORMAT
Return ONLY a ```rust code block containing exactly 2 `#[test]` functions (no mod wrapper):

```rust
#[test]
fn test_deleted_variant_handled() {{
    // construct the deleted variant and assert the function handles it correctly
}}

#[test]
fn test_deleted_variant_result_type() {{
    // verify the Ok/Some result shape for another deleted variant
}}
```
"""

    def _build_deletion_prompt(
        self,
        bug_pattern: BugPattern,
        functions: List[FunctionInfo],
        file_chunk: str,
        file_path: str,
        patch_text: str,
    ) -> str:
        """Prompt for pure deletion bugs that don't involve match arms."""
        func_sigs = self._format_func_signatures(functions)
        code_diff = self._format_original_vs_buggy(bug_pattern)
        deleted_calls = (
            ", ".join(f"`{c}`" for c in bug_pattern.deleted_function_calls)
            if bug_pattern.deleted_function_calls
            else "see deleted code below"
        )

        return f"""You are a Rust testing expert. A bug was introduced by DELETING code from `{bug_pattern.affected_function}`.

**BUG SUMMARY**: Lines were removed from `{bug_pattern.affected_function}`. The deleted code provided functionality
that is now missing. Tests must verify that functionality still works (they will FAIL on buggy code).

## DELETED FUNCTIONALITY
The following calls/logic were removed: {deleted_calls}

## FUNCTION SIGNATURES
```rust
{func_sigs}
```

## CODE CONTEXT
```rust
{file_chunk[:2000]}
```

## WHAT WAS DELETED
{code_diff}

## BUG PATCH
```diff
{patch_text[:1000]}
```

{self._BEHAVIORAL_RULES}

## YOUR TASK
Write TWO `#[test]` functions that exercise the deleted functionality:
1. Construct valid inputs that would exercise the code that was deleted
2. Assert on the return value, side effects, or error type
3. Tests FAIL when the deletion is present, PASS when the code is restored

## OUTPUT FORMAT
Return ONLY a ```rust code block with 2 `#[test]` functions (no mod wrapper).
"""

    def _build_modification_prompt(
        self,
        bug_pattern: BugPattern,
        functions: List[FunctionInfo],
        file_chunk: str,
        file_path: str,
        patch_text: str,
        bug_type: str,
    ) -> str:
        """Prompt for modification bugs (value changes, logic flips, wrong operators)."""
        func_sigs = self._format_func_signatures(functions)
        code_diff = self._format_original_vs_buggy(bug_pattern)

        return f"""You are a Rust testing expert. A bug was INTRODUCED by modifying function `{bug_pattern.affected_function}`.

**BUG TYPE**: {bug_type}
**DESCRIPTION**: {bug_pattern.description}

The patched code is WRONG. The original code is CORRECT.
Your tests must FAIL on the buggy (patched) code and PASS on the original.

## FUNCTION SIGNATURES
```rust
{func_sigs}
```

## CODE CONTEXT (around bug location)
```rust
{file_chunk[:2000]}
```

## ORIGINAL vs BUGGY CODE
{code_diff}

## BUG PATCH
```diff
{patch_text[:1000]}
```

{self._BEHAVIORAL_RULES}

## YOUR TASK
Write TWO `#[test]` functions:
1. **Primary regression**: Call `{bug_pattern.affected_function}` with an input that hits the buggy path.
   Assert the CORRECT (original) behavior — this assertion will FAIL on buggy code.
2. **Edge-case / boundary**: Test another input or boundary that also exposes the bug.

For comparison flips (`==`↔`!=`, `>`↔`<`): assert the condition is true/false with a concrete value.
For logic swaps (`&&`↔`||`): construct inputs where the bug produces a different boolean outcome.
For off-by-one: use boundary values (N, N-1, N+1).

## OUTPUT FORMAT
Return ONLY a ```rust code block with 2 `#[test]` functions (no mod wrapper).
"""

    # ------------------------------------------------------------------
    # LLM interaction
    # ------------------------------------------------------------------

    def _is_source_grep_test(self, test_code: str) -> bool:
        """Return True if the test code uses the forbidden source-grep pattern.

        Source-grep tests read source files as text and assert on string presence.
        They are fundamentally weak: any model that reads the bug patch knows what
        string to add back, so they don't measure true understanding.
        """
        forbidden = [
            "read_to_string",
            "include_str!",
            "std::fs",
            ".contains(",       # string contains on file text
            "normalize(&src)",
            "read_source()",
        ]
        return any(f in test_code for f in forbidden)

    def _call_llm_for_test(self, prompt: str, max_retries: int = 3) -> Optional[str]:
        """Call LLM and extract test code from response.

        Rejects source-grep patterns on every attempt.
        """
        for attempt in range(max_retries):
            try:
                # Slightly raise temperature on retries to get different output
                temperature = 0.1 + (attempt * 0.1)
                response = completion(
                    model=f"openai/{self.model}",
                    messages=[{"role": "user", "content": prompt}],
                    temperature=temperature,
                    max_tokens=4000,
                    api_key=self.api_key,
                    base_url=self.api_base,
                )

                content = response.choices[0].message.content
                test_code = self._extract_test_from_response(content)
                if not test_code:
                    print(f"  Attempt {attempt + 1}: could not extract code block")
                    continue

                if self._is_source_grep_test(test_code):
                    print(f"  Attempt {attempt + 1}: source-grep test detected, retrying")
                    continue

                names = self._extract_test_names(test_code)
                if len(names) >= 2:
                    return test_code
                if names and attempt == max_retries - 1:
                    # Accept single test on last attempt rather than returning nothing
                    return test_code

                print(f"  Attempt {attempt + 1}: only {len(names)} test(s) found, retrying")

            except Exception as e:
                print(f"  LLM call attempt {attempt + 1} failed: {e}")

        return None

    def _extract_test_from_response(self, response: str) -> Optional[str]:
        """Extract Rust test code from LLM markdown response."""
        # Try ```rust block first
        if "```rust" in response:
            start = response.find("```rust") + 7
            end = response.find("```", start)
            if end > start:
                return response[start:end].strip()

        # Try any ``` block
        if "```" in response:
            start = response.find("```") + 3
            # Skip language label on same line
            newline = response.find("\n", start)
            if newline > start and newline - start < 20:
                start = newline + 1
            end = response.find("```", start)
            if end > start:
                return response[start:end].strip()

        # Fallback: look for #[test] pattern
        match = re.search(
            r"(\#\[test\].*?\n.*?fn\s+\w+.*?\{.*?\n\})", response, re.DOTALL
        )
        if match:
            return match.group(1).strip()

        return None

    # ------------------------------------------------------------------
    # Test patch creation
    # ------------------------------------------------------------------

    def _create_test_patch(
        self, file_path: str, file_content: str, test_code: str
    ) -> Optional[str]:
        """Create unified diff that appends a #[cfg(test)] module to the file."""
        lines = file_content.split("\n")

        # Format test module
        indented_test = "\n".join(
            ("    " + line if line.strip() else line) for line in test_code.split("\n")
        )
        test_module = f"\n#[cfg(test)]\nmod regression_tests {{\n    use super::*;\n\n{indented_test}\n}}\n"

        test_lines = test_module.split("\n")

        # Find insertion point: end of file (after last non-empty line)
        insert_line = len(lines)
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip():
                insert_line = i + 1
                break

        # Build diff context around insertion point
        context_start = max(0, insert_line - 3)
        before_context = lines[context_start:insert_line]
        after_context = []  # Appending at end

        # Build unified diff
        old_start = context_start + 1
        old_count = len(before_context)
        new_start = context_start + 1
        new_count = len(before_context) + len(test_lines)

        diff_lines = [
            f"diff --git a/{file_path} b/{file_path}",
            f"--- a/{file_path}",
            f"+++ b/{file_path}",
            f"@@ -{old_start},{old_count} +{new_start},{new_count} @@",
        ]

        for line in before_context:
            diff_lines.append(" " + line)
        for line in test_lines:
            diff_lines.append("+" + line)
        # No after_context when appending at end

        patch = "\n".join(diff_lines) + "\n"
        return self._fix_hunk_headers(patch)

    def _fix_hunk_headers(self, patch: str) -> str:
        """Fix hunk header line counts that may be incorrect.

        LLMs and manual construction often produce wrong counts. This
        recalculates based on actual hunk content.
        """
        lines = patch.split("\n")
        result = []
        i = 0

        while i < len(lines):
            line = lines[i]
            hunk_match = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", line)
            if hunk_match:
                old_start = int(hunk_match.group(1))
                new_start = int(hunk_match.group(3))

                # Preserve any text after the closing @@
                header_end = line.find("@@", line.find("@@") + 2) + 2
                rest = line[header_end:]

                # Collect hunk lines and count
                i += 1
                hunk_lines = []
                old_actual = 0
                new_actual = 0

                while i < len(lines):
                    hunk_line = lines[i]
                    if re.match(r"^@@ -", hunk_line) or hunk_line.startswith("diff --git"):
                        break
                    if hunk_line.startswith("--- ") or hunk_line.startswith("+++ "):
                        break

                    hunk_lines.append(hunk_line)

                    if hunk_line.startswith("-") and not hunk_line.startswith("---"):
                        old_actual += 1
                    elif hunk_line.startswith("+") and not hunk_line.startswith("+++"):
                        new_actual += 1
                    elif hunk_line.startswith("\\"):
                        pass  # No newline marker
                    else:
                        old_actual += 1
                        new_actual += 1

                    i += 1

                # Write corrected header
                result.append(
                    f"@@ -{old_start},{old_actual} +{new_start},{new_actual} @@{rest}"
                )
                result.extend(hunk_lines)
                continue  # Don't increment i; already advanced
            else:
                result.append(line)

            i += 1

        return "\n".join(result)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _find_relevant_functions(
        self, functions: List[FunctionInfo], changed_line: int
    ) -> List[FunctionInfo]:
        """Find top 3 functions near the changed line."""
        relevant: List[FunctionInfo] = []
        for func in functions:
            if func.start_line <= changed_line <= func.end_line:
                relevant.insert(0, func)  # Most relevant first
            elif abs(func.start_line - changed_line) < 100:
                relevant.append(func)
        return relevant[:3]

    def _chunk_file_by_context(
        self, file_content: str, patch_line: int, context_size: int = 150
    ) -> str:
        """Extract ~300 lines around the patch location with overlap."""
        lines = file_content.split("\n")
        start = max(0, patch_line - context_size)
        end = min(len(lines), patch_line + context_size)
        return "\n".join(lines[start:end])

    def _extract_test_names(self, test_code: str) -> List[str]:
        """Extract only properly annotated #[test] function names from generated test code."""
        # Only match fn names that are preceded by #[test] within 3 lines
        names: List[str] = []
        lines = test_code.splitlines()
        for i, line in enumerate(lines):
            if "#[test]" in line or "#[tokio::test]" in line or "#[actix_rt::test]" in line:
                # Look for the fn definition in the next few lines
                for j in range(i + 1, min(i + 4, len(lines))):
                    m = re.match(r"\s*(?:async\s+)?fn\s+(\w+)\s*\(", lines[j])
                    if m:
                        names.append(m.group(1))
                        break
        return names
