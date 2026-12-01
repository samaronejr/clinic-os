"""Validate the waiter with controlled service states and a no-push delivery stub."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path

from ops.testing.runtime_paths import runtime_directory

SOURCE = Path(__file__).with_name("deliver-after.sh").resolve()
SYSTEMCTL = """#!/bin/bash
[[ "$*" == '--user show --property=ActiveState --value cpi-f5c-r9e-qualify-test.service' ]] || exit 7
printf '%s\\n' "$MOCK_STATE"
"""


class DeliveryWaiterTests(unittest.TestCase):
    def run_waiter(self, marker, state):
        root = Path(os.environ["R9E_TEST_ROOT"]).resolve(strict=True)
        with runtime_directory(root, purpose="r9e-waiter") as path:
            shutil.copyfile(SOURCE, path / SOURCE.name)
            (path / "deliver.sh").write_text("printf 'stub delivery reached\\n'\n")
            receipt = path / "qualify.exit"
            if marker is not None:
                receipt.write_text(marker)
            systemctl = path / "systemctl"
            systemctl.write_text(SYSTEMCTL)
            systemctl.chmod(0o700)
            return subprocess.run(
                ["/bin/bash", path / SOURCE.name, path, path, "cpi-f5c-r9e-qualify-test.service"],
                env={**os.environ, "PATH": f"{path}:/usr/bin:/bin", "MOCK_STATE": state},
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )

    def test_red_receipt_rejects_even_with_the_unit_still_active(self):
        result = self.run_waiter("1\n", "active")
        self.assertEqual(result.returncode, 1)
        self.assertIn("F5 R9E DELIVERY HELD", result.stdout)
        self.assertNotIn("stub delivery reached", result.stdout)

    def test_failed_unit_never_delivers_even_with_green_receipt(self):
        result = self.run_waiter("0\n", "failed")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("stub delivery reached", result.stdout)

    def test_missing_receipt_on_inactive_unit_rejects(self):
        result = self.run_waiter(None, "inactive")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("stub delivery reached", result.stdout)

    def test_green_receipt_on_inactive_unit_reaches_the_stub(self):
        result = self.run_waiter("0\n", "inactive")
        self.assertEqual(result.returncode, 0)
        self.assertIn("stub delivery reached", result.stdout)
