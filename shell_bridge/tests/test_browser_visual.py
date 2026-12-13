from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from application_modules import ModuleError, Registry
from browser_visual import BROWSER_VISUAL


class BrowserVisualTests(unittest.TestCase):
    def prepare(self, steps):
        return Registry((BROWSER_VISUAL,)).prepare_trusted({
            "name": "browser",
            "action": "run-visual-check",
            "parameters": {"schema": 1, "action": "run-visual-check", "steps": steps},
        })

    def test_typed_interaction_has_immutable_actions(self):
        steps = [
            {"kind": "open", "path": "/gallery"},
            {"kind": "click-role", "role": "button", "name": "Start"},
            {"kind": "press-key", "key": "KeyE"},
            {"kind": "expect-visible", "role": "button", "name": "Ready"},
            {"kind": "capture"},
        ]
        prepared = self.prepare(steps)
        steps[0]["path"] = "/changed"
        self.assertEqual(prepared.parameters()["steps"][0]["path"], "/gallery")
        self.assertEqual(prepared.action.effect, "application-mutation")

    def test_absolute_and_ambiguous_paths_fail_before_browser_launch(self):
        for path in ("http://localhost:99", "//localhost:99", "/\\localhost",
                     "/%2e%2e/hidden", "/../hidden", "/?next=remote", "/#url"):
            with self.subTest(path=path), self.assertRaises(ModuleError):
                self.prepare([{"kind": "open", "path": path}, {"kind": "capture"}])

    def test_raw_code_output_paths_and_missing_evidence_are_rejected(self):
        open_page = {"kind": "open", "path": "/"}
        for steps in (
            [open_page, {"kind": "evaluate", "code": "alert(1)"}, {"kind": "capture"}],
            [open_page, {"kind": "capture", "path": "/tmp/out.png"}],
            [open_page, {"kind": "press-key", "key": "Meta+L"}, {"kind": "capture"}],
            [open_page, {"kind": "press-key", "key": "Enter"}],
            [open_page, {"kind": "capture"}] + [{"kind": "capture"}] * 6,
            [open_page, {"kind": "open", "path": "/second"}, {"kind": "capture"}],
        ):
            with self.subTest(steps=steps), self.assertRaises(ModuleError):
                self.prepare(steps)
