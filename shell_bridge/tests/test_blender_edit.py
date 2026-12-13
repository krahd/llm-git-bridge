from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from application_modules import ModuleError, Registry
from blender_edit import BLENDER_EDIT


class BlenderEditTests(unittest.TestCase):
    def prepare(self, parameters):
        return Registry((BLENDER_EDIT,)).prepare({
            "module": "blender", "schema": 3, "action": "transform-and-render",
            "parameters": parameters,
        })

    def test_plan_is_typed_and_bounded(self):
        plan = self.prepare({"object": "Cube", "location": [1, 0, 0]})
        self.assertEqual(plan.parameters(), {"object": "Cube", "location": [1.0, 0.0, 0.0]})
        self.assertEqual(plan.action.effect, "filesystem-write")

    def test_path_code_and_invalid_transforms_are_rejected(self):
        for additional in ({"output": "/tmp/out"}, {"code": "ignored"}, {"scene": "different"}):
            with self.subTest(additional=additional), self.assertRaises(ModuleError):
                self.prepare({"object": "Cube", "location": [1, 0, 0], **additional})
        for location in ([1, 2], [True, 0, 0], [10001, 0, 0], [float("inf"), 0, 0]):
            with self.subTest(location=location), self.assertRaises(ModuleError):
                self.prepare({"object": "Cube", "location": location})
