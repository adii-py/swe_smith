"""Shared helpers for xyne test patch generation."""

from __future__ import annotations

import os
import re
from pathlib import Path


ENV_PREFIX = (
    "ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= "
    "SERVICE_ACCOUNT_ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)


def primary_file(patch: str) -> str | None:
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:].split("\t")[0].strip()
            if path.startswith("server/") and path.endswith(".ts"):
                return path
    return None


def changed_functions(patch: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for line in patch.splitlines():
        if not (line.startswith("+") or line.startswith("-")):
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        for m in re.finditer(
            r"(?:export\s+)?(?:async\s+)?function\s+(\w+)", line[1:]
        ):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
        for m in re.finditer(r"export\s+(?:async\s+)?const\s+(\w+)\s*=", line[1:]):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                names.append(m.group(1))
    return names[:5]


def extract_exported_functions(file_content: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(
        r"export\s+(?:async\s+)?(?:function|const)\s+(\w+)", file_content
    ):
        if m.group(1) not in seen:
            seen.add(m.group(1))
            names.append(m.group(1))
    return names


def slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", text).strip("_")[:60]


def make_test_path(file_path: str, fn_name: str, pull: int) -> str:
    rel = file_path.removeprefix("server/").replace("/", "_").replace(".ts", "")
    return f"server/tests/pr_mirror/pr_{pull}_{rel}_{slugify(fn_name)}.test.ts"


def build_test_cmd(test_paths: list[str]) -> str:
    paths = " ".join(test_paths)
    return f"{ENV_PREFIX} bun test --force {paths}"


def create_unified_diff(file_path: str, content: str) -> str:
    lines = content.splitlines()
    body = "\n".join("+" + ln for ln in lines)
    return (
        f"diff --git a/{file_path} b/{file_path}\n"
        f"new file mode 100644\n"
        f"--- /dev/null\n"
        f"+++ b/{file_path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}\n"
    )


def extract_hunk_context(file_content: str, patch: str, window: int = 80) -> str:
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


def import_path(test_path: str, source_path: str) -> str:
    test_dir = str(Path(test_path).parent)
    source_no_ext = str(Path(source_path).with_suffix(""))
    rel = os.path.relpath(source_no_ext, test_dir).replace("\\", "/")
    return rel if rel.startswith(".") else f"./{rel}"
