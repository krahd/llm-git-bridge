"""Independent Python verification of Node screenshot receipts on a private root.

The real Node writer and Python verifier run on disposable data; no browser,
web service, production mailbox or native enrolment is invoked.
"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from shell_bridge.application_modules import ModuleError
from shell_bridge.browser_visual import verify_visual_evidence

NODE = shutil.which("node")
BROWSER_ROOT = Path(__file__).resolve().parents[1]
JS = """
import { publishVisualEvidence } from './browser_visual_worker.mjs';
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y94d1kAAAAASUVORK5CYII=', 'base64');
const receipt = await publishVisualEvidence(process.argv[1], {
  captures: [png, png], errors: ['private browser diagnostic'], blockedRequests: 2,
});
console.log(JSON.stringify(receipt));
"""


@unittest.skipUnless(NODE, "Node.js unavailable for cross-language browser evidence")
class BrowserVisualEvidenceVerification(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.root.chmod(0o700)
        self.folder = self.root / "case"
        self.folder.mkdir(mode=0o700)
        run = subprocess.run(
            [NODE, "--input-type=module", "-e", JS, str(self.folder)],
            cwd=BROWSER_ROOT, capture_output=True, text=True,
            timeout=20, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr[-3000:])
        self.expected = json.loads(run.stdout)

    def verified(self):
        return verify_visual_evidence(self.folder, artifact_root=self.root)

    def test_writer_and_reader_agree_without_disclosing_console_data(self):
        actual = self.verified()
        self.assertEqual(actual, self.expected)
        self.assertNotIn("private browser diagnostic", json.dumps(actual))
        self.assertNotIn(str(self.root), json.dumps(actual))

    def test_changed_capture_is_rejected(self):
        capture = self.folder / "capture-01.png"
        capture.write_bytes(b"tampered image")
        capture.chmod(0o600)
        with self.assertRaises(ModuleError):
            self.verified()

    def test_symlinked_capture_is_rejected(self):
        capture = self.folder / "capture-01.png"
        capture.unlink()
        capture.symlink_to(self.folder / "capture-02.png")
        with self.assertRaises((ModuleError, OSError)):
            self.verified()

    def test_unexpected_local_file_is_rejected(self):
        (self.folder / "foreign.txt").write_text("unreviewed")
        with self.assertRaises(ModuleError):
            self.verified()

    def test_nonprivate_root_is_rejected(self):
        self.root.chmod(0o755)
        with self.assertRaises(ModuleError):
            self.verified()

    def test_changed_diagnostics_are_rejected(self):
        diagnostics = self.folder / "diagnostics.json"
        data = json.loads(diagnostics.read_bytes())
        data["errors"][0] = "silently changed"
        diagnostics.write_text(json.dumps(data) + "\n")
        diagnostics.chmod(0o600)
        with self.assertRaises(ModuleError):
            self.verified()

    def test_boolean_receipt_schema_is_rejected(self):
        receipt = self.folder / "receipt.json"
        data = json.loads(receipt.read_bytes())
        data["schema"] = True
        receipt.write_text(json.dumps(data) + "\n")
        receipt.chmod(0o600)
        with self.assertRaises(ModuleError):
            self.verified()

    def test_receipt_mismatch_is_rejected(self):
        receipt = self.folder / "receipt.json"
        data = json.loads(receipt.read_bytes())
        data["captures"][0]["width"] = 17
        receipt.write_text(json.dumps(data) + "\n")
        receipt.chmod(0o600)
        with self.assertRaises(ModuleError):
            self.verified()


if __name__ == "__main__":
    unittest.main()
