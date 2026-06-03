"""Helpers to normalize and validate Rust cargo test names for F2P/P2P lists."""

from __future__ import annotations

import re

from swebench.harness.constants import TestStatus

# Fails in Docker (missing RSA key); not a reliable maintenance test.
P2P_DENYLIST = frozenset(
    {
        "crypto::crypto_tests::test_rsa_pss_sha256_verify_signature",
    }
)

# nocapture debug lines, parser glitches, etc.
_INVALID_P2P_RE = re.compile(
    r'^["\[\']|'
    r"^test\s|"
    r"^Error\(|"
    r"\s=\s|"
    r"^error:|"
    r"crates/.+/src/|"
    r"panicked at|"
    r"^running \d+ tests"
)


def normalize_pilot_test_name(name: str) -> str:
    """Cargo `cargo test -p common_utils` logs omit the package root in test names."""
    name = name.strip()
    for prefix in ("common_utils::", "regression_tests::"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    if name.startswith("test ") and "::" in name:
        name = name[5:].strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].strip()
    if name.startswith("test "):
        name = name[5:].strip()
    return name


def _base_name_valid(name: str) -> bool:
    name = normalize_pilot_test_name(name)
    if not name or len(name) > 220:
        return False
    if _INVALID_P2P_RE.search(name):
        return False
    if "::" not in name:
        return False
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_:]*$", name):
        return False
    return True


def is_valid_f2p_test_name(name: str) -> bool:
    """F2P may include pilot_pr_* regression tests."""
    return _base_name_valid(name)


def is_valid_cargo_test_name(name: str) -> bool:
    """P2P baseline tests: exclude pilot/regression and known flaky tests."""
    name = normalize_pilot_test_name(name)
    if not _base_name_valid(name):
        return False
    if is_pilot_test(name) or name in P2P_DENYLIST:
        return False
    return True


def is_pilot_test(name: str) -> bool:
    return "pilot_pr_" in name or "regression" in name or "_tests::tests::" in name


def filter_test_names(names: list[str], *, for_f2p: bool = False) -> list[str]:
    """Drop invalid names; normalize survivors; preserve order."""
    valid = is_valid_f2p_test_name if for_f2p else is_valid_cargo_test_name
    out: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = normalize_pilot_test_name(str(raw))
        if not valid(name):
            continue
        if name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def build_p2p_from_status_map(
    status_map: dict[str, str],
    f2p: set[str],
    *,
    only_passed: bool = True,
) -> list[str]:
    """Build PASS_TO_PASS from a log_parser status map."""
    p2p: list[str] = []
    for name in sorted(status_map):
        if only_passed and status_map[name] != TestStatus.PASSED.value:
            continue
        norm = normalize_pilot_test_name(name)
        if not is_valid_cargo_test_name(norm):
            continue
        if norm in f2p or is_pilot_test(norm):
            continue
        p2p.append(norm)
    return p2p
