#!/usr/bin/env python3
"""Repository-wide hygiene checks: CJK allowlist & zero personal/host path leakage."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# CJK Unified Ideographs, Extension A, CJK punctuation, Fullwidth forms
CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")

# Allowed Chinese language-switch link in top lines of README.md
README_ZH_SWITCH_RE = re.compile(r"\[[\u7b80\u4f53\u4e2d\u6587]+\]\(README_ZH\.md\)")

SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"})

# Built with neutral regex patterns so this test file never embeds forbidden literals itself.
FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("win_users_abs_path", re.compile(r"(?:^|[^A-Za-z])[Cc]:[/\\]{1,2}[Uu]sers[/\\]{1,2}")),
    ("win_d_drive_abs_path", re.compile(r"(?:^|[^A-Za-z])[Dd]:[/\\]{1,2}")),
    ("private_lan_ip_192", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("private_lan_ip_10", re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    ("windows_desktop_hostname", re.compile(r"\bDESKTOP-[A-Z0-9]{4,}\b")),
]


def _iter_repo_text_files() -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        root_p = Path(root)
        for fname in sorted(files):
            fp = root_p / fname
            if fp.suffix.lower() in {".pyc", ".pyo", ".png", ".jpg", ".gif", ".ico", ".zip", ".exe"}:
                continue
            rel = str(fp.relative_to(REPO_ROOT)).replace("\\", "/")
            found.append((rel, fp))
    return found


class RepoHygieneTests(unittest.TestCase):
    def test_no_unexpected_cjk_characters(self) -> None:
        violations: list[str] = []
        for rel, fp in _iter_repo_text_files():
            if rel == "README_ZH.md":
                continue
            text = fp.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), start=1):
                check_line = line
                if rel == "README.md" and lineno <= 10:
                    check_line = README_ZH_SWITCH_RE.sub("", check_line)
                if CJK_RE.search(check_line):
                    violations.append(f"{rel}:{lineno}: {line.strip()[:120]}")
        self.assertEqual(
            violations,
            [],
            msg="Unexpected CJK characters found outside README_ZH.md / README.md switch link:\n"
            + "\n".join(violations),
        )

    def test_no_hardcoded_personal_paths_ips_or_hostnames(self) -> None:
        violations: list[str] = []
        for rel, fp in _iter_repo_text_files():
            text = fp.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), start=1):
                for pat_name, pat in FORBIDDEN_PATTERNS:
                    if pat.search(line):
                        violations.append(f"{rel}:{lineno} [{pat_name}]: {line.strip()[:120]}")
        self.assertEqual(
            violations,
            [],
            msg="Forbidden hardcoded path/IP/hostname pattern detected:\n" + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
