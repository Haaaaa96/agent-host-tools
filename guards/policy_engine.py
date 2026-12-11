#!/usr/bin/env python3
"""Platform-neutral safety policy engine for coding-agent PreToolUse hooks.

Standard library only. Evaluates platform-independent ActionRequest records:
  {op: "read" | "write" | "exec", path: str, command: str, cwd: str, raw_tool: str}
and returns a Decision:
  {decision: "allow" | "deny" | "ask", rule: str, reason: str}

Policy loading priority:
  1. Explicit policy_path (--policy)
  2. AGENT_GUARD_POLICY environment variable
  3. Built-in minimal safety policy (blocks force push, .ssh private key reads/writes,
     and .agents/secrets reads/writes; allows .ssh/*.pub reads)

Security invariants:
  - Command override_flag (e.g. --confirm-override) downgrades deny -> ask for human
    confirmation; it NEVER silently converts a blocked command into allow.
  - Hit logs store only sanitized metadata {ts, guard, decision, rule, tool} with zero
    command strings, file paths, or arguments.

Known limitations (accident guardrails, not an OS sandbox):
  - Path/key read rules apply to op="read" file-tool requests (Read, read_file, Grep),
    not arbitrary shell commands that read files (e.g. cat, type, Get-Content).
  - Shell force-push detection unwraps common shells (cmd, powershell/pwsh, bash, sh, wsl),
    script blocks ({ ... }), and command substitutions ($(...), `...`), but does not evaluate
    arbitrary dynamic indirection (xargs, Invoke-Expression/iex, Start-Process, git aliases,
    or remote.<name>.mirror git config settings).
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_POLICY_DATA: dict[str, Any] = {
    "schema_version": 1,
    "fail_mode": "open",
    "audit_unknown_tools": False,
    "protected_write_paths": [
        {
            "id": "secrets_or_ssh_write",
            "path_contains": ["/.agents/secrets/", "/.ssh/"],
            "action": "deny",
            "reason": "Direct writes to .agents/secrets or .ssh directories are blocked by default host policy.",
        }
    ],
    "sensitive_read_paths": [
        {
            "id": "secrets_dir_read",
            "path_contains": ["/.agents/secrets/"],
            "action": "deny",
            "reason": "Direct reads of .agents/secrets are blocked by default host policy.",
        }
    ],
    "sensitive_key_read_rules": [
        {
            "id": "ssh_private_key_read",
            "dir_contains": ["/.ssh/"],
            "allow_suffixes": [".pub"],
            "deny_name_prefixes": ["id_"],
            "deny_name_markers": ["private"],
            "deny_suffixes": [".pem", ".ppk", ".key"],
            "deny_exact_dir_names": [".ssh"],
            "action": "deny",
            "reason": "Reading SSH private key material is blocked (.pub public keys remain readable).",
        }
    ],
    "command_rules": [
        {
            "id": "git_force_push_blocked",
            "kind": "git_force_push",
            "action": "deny",
            "reason": "Force pushing (git push --force / -f / +ref / --mirror) is blocked by host policy.",
        }
    ],
}

SHELL_WRAPPERS = frozenset({
    "cmd", "cmd.exe",
    "powershell", "powershell.exe",
    "pwsh", "pwsh.exe",
    "bash", "bash.exe",
    "sh", "sh.exe",
    "zsh", "dash",
    "wsl", "wsl.exe",
})

GIT_GLOBAL_VALUE_FLAGS = frozenset({
    "-c", "-C", "--git-dir", "--work-tree", "--namespace",
    "--super-prefix", "--config-env", "--exec-path",
})

GIT_PUSH_VALUE_FLAGS = frozenset({
    "-o", "--push-option", "--repo", "--receive-pack", "--exec",
})

PREFIX_SKIP_COMMANDS = frozenset({"command", "builtin", "nohup", "time", "call", "&", "."})

APPLY_PATCH_PATH_RE = re.compile(
    r"^\*\*\*\s+(?:(?:Update|Add|Delete)\s+File|Move\s+to):\s+(.+)$",
    re.MULTILINE,
)


def extract_patch_paths(payload_or_text: dict | str | list) -> list[str]:
    """Extract all target file paths from an apply_patch payload or shell heredoc."""
    raw = ""
    if isinstance(payload_or_text, str):
        raw = payload_or_text
    elif isinstance(payload_or_text, list):
        raw = "\n".join(str(x) for x in payload_or_text)
    elif isinstance(payload_or_text, dict):
        for key in ("patch", "input", "content", "command", "cmd", "diff"):
            val = payload_or_text.get(key)
            if val:
                raw = "\n".join(str(x) for x in val) if isinstance(val, list) else str(val)
                break
    return [m.group(1).strip() for m in APPLY_PATCH_PATH_RE.finditer(raw) if m.group(1).strip()]


@dataclass(frozen=True)
class ActionRequest:
    op: str  # "read" | "write" | "exec"
    path: str = ""
    command: str = ""
    cwd: str = ""
    raw_tool: str = ""


@dataclass(frozen=True)
class Decision:
    decision: str  # "allow" | "deny" | "ask"
    rule: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, str]:
        out = {"decision": self.decision}
        if self.rule:
            out["rule"] = self.rule
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass
class CompiledPolicy:
    fail_mode: str = "open"
    audit_unknown_tools: bool = False
    load_error: str = ""
    protected_write_paths: list[dict[str, Any]] = field(default_factory=list)
    sensitive_read_paths: list[dict[str, Any]] = field(default_factory=list)
    sensitive_key_read_rules: list[dict[str, Any]] = field(default_factory=list)
    command_rules: list[dict[str, Any]] = field(default_factory=list)
    workspace_rules: list[dict[str, Any]] = field(default_factory=list)


def expand_path(raw: str | os.PathLike[str]) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(raw))))


def default_log_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "agent-host-tools" / "guards"
    return expand_path("~/.agent-host-tools/guards")


def get_hit_log_path() -> Path:
    override = os.environ.get("AGENT_GUARD_HIT_LOG", "").strip()
    if override:
        return expand_path(override)
    return default_log_dir() / "guard-hits.jsonl"


def get_error_log_path() -> Path:
    override = os.environ.get("AGENT_GUARD_ERROR_LOG", "").strip()
    if override:
        return expand_path(override)
    return default_log_dir() / "guard-errors.log"


def log_guard_hit(guard_name: str, decision: str, rule: str, tool: str) -> None:
    """Append sanitized metadata only (never paths, commands, or arguments)."""
    try:
        hit_path = get_hit_log_path()
        hit_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "guard": str(guard_name),
            "decision": str(decision),
            "rule": str(rule),
            "tool": str(tool),
        }
        with hit_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=True) + "\n")
    except Exception:
        pass


def log_guard_error(guard_name: str, message: str) -> None:
    try:
        err_path = get_error_log_path()
        err_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with err_path.open("a", encoding="utf-8") as fp:
            fp.write(f"{ts} [{guard_name}] {message}\n")
    except Exception:
        pass


def norm_resolved(raw_path: str, base_cwd: str | None = None) -> str:
    """Expand env/user vars, resolve relative paths against base_cwd, and normalize to lowercase POSIX slashes."""
    if not raw_path:
        return ""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        expanded = os.path.expandvars(os.path.expanduser(cleaned))
        p = Path(expanded)
        if not p.is_absolute():
            root = expand_path(base_cwd) if base_cwd else Path.cwd()
            p = root / p
        resolved = os.path.normpath(str(p))
    except Exception:
        resolved = cleaned
    return resolved.replace("\\", "/").rstrip("/").lower()


def _normalize_match_fragment(fragment: str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(fragment.strip()))
    return expanded.replace("\\", "/").lower()


def _path_variants(root: str) -> list[str]:
    norm = _normalize_match_fragment(root).rstrip("/")
    variants = [norm]
    if len(norm) >= 2 and norm[1] == ":":
        drive = norm[0].lower()
        rest = norm[2:]
        variants.append(f"/{drive}{rest}")
        variants.append(f"/mnt/{drive}{rest}")
    return variants


# --- Shell command tokenizer & git force-push analyzer ---

def _extract_subshells(cmd: str) -> list[str]:
    """Extract command substitutions $(...) and `...` outside single quotes."""
    subs: list[str] = []
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False

    while i < n:
        ch = cmd[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if ch == "\\" and not in_single and i + 1 < n and cmd[i + 1] in ('"', "$", "`", "\\"):
            i += 2
            continue
        if not in_single:
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                depth = 1
                j = i + 2
                s_in_s = False
                s_in_d = False
                while j < n and depth > 0:
                    c2 = cmd[j]
                    if c2 == "'" and not s_in_d:
                        s_in_s = not s_in_s
                    elif c2 == '"' and not s_in_s:
                        s_in_d = not s_in_d
                    elif not s_in_s and not s_in_d:
                        if c2 == "(":
                            depth += 1
                        elif c2 == ")":
                            depth -= 1
                    j += 1
                if depth == 0:
                    subs.append(cmd[i + 2 : j - 1])
                    i = j
                    continue
            elif ch == "`":
                j = i + 1
                while j < n and cmd[j] != "`":
                    if cmd[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    j += 1
                if j < n:
                    subs.append(cmd[i + 1 : j])
                    i = j + 1
                    continue
        i += 1
    return subs


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a command string on top-level unquoted shell separators (;, &&, ||, |, &, {, }, newlines)."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)

    while i < n:
        ch = cmd[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and in_double and i + 1 < n and cmd[i + 1] in ('"', "\\"):
            buf.append(cmd[i : i + 2])
            i += 2
            continue
        if not in_single and not in_double:
            if ch in (";", "\r", "\n", "{", "}", "(", ")"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            if ch in ("|", "&"):
                # Keep PowerShell leading call operator `& "path\git.exe"` intact when buf is empty
                if ch == "&" and not "".join(buf).strip():
                    buf.append(ch)
                    i += 1
                    continue
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                if i + 1 < n and cmd[i + 1] == ch:
                    i += 2
                else:
                    i += 1
                continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment(segment: str) -> list[str]:
    """Tokenize a shell command segment without mangling Windows backslashes."""
    tokens: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    has_token = False
    i = 0
    n = len(segment)

    while i < n:
        ch = segment[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            has_token = True
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            has_token = True
            i += 1
            continue
        if ch == "\\" and in_double and i + 1 < n and segment[i + 1] == '"':
            cur.append('"')
            has_token = True
            i += 2
            continue
        if not in_single and not in_double and ch.isspace():
            if has_token:
                tokens.append("".join(cur))
                cur = []
                has_token = False
            i += 1
            continue
        cur.append(ch)
        has_token = True
        i += 1

    if has_token:
        tokens.append("".join(cur))
    return tokens


def _exe_basename(token: str) -> str:
    cleaned = token.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    return cleaned.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _strip_command_prefixes(tokens: list[str]) -> list[str]:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        low = tok.lower()
        # Shell env assignment VAR=VALUE
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            idx += 1
            continue
        if low in PREFIX_SKIP_COMMANDS:
            idx += 1
            continue
        if low == "env":
            idx += 1
            while idx < n:
                if tokens[idx] in ("-u", "--unset", "-C", "--chdir") and idx + 1 < n:
                    idx += 2
                elif tokens[idx].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx]):
                    idx += 1
                else:
                    break
            continue
        if low == "sudo":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-u", "-g", "-C", "-h", "-p") and idx + 1 < n:
                    idx += 2
                else:
                    idx += 1
            continue
        if low == "start":
            idx += 1
            while idx < n and (tokens[idx].startswith("/") or tokens[idx] == ""):
                idx += 1
            continue
        break
    return tokens[idx:]


def _is_git_force_long_option(tok: str) -> bool:
    """Match force/mirror long options and unambiguous git prefix abbreviations."""
    if not tok.startswith("--"):
        return False
    opt = tok.split("=", 1)[0].lower()
    if opt in ("--force", "--mirror", "--force-if-includes", "--force-with-lease"):
        return True
    # Git accepts unique long-option prefixes:
    # --mi / --mir / ... -> --mirror; --for / --forc / --force-w / --force-i -> force variants.
    if len(opt) >= 4 and "--mirror".startswith(opt):
        return True
    if len(opt) >= 5 and (
        "--force".startswith(opt)
        or "--force-with-lease".startswith(opt)
        or "--force-if-includes".startswith(opt)
    ):
        return True
    return False


def _is_git_tokens_force_push(git_args: list[str]) -> bool:
    """Check argument list following `git` / `git.exe`."""
    idx = 0
    n = len(git_args)
    subcmd = ""

    while idx < n:
        tok = git_args[idx]
        if tok == "--":
            idx += 1
            break
        if tok in GIT_GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        subcmd = tok.lower()
        idx += 1
        break

    if subcmd != "push":
        return False

    after_dd = False
    while idx < n:
        tok = git_args[idx]
        if not after_dd:
            if tok == "--":
                after_dd = True
                idx += 1
                continue
            if tok in GIT_PUSH_VALUE_FLAGS:
                idx += 2
                continue
            if _is_git_force_long_option(tok):
                return True
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                if "f" in tok[1:]:
                    return True
                idx += 1
                continue
            if tok.startswith("-"):
                idx += 1
                continue

        # Positional argument (remote or refspec); a refspec starting with '+' forces update.
        if tok.startswith("+") and len(tok) > 1:
            return True
        idx += 1

    return False


def _decode_ps_encoded_command(b64_text: str) -> str:
    try:
        raw = base64.b64decode(b64_text.strip(), validate=False)
        return raw.decode("utf-16-le", errors="ignore")
    except Exception:
        return ""


def _check_tokens_git_force_push(tokens: list[str], depth: int) -> bool:
    if depth > 6 or not tokens:
        return False
    stripped = _strip_command_prefixes(tokens)
    if not stripped:
        return False

    head = _exe_basename(stripped[0])
    rest = stripped[1:]

    if head in ("git", "git.exe"):
        return _is_git_tokens_force_push(rest)

    if head in ("cmd", "cmd.exe"):
        for i, tok in enumerate(rest):
            if tok.lower() in ("/c", "/k"):
                tail = rest[i + 1 :]
                if not tail:
                    return False
                if len(tail) == 1:
                    return _is_git_force_push_inner(tail[0], depth + 1)
                return _check_tokens_git_force_push(tail, depth + 1) or _is_git_force_push_inner(
                    " ".join(tail), depth + 1
                )
        return False

    if head in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
        i = 0
        while i < len(rest):
            low = rest[i].lower()
            flag = low[1:] if low.startswith(("-", "/")) else ""
            if flag and (flag in ("c", "cmd") or (len(flag) >= 2 and "command".startswith(flag))):
                tail = rest[i + 1 :]
                if not tail:
                    return False
                if len(tail) == 1:
                    return _is_git_force_push_inner(tail[0], depth + 1)
                return _check_tokens_git_force_push(tail, depth + 1) or _is_git_force_push_inner(
                    " ".join(tail), depth + 1
                )
            if flag and (flag in ("e", "ec") or (len(flag) >= 3 and "encodedcommand".startswith(flag))) and i + 1 < len(rest):
                decoded = _decode_ps_encoded_command(rest[i + 1])
                if decoded and _is_git_force_push_inner(decoded, depth + 1):
                    return True
                i += 2
                continue
            i += 1
        return False

    if head in ("bash", "bash.exe", "sh", "sh.exe", "zsh", "dash"):
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                break
            if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
                if i + 1 < len(rest):
                    return _is_git_force_push_inner(rest[i + 1], depth + 1)
                return False
            i += 1
        return False

    if head in ("wsl", "wsl.exe"):
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok in ("--", "-e", "--exec"):
                tail = rest[i + 1 :]
                if len(tail) == 1:
                    return _is_git_force_push_inner(tail[0], depth + 1)
                return _check_tokens_git_force_push(tail, depth + 1) or _is_git_force_push_inner(
                    " ".join(tail), depth + 1
                )
            if tok in ("-d", "--distribution", "-u", "--user", "--cd") and i + 1 < len(rest):
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            tail = rest[i:]
            return _check_tokens_git_force_push(tail, depth + 1) or _is_git_force_push_inner(
                " ".join(tail), depth + 1
            )
        return False

    return False


def _collapse_inline_substitutions(cmd: str) -> str:
    """Collapse inline ${...}, $(...), and argument-position (...) to placeholder tokens."""
    out: list[str] = []
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False
    at_stmt_start = True

    while i < n:
        ch = cmd[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            at_stmt_start = False
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            at_stmt_start = False
            i += 1
            continue
        if ch == "\\" and not in_single and i + 1 < n:
            out.append(cmd[i : i + 2])
            at_stmt_start = False
            i += 2
            continue
        if not in_single and not in_double:
            if ch in (";", "|", "&", "{", "}", "\r", "\n"):
                out.append(ch)
                at_stmt_start = True
                i += 1
                continue
            if ch == "$" and i + 1 < n and cmd[i + 1] in ("(", "{"):
                open_ch = cmd[i + 1]
                close_ch = ")" if open_ch == "(" else "}"
                depth = 1
                j = i + 2
                s_in_s = False
                s_in_d = False
                while j < n and depth > 0:
                    c2 = cmd[j]
                    if c2 == "'" and not s_in_d:
                        s_in_s = not s_in_s
                    elif c2 == '"' and not s_in_s:
                        s_in_d = not s_in_d
                    elif not s_in_s and not s_in_d:
                        if c2 == open_ch:
                            depth += 1
                        elif c2 == close_ch:
                            depth -= 1
                    j += 1
                if depth == 0:
                    out.append("__SUB__")
                    at_stmt_start = False
                    i = j
                    continue
            if ch == "(" and not at_stmt_start:
                depth = 1
                j = i + 1
                s_in_s = False
                s_in_d = False
                while j < n and depth > 0:
                    c2 = cmd[j]
                    if c2 == "'" and not s_in_d:
                        s_in_s = not s_in_s
                    elif c2 == '"' and not s_in_s:
                        s_in_d = not s_in_d
                    elif not s_in_s and not s_in_d:
                        if c2 == "(":
                            depth += 1
                        elif c2 == ")":
                            depth -= 1
                    j += 1
                if depth == 0:
                    out.append("__SUB__")
                    at_stmt_start = False
                    i = j
                    continue
            if not ch.isspace() and ch != "(":
                at_stmt_start = False
        out.append(ch)
        i += 1
    return "".join(out)


def _is_git_force_push_inner(command: str, depth: int) -> bool:
    if depth > 6 or not command or not command.strip():
        return False

    # Inspect unquoted/double-quoted command substitutions $(...) and `...`
    for sub in _extract_subshells(command):
        if _is_git_force_push_inner(sub, depth + 1):
            return True

    candidates = [command]
    collapsed = _collapse_inline_substitutions(command)
    if collapsed != command:
        candidates.append(collapsed)

    for cand in candidates:
        for segment in _split_shell_segments(cand):
            seg = segment.strip()
            while seg.startswith("(") and seg.endswith(")"):
                seg = seg[1:-1].strip()
            tokens = _tokenize_segment(seg)
            if _check_tokens_git_force_push(tokens, depth):
                return True
    return False


def is_git_force_push(command: str) -> bool:
    """Return True if `command` actually executes `git push` with force/mirror/+refspec.

    Passive mentions inside commit messages, grep/rg patterns, echo strings, etc. return False.
    Shell wrappers (powershell -c, cmd /c, bash -lc, wsl) and subshells $(...) are unwrapped.
    """
    return _is_git_force_push_inner(command, 0)


# --- Policy compilation & evaluation ---

def _compile_policy(data: dict[str, Any]) -> CompiledPolicy:
    fail_mode = str(data.get("fail_mode") or "open").lower()
    if fail_mode not in ("open", "closed"):
        fail_mode = "open"
    audit_unknown = bool(data.get("audit_unknown_tools", False))

    key_rules_raw = data.get("sensitive_key_read_rules")
    if key_rules_raw is None:
        key_rules_raw = data.get("sensitive_key_Read_rules")
    if isinstance(key_rules_raw, dict):
        key_rules_list = [key_rules_raw]
    elif isinstance(key_rules_raw, list):
        key_rules_list = [r for r in key_rules_raw if isinstance(r, dict)]
    else:
        key_rules_list = []

    compiled_cmd_rules: list[dict[str, Any]] = []
    for raw_rule in data.get("command_rules") or []:
        if not isinstance(raw_rule, dict):
            continue
        entry = dict(raw_rule)
        if entry.get("pattern"):
            flags = re.IGNORECASE if entry.get("ignore_case", True) else 0
            entry["_compiled_re"] = re.compile(str(entry["pattern"]), flags)
        compiled_cmd_rules.append(entry)

    compiled_ws_rules: list[dict[str, Any]] = []
    for raw_rule in data.get("workspace_rules") or []:
        if not isinstance(raw_rule, dict):
            continue
        entry = dict(raw_rule)
        if entry.get("command_pattern"):
            flags = re.IGNORECASE if entry.get("ignore_case", True) else 0
            entry["_compiled_re"] = re.compile(str(entry["command_pattern"]), flags)
        compiled_ws_rules.append(entry)

    return CompiledPolicy(
        fail_mode=fail_mode,
        audit_unknown_tools=audit_unknown,
        protected_write_paths=[r for r in (data.get("protected_write_paths") or []) if isinstance(r, dict)],
        sensitive_read_paths=[r for r in (data.get("sensitive_read_paths") or []) if isinstance(r, dict)],
        sensitive_key_read_rules=key_rules_list,
        command_rules=compiled_cmd_rules,
        workspace_rules=compiled_ws_rules,
    )


def resolve_policy_path(cli_arg: str | None = None) -> Path | None:
    if cli_arg:
        return expand_path(cli_arg)
    env_val = os.environ.get("AGENT_GUARD_POLICY", "").strip()
    if env_val:
        return expand_path(env_val)
    return None


def load_policy(policy_path: str | Path | None = None, *, guard_name: str = "policy_engine") -> CompiledPolicy:
    env_fail_mode = os.environ.get("AGENT_GUARD_FAIL_MODE", "").strip().lower()
    resolved = resolve_policy_path(str(policy_path) if policy_path else None)
    if resolved is None:
        pol = _compile_policy(DEFAULT_POLICY_DATA)
        if env_fail_mode in ("open", "closed"):
            pol.fail_mode = env_fail_mode
        return pol
    try:
        raw_text = resolved.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("Policy JSON root must be an object")
        pol = _compile_policy(data)
        if env_fail_mode in ("open", "closed"):
            pol.fail_mode = env_fail_mode
        return pol
    except Exception as exc:
        log_guard_error(guard_name, f"Failed to load policy {resolved}: {type(exc).__name__}: {exc}")
        fallback = _compile_policy(DEFAULT_POLICY_DATA)
        if env_fail_mode == "closed":
            fallback.fail_mode = "closed"
        fallback.load_error = f"Policy file '{resolved.name}' could not be loaded ({type(exc).__name__})."
        return fallback


def _has_override_flag(command: str, override_flag: str) -> bool:
    if not override_flag:
        return False
    pat = re.compile(r"(?:^|\s)" + re.escape(override_flag) + r"(?=$|\s|[\"'])")
    return bool(pat.search(command))


def _apply_override_action(action: str, command: str, override_flag: str, base_reason: str) -> tuple[str, str]:
    normalized_action = action if action in ("deny", "ask") else "deny"
    if override_flag and _has_override_flag(command, override_flag):
        # Security invariant: override_flag downgrades deny -> ask, NEVER allow.
        return (
            "ask",
            f"{base_reason} (override flag '{override_flag}' detected; interactive human approval required)",
        )
    return normalized_action, base_reason


def _check_path_rule_list(target_norm: str, rules: list[dict[str, Any]]) -> Decision | None:
    if not target_norm:
        return None
    padded = target_norm + "/"
    for rule in rules:
        rule_id = str(rule.get("id") or "path_rule")
        action = str(rule.get("action") or "deny").lower()
        if action not in ("deny", "ask"):
            action = "deny"
        reason = str(rule.get("reason") or f"Blocked by path rule '{rule_id}'.")

        for frag in rule.get("path_contains") or []:
            norm_frag = _normalize_match_fragment(str(frag))
            if norm_frag and norm_frag in padded:
                return Decision(decision=action, rule=rule_id, reason=reason)

        for prefix in rule.get("path_prefixes") or []:
            norm_pref = _normalize_match_fragment(str(prefix)).rstrip("/")
            if norm_pref and (target_norm == norm_pref or target_norm.startswith(norm_pref + "/")):
                return Decision(decision=action, rule=rule_id, reason=reason)
    return None


def _check_sensitive_key_read(target_norm: str, rules: list[dict[str, Any]]) -> Decision | None:
    if not target_norm:
        return None
    padded = target_norm + "/"
    base_name = target_norm.rsplit("/", 1)[-1]

    for rule in rules:
        dir_contains = [_normalize_match_fragment(str(d)) for d in (rule.get("dir_contains") or [])]
        if not any(d and d in padded for d in dir_contains):
            continue
        allow_suffixes = tuple(str(s).lower() for s in (rule.get("allow_suffixes") or []))
        if allow_suffixes and target_norm.endswith(allow_suffixes):
            continue

        deny_prefixes = tuple(str(p).lower() for p in (rule.get("deny_name_prefixes") or []))
        deny_markers = tuple(str(m).lower() for m in (rule.get("deny_name_markers") or []))
        deny_suffixes = tuple(str(s).lower() for s in (rule.get("deny_suffixes") or []))
        deny_exact_dirs = {str(d).lower() for d in (rule.get("deny_exact_dir_names") or [])}

        matched = (
            (bool(deny_prefixes) and base_name.startswith(deny_prefixes))
            or any(marker in base_name for marker in deny_markers)
            or (bool(deny_suffixes) and base_name.endswith(deny_suffixes))
            or (base_name in deny_exact_dirs)
        )
        if matched:
            rule_id = str(rule.get("id") or "sensitive_key_read")
            action = str(rule.get("action") or "deny").lower()
            if action not in ("deny", "ask"):
                action = "deny"
            reason = str(rule.get("reason") or "Blocked read of sensitive key file.")
            return Decision(decision=action, rule=rule_id, reason=reason)
    return None


def _check_workspace_rules(req: ActionRequest, rules: list[dict[str, Any]]) -> Decision | None:
    cmd = req.command
    if not cmd:
        return None
    cwd_norm = norm_resolved(req.cwd or os.getcwd())
    cmd_norm = cmd.replace("\\", "/").lower()

    for rule in rules:
        compiled_re = rule.get("_compiled_re")
        if compiled_re is None or not compiled_re.search(cmd):
            continue

        rule_id = str(rule.get("id") or "workspace_rule")
        override_flag = str(rule.get("override_flag") or "")
        base_action = str(rule.get("action") or "deny").lower()
        base_reason = str(rule.get("reason") or f"Blocked by workspace rule '{rule_id}'.")

        blocked_list = rule.get("blocked_workspaces")
        if not isinstance(blocked_list, list) or not blocked_list or not all(
            isinstance(x, str) and x.strip() for x in blocked_list
        ):
            return Decision(
                decision="deny",
                rule=f"{rule_id}_policy_broken",
                reason=f"Fail-closed: workspace rule '{rule_id}' has missing or invalid blocked_workspaces list.",
            )

        hit_workspace = False
        for raw_root in blocked_list:
            root_norm = _normalize_match_fragment(raw_root).rstrip("/")
            if not root_norm:
                continue
            if cwd_norm == root_norm or cwd_norm.startswith(root_norm + "/") or (f"/{root_norm.lstrip('/')}/" in (cwd_norm + "/")):
                hit_workspace = True
                break
            for variant in _path_variants(raw_root):
                if re.search(re.escape(variant) + r'(?=$|[/"\'\s;|&)])', cmd_norm):
                    hit_workspace = True
                    break
            if hit_workspace:
                break

        if hit_workspace:
            final_action, final_reason = _apply_override_action(base_action, cmd, override_flag, base_reason)
            return Decision(decision=final_action, rule=rule_id, reason=final_reason)
    return None


def evaluate_request(req: ActionRequest, policy: CompiledPolicy) -> Decision:
    """Evaluate a single ActionRequest against a CompiledPolicy."""
    if policy.load_error and policy.fail_mode == "closed":
        return Decision(
            decision="deny",
            rule="policy_load_failed",
            reason=f"Fail-closed: {policy.load_error}",
        )
    op = req.op.lower()
    if op == "write":
        target = norm_resolved(req.path, req.cwd or None)
        hit = _check_path_rule_list(target, policy.protected_write_paths)
        if hit is not None:
            return hit
        return Decision(decision="allow")

    if op == "read":
        target = norm_resolved(req.path, req.cwd or None)
        hit = _check_path_rule_list(target, policy.sensitive_read_paths)
        if hit is not None:
            return hit
        key_hit = _check_sensitive_key_read(target, policy.sensitive_key_read_rules)
        if key_hit is not None:
            return key_hit
        return Decision(decision="allow")

    if op == "exec":
        cmd = req.command or ""
        first_ask: Decision | None = None

        for rule in policy.command_rules:
            rule_id = str(rule.get("id") or "command_rule")
            kind = str(rule.get("kind") or "").lower()
            matched = False
            if kind == "git_force_push":
                matched = is_git_force_push(cmd)
            else:
                compiled_re = rule.get("_compiled_re")
                if compiled_re is not None and compiled_re.search(cmd):
                    matched = True

            if not matched:
                continue

            base_action = str(rule.get("action") or "deny").lower()
            override_flag = str(rule.get("override_flag") or "")
            base_reason = str(rule.get("reason") or f"Blocked by command rule '{rule_id}'.")
            final_action, final_reason = _apply_override_action(base_action, cmd, override_flag, base_reason)
            dec = Decision(decision=final_action, rule=rule_id, reason=final_reason)
            if dec.decision == "deny":
                return dec
            if first_ask is None:
                first_ask = dec

        ws_hit = _check_workspace_rules(req, policy.workspace_rules)
        if ws_hit is not None:
            if ws_hit.decision == "deny":
                return ws_hit
            if first_ask is None:
                first_ask = ws_hit

        return first_ask if first_ask is not None else Decision(decision="allow")

    return Decision(decision="allow")
