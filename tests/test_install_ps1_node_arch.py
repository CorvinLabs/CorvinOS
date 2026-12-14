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
UPDATE = Path(__file__).resolve().parents[1] / "update.ps1"


def _pwsh() -> str | None:
    for cand in (os.environ.get("PWSH"), shutil.which("pwsh"), "/tmp/install-audit/pwsh/pwsh"):
        if cand and Path(cand).is_file():
            return cand
    return None


def _fn(path: Path) -> str:
    t = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    a = t.index("function Get-NativeWindowsArch")
    return t[a:t.index("\n}\n", a) + 3]


# the function reads WMI through Get-CimInstance; the stub says what the box's CPU is
_DRIVER = """
$global:WmiArch = $env:TEST_WMI_ARCH
function global:Get-CimInstance { param($ClassName, $ErrorAction)
    if ($global:WmiArch) { [pscustomobject]@{ Architecture = [int]$global:WmiArch } } else { throw 'no wmi' } }
%FN%
Write-Output (Get-NativeWindowsArch)
"""


class NodeArch(unittest.TestCase):
    def test_install_and_update_carry_the_same_function_and_both_call_it(self):
        self.assertEqual(_fn(INSTALL), _fn(UPDATE))
        self.assertIn("$nodeArch = Get-NativeWindowsArch", INSTALL.read_text(encoding="utf-8"))
        self.assertIn("$arch = Get-NativeWindowsArch", UPDATE.read_text(encoding="utf-8"))

    def test_install_ps1_stays_plain_ascii_where_it_names_the_architecture(self):
        text = INSTALL.read_text(encoding="utf-8")
        i = text.index("function Get-NativeWindowsArch")
        self.assertTrue(all(ord(c) < 128 for c in text[i - 400:i + 1600]))

    def _arch(self, **env_over):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PROCESSOR_", "TEST_WMI"))}
        env.update(env_over)
        r = subprocess.run([_pwsh(), "-NoProfile", "-Command", _DRIVER.replace("%FN%", _fn(INSTALL))],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    @unittest.skipUnless(_pwsh(), "needs a PowerShell (set PWSH)")
    def test_a_real_powershell_picks_the_native_build(self):
        self.assertEqual(self._arch(PROCESSOR_ARCHITECTURE="ARM64"), "arm64")
        self.assertEqual(self._arch(PROCESSOR_ARCHITECTURE="AMD64"), "x64")
        # a 32-bit host process on ARM64 reports the real machine in PROCESSOR_ARCHITEW6432
        self.assertEqual(self._arch(PROCESSOR_ARCHITECTURE="x86", PROCESSOR_ARCHITEW6432="ARM64"), "arm64")

    @unittest.skipUnless(_pwsh(), "needs a PowerShell (set PWSH)")
    def test_an_x64_emulated_shell_on_an_arm_machine_still_gets_arm64(self):
        # env says AMD64 (emulated shell, no ARM64 in PROCESSOR_ARCHITEW6432), WMI knows the CPU is ARM64 (Architecture 12)
        self.assertEqual(self._arch(PROCESSOR_ARCHITECTURE="AMD64", TEST_WMI_ARCH="12"), "arm64")
        # and a genuine x64 box (WMI 9 = x64) stays x64
        self.assertEqual(self._arch(PROCESSOR_ARCHITECTURE="AMD64", TEST_WMI_ARCH="9"), "x64")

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
