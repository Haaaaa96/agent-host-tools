#!/usr/bin/env python3
"""Claude Code & Codex CLI PreToolUse adapter (in-process policy_engine).

Eliminates per-file subprocess spawning overhead when inspecting multi-file `apply_patch`
invocations by importing and calling `policy_engine` in-process.

Features:
  - Explicit `--platform claude|codex` flag (takes priority; falls back to auto-detecting
    Codex when `turn_id` is present in the hook payload)
  - Resolves relative paths against payload `cwd`
  - Extracts all file paths from `apply_patch` (`Update File`, `Add File`, `Delete File`,
    and `Move to` headers)
  - Fail-closed mapping on Codex: `ask` -> `deny` (Codex PreToolUse rejects `ask`)
  - Optional audit logging for unknown file-like or `mcp__*` tools
  - Emits pure ASCII JSON (`ensure_ascii=True`)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import policy_engine  # noqa: E402

GUARD_NAME = "pre_tool_adapter"

FILE_WRITE_TOOLS = frozenset({
    "Write", "Edit", "MultiEdit", "NotebookEdit",
    "write_file", "edit_file", "apply_patch",
})
FILE_READ_TOOLS = frozenset({
    "Read", "Grep", "Glob", "read_file", "grep",
})
SHELL_TOOLS = frozenset({
    "Bash", "PowerShell", "shell", "exec_command",
    "shell_command", "local_shell", "run_command",
})


def extract_patch_paths(tool_input: dict | str | list) -> list[str]:
    paths = policy_engine.extract_patch_paths(tool_input)
    raw_len = len(str(tool_input).strip()) if tool_input else 0
    if raw_len and not paths:
        policy_engine.log_guard_error(
            GUARD_NAME,
            f"apply_patch received non-empty input ({raw_len} chars) with 0 matched file headers",
        )
    return paths


def build_requests(tool_name: str, tool_input: dict | str | list, base_cwd: str) -> list[policy_engine.ActionRequest]:
    if tool_name == "apply_patch":
        paths = extract_patch_paths(tool_input)
        return [
            policy_engine.ActionRequest(op="write", path=p, cwd=base_cwd, raw_tool=tool_name)
            for p in paths
        ]

    if not isinstance(tool_input, dict):
        return []

    if tool_name in FILE_WRITE_TOOLS:
        path = (
            tool_input.get("file_path")
            or tool_input.get("notebook_path")
            or tool_input.get("path")
            or tool_input.get("Path")
            or ""
        )
        return [policy_engine.ActionRequest(op="write", path=str(path), cwd=base_cwd, raw_tool=tool_name)]

    if tool_name in FILE_READ_TOOLS:
        raw_p = tool_input.get("file_path") or tool_input.get("path") or tool_input.get("Path")
        effective_p = str(raw_p) if raw_p is not None else (base_cwd if tool_name.lower() in ("grep", "glob") else "")
        return [policy_engine.ActionRequest(op="read", path=effective_p, cwd=base_cwd, raw_tool=tool_name)]

    if tool_name in SHELL_TOOLS:
        raw_cmd = tool_input.get("command") or tool_input.get("cmd") or tool_input.get("CommandLine") or ""
        if isinstance(raw_cmd, list):
            cmd_str = " ".join(str(part) for part in raw_cmd)
        else:
            cmd_str = str(raw_cmd)
        reqs = [policy_engine.ActionRequest(op="exec", command=cmd_str, cwd=base_cwd, raw_tool=tool_name)]
        # Also inspect apply_patch payloads embedded in shell/exec_command invocations (e.g. Codex heredocs)
        if "*** Begin Patch" in cmd_str:
            for p in policy_engine.extract_patch_paths(raw_cmd):
                reqs.append(policy_engine.ActionRequest(op="write", path=p, cwd=base_cwd, raw_tool=tool_name))
        return reqs

    return []


def to_hook_output(dec: policy_engine.Decision, *, is_codex: bool) -> dict | None:
    if dec.decision == "allow":
        return None
    reason = dec.reason or "Blocked by host safety guard."
    if dec.decision == "deny":
        mapped = "deny"
    elif dec.decision == "ask":
        if is_codex:
            mapped = "deny"
            reason = (
                f"{reason} (Codex PreToolUse does not support interactive 'ask'; "
                "failing closed to 'deny' until explicitly approved outside the hook)"
            )
        else:
            mapped = "ask"
    else:
        return None

    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": mapped,
            "permissionDecisionReason": reason,
        }
    }


def evaluate_pre_tool_payload(
    payload: dict,
    policy: policy_engine.CompiledPolicy,
    *,
    platform_hint: str | None = None,
) -> dict | None:
    if platform_hint:
        is_codex = platform_hint.lower() == "codex"
    else:
        is_codex = "turn_id" in payload

    base_cwd = str(payload.get("cwd") or os.getcwd())
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if payload.get("tool_input") is not None else {}

    if policy.load_error and policy.fail_mode == "closed":
        policy_engine.log_guard_hit(GUARD_NAME, "deny", "policy_load_failed", tool_name or "unknown")
        return to_hook_output(
            policy_engine.Decision(
                decision="deny",
                rule="policy_load_failed",
                reason=f"Fail-closed: {policy.load_error}",
            ),
            is_codex=is_codex,
        )

    requests = build_requests(tool_name, tool_input, base_cwd)
    if not requests:
        if tool_name and (
            policy.audit_unknown_tools or os.environ.get("AGENT_GUARD_AUDIT_UNKNOWN", "").strip() == "1"
        ):
            lower_name = tool_name.lower()
            if lower_name.startswith("mcp__") or any(k in lower_name for k in ("file", "write", "edit", "patch", "read")):
                policy_engine.log_guard_hit(GUARD_NAME, "audit", "unknown_or_mcp_tool", tool_name)
        return None

    first_ask_decision: policy_engine.Decision | None = None
    for req in requests:
        dec = policy_engine.evaluate_request(req, policy)
        if dec.decision == "deny":
            policy_engine.log_guard_hit(GUARD_NAME, "deny", dec.rule, tool_name)
            return to_hook_output(dec, is_codex=is_codex)
        if dec.decision == "ask" and first_ask_decision is None:
            first_ask_decision = dec

    if first_ask_decision is not None:
        effective_decision = "deny" if is_codex else "ask"
        policy_engine.log_guard_hit(GUARD_NAME, effective_decision, first_ask_decision.rule, tool_name)
        return to_hook_output(first_ask_decision, is_codex=is_codex)

    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Claude Code & Codex CLI PreToolUse safety adapter")
    parser.add_argument(
        "--platform",
        choices=["claude", "codex"],
        default=None,
        help="Target CLI platform (explicit flag takes priority; otherwise auto-detects Codex via turn_id)",
    )
    parser.add_argument("--policy", help="Path to guard-policy.json (overrides AGENT_GUARD_POLICY)")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="ignore")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = build_parser()
    args = parser.parse_args(argv)
    policy = policy_engine.load_policy(args.policy, guard_name=GUARD_NAME)

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin or "{}")
        if not isinstance(payload, dict):
            raise ValueError("Hook payload must be a JSON object")
        out = evaluate_pre_tool_payload(payload, policy, platform_hint=args.platform)
        if out is not None:
            print(json.dumps(out, ensure_ascii=True))
        return 0
    except Exception as exc:
        policy_engine.log_guard_error(GUARD_NAME, f"fail-{policy.fail_mode} on {type(exc).__name__}: {exc}")
        if policy.fail_mode == "closed":
            fail_out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "Host safety adapter failed closed on internal error.",
                }
            }
            print(json.dumps(fail_out, ensure_ascii=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
