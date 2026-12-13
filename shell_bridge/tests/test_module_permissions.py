from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from application_modules import Action, Module, ModuleError, Registry
from module_permissions import Choice, ModuleIdentity, Operation, grant_reviewed


def action(name):
    return Action(name, "read", lambda value: value, 5, 1024)


class ModulePermissionsTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry((
            Module("blender", 2, tuple(map(action, ("inspect-scene", "inspect-object", "export")))),
        ))
        self.identity = ModuleIdentity("blender", 2, "a" * 64, "b" * 64, "c" * 64, "d" * 64)
        self.inspection = frozenset({"inspect-scene", "inspect-object"})
        self.operation = self.operation_for("inspect-scene")

    def operation_for(self, name):
        prepared = self.registry.prepare({
            "module": "blender", "schema": 2, "action": name, "parameters": {},
        })
        return Operation(prepared, self.identity, "e" * 64, "f" * 64)

    def grant(self, choice, actions):
        return grant_reviewed(
            self.operation, choice, recurring_actions=self.inspection, reviewed_actions=actions,
        )

    def test_once_requires_exact_resolved_request_and_action(self):
        grant = self.grant(Choice.ONCE, frozenset({"inspect-scene"}))
        self.assertTrue(grant.matches(self.operation))
        self.assertFalse(grant.matches(replace(self.operation, request_sha256="1" * 64)))
        self.assertFalse(grant.matches(self.operation_for("inspect-object")))
        with self.assertRaises(ModuleError):
            self.grant(Choice.ONCE, self.inspection)

    def test_session_requires_same_verified_session(self):
        grant = self.grant(Choice.SESSION, self.inspection)
        self.assertTrue(grant.matches(self.operation_for("inspect-object")))
        self.assertFalse(grant.matches(replace(self.operation, session_sha256=None)))
        self.assertFalse(grant.matches(replace(self.operation, session_sha256="1" * 64)))
        with self.assertRaises(ModuleError):
            grant_reviewed(replace(self.operation, session_sha256=None), Choice.SESSION,
                           recurring_actions=self.inspection, reviewed_actions=self.inspection)

    def test_allow_all_only_covers_reviewed_actions_and_exact_identity(self):
        grant = self.grant(Choice.ALL_REVIEWED, self.inspection)
        self.assertTrue(grant.matches(replace(self.operation_for("inspect-object"), session_sha256=None)))
        self.assertFalse(grant.matches(self.operation_for("export")))
        for field in ("worker_sha256", "profile_sha256", "resource_sha256", "client_sha256"):
            with self.subTest(field=field):
                different = replace(self.identity, **{field: "1" * 64})
                self.assertFalse(grant.matches(replace(self.operation, identity=different)))
        with self.assertRaises(ModuleError):
            self.grant(Choice.ALL_REVIEWED, self.inspection | {"export"})
