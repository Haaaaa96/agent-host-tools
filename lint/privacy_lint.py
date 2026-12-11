#!/usr/bin/env python3
"""Generic privacy, secret, and build-artifact scanner with commit-range Git pre-push hook.

Standard library only (Python 3.11+). Ships no personal or host-specific identifiers;
built-in rules target generic build/secret artifacts while user-specific rules load externally:
  1. --rules <path> (repeatable)
  2. AGENT_PRIVACY_RULES environment variable
  3. .privacy-rules.json in the repository/scan root (if present)

Built-in universal protections (always active):
  - Flags any Python bytecode artifact (*.pyc, *.pyo, or __pycache__/ paths) and debug symbols (*.pdb)
  - Flags SSH private key filenames (id_* private keys and *.ppk)
  - Flags local secret JSON manifests and local DuckDB database files (.gitignore exempt)
  - Flags PEM/OpenSSH private key headers in text content
  - Scans relative file paths, UTF-8 / UTF-16 LE & BE BOM text, binary files (UTF-8 & UTF-16LE literal search),
    and ZIP-based containers (.zip, .docx, .xlsx, .pptx, .whl, .jar, .nupkg, .vsix, .apk, or PK magic)
  - Fail-closed on unreadable files, corrupt ZIPs, and oversized non-binary files
  - Commit-range scanning (--scan-git-commits) and pre-push stdin scanning (--pre-push-stdin)
    covering historical blobs (even deleted files) and commit author/committer emails

Exit codes:
  0 = clean / hook installed
  2 = privacy or artifact violation found
  1 = invocation / IO / external Git error
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_TEXT_SCAN_BYTES = 10 * 1024 * 1024  # 10 MB default cap
BINARY_SNIFF_BYTES = 4096
MAX_ZIP_DEPTH = 5
UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
HOOK_MARKER = "# Installed by agent-host-tools lint/privacy_lint.py"

ZIP_CONTAINER_SUFFIXES = frozenset({
    ".zip", ".docx", ".xlsx", ".pptx", ".whl", ".jar", ".nupkg", ".vsix", ".apk",
})
ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06")

MEDIA_SKIP_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".mp3", ".mp4", ".wav", ".ogg", ".mov", ".avi",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".pdf",
})

# Built via concatenation so self-scanning this source file produces 0 findings.
_SSH_KEY_NAMES = ("id_" + "rsa", "id_" + "ed25519", "id_" + "ecdsa", "id_" + "dsa")
_LOCAL_SECRETS_FILE = "local_" + "secrets.json"
_DUCKDB_SUFFIX = "." + "duckdb"

BUILTIN_FILENAME_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("python_bytecode_artifact", re.compile(r"(?:^|[/\\])__pycache__(?:[/\\]|$)|\.py[co]$", re.IGNORECASE)),
    ("debug_symbol_artifact", re.compile(r"\.pdb$", re.IGNORECASE)),
    (
        "sensitive_file_ssh_private_key",
        re.compile(r"(?:^|[/\\])(?:" + "|".join(re.escape(k) for k in _SSH_KEY_NAMES) + r")$|\.ppk$", re.IGNORECASE),
    ),
    ("sensitive_file_local_secrets", re.compile(r"(?:^|[/\\])" + re.escape(_LOCAL_SECRETS_FILE) + r"$", re.IGNORECASE)),
    ("sensitive_file_duckdb", re.compile(re.escape(_DUCKDB_SUFFIX) + r"$", re.IGNORECASE)),
]

BUILTIN_CONTENT_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("secret_ref_local_secrets", re.compile(r"\b" + re.escape(_LOCAL_SECRETS_FILE) + r"\b", re.IGNORECASE)),
    ("secret_ref_duckdb", re.compile(re.escape(_DUCKDB_SUFFIX) + r"\b", re.IGNORECASE)),
    ("private_key_header", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")),
]

GITIGNORE_EXEMPT_RULES = frozenset({"secret_ref_local_secrets", "secret_ref_duckdb"})

_BACKSLASH_1_OR_2 = r"\\{1,2}"
_PATH_LEFT_EDGE = r"(?<![A-Za-z0-9_.\-])"
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[/\\]+(.+)$")


@dataclass
class Finding:
    target: str
    rule: str
    line: int | None
    kind: str  # "filename" | "path" | "content" | "commit_meta" | "oversized" | "io_error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "rule": self.rule,
            "line": self.line,
            "kind": self.kind,
        }


@dataclass
class RuleSet:
    filename_rules: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)
    content_rules: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)
    custom_content_rules: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)
    binary_content_rules: list[tuple[str, re.Pattern[bytes]]] = field(default_factory=list)
    author_email_blocklist: list[re.Pattern[str]] = field(default_factory=list)
    loaded_rule_files: set[Path] = field(default_factory=set)
    max_text_bytes: int = MAX_TEXT_SCAN_BYTES


def expand_path(raw: str | os.PathLike[str]) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(raw))))


def _utf16le_ci_regex_bytes(text: str) -> bytes:
    parts: list[bytes] = []
    for ch in text:
        if ch.isascii() and ch.isalpha():
            parts.append(b"[" + ch.lower().encode("ascii") + ch.upper().encode("ascii") + b"]\x00")
        else:
            parts.append(re.escape(ch.encode("utf-16-le")))
    return b"".join(parts)


def _compile_binary_literal_rules(rule_id: str, literal: str) -> list[tuple[str, re.Pattern[bytes]]]:
    utf8_pat = re.compile(re.escape(literal.encode("utf-8")), re.IGNORECASE)
    utf16_pat = re.compile(_utf16le_ci_regex_bytes(literal))
    return [(f"{rule_id}_bin_utf8", utf8_pat), (f"{rule_id}_bin_utf16le", utf16_pat)]


def _compile_binary_path_rules(raw_path: str, index: int) -> list[tuple[str, re.Pattern[bytes]]]:
    cleaned = raw_path.strip().rstrip("/\\")
    if not cleaned:
        return []
    out: list[tuple[str, re.Pattern[bytes]]] = []
    m = _WIN_DRIVE_RE.match(cleaned)
    if m:
        drive = m.group(1)
        rest_parts = [p for p in re.split(r"[/\\]+", m.group(2)) if p]
        if not rest_parts:
            return []
        sep8 = br"\\{1,2}"
        sep16 = br"(?:\\\x00){1,2}"
        win8 = re.escape(f"{drive}:".encode("utf-8")) + sep8 + sep8.join(re.escape(p.encode("utf-8")) for p in rest_parts)
        win16 = _utf16le_ci_regex_bytes(f"{drive}:") + sep16 + sep16.join(_utf16le_ci_regex_bytes(p) for p in rest_parts)
        out.append((f"custom_path_{index}_win_bin_utf8", re.compile(win8, re.IGNORECASE)))
        out.append((f"custom_path_{index}_win_bin_utf16le", re.compile(win16)))
        for tag, variant in (
            ("posix", f"{drive}:/" + "/".join(rest_parts)),
            ("msys", f"/{drive.lower()}/" + "/".join(rest_parts)),
            ("wsl", f"/mnt/{drive.lower()}/" + "/".join(rest_parts)),
        ):
            out.extend(_compile_binary_literal_rules(f"custom_path_{index}_{tag}", variant))
        return out
    return _compile_binary_literal_rules(f"custom_path_{index}", cleaned.replace("\\", "/"))


def _compile_path_literal_rules(raw_path: str, index: int) -> list[tuple[str, re.Pattern[str]]]:
    cleaned = raw_path.strip().rstrip("/\\")
    if not cleaned:
        return []

    rules: list[tuple[str, re.Pattern[str]]] = []
    m = _WIN_DRIVE_RE.match(cleaned)
    if m:
        drive = m.group(1)
        rest_parts = [p for p in re.split(r"[/\\]+", m.group(2)) if p]
        if not rest_parts:
            return []
        win_body = re.escape(f"{drive}:") + _BACKSLASH_1_OR_2 + _BACKSLASH_1_OR_2.join(re.escape(p) for p in rest_parts)
        posix_body = re.escape(f"{drive}:/" + "/".join(rest_parts))
        msys_body = _PATH_LEFT_EDGE + re.escape(f"/{drive.lower()}/" + "/".join(rest_parts))
        wsl_body = _PATH_LEFT_EDGE + re.escape(f"/mnt/{drive.lower()}/" + "/".join(rest_parts))
        rules.append((f"custom_path_{index}_win", re.compile(win_body, re.IGNORECASE)))
        rules.append((f"custom_path_{index}_posix", re.compile(posix_body, re.IGNORECASE)))
        rules.append((f"custom_path_{index}_msys", re.compile(msys_body, re.IGNORECASE)))
        rules.append((f"custom_path_{index}_wsl", re.compile(wsl_body, re.IGNORECASE)))
        return rules

    posix_norm = cleaned.replace("\\", "/")
    rules.append((f"custom_path_{index}", re.compile(re.escape(posix_norm), re.IGNORECASE)))
    return rules


def build_ruleset(
    rule_files: list[Path] | None = None,
    *,
    max_text_bytes: int = MAX_TEXT_SCAN_BYTES,
) -> RuleSet:
    rs = RuleSet(
        filename_rules=list(BUILTIN_FILENAME_RULES),
        content_rules=list(BUILTIN_CONTENT_RULES),
        custom_content_rules=[],
        author_email_blocklist=[],
        loaded_rule_files=set(),
        max_text_bytes=max_text_bytes,
    )

    for rf in rule_files or []:
        resolved = rf.resolve()
        data = json.loads(resolved.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"Rules file must contain a JSON object: {resolved}")
        rs.loaded_rule_files.add(resolved)

        for idx, pl in enumerate(data.get("path_literals") or [], start=1):
            if isinstance(pl, str) and pl.strip():
                compiled = _compile_path_literal_rules(pl, idx)
                rs.content_rules.extend(compiled)
                rs.custom_content_rules.extend(compiled)
                rs.binary_content_rules.extend(_compile_binary_path_rules(pl, idx))

        for idx, lit in enumerate(data.get("literals") or [], start=1):
            if isinstance(lit, str) and lit.strip():
                pat = re.compile(re.escape(lit), re.IGNORECASE)
                entry = (f"custom_literal_{idx}", pat)
                rs.content_rules.append(entry)
                rs.custom_content_rules.append(entry)
                rs.binary_content_rules.extend(_compile_binary_literal_rules(f"custom_literal_{idx}", lit))

        for idx, rspec in enumerate(data.get("regex_rules") or [], start=1):
            if not isinstance(rspec, dict) or not rspec.get("pattern"):
                continue
            rid = str(rspec.get("id") or f"custom_regex_{idx}")
            flags = re.IGNORECASE if rspec.get("ignore_case", True) else 0
            entry = (rid, re.compile(str(rspec["pattern"]), flags))
            rs.content_rules.append(entry)
            rs.custom_content_rules.append(entry)

        for idx, fspec in enumerate(data.get("filename_regex_rules") or [], start=1):
            if not isinstance(fspec, dict) or not fspec.get("pattern"):
                continue
            rid = str(fspec.get("id") or f"custom_filename_{idx}")
            flags = re.IGNORECASE if fspec.get("ignore_case", True) else 0
            rs.filename_rules.append((rid, re.compile(str(fspec["pattern"]), flags)))

        for email in data.get("author_email_blocklist") or []:
            if isinstance(email, str) and email.strip():
                rs.author_email_blocklist.append(re.compile(re.escape(email.strip()), re.IGNORECASE))

    return rs


def resolve_rule_files(cli_rules: list[str], search_roots: list[Path]) -> list[Path]:
    if cli_rules:
        return [expand_path(p) for p in cli_rules]

    env_val = os.environ.get("AGENT_PRIVACY_RULES", "").strip()
    if env_val:
        parts = [p.strip() for p in env_val.split(os.pathsep) if p.strip()]
        return [expand_path(p) for p in parts]

    discovered: list[Path] = []
    seen: set[Path] = set()
    for root in search_roots:
        cand = (root if root.is_dir() else root.parent) / ".privacy-rules.json"
        if cand.is_file():
            res = cand.resolve()
            if res not in seen:
                seen.add(res)
                discovered.append(res)
    return discovered


def _has_utf16_bom(data: bytes) -> bool:
    return data[:2] in UTF16_BOMS


def _is_probably_binary(head: bytes) -> bool:
    if _has_utf16_bom(head):
        return False
    return b"\x00" in head[:BINARY_SNIFF_BYTES]


def _decode_text(data: bytes) -> str:
    if _has_utf16_bom(data):
        return data.decode("utf-16", errors="ignore")
    return data.decode("utf-8", errors="ignore")


def _scan_relative_path(
    rel_path: str,
    ruleset: RuleSet,
    *,
    target_display: str | None = None,
    skip_custom: bool = False,
) -> list[Finding]:
    hits: list[Finding] = []
    norm_path = rel_path.replace("\\", "/")
    display = target_display or norm_path

    for rule_id, pat in ruleset.filename_rules:
        if pat.search(norm_path):
            hits.append(Finding(target=display, rule=rule_id, line=None, kind="filename"))

    if not skip_custom:
        for rule_id, pat in ruleset.custom_content_rules:
            if pat.search(norm_path):
                hits.append(Finding(target=display, rule=rule_id, line=None, kind="path"))
    return hits


def _is_gitignore_name(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("commit:"):
        parts = norm.split(":", 2)
        if len(parts) == 3:
            norm = parts[2]
    if "!/" in norm:
        norm = norm.rsplit("!/", 1)[-1]
    return norm.rsplit("/", 1)[-1] == ".gitignore"


def _is_zip_container(name: str, head: bytes) -> bool:
    suffix = Path(name.replace("\\", "/")).suffix.lower()
    if suffix in ZIP_CONTAINER_SUFFIXES:
        return True
    return len(head) >= 4 and head[:4] in ZIP_MAGIC_PREFIXES


def _scan_binary_bytes(
    display_name: str,
    data: bytes,
    ruleset: RuleSet,
    *,
    skip_custom: bool = False,
) -> list[Finding]:
    if skip_custom or not data or not ruleset.binary_content_rules:
        return []
    hits: list[Finding] = []
    seen_rules: set[str] = set()
    for rule_id, pat in ruleset.binary_content_rules:
        if rule_id in seen_rules:
            continue
        if pat.search(data):
            seen_rules.add(rule_id)
            hits.append(Finding(target=display_name, rule=rule_id, line=None, kind="binary_content"))
    return hits


def _scan_text_bytes(
    display_name: str,
    data: bytes,
    ruleset: RuleSet,
    *,
    skip_custom: bool = False,
) -> list[Finding]:
    if not data:
        return []
    if _is_probably_binary(data):
        if len(data) <= ruleset.max_text_bytes:
            return _scan_binary_bytes(display_name, data, ruleset, skip_custom=skip_custom)
        return []
    if len(data) > ruleset.max_text_bytes:
        return [Finding(target=display_name, rule="oversized_unscanned_file", line=None, kind="oversized")]

    text = _decode_text(data)
    is_gitignore = _is_gitignore_name(display_name)
    active_rules = BUILTIN_CONTENT_RULES if skip_custom else ruleset.content_rules

    hits: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule_id, pat in active_rules:
            if is_gitignore and rule_id in GITIGNORE_EXEMPT_RULES:
                continue
            if pat.search(line):
                hits.append(Finding(target=display_name, rule=rule_id, line=lineno, kind="content"))
    return hits


def _scan_zip_bytes(
    archive_display: str,
    raw_zip: bytes,
    ruleset: RuleSet,
    *,
    depth: int = 0,
) -> list[Finding]:
    if depth > MAX_ZIP_DEPTH:
        return [Finding(target=archive_display, rule="zip_nesting_limit_exceeded", line=None, kind="io_error")]
    hits: list[Finding] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                member_name = info.filename.replace("\\", "/")
                member_display = f"{archive_display}!/{member_name}"
                hits.extend(_scan_relative_path(member_name, ruleset, target_display=member_display))

                suffix = Path(member_name).suffix.lower()
                if suffix in MEDIA_SKIP_SUFFIXES:
                    continue

                with zf.open(info) as fp:
                    head = fp.read(BINARY_SNIFF_BYTES)

                if _is_zip_container(member_name, head):
                    if info.file_size > ruleset.max_text_bytes * 5:
                        hits.append(Finding(target=member_display, rule="oversized_unscanned_file", line=None, kind="oversized"))
                    else:
                        hits.extend(_scan_zip_bytes(member_display, zf.read(info), ruleset, depth=depth + 1))
                    continue

                if info.file_size <= ruleset.max_text_bytes:
                    hits.extend(_scan_text_bytes(member_display, zf.read(info), ruleset))
                elif not _is_probably_binary(head):
                    hits.append(Finding(target=member_display, rule="oversized_unscanned_file", line=None, kind="oversized"))
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError) as exc:
        hits.append(Finding(target=f"{archive_display} ({type(exc).__name__})", rule="zip_read_error", line=None, kind="io_error"))
    return hits


def scan_bytes_payload(
    display_name: str,
    data: bytes,
    ruleset: RuleSet,
    *,
    skip_custom: bool = False,
) -> list[Finding]:
    hits = _scan_relative_path(display_name, ruleset, skip_custom=skip_custom)
    suffix = Path(display_name.replace("\\", "/")).suffix.lower()
    if suffix in MEDIA_SKIP_SUFFIXES:
        return hits
    if _is_zip_container(display_name, data[:4]):
        hits.extend(_scan_zip_bytes(display_name, data, ruleset))
        return hits
    hits.extend(_scan_text_bytes(display_name, data, ruleset, skip_custom=skip_custom))
    return hits


def scan_file(file_path: Path, ruleset: RuleSet, *, base_display: str | None = None) -> list[Finding]:
    display = (base_display or str(file_path)).replace("\\", "/")
    try:
        resolved = file_path.resolve()
    except OSError:
        resolved = file_path
    skip_custom = resolved in ruleset.loaded_rule_files

    hits = _scan_relative_path(display, ruleset, skip_custom=skip_custom)
    suffix = file_path.suffix.lower()
    if suffix in MEDIA_SKIP_SUFFIXES:
        return hits

    try:
        size = file_path.stat().st_size
        with file_path.open("rb") as fp:
            head = fp.read(BINARY_SNIFF_BYTES)

        if _is_zip_container(display, head):
            if size > ruleset.max_text_bytes * 5:
                hits.append(Finding(target=display, rule="oversized_unscanned_file", line=None, kind="oversized"))
            else:
                hits.extend(_scan_zip_bytes(display, file_path.read_bytes(), ruleset))
            return hits

        if size <= ruleset.max_text_bytes:
            hits.extend(_scan_text_bytes(display, file_path.read_bytes(), ruleset, skip_custom=skip_custom))
        elif not _is_probably_binary(head):
            hits.append(Finding(target=display, rule="oversized_unscanned_file", line=None, kind="oversized"))
    except OSError as exc:
        # Fail-closed on unreadable files
        hits.append(Finding(target=f"{display} ({type(exc).__name__})", rule="unreadable_file", line=None, kind="io_error"))
    return hits


def scan_target(target: Path, ruleset: RuleSet) -> list[Finding]:
    if not target.exists():
        raise FileNotFoundError(f"Scan target does not exist: {target}")
    if target.is_file():
        return scan_file(target, ruleset)

    hits: list[Finding] = []
    for root, dirs, files in os.walk(target):
        # Intentionally do NOT skip __pycache__: bytecode artifacts must be flagged.
        dirs[:] = sorted(d for d in dirs if d not in (".git", "node_modules", ".venv"))
        root_p = Path(root)
        for fname in sorted(files):
            fp = root_p / fname
            rel = str(fp.relative_to(target)).replace("\\", "/")
            hits.extend(scan_file(fp, ruleset, base_display=rel))
    return hits


def _run_git(repo_dir: Path, git_args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    completed = subprocess.run(
        ["git", "-C", str(repo_dir), *git_args],
        capture_output=True,
        timeout=120,
    )
    if check and completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(git_args)} failed in {repo_dir} ({completed.returncode}): {err}")
    return completed


def list_git_tracked_files(repo_dir: Path) -> list[str]:
    completed = _run_git(repo_dir, ["ls-files", "-z"])
    raw = completed.stdout.decode("utf-8", errors="surrogateescape")
    return [p for p in raw.split("\0") if p]


def scan_git_tracked(repo_dir: Path, ruleset: RuleSet) -> list[Finding]:
    if not repo_dir.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {repo_dir}")
    hits: list[Finding] = []
    for rel in list_git_tracked_files(repo_dir):
        fp = repo_dir / rel
        if not fp.is_file():
            continue
        hits.extend(scan_file(fp, ruleset, base_display=rel))
    return hits


def _list_commits_for_spec(repo_dir: Path, rev_args: list[str]) -> list[str]:
    completed = _run_git(repo_dir, ["rev-list", *rev_args])
    out = completed.stdout.decode("utf-8", errors="replace")
    return [line.strip() for line in out.splitlines() if line.strip()]


def scan_git_commits(repo_dir: Path, rev_spec: str | list[str], ruleset: RuleSet) -> list[Finding]:
    """Scan all commits in rev_spec: author/committer emails, commit messages, and every tree blob."""
    if not repo_dir.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {repo_dir}")

    rev_args = rev_spec if isinstance(rev_spec, list) else rev_spec.split()
    commits = _list_commits_for_spec(repo_dir, rev_args)
    if not commits:
        return []

    hits: list[Finding] = []
    scanned_blobs: set[tuple[str, str]] = set()

    for sha in commits:
        short_sha = sha[:12]

        # 1. Inspect commit metadata (author/committer names & emails, commit message)
        meta_out = _run_git(repo_dir, ["show", "-s", "--format=%ae%n%ce%n%an%n%cn%n%B", sha]).stdout.decode(
            "utf-8", errors="replace"
        )
        meta_lines = meta_out.splitlines()
        author_email = meta_lines[0] if len(meta_lines) > 0 else ""
        committer_email = meta_lines[1] if len(meta_lines) > 1 else ""
        author_name = meta_lines[2] if len(meta_lines) > 2 else ""
        committer_name = meta_lines[3] if len(meta_lines) > 3 else ""
        commit_msg_lines = meta_lines[4:] if len(meta_lines) > 4 else []

        for label, email_val in (("author_email", author_email), ("committer_email", committer_email)):
            if not email_val:
                continue
            for pat in ruleset.author_email_blocklist:
                if pat.search(email_val):
                    hits.append(Finding(target=f"commit:{short_sha}:{label}", rule="blocked_author_email", line=None, kind="commit_meta"))
            for rule_id, pat in ruleset.custom_content_rules:
                if pat.search(email_val):
                    hits.append(Finding(target=f"commit:{short_sha}:{label}", rule=rule_id, line=None, kind="commit_meta"))

        for label, name_val in (("author_name", author_name), ("committer_name", committer_name)):
            if not name_val:
                continue
            for rule_id, pat in ruleset.custom_content_rules:
                if pat.search(name_val):
                    hits.append(Finding(target=f"commit:{short_sha}:{label}", rule=rule_id, line=None, kind="commit_meta"))

        for lineno, msg_line in enumerate(commit_msg_lines, start=1):
            for rule_id, pat in ruleset.custom_content_rules:
                if pat.search(msg_line):
                    hits.append(Finding(target=f"commit:{short_sha}:message", rule=rule_id, line=lineno, kind="commit_meta"))

        # 2. Inspect every blob in the commit tree (deduplicated by (blob_sha, rel_path))
        tree_raw = _run_git(repo_dir, ["ls-tree", "-r", "-z", sha]).stdout
        for entry in tree_raw.split(b"\0"):
            if not entry:
                continue
            tab_idx = entry.find(b"\t")
            if tab_idx == -1:
                continue
            header = entry[:tab_idx].decode("utf-8", errors="replace").split()
            if len(header) < 3 or header[1] != "blob":
                continue
            blob_sha = header[2]
            rel_path = entry[tab_idx + 1 :].decode("utf-8", errors="surrogateescape").replace("\\", "/")

            blob_key = (blob_sha, rel_path)
            if blob_key in scanned_blobs:
                continue
            scanned_blobs.add(blob_key)

            # Skip custom rules only if rel_path corresponds to a loaded rule file inside repo_dir
            try:
                skip_custom = (repo_dir / rel_path).resolve() in ruleset.loaded_rule_files
            except OSError:
                skip_custom = False

            display = f"commit:{short_sha}:{rel_path}"
            hits.extend(_scan_relative_path(rel_path, ruleset, target_display=display, skip_custom=skip_custom))

            suffix = Path(rel_path).suffix.lower()
            if suffix in MEDIA_SKIP_SUFFIXES:
                continue

            size_proc = _run_git(repo_dir, ["cat-file", "-s", blob_sha])
            blob_size = int(size_proc.stdout.decode("utf-8", errors="replace").strip() or "0")

            if blob_size > ruleset.max_text_bytes * 5:
                hits.append(Finding(target=display, rule="oversized_unscanned_file", line=None, kind="oversized"))
                continue

            blob_bytes = _run_git(repo_dir, ["cat-file", "blob", blob_sha]).stdout
            if _is_zip_container(rel_path, blob_bytes[:4]):
                hits.extend(_scan_zip_bytes(display, blob_bytes, ruleset))
                continue

            if blob_size > ruleset.max_text_bytes:
                if not _is_probably_binary(blob_bytes[:BINARY_SNIFF_BYTES]):
                    hits.append(Finding(target=display, rule="oversized_unscanned_file", line=None, kind="oversized"))
                continue

            hits.extend(_scan_text_bytes(display, blob_bytes, ruleset, skip_custom=skip_custom))

    return hits


def _has_remote_tracking_refs(repo_dir: Path, remote_name: str) -> bool:
    if not remote_name or "/" in remote_name or ":" in remote_name or remote_name.startswith("-"):
        return False
    proc = _run_git(repo_dir, ["for-each-ref", "--count=1", f"refs/remotes/{remote_name}/"], check=False)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def scan_pre_push_stdin(
    repo_dir: Path,
    stdin_text: str,
    ruleset: RuleSet,
    *,
    remote_name: str | None = None,
) -> list[Finding]:
    """Handle Git pre-push hook stdin (<local_ref> <local_sha> <remote_ref> <remote_sha>)."""
    hits = scan_git_tracked(repo_dir, ruleset)

    lines = [ln.strip() for ln in stdin_text.splitlines() if ln.strip()]
    if not lines:
        head_check = _run_git(repo_dir, ["rev-parse", "--verify", "HEAD"], check=False)
        if head_check.returncode == 0:
            hits.extend(scan_git_commits(repo_dir, ["HEAD"], ruleset))
        return hits

    use_target_remote = bool(remote_name and _has_remote_tracking_refs(repo_dir, remote_name))

    for ln in lines:
        parts = ln.split()
        if len(parts) < 4:
            continue
        _local_ref, local_sha, _remote_ref, remote_sha = parts[:4]
        if set(local_sha) == {"0"}:
            # Remote branch deletion; no commits pushed
            continue
        if set(remote_sha) == {"0"}:
            # New branch: only exclude commits already known to be on THAT target remote,
            # never commits on a separate private remote; if target remote has no tracking
            # refs (or is a URL / unknown), scan local_sha history in full.
            if use_target_remote:
                hits.extend(scan_git_commits(repo_dir, [local_sha, "--not", f"--remotes={remote_name}"], ruleset))
            else:
                hits.extend(scan_git_commits(repo_dir, [local_sha], ruleset))
        else:
            hits.extend(scan_git_commits(repo_dir, [f"{remote_sha}..{local_sha}"], ruleset))
    return hits


def _backup_foreign_hook(hook_path: Path) -> Path:
    backup = hook_path.with_name("pre-push.bak")
    if backup.exists():
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = hook_path.with_name(f"pre-push.bak.{ts}")
    shutil.copy2(hook_path, backup)
    return backup


def install_pre_push_hook(
    repo_dir: Path,
    *,
    force: bool = False,
    rules_paths: list[Path] | None = None,
) -> Path:
    git_dir = repo_dir / ".git"
    if not git_dir.is_dir():
        raise ValueError(f"Not a git repository (missing .git directory): {repo_dir}")
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-push"

    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER not in existing:
            if not force:
                raise FileExistsError(
                    f"Refusing to overwrite existing foreign pre-push hook: {hook_path} "
                    "(re-run with --force-hook to back it up as pre-push.bak and replace it)"
                )
            _backup_foreign_hook(hook_path)

    py_exe = Path(sys.executable).resolve().as_posix()
    script_path = Path(__file__).resolve().as_posix()
    rules_flags = ""
    for rp in rules_paths or []:
        rules_flags += f' --rules "{rp.resolve().as_posix()}"'

    hook_body = (
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        f'"{py_exe}" "{script_path}" --pre-push-stdin --remote "$1" --repo "."{rules_flags}\n'
        "rc=$?\n"
        "if [ $rc -ne 0 ]; then\n"
        '  echo "[pre-push] Blocked: privacy_lint.py detected private or disallowed artifacts." >&2\n'
        "  exit $rc\n"
        "fi\n"
        "exit 0\n"
    )
    hook_path.write_text(hook_body, encoding="utf-8", newline="\n")
    try:
        cur_mode = hook_path.stat().st_mode
        hook_path.chmod(cur_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return hook_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generic privacy, secret, and build-artifact scanner for repos, commits, and ZIP archives."
    )
    parser.add_argument(
        "--rules",
        action="append",
        default=[],
        help="Path to JSON rules file (repeatable; overrides AGENT_PRIVACY_RULES and .privacy-rules.json).",
    )
    parser.add_argument(
        "--scan",
        action="append",
        default=[],
        help="File, directory, or .zip archive to scan (repeatable).",
    )
    parser.add_argument(
        "--scan-git-tracked",
        action="append",
        default=[],
        help="Scan Git tracked files in this repository directory (repeatable).",
    )
    parser.add_argument(
        "--scan-git-commits",
        action="append",
        default=[],
        help="Scan commit range (rev_spec, e.g. HEAD~5..HEAD or HEAD) in --repo (repeatable).",
    )
    parser.add_argument(
        "--pre-push-stdin",
        action="store_true",
        help="Read Git pre-push hook stdin ref updates and scan tracked files + pushed commit blobs.",
    )
    parser.add_argument(
        "--remote",
        default=None,
        help="Target Git remote name passed by pre-push ($1) so other remotes do not mask unpushed history.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository directory used with --scan-git-commits and --pre-push-stdin (default: '.').",
    )
    parser.add_argument(
        "--install-hook",
        default=None,
        help="Install commit-aware Git pre-push hook into target repository directory.",
    )
    parser.add_argument(
        "--force-hook",
        action="store_true",
        help="With --install-hook: back up an existing foreign pre-push hook and replace it.",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=MAX_TEXT_SCAN_BYTES,
        help=f"Maximum text file size in bytes before fail-closed oversized finding (default: {MAX_TEXT_SCAN_BYTES}).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = build_parser()
    args = parser.parse_args(argv)

    has_action = any([
        args.scan,
        args.scan_git_tracked,
        args.scan_git_commits,
        args.pre_push_stdin,
        args.install_hook,
    ])
    if not has_action:
        parser.print_help(sys.stderr)
        return 1

    try:
        search_roots: list[Path] = []
        for s in args.scan:
            search_roots.append(expand_path(s))
        for r in args.scan_git_tracked:
            search_roots.append(expand_path(r))
        if args.scan_git_commits or args.pre_push_stdin:
            search_roots.append(expand_path(args.repo))
        if args.install_hook:
            search_roots.append(expand_path(args.install_hook))
        if not search_roots:
            search_roots.append(Path.cwd())

        rule_files = resolve_rule_files(args.rules, search_roots)
        ruleset = build_ruleset(rule_files, max_text_bytes=args.max_bytes)

        if args.install_hook:
            explicit_rules = [expand_path(p) for p in args.rules] if args.rules else None
            hp = install_pre_push_hook(
                expand_path(args.install_hook),
                force=args.force_hook,
                rules_paths=explicit_rules,
            )
            if args.json:
                print(json.dumps({"ok": True, "hook": str(hp)}, ensure_ascii=True))
            else:
                print(f"Installed commit-aware pre-push privacy hook: {hp}")

        if args.scan or args.scan_git_tracked or args.scan_git_commits or args.pre_push_stdin:
            all_findings: list[Finding] = []
            for s in args.scan:
                all_findings.extend(scan_target(expand_path(s), ruleset))
            for repo in args.scan_git_tracked:
                all_findings.extend(scan_git_tracked(expand_path(repo), ruleset))
            for rev_spec in args.scan_git_commits:
                all_findings.extend(scan_git_commits(expand_path(args.repo), rev_spec, ruleset))
            if args.pre_push_stdin:
                stdin_text = sys.stdin.read()
                all_findings.extend(
                    scan_pre_push_stdin(
                        expand_path(args.repo),
                        stdin_text,
                        ruleset,
                        remote_name=args.remote,
                    )
                )

            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": len(all_findings) == 0,
                            "finding_count": len(all_findings),
                            "findings": [f.to_dict() for f in all_findings],
                        },
                        ensure_ascii=True,
                    )
                )
            else:
                if not all_findings:
                    print("PASS: 0 privacy/artifact findings.")
                else:
                    print(f"FAIL: {len(all_findings)} privacy/artifact finding(s) detected:", file=sys.stderr)
                    for f in all_findings:
                        loc = f":{f.line}" if f.line is not None else ""
                        print(f"  - [{f.rule}] ({f.kind}) {f.target}{loc}", file=sys.stderr)
            if all_findings:
                return 2
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
