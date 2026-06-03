"""LM bug generation using lm_unified_bugs.yml on grounded context packs."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml
from litellm import completion

from swesmith.bug_gen.llm.utils import PROMPT_KEYS, extract_code_block

from ..retrieval.context_retriever import ContextPack
from .llm_transform_generator import LLMTransformGenerator

RUST_SUFFIX = """

IMPORTANT: The target code is **Rust**, not Python.
- Use ```rust code fences for the buggy function
- Preserve Rust syntax, types, and async/await
- Only modify the target function body; keep signature and attributes unchanged
"""


@dataclass
class GeneratedBug:
    """Generated bug with patch and optional file snapshots."""

    patch: str
    explanation: str
    affected_files: List[str]
    strategy: str
    original_files: Dict[str, str] = field(default_factory=dict)
    modified_files: Dict[str, str] = field(default_factory=dict)


class LmUnifiedBugGenerator:
    """Generate bugs via lm_unified_bugs.yml + grounded context retrieval."""

    def __init__(
        self,
        config_path: str | Path,
        model: str = "private-large",
    ):
        self.model = model
        self.api_key = os.getenv("LITE_LLM_API_KEY", "")
        self.api_base = os.getenv("LITE_LLM_URL", "")
        self.transformer = LLMTransformGenerator(model=model)

        with open(config_path) as f:
            self.config = yaml.safe_load(f)

        self.config_name = self.config.get("name", "lm_unified_bugs")

    def _format_prompt(self, template: str | None, pack: ContextPack) -> str:
        if not template:
            return ""

        func_key = f"{pack.target_file}::{pack.target_function}"
        func_signature = pack.target_function
        parser_funcs = getattr(self, "_parser_funcs", None) or {}
        func = parser_funcs.get(func_key)
        if func is not None:
            func_signature = func.signature

        file_src = pack.file_contents.get(pack.target_file, pack.function_body)
        return template.format(
            func_signature=func_signature,
            file_src_code=file_src,
            **self.config.get("parameters", {}),
        )

    def set_parser_functions(self, functions: dict) -> None:
        """Optional: supply parser.functions for richer signatures."""
        self._parser_funcs = functions

    def _build_messages(self, pack: ContextPack, context_str: str) -> list[dict]:
        messages = []
        for key in PROMPT_KEYS:
            content = self._format_prompt(self.config.get(key), pack)
            if not content:
                continue
            role = "system" if key == "system" else "user"
            messages.append({"role": role, "content": content})

        if context_str:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Grounded repository context (AST + call graph + related files):\n\n"
                        f"{context_str}"
                    ),
                }
            )

        if messages and messages[0]["role"] == "system":
            messages[0]["content"] += RUST_SUFFIX
        else:
            messages.insert(0, {"role": "system", "content": RUST_SUFFIX.strip()})

        return messages

    def generate_bug(
        self,
        context_pack: ContextPack,
        context_str: str = "",
        max_retries: int = 3,
    ) -> Optional[GeneratedBug]:
        """Generate a bug from a grounded context pack."""
        messages = self._build_messages(context_pack, context_str)
        file_contents = dict(context_pack.file_contents)
        target_function = context_pack.target_function

        for attempt in range(max_retries):
            try:
                response = completion(
                    model=f"openai/{self.model}",
                    messages=messages,
                    temperature=0.5 + (attempt * 0.1),
                    max_tokens=6000,
                    timeout=180,
                    api_key=self.api_key,
                    base_url=self.api_base,
                )
                content = response.choices[0].message.content or ""
            except Exception as e:
                print(f"  LM attempt {attempt + 1} failed: {e}")
                continue

            transformed = self._extract_rust_code(content)
            explanation = self._extract_explanation(content)

            if not transformed:
                print(f"  Attempt {attempt + 1}: no Rust code extracted")
                continue

            modified_files = self.transformer._apply_transformation(
                file_contents,
                target_function,
                transformed,
            )
            if not modified_files:
                print(f"  Attempt {attempt + 1}: failed to apply transformation")
                continue

            from ..validator.code_validator import MutatedCodeValidator

            bug_stub = type(
                "BugStub",
                (),
                {
                    "original_files": file_contents,
                    "modified_files": modified_files,
                    "patch": "",
                },
            )()
            patch = MutatedCodeValidator(".").generate_patch_from_bug(bug_stub)

            if not patch.strip():
                print(f"  Attempt {attempt + 1}: empty patch")
                continue

            affected = [
                fp
                for fp in modified_files
                if modified_files[fp] != file_contents.get(fp, "")
            ]

            return GeneratedBug(
                patch=patch,
                explanation=explanation or "lm_unified subtle logic bug",
                affected_files=affected,
                strategy=self.config_name,
                original_files=dict(file_contents),
                modified_files=modified_files,
            )

        return None

    def _extract_rust_code(self, content: str) -> Optional[str]:
        for pattern in (
            r"```rust\s*\n(.*?)```",
            r"```rs\s*\n(.*?)```",
            r"```python\s*\n(.*?)```",
            r"```\s*\n(.*?)```",
        ):
            match = re.search(pattern, content, re.DOTALL)
            if match:
                code = match.group(1).strip()
                if "fn " in code:
                    return code

        block = extract_code_block(content)
        if block and "fn " in block:
            return block

        match = re.search(
            r"((?:pub\s+)?(?:async\s+)?fn\s+\w+\s*\([^)]*\)[^{]*\{.*\})",
            content,
            re.DOTALL,
        )
        return match.group(1).strip() if match else None

    def _extract_explanation(self, content: str) -> Optional[str]:
        for label in ("Explanation:", "Bug Type:"):
            if label in content:
                part = content.split(label, 1)[-1].split("```")[0].strip()
                lines = [ln.strip() for ln in part.splitlines() if ln.strip()]
                if lines:
                    return " ".join(lines[:3])[:400]
        return None
