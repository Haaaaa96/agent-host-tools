#!/usr/bin/env python3
"""Repository-wide hygiene checks: bilingual parity, links, CJK allowlist & zero private leaks."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# CJK Unified Ideographs, Extension A, CJK punctuation, Fullwidth forms
CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")

ZH_LABEL = "\u7b80\u4f53\u4e2d\u6587"  # Simplified Chinese label (escaped so this .py stays 0-CJK)
ZH_COMPROMISE_RE = re.compile(r"[\(\uff08]\u82f1\u6587[\)\uff09]")

SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"})

# Built with neutral regex patterns so this test file never embeds forbidden literals itself.
FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("win_users_abs_path", re.compile(r"(?:^|[^A-Za-z])[Cc]:[/\\]{1,2}[Uu]sers[/\\]{1,2}")),
    ("win_d_drive_abs_path", re.compile(r"(?:^|[^A-Za-z])[Dd]:[/\\]{1,2}")),
    ("private_lan_ip_192", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("private_lan_ip_10", re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    ("windows_desktop_hostname", re.compile(r"\bDESKTOP-[A-Z0-9]{4,}\b")),
]

FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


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


def _iter_markdown_files() -> list[tuple[str, Path]]:
    return [(rel, fp) for rel, fp in _iter_repo_text_files() if fp.suffix.lower() == ".md"]


def _is_zh_markdown(rel: str) -> bool:
    return rel.endswith("_ZH.md")


def _pair_name(fname: str) -> str:
    if fname.endswith("_ZH.md"):
        return fname[:-6] + ".md"
    return fname[:-3] + "_ZH.md"


def _first_body_line_index(lines: list[str]) -> int:
    """Return 0-based index of the first non-blank line after optional YAML frontmatter."""
    idx = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                idx = i + 1
                break
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return idx


def _expected_switch_line(rel: str) -> str:
    fname = Path(rel).name
    peer = _pair_name(fname)
    if _is_zh_markdown(rel):
        return f"[English]({peer}) | {ZH_LABEL}"
    return f"English | [{ZH_LABEL}]({peer})"


def _iter_markdown_links(text: str) -> list[tuple[int, str, str]]:
    """Return (lineno, label, raw_target) for Markdown links outside fenced/inline code."""
    results: list[tuple[int, str, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    lines = text.splitlines()
    start_idx = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start_idx = i + 1
                break

    for lineno, line in enumerate(lines[start_idx:], start=start_idx + 1):
        m_fence = FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        if in_fence:
            continue

        stripped = INLINE_CODE_RE.sub("", line)
        for m in MD_LINK_RE.finditer(stripped):
            results.append((lineno, m.group(1), m.group(2)))
    return results


class RepoHygieneTests(unittest.TestCase):
    def test_no_unexpected_cjk_characters(self) -> None:
        violations: list[str] = []
        for rel, fp in _iter_repo_text_files():
            if _is_zh_markdown(rel):
                continue
            text = fp.read_text(encoding="utf-8", errors="ignore")
            lines = text.splitlines()
            allowed_line_idx = -1
            allowed_switch = ""
            if fp.suffix.lower() == ".md":
                allowed_line_idx = _first_body_line_index(lines)
                allowed_switch = _expected_switch_line(rel)

            for idx, line in enumerate(lines):
                check_line = line
                if idx == allowed_line_idx and line.strip() == allowed_switch:
                    check_line = check_line.replace(allowed_switch, "", 1)
                if CJK_RE.search(check_line):
                    violations.append(f"{rel}:{idx + 1}: {line.strip()[:120]}")
        self.assertEqual(
            violations,
            [],
            msg="Unexpected CJK characters found outside *_ZH.md or EN language-switch bar:\n"
            + "\n".join(violations),
        )

    def test_bilingual_markdown_pairs_and_switch_bars(self) -> None:
        md_files = _iter_markdown_files()
        md_set = {rel for rel, _ in md_files}
        missing_pairs: list[str] = []
        switch_issues: list[str] = []

        for rel, fp in md_files:
            parent = Path(rel).parent
            peer_name = _pair_name(Path(rel).name)
            peer_rel = peer_name if str(parent) == "." else f"{parent.as_posix()}/{peer_name}"
            if peer_rel not in md_set:
                missing_pairs.append(f"{rel} -> missing {peer_rel}")

            lines = fp.read_text(encoding="utf-8").splitlines()
            body_idx = _first_body_line_index(lines)
            expected = _expected_switch_line(rel)
            if body_idx >= len(lines) or lines[body_idx].strip() != expected:
                actual = lines[body_idx].strip() if body_idx < len(lines) else "<EOF>"
                switch_issues.append(f"{rel}:{body_idx + 1}: expected {expected!r}, got {actual!r}")
                continue

            # Ensure the language switch bar appears BEFORE the first H1 heading.
            next_non_blank = body_idx + 1
            while next_non_blank < len(lines) and not lines[next_non_blank].strip():
                next_non_blank += 1
            if next_non_blank >= len(lines) or not lines[next_non_blank].startswith("# "):
                actual_h1 = lines[next_non_blank].strip() if next_non_blank < len(lines) else "<EOF>"
                switch_issues.append(
                    f"{rel}:{next_non_blank + 1}: expected '# ' heading after switch bar, got {actual_h1!r}"
                )

        self.assertEqual(
            missing_pairs,
            [],
            msg="Every Markdown file must have a bilingual pair (*.md <-> *_ZH.md):\n"
            + "\n".join(missing_pairs),
        )
        self.assertEqual(
            switch_issues,
            [],
            msg="Language switch bar missing or misplaced:\n" + "\n".join(switch_issues),
        )

    def test_markdown_links_and_language_track_isolation(self) -> None:
        broken_links: list[str] = []
        track_violations: list[str] = []

        repo_resolved = REPO_ROOT.resolve()
        for rel, fp in _iter_markdown_files():
            text = fp.read_text(encoding="utf-8")
            is_zh = _is_zh_markdown(rel)
            own_peer = _pair_name(fp.name)

            if rel == "README_ZH.md" and ZH_COMPROMISE_RE.search(text):
                track_violations.append("README_ZH.md still contains English-only compromise annotation")

            for lineno, label, raw_target in _iter_markdown_links(text):
                if raw_target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                target_path_str = raw_target.split("#", 1)[0]
                if not target_path_str:
                    continue

                resolved = (fp.parent / target_path_str).resolve()
                try:
                    resolved.relative_to(repo_resolved)
                except ValueError:
                    broken_links.append(f"{rel}:{lineno}: link escapes repo root -> {raw_target}")
                    continue

                if not resolved.exists():
                    broken_links.append(f"{rel}:{lineno}: broken link -> {raw_target}")
                    continue

                if resolved.suffix.lower() == ".md":
                    if is_zh:
                        if label == "English" and target_path_str == own_peer:
                            continue
                        if not resolved.name.endswith("_ZH.md"):
                            track_violations.append(
                                f"{rel}:{lineno}: ZH page links to EN markdown [{label}]({raw_target})"
                            )
                    else:
                        if label == ZH_LABEL and target_path_str == own_peer:
                            continue
                        if resolved.name.endswith("_ZH.md"):
                            track_violations.append(
                                f"{rel}:{lineno}: EN page links to ZH markdown [{label}]({raw_target})"
                            )

        self.assertEqual(
            broken_links,
            [],
            msg="Broken relative Markdown links detected:\n" + "\n".join(broken_links),
        )
        self.assertEqual(
            track_violations,
            [],
            msg="Language-track isolation violations detected:\n" + "\n".join(track_violations),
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
