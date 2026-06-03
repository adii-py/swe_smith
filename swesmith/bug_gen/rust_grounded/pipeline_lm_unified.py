"""Grounded Rust bug pipeline: AST + graph + context retriever + lm_unified_bugs.yml."""

from __future__ import annotations

import json
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from swesmith.constants import LOG_DIR_BUG_GEN, PREFIX_BUG, PREFIX_METADATA

from .generator.lm_unified_generator import GeneratedBug, LmUnifiedBugGenerator
from .generator.test_patch_generator import TestPatchGenerator
from .pipeline import GroundedBugPipeline
from .validator.code_validator import MutatedCodeValidator
from .scorer.quality_scorer import QualityScorer

DEFAULT_CONFIG = Path(__file__).resolve().parents[3] / "configs/bug_gen/lm_unified_bugs.yml"


class GroundedLmUnifiedPipeline(GroundedBugPipeline):
    """Grounded pipeline using LM rewrite (lm_unified_bugs.yml) instead of AST mutations."""

    def __init__(
        self,
        repo_path: str,
        model: str = "private-large",
        max_bugs: int = 10,
        min_difficulty: str = "medium",
        config_path: str | Path = DEFAULT_CONFIG,
        skip_compile: bool = False,
        skip_tests: bool = False,
    ):
        self.repo_path = Path(repo_path)
        self.model = model
        self.max_bugs = max_bugs
        self.min_difficulty = min_difficulty
        self.config_path = Path(config_path)
        self.skip_compile = skip_compile
        self.skip_tests = skip_tests

        self.parser = None
        self.graph = None
        self.retriever = None
        self.generator = LmUnifiedBugGenerator(config_path=self.config_path, model=model)
        self.test_generator = TestPatchGenerator(model)
        self.validator = MutatedCodeValidator(repo_path)
        self.scorer = QualityScorer()

        self.stats = {
            "processed": 0,
            "planned": 0,
            "transformed": 0,
            "validated": 0,
            "failed": 0,
            "by_stage": {},
        }

    def run(self) -> List[dict]:
        print("=" * 70)
        print("GROUNDED RUST BUG PIPELINE (LM UNIFIED + AST/GRAPH CONTEXT)")
        print("=" * 70)
        print(f"Repository: {self.repo_path}")
        print(f"Config: {self.config_path}")
        print(f"Max bugs: {self.max_bugs}")

        print("\n[Stage 1] Parsing repository...")
        from .parser.repository_parser import RepositoryParser

        self.parser = RepositoryParser(str(self.repo_path))
        self.parser.parse_full_repository()
        self.generator.set_parser_functions(self.parser.ast_extractor.functions)
        print(f"  Found {len(self.parser.ast_extractor.functions)} functions")

        print("\n[Stage 2] Building dependency graphs...")
        from .graph.builder import GraphBuilder

        self.graph = GraphBuilder(self.parser.ast_extractor)
        self.graph.build_all_graphs()
        print(f"  Call graph: {self.graph.call_graph.number_of_nodes()} nodes")

        print("\n[Stage 3] Initializing context retriever...")
        from .retrieval.context_retriever import ContextRetriever

        self.retriever = ContextRetriever(self.parser, self.graph, self.repo_path)

        print("\n[Stage 4] Selecting target functions...")
        targets = self._select_targets_extended()
        print(f"  Candidate targets: {len(targets)}")

        print("\n[Stage 5] Generating bugs via LM (lm_unified_bugs.yml)...")
        bugs = self._generate_bugs_lm(targets)

        print("\n" + "=" * 70)
        print("PIPELINE COMPLETE")
        print("=" * 70)
        print(f"Validated bugs: {len(bugs)}")
        print(f"Failures: {self.stats['failed']}")
        return bugs

    def _select_targets_extended(self) -> List[str]:
        """Select logic-heavy functions (hotspots are mostly clone/new boilerplate)."""
        external_patterns = ["redis", "kafka", "elastic", "smtp"]
        boilerplate = {
            "new",
            "default",
            "from",
            "into",
            "clone",
            "drop",
            "eq",
            "partial_eq",
            "fmt",
            "display",
            "debug",
            "as_ref",
            "as_mut",
            "as_ptr",
            "deref",
            "deref_mut",
            "to_string",
            "try_from",
            "try_into",
            "build",
        }
        preferred_crates = ("router", "common_utils", "payment_link", "api_models", "diesel_models")

        scored: list[tuple[float, str]] = []
        for func_key, func in self.parser.ast_extractor.functions.items():
            if len(func.body) < 80:
                continue
            if func.name.startswith(("get_", "set_", "is_", "test_")):
                continue
            if func.name in boilerplate:
                continue
            if "test" in func.file_path:
                continue
            file_lower = func.file_path.lower()
            if any(pat in file_lower for pat in external_patterns):
                continue
            if "async" not in func.signature and len(func.calls) < 1 and len(func.body) < 120:
                continue

            score = len(func.body) / 100.0
            score += len(func.calls) + len(func.callers)
            if "async" in func.signature:
                score += 3
            if any(c in func.file_path for c in preferred_crates):
                score += 5
            if "common_utils" in func.file_path:
                score += 8
            if len(func.body) > 4000:
                score -= 4
            if any(tok in func.body for tok in ("if ", "match ", "for ", "while ", "?")):
                score += 2

            scored.append((score, func_key))

        scored.sort(key=lambda x: x[0], reverse=True)
        limit = max(self.max_bugs * 12, 24)
        return [key for _, key in scored[:limit]]

    def _generate_bugs_lm(self, targets: List[str]) -> List[dict]:
        bugs: List[dict] = []
        log_dir = LOG_DIR_BUG_GEN / self.repo_path.name / "lm_unified_grounded"
        log_dir.mkdir(parents=True, exist_ok=True)

        for i, func_key in enumerate(targets, 1):
            if len(bugs) >= self.max_bugs:
                break

            print(f"\n[{i}/{len(targets)}] Processing {func_key}...")
            self.stats["processed"] += 1

            context_pack = self.retriever.build_context_pack(func_key)
            if not context_pack:
                print("  Failed to build context pack")
                self._record_failure("context_build")
                continue

            context_str = self.retriever.format_context_for_prompt(context_pack)

            bug = self.generator.generate_bug(context_pack, context_str=context_str)
            if not bug:
                print("  Failed to generate bug")
                self._record_failure("generation")
                continue

            self.stats["planned"] += 1
            self.stats["transformed"] += 1
            print(f"  Strategy: {bug.strategy}")
            print(f"  Patch size: {len(bug.patch)} chars")

            with tempfile.TemporaryDirectory() as tmpdir:
                result = subprocess.run(
                    ["git", "clone", "--quiet", str(self.repo_path), tmpdir],
                    capture_output=True,
                )
                if result.returncode != 0:
                    self._record_failure("clone")
                    continue
                result = subprocess.run(
                    ["git", "apply", "-"],
                    cwd=tmpdir,
                    input=bug.patch,
                    capture_output=True,
                    text=True,
                )
                if result.returncode != 0:
                    print(f"  Patch apply failed: {(result.stderr or '')[:120]}")
                    self._record_failure("patch_apply")
                    continue
                print("  Patch applies cleanly")

            if not self.skip_compile:
                crate_name = self._get_crate_name(context_pack.target_file)
                result = self.validator.validate_bug(bug, crate_name)
                if not result.success:
                    print(f"  Validation failed at '{result.stage}': {result.message[:200]}")
                    self._record_failure(f"validation:{result.stage}")
                    continue
                print("  Validation passed (cargo check)")
            else:
                print("  Skipping cargo check (--skip-compile)")

            self.stats["validated"] += 1

            if self.skip_tests:
                test_patch, test_names = None, None
            else:
                test_patch, test_names = self._generate_test_patch(bug, context_pack)
            quality_score = self.scorer.score(bug)
            print(f"  Quality score: {quality_score:.2f}")

            if quality_score < 0.5:
                print(f"  Skipping: quality score too low ({quality_score:.2f})")
                self._record_failure("quality_filter")
                continue

            git_patch = self.validator.generate_patch_from_bug(bug)
            bug_data = self._save_bug_lm(
                func_key,
                context_pack,
                bug,
                git_patch,
                test_patch,
                quality_score,
                log_dir,
                test_names=test_names,
            )
            bugs.append(bug_data)

        return bugs

    def _save_bug_lm(
        self,
        func_key: str,
        context_pack,
        bug: GeneratedBug,
        git_patch: str,
        test_patch: Optional[str],
        quality_score: float,
        log_dir: Path,
        test_names: Optional[list] = None,
    ) -> dict:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo_path,
            capture_output=True,
            text=True,
        )
        base_commit = result.stdout.strip() if result.returncode == 0 else "HEAD"

        if test_names:
            fail_to_pass = [f"regression_tests::{name}" for name in test_names[:5]]
        else:
            fail_to_pass = [f"regression_{context_pack.target_function}::test_bug"]

        instance = {
            "instance_id": (
                f"{self.repo_path.name}.{base_commit[:7]}."
                f"lm_unified.{context_pack.target_function}"
            ),
            "repo": str(self.repo_path.name).replace(".", "/"),
            "base_commit": base_commit,
            "version": base_commit,
            "language": "rust",
            "patch": git_patch,
            "test_patch": test_patch or "",
            "problem_statement": (
                f"## Bug ({bug.strategy})\n\n{bug.explanation}\n\n"
                f"**Target:** {context_pack.target_function} in {context_pack.target_file}"
            ),
            "hints_text": f"Look for {context_pack.target_function} in {context_pack.target_file}",
            "FAIL_TO_PASS": fail_to_pass,
            "PASS_TO_PASS": [],
            "test_cmd": (
                f"cargo test --release -p {self._get_crate_name(context_pack.target_file) or 'router'} --lib"
            ),
            "target_function": context_pack.target_function,
            "target_file": context_pack.target_file,
            "affected_files": bug.affected_files,
            "generation_time": datetime.now().isoformat(),
            "strategy": bug.strategy,
            "quality_score": quality_score,
            "bug_type": "lm_unified_grounded",
        }

        bug_dir = log_dir / f"{context_pack.target_function}_bug"
        bug_dir.mkdir(parents=True, exist_ok=True)
        uuid_str = f"lm_{hash(git_patch) & 0xFFFFFFFF:08x}"

        with open(bug_dir / f"{PREFIX_METADATA}__{uuid_str}.json", "w") as f:
            json.dump(instance, f, indent=2)
        with open(bug_dir / f"{PREFIX_BUG}__lm_unified_bugs__{uuid_str}.diff", "w") as f:
            f.write(git_patch)

        print(f"  Saved to {bug_dir}")
        return instance

    def _record_failure(self, stage: str) -> None:
        self.stats["failed"] += 1
        by_stage = self.stats.setdefault("by_stage", {})
        by_stage[stage] = by_stage.get(stage, 0) + 1

    def _get_crate_name(self, file_path: str) -> Optional[str]:
        """Extract crate name from a file path like crates/router/src/..."""
        import re
        m = re.search(r"crates/([^/]+)/", file_path)
        return m.group(1) if m else None

    def _generate_test_patch(self, bug: GeneratedBug, context_pack) -> tuple:
        """Generate a regression test patch for the bug."""
        try:
            result = self.test_generator.generate(bug, context_pack)
            if result:
                return result.patch, result.test_names
        except Exception as e:
            print(f"  Test patch generation failed: {e}")
        return None, None


