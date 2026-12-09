import plistlib
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = (ROOT / "install.sh").read_text(encoding="utf-8")


def generate_info(path: Path, label: str, approval_root: Path):
    fragment = INSTALLER.split("<<'PYAPPPLIST'\n", 1)[1].split("\nPYAPPPLIST", 1)[0]
    proc = subprocess.run(
        [sys.executable, "-c", fragment, str(path), str(approval_root),
         "/opt/bridge/approval_helper.py", sys.executable, label,
         "6", "a" * 40, "2026-10-30T09:45:00-06:00"],
        text=True, capture_output=True, timeout=8,
    )
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return plistlib.loads(path.read_bytes())


class UniqueApprovalBundleIdentityTests(unittest.TestCase):
    def test_stage_and_production_have_independent_launch_services_identity(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            base = Path(temp)
            staging = generate_info(
                base / "stage.plist",
                "net.laurenzo.local-executor-bridge-v6-candidate-a1b2c3",
                base / "staging-approvals",
            )
            production = generate_info(
                base / "production.plist",
                "net.laurenzo.local-executor-bridge-v6-production-a1b2c3",
                base / "production-approvals",
            )
            self.assertNotEqual(staging["CFBundleIdentifier"],
                                production["CFBundleIdentifier"])
            self.assertTrue(staging["CFBundleIdentifier"].startswith(
                "net.laurenzo.local-executor-approval."))
            self.assertTrue(production["CFBundleIdentifier"].startswith(
                "net.laurenzo.local-executor-approval."))
            self.assertEqual(staging["BridgeVersion"], "6")
            self.assertEqual(staging["CFBundleShortVersionString"], "6.0")
            self.assertEqual(staging["BridgeSourceCommit"], "a" * 40)
            self.assertEqual(staging["BridgeSourceUpdatedAt"], "2026-10-30T15:45:00Z")
            self.assertEqual(production["BridgeSourceUpdatedAt"], "2026-10-30T15:45:00Z")
            self.assertEqual(staging["ApprovalRoot"], str(base / "staging-approvals"))
            self.assertEqual(production["ApprovalRoot"], str(base / "production-approvals"))
            self.assertIn("v6-candidate", staging["ApprovalInstanceLabel"])
            self.assertIn("v6-production", production["ApprovalInstanceLabel"])
            self.assertNotEqual(staging["ApprovalInstanceLabel"],
                                production["ApprovalInstanceLabel"])
            self.assertTrue(staging["LSUIElement"])
            self.assertTrue(production["LSUIElement"])

    def test_approval_app_remains_accessory_during_foreground_reviews(self):
        source = (ROOT / "approval_gui.swift").read_text(encoding="utf-8")
        self.assertIn("NSApp.setActivationPolicy(.accessory)", source)
        self.assertNotIn("NSApp.setActivationPolicy(.regular)", source)
        review = source.split("private func reviewRequest(", 1)[1].split("private func closeReview()", 1)[0]
        self.assertIn("NSApp.activate(ignoringOtherApps: true)", review)
        self.assertIn("alert.window.makeKeyAndOrderFront(nil)", review)
        self.assertIn("alert.window.makeFirstResponder(contents)", review)
        self.assertIn('button.keyEquivalent = ""', review)

    def test_every_window_presentation_uses_explicit_display(self):
        source = (ROOT / "approval_gui.swift").read_text(encoding="utf-8")
        self.assertNotIn("alert.window.center()", source)
        self.assertIn("menu.delegate = self", source)
        self.assertIn("menuOpeningPoint = NSEvent.mouseLocation", source)
        self.assertIn("targetPoint: menuOpeningPoint ?? NSEvent.mouseLocation", source)
        self.assertIn("targetPoint: NSEvent.mouseLocation", source)
        self.assertIn("applicationDidChangeScreenParameters", source)
        self.assertEqual(source.count("positionWindow(alert.window, at: targetPoint)"), 4)
        self.assertIn("screen.visibleFrame", source)

    @unittest.skipUnless(shutil.which("swift"), "requires Swift")
    def test_real_swift_placement_geometry(self):
        source = (ROOT / "approval_gui.swift").read_text(encoding="utf-8")
        geometry = source.split("struct ApprovalWindowPlacement {", 1)[1].split("// A heartbeat", 1)[0]
        driver = r'''
let primary = CGRect(x: 0, y: 0, width: 1440, height: 900)
let left = CGRect(x: -1920, y: 0, width: 1920, height: 1080)
let above = CGRect(x: 0, y: 900, width: 1920, height: 1080)
let frames = [primary, left, above]
precondition(ApprovalWindowPlacement.screenIndex(at: CGPoint(x: 700, y: 890), frames: frames) == 0)
precondition(ApprovalWindowPlacement.screenIndex(at: CGPoint(x: -800, y: 1070), frames: frames) == 1)
precondition(ApprovalWindowPlacement.screenIndex(at: CGPoint(x: 800, y: 1970), frames: frames) == 2)
precondition(ApprovalWindowPlacement.screenIndex(at: CGPoint(x: -800, y: 1070), frames: [primary]) == nil)
precondition(ApprovalWindowPlacement.screenIndex(at: .zero, frames: []) == nil)
let visible = CGRect(x: -1920, y: 50, width: 1920, height: 1000)
let size = CGSize(width: 800, height: 500)
let origin = ApprovalWindowPlacement.origin(for: size, in: visible)
precondition(origin == CGPoint(x: -1360, y: 300))
precondition(visible.contains(CGRect(origin: origin, size: size)))
precondition(ApprovalWindowPlacement.origin(for: CGSize(width: 2200, height: 1200), in: visible) == visible.origin)
'''
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            path = Path(tmp) / "placement.swift"
            path.write_text("import Foundation\n#if canImport(CoreGraphics)\nimport CoreGraphics\n#endif\nstruct ApprovalWindowPlacement {" + geometry + driver)
            subprocess.run([shutil.which("swift"), str(path)], check=True, timeout=90)

    def test_build_metadata_has_validated_timestamp_and_commit(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            root = Path(temp)
            plist = generate_info(root / "about.plist", "v6-candidate-alpha", root / "approvals")
            self.assertEqual(plist["BridgeVersion"], "6")
            self.assertEqual(plist["BridgeSourceCommit"], "a" * 40)
            self.assertTrue(plist["BridgeSourceUpdatedAt"].endswith("Z"))

    def test_rebuild_of_same_agent_retains_bundle_identity(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            root = Path(temp)
            first = generate_info(root / "one.plist", "v6-candidate-alpha", root / "a")
            second = generate_info(root / "two.plist", "v6-candidate-alpha", root / "b")
            self.assertEqual(first["CFBundleIdentifier"],
                             second["CFBundleIdentifier"])
            self.assertNotEqual(first["ApprovalRoot"], second["ApprovalRoot"])


if __name__ == "__main__":
    unittest.main()
