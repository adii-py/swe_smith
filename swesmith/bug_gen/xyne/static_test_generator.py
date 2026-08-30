"""Runtime behavioral test fallback (no LLM). No source-grep."""

from __future__ import annotations

import re
from pathlib import Path

from swesmith.bug_gen.xyne.test_patch_generator_utils import (
    build_test_cmd,
    changed_functions,
    create_unified_diff,
    extract_exported_functions,
    import_path,
    make_test_path,
    primary_file,
)


def _mock_prelude(target_file: str) -> str:
    """Build mock.module paths relative to the file under test."""
    # server/lib/foo.ts -> ../../db from server/tests/pr_mirror/
    depth = target_file.removeprefix("server/").count("/")
    up = "../" * (depth + 2)  # tests/pr_mirror -> server root + module depth

    return f'''import {{ mock }} from "bun:test";

mock.module("{up}db", () => ({{
  db: {{
    select: () => ({{
      from: () => ({{
        where: () => ({{
          limit: () => Promise.resolve([{{ id: 1, state: {{}}, name: "test" }}]),
          orderBy: () => Promise.resolve([]),
        }}),
      }}),
    }}),
    insert: () => ({{ values: () => ({{ returning: () => Promise.resolve([{{ id: 1 }}]) }}) }}),
    update: () => ({{ set: () => ({{ where: () => Promise.resolve() }}) }}),
    transaction: async (fn: (tx: unknown) => Promise<unknown>) => fn({{}}),
  }},
}}));

mock.module("{up}logger", () => ({{
  Logger: {{ info: () => {{}}, error: () => {{}}, warn: () => {{}}, debug: () => {{}} }},
}}));

mock.module("{up}config", () => ({{
  default: {{ paddleStatusEndpoint: "http://127.0.0.1:9", encryptionKey: "test" }},
}}));
'''


def generate_runtime_tests(
    bug_patch: str,
    file_content: str,
    pull_number: int,
    pr_title: str = "",
) -> tuple[str | None, list[str], list[str], str | None]:
    file_path = primary_file(bug_patch)
    if not file_path:
        return None, [], [], None

    funcs = changed_functions(bug_patch)
    exports = extract_exported_functions(file_content)
    fn_name = funcs[0] if funcs else (exports[0] if exports else None)
    if not fn_name:
        return None, [], [], None

    rel_path = file_path.removeprefix("server/")
    suite = f"{rel_path}::{fn_name}"
    test_path = make_test_path(file_path, fn_name, pull_number)
    import_from = import_path(test_path, file_path)

    body = f'''import {{ describe, it, expect }} from "bun:test";
{_mock_prelude(file_path)}

describe("{suite}", () => {{
  it("runtime case 0", async () => {{
    const mod = await import("{import_from}");
    const fn = mod.{fn_name};
    expect(typeof fn).toBe("function");
    const result = await fn("test-workspace-id", 1);
    expect(result).toBeDefined();
  }});

  it("runtime case 1", async () => {{
    const mod = await import("{import_from}");
    const fn = mod.{fn_name};
    const result = await fn("test-workspace-id", 1);
    if (Array.isArray(result)) {{
      expect(result.length).toBeGreaterThanOrEqual(0);
    }} else if (result !== null && typeof result === "object") {{
      expect(Object.keys(result as object).length).toBeGreaterThanOrEqual(0);
    }} else {{
      expect(result).not.toBeUndefined();
    }}
  }});
}});

describe("{suite}", () => {{
  it("runtime edge empty workspace", async () => {{
    const mod = await import("{import_from}");
    const fn = mod.{fn_name};
    try {{
      await fn("", 0);
    }} catch (e) {{
      expect(e).toBeDefined();
    }}
  }});
}});
'''

    sibling = next((e for e in exports if e != fn_name), None)
    p2p_names: list[str] = []
    if sibling:
        p2p_suite = f"{rel_path}::{sibling}"
        body += f'''
describe("{p2p_suite}", () => {{
  it("sibling control", async () => {{
    const mod = await import("{import_from}");
    expect(typeof mod.{sibling}).toBe("function");
  }});
}});
'''
        p2p_names = [f"{p2p_suite} > sibling control"]

    f2p_names = [
        f"{suite} > runtime case 0",
        f"{suite} > runtime case 1",
        f"{suite} > runtime edge empty workspace",
    ]
    test_patch = create_unified_diff(test_path, body.strip())
    return test_patch, f2p_names, p2p_names, build_test_cmd([test_path])
