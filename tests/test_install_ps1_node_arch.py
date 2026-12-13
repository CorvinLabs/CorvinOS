"""install.ps1 picks Node's native win-arm64 build on Windows on ARM (audit of the IDE install path, 2026-12-13).

Before: ``$nodeArch`` was x64 on every 64-bit Windows, so an ARM64 machine downloaded the x64 zip (runs only under emulation, not at all on
older Windows 10 on ARM). The test runs the real expression of install.ps1 in a real PowerShell with PROCESSOR_ARCHITECTURE set; it needs
pwsh (PWSH, PATH or the audit's portable copy) and skips otherwise. A static check holds the line even where there is no pwsh.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

INSTALL = Path(__file__).resolve().parents[1] / "install.ps1"
_LINES = re.compile(r"^\$procArch = .*\n^\$nodeArch = .*$", re.M)


def _pwsh() -> str | None:
    for cand in (os.environ.get("PWSH"), shutil.which("pwsh"), "/tmp/install-audit/pwsh/pwsh"):
        if cand and Path(cand).is_file():
            return cand
    return None


class NodeArch(unittest.TestCase):
    def test_the_arm64_branch_exists_and_comes_before_the_generic_64_bit_one(self):
        text = INSTALL.read_text(encoding="utf-8")
        m = _LINES.search(text)
        self.assertIsNotNone(m, "the $procArch / $nodeArch lines of install.ps1 changed shape; update this test with them")
        block = m.group(0)
        self.assertIn('"ARM64"', block)
        self.assertLess(block.index('"arm64"'), block.index('"x64"'))
        self.assertIn("PROCESSOR_ARCHITEW6432", block)

    def test_install_ps1_stays_plain_ascii_where_it_names_the_architecture(self):
        text = INSTALL.read_text(encoding="utf-8")
        i = text.index("$procArch")
        self.assertTrue(all(ord(c) < 128 for c in text[i - 400:i + 400]))

    @unittest.skipUnless(_pwsh(), "needs a PowerShell (set PWSH)")
    def test_a_real_powershell_picks_the_native_build(self):
        block = _LINES.search(INSTALL.read_text(encoding="utf-8")).group(0)
        script = block + '\nWrite-Output $nodeArch\n'
        for arch, want in (("ARM64", "arm64"), ("AMD64", "x64")):
            env = {k: v for k, v in os.environ.items() if not k.startswith("PROCESSOR_")}
            env["PROCESSOR_ARCHITECTURE"] = arch
            r = subprocess.run([_pwsh(), "-NoProfile", "-Command", script], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.stdout.strip(), want, (arch, r.stdout, r.stderr))
        # a 32-bit host process on ARM64 reports the real machine in PROCESSOR_ARCHITEW6432
        env = {k: v for k, v in os.environ.items() if not k.startswith("PROCESSOR_")}
        env.update({"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "ARM64"})
        r = subprocess.run([_pwsh(), "-NoProfile", "-Command", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.stdout.strip(), "arm64", (r.stdout, r.stderr))

    @unittest.skipUnless(_pwsh(), "needs a PowerShell (set PWSH)")
    def test_install_ps1_still_parses(self):
        import tempfile
        driver = ("param($path)\n$t = $null; $e = $null\n[void][System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$t, [ref]$e)\n"
                  "Write-Output $e.Count\n")
        with tempfile.TemporaryDirectory() as td:
            drv = Path(td) / "parse.ps1"
            drv.write_text(driver, encoding="utf-8")
            r = subprocess.run([_pwsh(), "-NoProfile", "-File", str(drv), str(INSTALL)], capture_output=True, text=True, timeout=120)
            self.assertEqual(r.stdout.strip().splitlines()[-1], "0", r.stdout + r.stderr)
            # positive control: the parser does report a broken script
            bad = Path(td) / "bad.ps1"
            bad.write_text("if ( { ", encoding="utf-8")
            r2 = subprocess.run([_pwsh(), "-NoProfile", "-File", str(drv), str(bad)], capture_output=True, text=True, timeout=120)
            self.assertNotEqual(r2.stdout.strip().splitlines()[-1], "0")


if __name__ == "__main__":
    unittest.main()
