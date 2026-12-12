from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from application_modules import ModuleError
from module_catalog import ReviewedProfile, prepare_module_operation
from module_permissions import Choice, ModuleIdentity, grant_reviewed


class ModuleCatalogTests(unittest.TestCase):
    def setUp(self):
        self.operation = {"name": "blender", "action": "inspect-object",
                          "parameters": {"schema": 2, "action": "inspect-object", "name": "Cube"}}
        identity = ModuleIdentity("blender", 2, "a" * 64, "b" * 64, "c" * 64, "d" * 64)
        self.profile = ReviewedProfile(identity, frozenset({"inspect-object"}), frozenset())

    def prepare(self, operation=None, **override):
        kwargs = {"operation_id": "fixture-alpha", "effective_timeout": 10,
                  "source_request_sha256": "b" * 64}
        kwargs.update(override)
        return prepare_module_operation(operation or self.operation, self.profile, **kwargs)

    def test_once_grant_binds_to_effective_operation(self):
        initial = self.prepare()
        scope = grant_reviewed(initial, Choice.ONCE, recurring_actions=self.profile.recurring_actions,
                               reviewed_actions=frozenset({"inspect-object"}))
        self.assertTrue(scope.matches(self.prepare()))
        self.assertFalse(scope.matches(self.prepare(operation_id="different-id")))
        self.assertFalse(scope.matches(self.prepare(effective_timeout=11)))
        changed = {**self.operation, "parameters": {**self.operation["parameters"], "name": "Plane"}}
        self.assertFalse(scope.matches(self.prepare(changed)))

    def test_missing_profile_action_and_excess_limits_refuse_preparation(self):
        blocked = {"name": "blender", "action": "inspect-scene",
                   "parameters": {"schema": 2, "action": "inspect-scene"}}
        with self.assertRaisesRegex(ModuleError, "outside the reviewed profile"):
            self.prepare(blocked)
        with self.assertRaisesRegex(ModuleError, "timeout"):
            self.prepare(effective_timeout=16)
        with self.assertRaisesRegex(ModuleError, "durable request identity"):
            self.prepare(operation_id="../foreign")
