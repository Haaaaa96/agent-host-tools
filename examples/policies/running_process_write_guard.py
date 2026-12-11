#!/usr/bin/env python3
"""Example PreToolUse guard: block hot-writes to a directory while a process from it is running.

Use case: prevent coding agents from overwriting binaries, plugins, or config files
inside an installed application or local service directory while that application is
actively running.

Configuration:
  --watch-root <dir>           Directory root to protect against hot-writes (repeatable).
  AGENT_RUNNING_GUARD_ROOTS    Fallback os.pathsep-delimited list of directory roots.
  AGENT_GUARD_HIT_LOG          Optional override for sanitized hit log path.
  AGENT_GUARD_ERROR_LOG        Optional override for error log path.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GUARDS_DIR = str(_REPO_ROOT / "guards")
if _GUARDS_DIR not in sys.path:
    sys.path.insert(0, _GUARDS_DIR)

import policy_engine  # noqa: E402

GUARD_NAME = "running_process_write_guard"

WRITE_CMD_RE = re.compile(
    r"\b(?:copy-item|move-item|remove-item|expand-archive|set-content|out-file|"
    r"cp|mv|rm|copy|xcopy|robocopy|tar|7z|write_bytes|shutil\.copy|zipfile)\b",
    re.IGNORECASE,
)


def _norm_root(raw: str) -> str:
    return policy_engine.norm_resolved(raw)


def resolve_watch_roots(cli_roots: list[str] | None = None) -> list[str]:
    raw_items: list[str] = list(cli_roots or [])
    if not raw_items:
        env_val = os.environ.get("AGENT_RUNNING_GUARD_ROOTS", "").strip()
        if env_val:
            raw_items = [p.strip() for p in env_val.split(os.pathsep) if p.strip()]
    return [_norm_root(r) for r in raw_items if r.strip()]


def find_running_process_under_root(root_norm: str) -> str:
    """Return process name if any running process executable resides under root_norm."""
    if os.name == "nt":
        shell_exe = shutil.which("pwsh") or shutil.which("powershell")
        if not shell_exe:
            return ""
        # Match normalized forward-slash paths inside PowerShell safely via environment variable
        env = os.environ.copy()
        env["_GUARD_ROOT_NORM"] = root_norm.rstrip("/") + "/"
        ps_cmd = (
            "$r = $env:_GUARD_ROOT_NORM; "
            "Get-Process | Where-Object { $_.Path -and (($_.Path -replace '\\\\', '/').ToLower().StartsWith($r)) } | "
            "Select-Object -First 1 -ExpandProperty ProcessName"
        )
        completed = subprocess.run(
            [shell_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            env=env,
            timeout=5,
        )
        out = (completed.stdout or "").strip()
        return out.splitlines()[0].strip() if out else ""

    # POSIX fallback via /proc/<pid>/exe
    proc_root = Path("/proc")
    if proc_root.is_dir():
        prefix = root_norm.rstrip("/") + "/"
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                exe = os.readlink(entry / "exe").replace("\\", "/").lower()
                if exe.startswith(prefix):
                    return (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip() or entry.name
            except OSError:
                continue
    return ""


def _match_watched_root(path_or_cmd: str, watch_roots: list[str], *, is_command: bool, base_cwd: str | None) -> str | None:
    if not path_or_cmd or not watch_roots:
        return None
    if not is_command:
        target = policy_engine.norm_resolved(path_or_cmd, base_cwd)
        for root in watch_roots:
            if target == root or target.startswith(root + "/"):
                return root
        return None

    if not WRITE_CMD_RE.search(path_or_cmd):
        return None
    cmd_norm = path_or_cmd.replace("\\", "/").lower()
    cwd_norm = policy_engine.norm_resolved(base_cwd or os.getcwd())
    for root in watch_roots:
        if cwd_norm == root or cwd_norm.startswith(root + "/"):
            return root
        if root in cmd_norm:
            return root
    return None


def evaluate_payload(
    payload: dict,
    watch_roots: list[str],
    *,
    process_finder: Callable[[str], str] = find_running_process_under_root,
) -> dict:
    base_cwd = str(payload.get("cwd") or "") or None
    tc = payload.get("toolCall") or {}
    name = str(tc.get("name") or "").lower()
    args = tc.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    matched_root: str | None = None
    if name in ("write_file", "edit_file"):
        matched_root = _match_watched_root(
            str(args.get("Path") or ""), watch_roots, is_command=False, base_cwd=base_cwd
        )
    elif name == "run_command":
        matched_root = _match_watched_root(
            str(args.get("CommandLine") or ""), watch_roots, is_command=True, base_cwd=base_cwd
        )

    if matched_root:
        proc_name = process_finder(matched_root)
        if proc_name:
            policy_engine.log_guard_hit(GUARD_NAME, "deny", "running_process_hotwrite", name)
            return {
                "decision": "deny",
                "reason": (
                    f"Hot-write lock triggered: process '{proc_name}' is currently running from "
                    "the protected target directory. Stage updates separately and apply after the process exits."
                ),
            }

    return {"decision": "allow"}


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="ignore")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Block writes into directories with active running processes")
    parser.add_argument("--watch-root", action="append", default=[], help="Directory root to protect (repeatable)")
    args = parser.parse_args(argv)

    try:
        watch_roots = resolve_watch_roots(args.watch_root)
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            print(json.dumps({"decision": "allow"}, ensure_ascii=True))
            return 0
        result = evaluate_payload(payload, watch_roots)
        print(json.dumps(result, ensure_ascii=True))
    except Exception as exc:
        policy_engine.log_guard_error(GUARD_NAME, f"fail-open on {type(exc).__name__}: {exc}")
        print(json.dumps({"decision": "allow"}, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