def main():
    import argparse
    import os

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[3] / ".env")

    parser = argparse.ArgumentParser(
        description="Grounded Rust bugs via lm_unified_bugs.yml + AST/graph context"
    )
    parser.add_argument("--repo", type=str, required=True, help="Path to Rust repository")
    parser.add_argument("--model", type=str, default="private-large")
    parser.add_argument("--max-bugs", type=int, default=2)
    parser.add_argument(
        "--config",
        type=str,
        default=str(DEFAULT_CONFIG),
        help="Path to lm_unified_bugs.yml",
    )
    parser.add_argument("--output", type=str, default=None, help="Output JSON file")
    parser.add_argument(
        "--skip-compile",
        action="store_true",
        help="Skip cargo check (git apply only; much faster)",
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Skip test patch generation",
    )

    args = parser.parse_args()

    pipeline = GroundedLmUnifiedPipeline(
        repo_path=args.repo,
        model=args.model,
        max_bugs=args.max_bugs,
        config_path=args.config,
        skip_compile=args.skip_compile,
        skip_tests=args.skip_tests,
    )
    bugs = pipeline.run()

    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w") as f:
            json.dump(bugs, f, indent=2)
        print(f"\nSaved {len(bugs)} bugs to {out}")


if __name__ == "__main__":
    main()
