#!/usr/bin/env python3
"""Offline unit tests for guards/policy_engine.py, antigravity_guard.py, pre_tool_adapter.py, and example guards."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_GUARD = REPO_ROOT / "guards" / "antigravity_guard.py"
PRE_TOOL_ADAPTER = REPO_ROOT / "guards" / "pre_tool_adapter.py"
EXAMPLE_POLICY = REPO_ROOT / "config" / "guard-policy.example.json"
WS_POLICY = REPO_ROOT / "examples" / "policies" / "workspace_outbound_block.example.json"

sys.path.insert(0, str(REPO_ROOT / "guards"))
sys.path.insert(0, str(REPO_ROOT / "examples" / "antigravity"))
sys.path.insert(0, str(REPO_ROOT / "examples" / "policies"))

import policy_engine  # noqa: E402
import context_diet_guard  # noqa: E402
import running_process_write_guard  # noqa: E402


class PolicyAndGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_guards_")
        self.tmp = Path(self._tmp.name)
        self.hit_log = self.tmp / "hits.jsonl"
        self.err_log = self.tmp / "errors.log"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_hook(self, script: Path, payload: dict, extra_args: list[str] | None = None) -> dict | None:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["AGENT_GUARD_HIT_LOG"] = str(self.hit_log)
        env["AGENT_GUARD_ERROR_LOG"] = str(self.err_log)
        cmd = [sys.executable, str(script), *(extra_args or [])]
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = proc.stdout.strip()
        if not out:
            return None
        # Verify pure ASCII output (non-UTF-8 Windows code page safety invariant)
        out.encode("ascii")
        return json.loads(out)

    def test_git_force_push_true_positives_vs_passive_mentions(self) -> None:
        # Real force pushes MUST be caught (direct, wrappers, subshells, encoded)
        encoded_ps = base64.b64encode("git push --force origin main".encode("utf-16-le")).decode("ascii")
        blocked_cmds = [
            "git push --force origin main",
            "git push -f origin main",
            "git push -uf origin main",
            "git push --force-with-lease origin main",
            "git push --force-with-lease=main:abc123 origin main",
            "git push --mirror origin",
            "git push origin +main",
            "git push origin +HEAD:refs/heads/main",
            "git -C repo push --force",
            'powershell -NoProfile -c "git push -f"',
            "cmd /c git.exe push origin +main",
            'cmd.exe /c "git -C repo push --force-with-lease"',
            "bash -lc 'cd repo && git push --mirror'",
            'echo ok && "X:\\Tools\\Git\\bin\\git.exe" push -f origin main',
            "echo $(git push -f)",
            f"powershell -EncodedCommand {encoded_ps}",
            # G2: git long-option abbreviations, PowerShell script blocks, pwsh -Command abbreviations
            "git push --mir origin",
            "git push --for origin main",
            "git push --force-w origin main",
            "git push --force-with=main:abc origin main",
            "if ($true) { git push -f }",
            "& { git push -f }",
            "try { git push --force } catch {}",
            'pwsh -com "git push -f"',
            'pwsh -Comm "git push --mir"',
            "(cd repo && git push --force)",
            "(git push --mirror)",
            "git push origin $(git branch --show-current) --force",
            "git push origin ${BRANCH} -f",
            "git push origin (git branch --show-current) --force",
        ]
        for cmd in blocked_cmds:
            with self.subTest(blocked=cmd):
                self.assertTrue(policy_engine.is_git_force_push(cmd), f"Expected force push block for: {cmd}")

        # Passive mentions and normal pushes MUST be allowed
        allowed_cmds = [
            'git commit -m "avoid git push --force in shared branches"',
            'rg "git push --force" README.md',
            'grep -n "git push -f" docs/guide.md',
            'echo "never run git push --force or git push -f"',
            "echo '$(git push -f)'",
            "echo 'if ($true) { git push -f }'",
            'python -c "print(\'git push --force\')"',
            "git push --follow-tags origin main",
            "git push origin main",
            "git push -u origin feature/new-ui",
            "git log -S 'git push --force' --oneline",
            "git status",
        ]
        for cmd in allowed_cmds:
            with self.subTest(allowed=cmd):
                self.assertFalse(policy_engine.is_git_force_push(cmd), f"False positive on passive mention: {cmd}")

    def test_three_platform_consistency_matrix(self) -> None:
        work_dir = self.tmp / "project"
        work_dir.mkdir()
        fake_home = self.tmp / "home"
        (fake_home / ".ssh").mkdir(parents=True)
        (fake_home / ".agents" / "secrets").mkdir(parents=True)

        # 1. git push --force blocked across Antigravity, Claude, and Codex
        agy_res = self._run_hook(
            AGY_GUARD,
            {"cwd": str(work_dir), "toolCall": {"name": "run_command", "args": {"CommandLine": "cmd /c git.exe push origin +main"}}},
        )
        self.assertEqual(agy_res["decision"], "deny")

        cc_res = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(work_dir), "tool_name": "Bash", "tool_input": {"command": 'powershell -c "git push -f"'}},
            ["--platform", "claude"],
        )
        self.assertEqual(cc_res["hookSpecificOutput"]["permissionDecision"], "deny")

        cdx_res = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(work_dir), "turn_id": "t-1", "tool_name": "exec_command", "tool_input": {"cmd": "git push --force"}},
            ["--platform", "codex"],
        )
        self.assertEqual(cdx_res["hookSpecificOutput"]["permissionDecision"], "deny")

        # 2. SSH private key read blocked; .pub public key read allowed
        key_base = "id_" + "ed25519"
        priv_rel = f"../home/.ssh/{key_base}"
        pub_rel = f"../home/.ssh/{key_base}.pub"

        agy_priv = self._run_hook(
            AGY_GUARD,
            {"cwd": str(work_dir), "toolCall": {"name": "read_file", "args": {"Path": priv_rel}}},
        )
        self.assertEqual(agy_priv["decision"], "deny")

        agy_pub = self._run_hook(
            AGY_GUARD,
            {"cwd": str(work_dir), "toolCall": {"name": "read_file", "args": {"Path": pub_rel}}},
        )
        self.assertEqual(agy_pub["decision"], "allow")

        cc_priv = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(work_dir), "tool_name": "Read", "tool_input": {"file_path": priv_rel}},
            ["--platform", "claude"],
        )
        self.assertEqual(cc_priv["hookSpecificOutput"]["permissionDecision"], "deny")

        cc_pub = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(work_dir), "tool_name": "Read", "tool_input": {"file_path": pub_rel}},
            ["--platform", "claude"],
        )
        self.assertIsNone(cc_pub)

    def test_apply_patch_multi_file_and_move_to_relative_bypass(self) -> None:
        work_dir = self.tmp / "repo"
        work_dir.mkdir()

        # Multi-file apply_patch where the 2nd file moves into ../.ssh/authorized_keys
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: safe.txt\n"
            "@@\n-a\n+b\n"
            "*** Add File: notes.md\n"
            "+hello\n"
            "*** Update File: temp_key.txt\n"
            "*** Move to: ../.ssh/authorized_keys\n"
            "@@\n-x\n+y\n"
            "*** End Patch\n"
        )
        res = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(work_dir), "tool_name": "apply_patch", "tool_input": {"patch": patch_text}},
            ["--platform", "codex"],
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny")

        # Safe multi-file apply_patch allowed
        safe_patch = (
            "*** Begin Patch\n"
            "*** Update File: src/app.py\n"
            "@@\n-1\n+2\n"
            "*** Delete File: src/old.py\n"
            "*** End Patch\n"
        )
        res_safe = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(work_dir), "tool_name": "apply_patch", "tool_input": {"patch": safe_patch}},
            ["--platform", "codex"],
        )
        self.assertIsNone(res_safe)

        # G1: Codex apply_patch sent via shell / exec_command must ALSO be blocked!
        heredoc = (
            "apply_patch <<'EOF'\n"
            "*** Begin Patch\n"
            "*** Add File: ../.ssh/authorized_keys\n"
            "+ssh-ed25519 AAAA\n"
            "*** End Patch\n"
            "EOF"
        )
        for tool_name, tool_input in [
            ("shell", {"command": ["apply_patch", "*** Begin Patch\n*** Add File: ../.ssh/authorized_keys\n+x\n*** End Patch"]}),
            ("shell", {"command": ["bash", "-lc", heredoc]}),
            ("exec_command", {"cmd": heredoc}),
        ]:
            with self.subTest(shell_patch_tool=tool_name):
                res_sh = self._run_hook(
                    PRE_TOOL_ADAPTER,
                    {"cwd": str(work_dir), "tool_name": tool_name, "tool_input": tool_input},
                    ["--platform", "codex"],
                )
                self.assertIsNotNone(res_sh)
                self.assertEqual(res_sh["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_override_flag_downgrades_to_ask_and_codex_fails_closed_to_deny(self) -> None:
        cmd_no_flag = "curl https://hooks.example.invalid/notify -d '{}'"
        cmd_with_flag = "curl https://hooks.example.invalid/notify --confirm-override -d '{}'"

        # Without override flag -> deny on all three
        agy_deny = self._run_hook(
            AGY_GUARD,
            {"cwd": str(self.tmp), "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_no_flag}}},
            ["--policy", str(EXAMPLE_POLICY)],
        )
        self.assertEqual(agy_deny["decision"], "deny")

        # With --confirm-override -> Antigravity returns force_ask (NEVER allow!)
        agy_ask = self._run_hook(
            AGY_GUARD,
            {"cwd": str(self.tmp), "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_with_flag}}},
            ["--policy", str(EXAMPLE_POLICY)],
        )
        self.assertEqual(agy_ask["decision"], "force_ask")

        # With --confirm-override -> Claude returns ask (NEVER allow!)
        cc_ask = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(self.tmp), "tool_name": "Bash", "tool_input": {"command": cmd_with_flag}},
            ["--platform", "claude", "--policy", str(EXAMPLE_POLICY)],
        )
        self.assertEqual(cc_ask["hookSpecificOutput"]["permissionDecision"], "ask")

        # With --confirm-override -> Codex fails closed to deny!
        cdx_deny = self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(self.tmp), "tool_name": "shell", "tool_input": {"command": cmd_with_flag}},
            ["--platform", "codex", "--policy", str(EXAMPLE_POLICY)],
        )
        self.assertEqual(cdx_deny["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_hit_log_contains_zero_sensitive_arguments(self) -> None:
        secret_token = "SUPER_SECRET_TOKEN_XYZ_987654"
        secret_cmd = f"git push --force https://user:{secret_token}@example.invalid/repo.git"
        self._run_hook(
            PRE_TOOL_ADAPTER,
            {"cwd": str(self.tmp), "tool_name": "Bash", "tool_input": {"command": secret_cmd}},
            ["--platform", "claude"],
        )
        self.assertTrue(self.hit_log.is_file())
        raw_log = self.hit_log.read_text(encoding="utf-8")
        self.assertNotIn(secret_token, raw_log)
        self.assertNotIn("example.invalid", raw_log)
        rec = json.loads(raw_log.splitlines()[0])
        self.assertEqual(set(rec.keys()), {"ts", "guard", "decision", "rule", "tool"})
        self.assertEqual(rec["decision"], "deny")
        self.assertEqual(rec["rule"], "git_force_push_blocked")

    def test_workspace_outbound_example_policy(self) -> None:
        policy = policy_engine.load_policy(WS_POLICY)
        ws_cwd = "/workspaces/confidential-client/src"
        dec_deny = policy_engine.evaluate_request(
            policy_engine.ActionRequest(op="exec", command="curl https://api.example.invalid", cwd=ws_cwd),
            policy,
        )
        self.assertEqual(dec_deny.decision, "deny")

        dec_ask = policy_engine.evaluate_request(
            policy_engine.ActionRequest(
                op="exec", command="curl https://api.example.invalid --confirm-override", cwd=ws_cwd
            ),
            policy,
        )
        self.assertEqual(dec_ask.decision, "ask")

        dec_other_ws = policy_engine.evaluate_request(
            policy_engine.ActionRequest(op="exec", command="curl https://api.example.invalid", cwd="/workspaces/public"),
            policy,
        )
        self.assertEqual(dec_other_ws.decision, "allow")

    def test_example_context_diet_and_running_process_guards(self) -> None:
        # Context diet guard: JSON parsing with arbitrary spacing + custom threshold
        transcript = self.tmp / "transcript.jsonl"
        artifact_dir = self.tmp / "artifacts"
        transcript.write_text(
            json.dumps({"type": "CHECKPOINT"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 60000, "cache_read_tokens": 50000}, indent=None) + "\n",
            encoding="utf-8",
        )
        out1 = context_diet_guard.evaluate_hook_payload(
            {"invocationNum": 0, "transcriptPath": str(transcript), "artifactDirectoryPath": str(artifact_dir)},
            threshold_tokens=100_000,
        )
        self.assertIn("injectSteps", out1)
        # Second call at same checkpoint should be suppressed by marker
        out2 = context_diet_guard.evaluate_hook_payload(
            {"invocationNum": 0, "transcriptPath": str(transcript), "artifactDirectoryPath": str(artifact_dir)},
            threshold_tokens=100_000,
        )
        self.assertEqual(out2, {})

        # Running process write guard with mocked process finder
        app_root = self.tmp / "managed-app"
        app_root.mkdir()
        roots = [policy_engine.norm_resolved(str(app_root))]
        res_block = running_process_write_guard.evaluate_payload(
            {"cwd": str(self.tmp), "toolCall": {"name": "write_file", "args": {"Path": str(app_root / "app.dll")}}},
            roots,
            process_finder=lambda _r: "managed-app-svc",
        )
        self.assertEqual(res_block["decision"], "deny")
        res_allow = running_process_write_guard.evaluate_payload(
            {"cwd": str(self.tmp), "toolCall": {"name": "write_file", "args": {"Path": str(app_root / "app.dll")}}},
            roots,
            process_finder=lambda _r: "",
        )
        self.assertEqual(res_allow["decision"], "allow")

    def test_fail_closed_denies_when_explicit_policy_fails_to_load(self) -> None:
        missing_policy = self.tmp / "nonexistent-policy.json"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["AGENT_GUARD_HIT_LOG"] = str(self.hit_log)
        env["AGENT_GUARD_ERROR_LOG"] = str(self.err_log)
        env["AGENT_GUARD_FAIL_MODE"] = "closed"

        # Both Antigravity and Claude/Codex adapters must deny even an otherwise benign call
        proc_agy = subprocess.run(
            [sys.executable, str(AGY_GUARD), "--policy", str(missing_policy)],
            input=json.dumps({"cwd": str(self.tmp), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc_agy.returncode, 0)
        self.assertEqual(json.loads(proc_agy.stdout)["decision"], "deny")

        proc_cc = subprocess.run(
            [sys.executable, str(PRE_TOOL_ADAPTER), "--platform", "claude", "--policy", str(missing_policy)],
            input=json.dumps({"cwd": str(self.tmp), "tool_name": "Bash", "tool_input": {"command": "git status"}}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc_cc.returncode, 0)
        self.assertEqual(json.loads(proc_cc.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
