import sys
import plistlib
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import xcode_capability_preview as xcode


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        source, output = root / "snapshot", root / "output"
        source.mkdir()
        output.mkdir()
        project = source / "Work.xcodeproj"
        scheme = project / "xcshareddata/xcschemes/Work.xcscheme"
        scheme.parent.mkdir(parents=True)
        scheme.write_text('''<Scheme><BuildAction><BuildActionEntries><BuildActionEntry><BuildableReference BlueprintName="Work" BuildableName="Work.app" ReferencedContainer="container:Work.xcodeproj" BlueprintIdentifier="ABCD"/></BuildActionEntry></BuildActionEntries></BuildAction></Scheme>''')
        (project / "project.pbxproj").write_text("fixture")
        self.profile = dict(source=str(source), source_sha256=xcode.tree_digest(source),
                            project="Work.xcodeproj", scheme="Work", target="Work", product="Work.app", configuration="Debug",
                            team="ABCDEFGHIJ", device="12345678-1234", bundle_id="net.example.work",
                            output=str(output))
        for name in ("xcodebuild", "devicectl"):
            tool = root / name
            tool.write_text("fixture")
            self.profile[name] = str(tool)
            self.profile[name + "_sha256"] = xcode.digest_file(tool)

    def test_build_is_exact_and_never_authorizes_execution(self):
        plan = xcode.preview(self.profile, {"action": "build"})
        self.assertFalse(plan["execution_authorized"])
        self.assertFalse(plan["network_authorized"])
        self.assertIn("DEVELOPMENT_TEAM=ABCDEFGHIJ", plan["argv"])
        self.assertIn("id=12345678-1234", plan["argv"])
        self.assertEqual(plan, xcode.preview(self.profile, {"action": "build"}))

    def test_request_cannot_override_team_target_or_arguments(self):
        for field in ("team", "device", "project", "cwd", "args", "script", "network"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                xcode.preview(self.profile, {"action": "build", field: "anything"})

    def test_source_or_tool_tampering_refused(self):
        p = Path(self.profile["source"]) / "new-script.sh"
        p.write_text("changed")
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            xcode.preview(self.profile, {"action": "build"})
        p.unlink()
        Path(self.profile["xcodebuild"]).write_text("modified")
        with self.assertRaisesRegex(ValueError, "tool changed"):
            xcode.preview(self.profile, {"action": "build"})

    def test_install_is_separate_and_hash_bound(self):
        app = Path(self.profile["output"]) / "Work.app"
        app.mkdir()
        (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "net.example.work"}))
        executable = app / "Work"
        executable.write_text("fixture")
        digest = xcode.tree_digest(app)
        request = {"action": "install", "artifact_sha256": digest}
        plan = xcode.preview(self.profile, request)
        self.assertEqual(plan["argv"][-1], str(app))
        self.assertFalse(plan["execution_authorized"])
        executable.write_text("changed")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            xcode.preview(self.profile, request)

    def test_mismatched_target_is_refused(self):
        wrong = dict(self.profile, target="Other")
        with self.assertRaisesRegex(ValueError, "exact enrolled target"):
            xcode.preview(wrong, {"action": "build"})

    def test_wrong_bundle_identifier_is_refused_even_with_matching_digest(self):
        app = Path(self.profile["output"]) / "Work.app"
        app.mkdir()
        (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "net.other.work"}))
        with self.assertRaisesRegex(ValueError, "bundle identifier mismatch"):
            xcode.preview(self.profile, {"action": "install", "artifact_sha256": xcode.tree_digest(app)})

    def test_symlinked_snapshot_content_is_refused(self):
        link = Path(self.profile["source"]) / "escape"
        link.symlink_to(self.profile["output"])
        with self.assertRaisesRegex(ValueError, "link or special"):
            xcode.tree_digest(Path(self.profile["source"]))
