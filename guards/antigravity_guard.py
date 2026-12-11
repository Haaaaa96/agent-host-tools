#!/usr/bin/env python3
"""Antigravity PreToolUse thin guard adapter.

Reads Antigravity hook JSON from stdin, evaluates requests in-process via policy_engine,
and prints pure ASCII JSON (ensure_ascii=True) so non-UTF-8 Windows code pages (such as
CP1252, CP932, or CP936) cannot corrupt Go protojson decoding. Maps `ask` -> `force_ask`.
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

GUARD_NAME = "antigravity_guard"

WRITE_TOOLS = frozenset({"write_file", "write_to_file", "edit_file", "multi_replace_file_content", "replace_file_content"})
READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name"})
EXEC_TOOLS = frozenset({"run_command"})


def emit_ascii(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=True))


def build_requests(payload: dict) -> tuple[list[policy_engine.ActionRequest], str]:
    base_cwd = str(payload.get("cwd") or os.getcwd())
    tc = payload.get("toolCall") or {}
    raw_name = str(tc.get("name") or "")
    name = raw_name.lower()
    args = tc.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    if name in WRITE_TOOLS:
        raw_path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "")
        return [policy_engine.ActionRequest(op="write", path=raw_path, cwd=base_cwd, raw_tool=raw_name)], raw_name

    if name in READ_TOOLS:
        raw_path = str(
            args.get("Path")
            or args.get("AbsolutePath")
            or args.get("SearchPath")
            or args.get("SearchDirectory")
            or args.get("path")
            or ""
        )
        return [policy_engine.ActionRequest(op="read", path=raw_path, cwd=base_cwd, raw_tool=raw_name)], raw_name

    if name in EXEC_TOOLS:
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        reqs = [policy_engine.ActionRequest(op="exec", command=cmd, cwd=base_cwd, raw_tool=raw_name)]
        if "*** Begin Patch" in cmd:
            for p in policy_engine.extract_patch_paths(cmd):
                reqs.append(policy_engine.ActionRequest(op="write", path=p, cwd=base_cwd, raw_tool=raw_name))
        return reqs, raw_name

    return [], raw_name


def evaluate_antigravity_payload(payload: dict, policy: policy_engine.CompiledPolicy) -> dict:
    requests, raw_name = build_requests(payload)
    if policy.load_error and policy.fail_mode == "closed":
        policy_engine.log_guard_hit(GUARD_NAME, "deny", "policy_load_failed", raw_name or "unknown")
        return {"decision": "deny", "reason": f"Fail-closed: {policy.load_error}"}
    if not requests:
        if raw_name and (
            policy.audit_unknown_tools or os.environ.get("AGENT_GUARD_AUDIT_UNKNOWN", "").strip() == "1"
        ):
            if raw_name.lower().startswith("mcp__") or "file" in raw_name.lower() or "write" in raw_name.lower():
                policy_engine.log_guard_hit(GUARD_NAME, "audit", "unknown_or_mcp_tool", raw_name)
        return {"decision": "allow"}

    first_ask: policy_engine.Decision | None = None
    for req in requests:
        dec = policy_engine.evaluate_request(req, policy)
        if dec.decision == "deny":
            policy_engine.log_guard_hit(GUARD_NAME, "deny", dec.rule, req.raw_tool)
            return {"decision": "deny", "reason": dec.reason}
        if dec.decision == "ask" and first_ask is None:
            first_ask = dec

    if first_ask is not None:
        policy_engine.log_guard_hit(GUARD_NAME, "force_ask", first_ask.rule, raw_name)
        return {"decision": "force_ask", "reason": first_ask.reason}

    return {"decision": "allow"}


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="ignore")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Antigravity PreToolUse guard adapter")
    parser.add_argument("--policy", help="Path to guard-policy.json (overrides AGENT_GUARD_POLICY)")
    args = parser.parse_args(argv)

    policy = policy_engine.load_policy(args.policy, guard_name=GUARD_NAME)
    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin or "{}")
        if not isinstance(payload, dict):
            raise ValueError("Hook payload must be a JSON object")
        result = evaluate_antigravity_payload(payload, policy)
        emit_ascii(result)
        return 0
    except Exception as exc:
        policy_engine.log_guard_error(GUARD_NAME, f"fail-{policy.fail_mode} on {type(exc).__name__}: {exc}")
        if policy.fail_mode == "closed":
            emit_ascii({"decision": "deny", "reason": "Host safety guard failed closed on internal error."})
        else:
            emit_ascii({"decision": "allow"})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
