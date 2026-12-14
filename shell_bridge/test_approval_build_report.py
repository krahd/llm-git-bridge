"""Exercise the real Swift heartbeat formatter without launching the approval GUI."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys

SOURCE = Path(__file__).resolve().parent / "approval_gui.swift"

@unittest.skipUnless(sys.platform == "darwin", "requires Swift on macOS")
class ApprovalBuildReportTests(unittest.TestCase):
    def test_report_uses_freshness_integrity_and_commit_identity(self):
        source = SOURCE.read_text()
        formatter = source.split("struct ApprovalBuildReport {", 1)[1].split("struct ApprovalRequest:", 1)[0]
        driver = r'''
let app = String(repeating: "a", count: 40)
let other = String(repeating: "b", count: 40)
let now = ISO8601DateFormatter().date(from: "2026-12-04T19:13:17Z")!
func report(_ commit: String, _ stamp: String, _ integrity: String) -> String {
    let obj: [String: Any] = ["kind": "shell_bridge_health", "bridge_version": "6.1",
        "build_source_commit": commit, "publisher_pid": 123, "updated_at": stamp,
        "build_code_integrity": integrity]
    return ApprovalBuildReport.describe(try! JSONSerialization.data(withJSONObject: obj), appCommit: app, now: now)
}
precondition(report(app, "2026-12-04T19:13:00Z", "matches_manifest").contains("Matching fresh heartbeat"))
precondition(report(app, "2026-12-04T19:13:00Z", "matches_manifest").contains("v6.1"))
precondition(report(other, "2026-12-04T19:13:00Z", "matches_manifest").contains("BUILD MISMATCH"))
precondition(report(app, "2026-12-04T19:00:00Z", "matches_manifest").contains("STALE"))
precondition(report(app, "2026-12-04T19:13:00Z", "bad").contains("Integrity unconfirmed"))
precondition(ApprovalBuildReport.describe(Data(), appCommit: app, now: now).contains("unavailable"))
'''
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.swift"
            path.write_text("import Foundation\nstruct ApprovalBuildReport {" + formatter + driver)
            subprocess.run(["/usr/bin/xcrun", "swift", str(path)], check=True, timeout=90)

if __name__ == '__main__':
    unittest.main()
