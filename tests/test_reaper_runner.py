"""Runs tests/test_reaper.ps1 so that `python -m unittest discover -s tests -v` covers the PowerShell code.

PowerShell 7 (pwsh) is preferred; Windows PowerShell (powershell.exe) is the fallback. On a system with
neither, the test is skipped outside Windows and fails with a clear message on Windows.
"""

import os
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SUITE = TESTS_DIR / "test_reaper.ps1"


def find_powershell():
    for name in ("pwsh", "powershell"):
        path = shutil.which(name)
        if path:
            return path
    return None


class ReaperPowerShellSuite(unittest.TestCase):
    def test_powershell_suite(self):
        shell = find_powershell()
        if shell is None:
            if os.name != "nt":
                self.skipTest("no pwsh or powershell on PATH; the reaper is Windows-only")
            self.fail("neither pwsh nor powershell was found on PATH; install PowerShell 7 to run the reaper tests")

        command = [shell, "-NoProfile", "-NonInteractive"]
        if os.name == "nt":
            command += ["-ExecutionPolicy", "Bypass"]
        command += ["-File", str(SUITE)]
        result = subprocess.run(
            command,
            cwd=str(TESTS_DIR.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
        report = f"\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        self.assertEqual(result.returncode, 0, f"{Path(shell).name} {SUITE.name} failed{report}")
        self.assertIn("0 failed", result.stdout, report)


if __name__ == "__main__":
    unittest.main()
