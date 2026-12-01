#!/usr/bin/env python3
"""Fail if a tracked text file contains private key material.

Prints "path: rule" and exits 1. The matched text is never printed.
Markers below are split so this file is not itself a finding.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

# Alchemy keys are 32 characters. 20 skips a short path segment after /v2/.
_ALCHEMY_TOKEN = r"[A-Za-z0-9_-]{20,}"

_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("shopify_admin_token", re.compile(re.escape("shp" + "at_"))),
    ("shopify_shared_secret", re.compile(re.escape("shp" + "ss_"))),
    ("stripe_secret_key", re.compile(re.escape("sk_" + "live_"))),
    ("stripe_restricted_key", re.compile(re.escape("rk_" + "live_"))),
    ("aws_access_key_id", re.compile(("AK" + "IA") + r"[0-9A-Z]{16}")),
    ("pem_private_key", re.compile(re.escape("BEGIN " + "PRIVATE KEY"))),
    ("pem_rsa_private_key", re.compile(re.escape("BEGIN " + "RSA PRIVATE KEY"))),
    (
        "alchemy_api_key",
        re.compile(re.escape("alchemy.com/" + "v2/") + _ALCHEMY_TOKEN),
    ),
]


def find_rules(text: str) -> list[str]:
    """Return the rule names that match text, in scanner order."""
    return [name for name, pattern in _RULES if pattern.search(text)]


def read_text(path: Path) -> str | None:
    """Return file text, or None when the file is binary."""
    data = path.read_bytes()
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def tracked_paths(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [name for name in proc.stdout.decode("utf-8").split("\0") if name]


def scan_tracked(root: Path) -> list[tuple[str, str]]:
    """Scan tracked text files. Each hit is (relative path, rule name)."""
    findings: list[tuple[str, str]] = []
    for rel in tracked_paths(root):
        path = root / rel
        if not path.is_file():
            continue
        text = read_text(path)
        if text is None:
            continue
        for rule in find_rules(text):
            findings.append((rel, rule))
    return findings


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    root = Path(args[1]).resolve() if len(args) > 1 else Path.cwd()
    findings = scan_tracked(root)
    for path, rule in findings:
        print(f"{path}: {rule}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
