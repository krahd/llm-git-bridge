"""Run browser evidence contract checks through the bridge regression suite.

No Playwright service, network, credential or OS permission is used. Tests
exercise only Node's built-in filesystem and hashing APIs on disposable data.
"""
from pathlib import Path
import shutil
import subprocess
import unittest

NODE = shutil.which("node")
SCRIPT = Path(__file__).with_name("browser_visual_artifacts.test.mjs")


class BrowserEvidenceReceiptTests(unittest.TestCase):
    @unittest.skipUnless(NODE, "Node.js unavailable for browser artifact tests")
    def test_private_browser_receipts(self):
        completed = subprocess.run(
            [NODE, "--test", str(SCRIPT)],
            capture_output=True, text=True, timeout=40, check=False,
        )
        self.assertEqual(
            completed.returncode, 0,
            "Browser artifact test failed:\n" + completed.stdout[-10000:]
            + "\n" + completed.stderr[-10000:],
        )


if __name__ == "__main__":
    unittest.main()
