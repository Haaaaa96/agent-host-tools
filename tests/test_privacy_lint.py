#!/usr/bin/env python3
"""Offline unit tests for lint/privacy_lint.py (zero production paths, zero network)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LINT_SCRIPT = REPO_ROOT / "lint" / "privacy_lint.py"
sys.path.insert(0, str(REPO_ROOT / "lint"))

import privacy_lint as plint  # noqa: E402


class PrivacyLintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_privacy_lint_")
        self.tmp = Path(self._tmp.name)
        self.rules_path = self.tmp / "synthetic-rules.json"
        self.rules_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "path_literals": [
                        "Z:\\SyntheticOwner\\SecretVault",
                    ],
                    "literals": [
                        "SYNTHETIC-HOST-777",
                        "bob@synthetic.invalid",
                    ],
                    "regex_rules": [
                        {"id": "synthetic_token", "pattern": r"\bsyntok_[0-9a-f]{12,}\b", "ignore_case": True}
                    ],
                    "author_email_blocklist": [
                        "bob@synthetic.invalid",
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self.ruleset = plint.build_ruleset([self.rules_path])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pyc_and_pycache_artifacts_always_blocked(self) -> None:
        pkg = self.tmp / "pkg"
        pycache = pkg / "__pycache__"
        pycache.mkdir(parents=True)
        # Real .pyc files contain NUL bytes; must STILL be flagged (never skipped as binary!)
        pyc_file = pycache / "mod.cpython-312.pyc"
        pyc_file.write_bytes(b"\xcb\x0d\x0d\x0a\x00\x00\x00\x00fake-bytecode")

        findings = plint.scan_target(pkg, self.ruleset)
        rules = {f.rule for f in findings}
        self.assertIn("python_bytecode_artifact", rules)

    def test_utf16_bom_and_path_variants_and_relative_path_scan(self) -> None:
        scan_dir = self.tmp / "docs"
        scan_dir.mkdir()

        # UTF-16 LE BOM text with synthetic host
        (scan_dir / "utf16_le.txt").write_bytes("Found on SYNTHETIC-HOST-777\n".encode("utf-16-le") if False else b"\xff\xfe" + "Found on SYNTHETIC-HOST-777\n".encode("utf-16-le"))
        # UTF-16 BE BOM text with synthetic token
        (scan_dir / "utf16_be.txt").write_bytes(b"\xfe\xff" + "token=syntok_abcdef123456\n".encode("utf-16-be"))

        # JSON double-backslash Windows path, POSIX path, MSYS path, and WSL path
        (scan_dir / "paths.json").write_text(
            json.dumps(
                {
                    "win_escaped": "Z:\\SyntheticOwner\\SecretVault\\a.txt",
                    "posix": "Z:/SyntheticOwner/SecretVault/b.txt",
                    "msys": "open /z/SyntheticOwner/SecretVault/c.txt",
                    "wsl": "open /mnt/z/SyntheticOwner/SecretVault/d.txt",
                }
            ),
            encoding="utf-8",
        )

        # Empty file whose relative path itself leaks a sensitive literal
        leak_subdir = scan_dir / "SYNTHETIC-HOST-777"
        leak_subdir.mkdir()
        (leak_subdir / "empty.txt").write_text("", encoding="utf-8")

        findings = plint.scan_target(scan_dir, self.ruleset)
        by_target = {(f.target, f.kind, f.rule) for f in findings}
        self.assertTrue(any(t == "utf16_le.txt" and k == "content" for t, k, _ in by_target), msg=by_target)
        self.assertTrue(any(t == "utf16_be.txt" and r == "synthetic_token" for t, _, r in by_target), msg=by_target)
        self.assertTrue(any(t == "paths.json" and r.endswith("_win") for t, _, r in by_target), msg=by_target)
        self.assertTrue(any(t == "paths.json" and r.endswith("_posix") for t, _, r in by_target), msg=by_target)
        self.assertTrue(any(t == "paths.json" and r.endswith("_msys") for t, _, r in by_target), msg=by_target)
        self.assertTrue(any(t == "paths.json" and r.endswith("_wsl") for t, _, r in by_target), msg=by_target)
        self.assertTrue(any(t == "SYNTHETIC-HOST-777/empty.txt" and k == "path" for t, k, _ in by_target), msg=by_target)

    def test_zip_archive_leak_and_pyc_and_fail_closed_oversized(self) -> None:
        zpath = self.tmp / "release.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("notes.txt", "contact bob@synthetic.invalid for keys\n")
            zf.writestr("pkg/__pycache__/a.pyc", b"\x00\x01bytecode")
        findings = plint.scan_target(zpath, self.ruleset)
        rules = {f.rule for f in findings}
        self.assertIn("python_bytecode_artifact", rules)
        self.assertTrue(any(r.startswith("custom_literal_") for r in rules))

        # L1: ZIP-based containers (.docx, .whl, and magic-sniffed unknown suffix)
        docx_path = self.tmp / "report.docx"
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("docProps/core.xml", "<creator>bob@synthetic.invalid</creator>")
        docx_hits = plint.scan_target(docx_path, self.ruleset)
        self.assertTrue(any("core.xml" in f.target for f in docx_hits), msg=docx_hits)

        whl_path = self.tmp / "tool-1.0-py3-none-any.whl"
        with zipfile.ZipFile(whl_path, "w") as zf:
            zf.writestr("tool/meta.txt", "built on SYNTHETIC-HOST-777")
        whl_hits = plint.scan_target(whl_path, self.ruleset)
        self.assertTrue(any("meta.txt" in f.target for f in whl_hits), msg=whl_hits)

        magic_path = self.tmp / "disguised.dat"
        with zipfile.ZipFile(magic_path, "w") as zf:
            zf.writestr("inner.txt", "Z:\\SyntheticOwner\\SecretVault\\leaked.txt")
        magic_hits = plint.scan_target(magic_path, self.ruleset)
        self.assertTrue(any("inner.txt" in f.target for f in magic_hits), msg=magic_hits)

        # L2: .pdb debug artifact + binary UTF-8 & UTF-16LE literal search
        pdb_path = self.tmp / "app.pdb"
        pdb_path.write_bytes(b"Microsoft C/C++ MSF 7.00\x00\x00Z:\\SyntheticOwner\\SecretVault\\app.obj\x00")
        pdb_hits = plint.scan_target(pdb_path, self.ruleset)
        pdb_rules = {f.rule for f in pdb_hits}
        self.assertIn("debug_symbol_artifact", pdb_rules)
        self.assertTrue(any(f.kind == "binary_content" for f in pdb_hits), msg=pdb_hits)

        bin_path = self.tmp / "blob.bin"
        bin_path.write_bytes(b"\x00\x01\x02" + "SYNTHETIC-HOST-777".encode("utf-16-le") + b"\x00\x00")
        bin_hits = plint.scan_target(bin_path, self.ruleset)
        self.assertTrue(any(f.kind == "binary_content" and f.rule.endswith("_utf16le") for f in bin_hits), msg=bin_hits)

        # Fail-closed on oversized non-binary file
        big_txt = self.tmp / "huge.txt"
        big_txt.write_text("clean text " * 200, encoding="utf-8")
        small_cap_rules = plint.build_ruleset([self.rules_path], max_text_bytes=128)
        big_findings = plint.scan_target(big_txt, small_cap_rules)
        self.assertEqual([f.rule for f in big_findings], ["oversized_unscanned_file"])

        # .gitignore exempts local secret manifest and DuckDB database references
        gi = self.tmp / ".gitignore"
        local_sec = "local_" + "secrets.json"
        duck_glob = "*." + "duckdb"
        gi.write_text(f"{local_sec}\n{duck_glob}\n", encoding="utf-8")
        self.assertEqual(plint.scan_file(gi, self.ruleset, base_display=".gitignore"), [])

    def test_git_commit_history_catches_deleted_leak_and_author_email(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()

        def git(*args: str, env_extra: dict[str, str] | None = None) -> str:
            env = os.environ.copy()
            env.update({
                "GIT_AUTHOR_NAME": "Test Author",
                "GIT_AUTHOR_EMAIL": "clean@example.org",
                "GIT_COMMITTER_NAME": "Test Author",
                "GIT_COMMITTER_EMAIL": "clean@example.org",
            })
            if env_extra:
                env.update(env_extra)
            proc = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"git {args} failed: {proc.stderr}")
            return proc.stdout.strip()

        git("init")
        (repo / "README.md").write_text("Clean repository.\n", encoding="utf-8")
        git("add", "README.md")
        git("commit", "-m", "Initial clean commit")
        base_sha = git("rev-parse", "HEAD")

        # Commit 2: introduces leaked file AND blocked author email
        (repo / "leak.txt").write_text("Machine: SYNTHETIC-HOST-777\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-m", "Accidental leak", env_extra={"GIT_AUTHOR_EMAIL": "bob@synthetic.invalid"})

        # Commit 3: deletes leaked file so working tree & tracked files look clean!
        (repo / "leak.txt").unlink()
        git("add", "-A")
        git("commit", "-m", "Remove leaked file")
        head_sha = git("rev-parse", "HEAD")

        # Working-tree tracked scan alone sees 0 findings (proving why commit scanning matters!)
        tracked_hits = plint.scan_git_tracked(repo, self.ruleset)
        self.assertEqual(tracked_hits, [])

        # --scan-git-commits catches BOTH the deleted historical blob AND the blocked author email!
        commit_hits = plint.scan_git_commits(repo, f"{base_sha}..{head_sha}", self.ruleset)
        hit_rules = {f.rule for f in commit_hits}
        hit_kinds = {f.kind for f in commit_hits}
        self.assertIn("blocked_author_email", hit_rules)
        self.assertIn("content", hit_kinds)
        self.assertTrue(any("leak.txt" in f.target for f in commit_hits), msg=commit_hits)

        # --pre-push-stdin simulates Git pre-push hook input and catches the same leak
        pre_push_line = f"refs/heads/main {head_sha} refs/heads/main {base_sha}\n"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        res = subprocess.run(
            [
                sys.executable,
                str(LINT_SCRIPT),
                "--pre-push-stdin",
                "--repo",
                str(repo),
                "--rules",
                str(self.rules_path),
                "--json",
            ],
            input=pre_push_line,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
        )
        self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
        payload = json.loads(res.stdout)
        self.assertFalse(payload["ok"])
        self.assertGreaterEqual(payload["finding_count"], 2)

        # --install-hook installs pre-push (passing --remote "$1") and protects foreign hooks
        hook_path = plint.install_pre_push_hook(repo, rules_paths=[self.rules_path])
        self.assertTrue(hook_path.is_file())
        hook_text = hook_path.read_text(encoding="utf-8")
        self.assertIn("--pre-push-stdin", hook_text)
        self.assertIn('--remote "$1"', hook_text)

        # Pushing a new branch (remote_sha = 0000...) to a SECOND remote ("public") when commits
        # already exist on refs/remotes/private/main must STILL scan full history and catch the leak!
        git("update-ref", "refs/remotes/private/main", head_sha)
        zero_sha = "0" * 40
        second_remote_hits = plint.scan_pre_push_stdin(
            repo,
            f"refs/heads/main {head_sha} refs/heads/main {zero_sha}\n",
            self.ruleset,
            remote_name="public",
        )
        self.assertTrue(any("leak.txt" in f.target for f in second_remote_hits), msg=second_remote_hits)

        # Foreign hook protection
        hook_path.write_text("#!/bin/sh\necho custom hook\n", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            plint.install_pre_push_hook(repo, force=False)
        plint.install_pre_push_hook(repo, force=True)
        self.assertTrue((repo / ".git" / "hooks" / "pre-push.bak").is_file())


if __name__ == "__main__":
    unittest.main()
