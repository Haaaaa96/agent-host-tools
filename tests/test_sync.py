#!/usr/bin/env python3
"""Offline unit tests for sync/platform_sync.py (zero production paths, zero network)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = REPO_ROOT / "sync" / "platform_sync.py"
sys.path.insert(0, str(REPO_ROOT / "sync"))

import platform_sync as psync  # noqa: E402


class PlatformSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_sync_")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_fixture(self) -> tuple[Path, dict]:
        src_dir = self.tmp / "sources"
        out_dir = self.tmp / "targets"
        state_dir = self.tmp / "state"
        mcp_dir = self.tmp / "mcp"
        src_dir.mkdir()
        mcp_dir.mkdir()

        # Base with UTF-8 BOM + CRLF YAML frontmatter
        base_file = src_dir / "BASE_AGENTS.md"
        base_content = "\ufeff---\r\ntitle: Base Rules\r\nversion: 1\r\n---\r\n\r\n# Shared Rules\r\nKeep state portable.\r\n"
        base_file.write_bytes(base_content.encode("utf-8"))

        claude_ov = src_dir / "claude-overlay.md"
        claude_ov.write_text("# Claude Overlay\nUse Read/Grep/Glob.\n", encoding="utf-8")

        codex_ov = src_dir / "codex-overlay.md"
        codex_ov.write_text("# Codex Overlay\nSingle AGENTS.md target.\n", encoding="utf-8")

        agy_mcp = mcp_dir / "agy_mcp.json"
        agy_mcp.write_text(json.dumps({"mcpServers": {"filesystem": {"command": "fs"}}}), encoding="utf-8")

        claude_mcp = mcp_dir / "claude.json"
        claude_mcp.write_text(json.dumps({"mcpServers": {"filesystem": {"command": "fs"}}}), encoding="utf-8")

        codex_toml = mcp_dir / "config.toml"
        codex_toml.write_text(
            '# [mcp_servers.commented_out_server]\n'
            '# command = "should-be-ignored"\n\n'
            '[mcp_servers.filesystem]\n'
            'command = "fs"\n',
            encoding="utf-8",
        )

        manifest = {
            "schema_version": 1,
            "roles": {"primary": "antigravity", "reviewer": "claude", "reserve": "codex"},
            "rules": {
                "base_source": str(base_file),
                "base_byte_limit": 24000,
                "base_mirrors": [
                    str(out_dir / "mirror1" / "AGENTS.md"),
                    str(out_dir / "mirror2" / "host-rules.md"),
                ],
                "state_file": str(state_dir / "state.json"),
                "backup_dir": str(state_dir / "backups"),
                "manifest_snapshot": str(state_dir / "host-manifest.snapshot.json"),
                "overlays": {
                    "claude": {
                        "source": str(claude_ov),
                        "target": str(out_dir / "claude" / "CLAUDE.md"),
                        "snapshot": str(state_dir / "snaps" / "claude.md"),
                        "mode": "direct_copy",
                        "byte_limit": 8000,
                    },
                    "codex": {
                        "source": str(codex_ov),
                        "target": str(out_dir / "codex" / "AGENTS.md"),
                        "snapshot": str(state_dir / "snaps" / "codex.md"),
                        "mode": "inline_base_plus_overlay",
                        "byte_limit": 24000,
                    },
                },
            },
            "cli_profiles": {},
            "mcp_servers": {
                "config_paths": {
                    "antigravity": [str(agy_mcp)],
                    "claude": [str(claude_mcp)],
                    "codex": [str(codex_toml)],
                },
                "servers": {
                    "filesystem": {
                        "transport": "stdio",
                        "platforms": ["antigravity", "claude", "codex"],
                    }
                },
            },
        }
        manifest_path = self.tmp / "host-manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest_path, manifest

    def test_utf8_bom_and_crlf_frontmatter_stripping(self) -> None:
        base_bytes = "\ufeff---\r\ntitle: Demo\r\nfoo: bar\r\n---\r\n\r\n# Body Heading\r\nLine 2\r\n".encode("utf-8")
        ov_bytes = b"# Codex Extra\nRule A\n"
        rendered = psync.render_inline_base_plus_overlay(base_bytes, ov_bytes).decode("utf-8")
        self.assertNotIn("\ufeff", rendered)
        self.assertNotIn("title: Demo", rendered)
        self.assertIn("# Body Heading", rendered)
        self.assertIn("# Codex Extra", rendered)

    def test_partial_write_failure_recovery_does_not_false_positive_out_of_band(self) -> None:
        manifest_path, manifest = self._build_fixture()
        # Initial full sync
        rc0 = psync.apply_rules(manifest, manifest_path, yes=True, force=False)
        self.assertEqual(rc0, 0)

        # Modify Base source (v2)
        base_src = Path(manifest["rules"]["base_source"])
        base_src.write_bytes(b"---\r\ntitle: v2\r\n---\r\n# Shared Rules v2\r\nUpdated content.\r\n")

        # Simulate mid-run failure on the 2nd write (mirror2 fails after mirror1 was updated!)
        write_count = 0

        def flaky_writer(target: Path, data: bytes) -> None:
            nonlocal write_count
            write_count += 1
            if write_count == 2:
                raise OSError("Simulated disk lock on mirror2")
            psync.atomic_write_bytes(target, data)

        with self.assertRaises(OSError):
            psync.apply_rules(manifest, manifest_path, yes=True, force=False, writer=flaky_writer)

        # Retry without --force MUST succeed (no false out-of-band abort on mirror2 or codex target!)
        rc_retry = psync.apply_rules(manifest, manifest_path, yes=True, force=False)
        self.assertEqual(rc_retry, 0)

        # Now simulate a genuine out-of-band edit to Codex target -> MUST abort with exit code 2
        codex_target = Path(manifest["rules"]["overlays"]["codex"]["target"])
        codex_target.write_text("# Hand-edited directly!\n", encoding="utf-8")
        rc_oob = psync.apply_rules(manifest, manifest_path, yes=True, force=False)
        self.assertEqual(rc_oob, 2)

        # --force overrides out-of-band guard
        rc_force = psync.apply_rules(manifest, manifest_path, yes=True, force=True)
        self.assertEqual(rc_force, 0)

    def test_tomllib_ignores_commented_mcp_sections_and_handles_corrupt_files(self) -> None:
        manifest_path, manifest = self._build_fixture()
        # Commented-out # [mcp_servers.commented_out_server] must NOT trigger unregistered MCP drift
        issues = psync.check_mcp_drift(manifest)
        self.assertEqual(issues, [])

        # Add an active unregistered server in TOML -> detected
        codex_toml = Path(manifest["mcp_servers"]["config_paths"]["codex"][0])
        codex_toml.write_text(
            codex_toml.read_text(encoding="utf-8") + '\n[mcp_servers.rogue_srv]\ncommand = "x"\n',
            encoding="utf-8",
        )
        issues2 = psync.check_mcp_drift(manifest)
        self.assertTrue(any("rogue_srv" in i for i in issues2), msg=issues2)

        # Corrupt JSON/TOML produces clean drift issue instead of crashing
        codex_toml.write_text("[mcp_servers.broken\n", encoding="utf-8")
        issues3 = psync.check_mcp_drift(manifest)
        self.assertTrue(any("Codex MCP config read error" in i for i in issues3), msg=issues3)

    def test_check_and_check_mcp_perform_zero_disk_writes(self) -> None:
        manifest_path, manifest = self._build_fixture()
        state_dir = Path(manifest["rules"]["state_file"]).parent
        out_dir = Path(manifest["rules"]["base_mirrors"][0]).parent.parent
        self.assertFalse(state_dir.exists())
        self.assertFalse(out_dir.exists())

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        # --check must be 100% read-only (returns 1 because targets not synced yet, writes ZERO files)
        r_chk = subprocess.run(
            [sys.executable, str(SYNC_SCRIPT), "--manifest", str(manifest_path), "--check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        self.assertEqual(r_chk.returncode, 1)
        self.assertFalse(state_dir.exists(), "--check must never create state_dir")
        self.assertFalse(out_dir.exists(), "--check must never create output targets")

        # --check-mcp and compatibility alias --apply-mcp both pass and write ZERO files
        for flag in ("--check-mcp", "--apply-mcp"):
            with self.subTest(flag=flag):
                r_mcp = subprocess.run(
                    [sys.executable, str(SYNC_SCRIPT), "--manifest", str(manifest_path), flag],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=env,
                    timeout=20,
                )
                self.assertEqual(r_mcp.returncode, 0, msg=r_mcp.stdout + r_mcp.stderr)
                self.assertFalse(state_dir.exists())


if __name__ == "__main__":
    unittest.main()
