"""Module enrolment preflight: no sockets, native app, or production writes."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from shell_bridge.application_module_profiles import (
    ModuleError, admit, canonical, parse_operation, parse_record,
)

COMMIT = "a" * 40
SHA = "b" * 64
WORKER = "c" * 64
INSTANCE = "test-operator"
DRIVE = "drive-identity"


class ModuleProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir(mode=0o700)
        self.agent_root = Path(self.tmp.name) / "agent-root"
        self.agent_root.mkdir(mode=0o700)
        self.private = self.home / "profiles"
        self.private.mkdir(mode=0o700)
        self.record = {
            "schema": 1, "profile_id": "a-room-ahead", "enabled": True,
            "module": "browser", "module_schema": 1,
            "permitted_actions": ["run-visual-check"],
            "scope": {"origin": "http://127.0.0.1:4173",
                      "project_sha256": SHA, "runtime_sha256": SHA},
            "worker_sha256": WORKER, "source_commit": COMMIT,
            "bridge_instance_id": INSTANCE, "drive_root_folder_id": DRIVE,
            "approval": "operator-reviewed-project",
        }
        self.operation = {"schema": 1, "action": "dispatch",
                          "profile_id": "a-room-ahead",
                          "profile_sha256": "", "module": "browser",
                          "module_schema": 1, "module_action": "run-visual-check",
                          "parameters": {"steps": [{"kind": "open", "path": "/"},
                                                  {"kind": "capture"}]}}
        self.store()

    def store(self):
        raw = canonical(self.record)
        path = self.private / "a-room-ahead.json"
        if path.is_symlink():
            path.unlink()
        path.write_bytes(raw)
        path.chmod(0o600)
        self.operation["profile_sha256"] = hashlib.sha256(raw).hexdigest()
        return path

    def accepted(self):
        return admit(self.operation, directory=self.private, home=self.home,
                     allowed_root=self.agent_root, release_commit=COMMIT,
                     release_worker_sha256=WORKER,
                     bridge_instance_id=INSTANCE, drive_root_folder_id=DRIVE,
                     operation_id="module-op-alpha", effective_timeout=5)

    def test_accepted_bound_to_operator_not_mailbox_claim(self):
        prepared = self.accepted()
        self.assertEqual(prepared.record["scope"]["origin"], "http://127.0.0.1:4173")
        self.assertEqual(prepared.effect, "application-mutation")
        self.assertEqual(prepared.max_seconds, 120)
        self.assertEqual(prepared.record["module"], "browser")
        self.assertRegex(prepared.normalised_sha256, r"^[0-9a-f]{64}$")
        self.assertNotIn("origin", prepared.operation)
        self.assertEqual(prepared.operation["parameters"]["steps"][1], {"kind": "capture"})

    def test_unknown_extra_permission_and_invalid_action_rejected(self):
        invalid = [
            {**self.operation, "endpoint": "https://elsewhere.test"},
            {**self.operation, "module": "blender"},
            {**self.operation, "module_schema": True},
            {**self.operation, "action": "shell"},
            {**self.operation, "profile_id": "../secrets"},
            {**self.operation, "profile_sha256": "wrong"},
            {**self.operation, "parameters": {"steps": [{"kind": "open", "path": "//outside"},
                                                        {"kind": "capture"}]}},
            {**self.operation, "parameters": {"steps": [{"kind": "open", "path": "/"},
                                                        {"kind": "capture"}],
                                              "script": "execute()"}},
        ]
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ModuleError):
                parse_operation(bad)

    def test_profile_does_not_grant_different_action_schema_or_client(self):
        for change in [
            {"permitted_actions": ["inspect-scene"]},
            {"module": "blender", "module_schema": 2,
             "scope": {"project_id": "b" * 16, "scene": "Scene",
                       "listener_sha256": SHA}},
            {"enabled": False},
            {"approval": "agent-owned"},
            {"bridge_instance_id": "another-operator"},
            {"drive_root_folder_id": "another-mailbox"},
            {"source_commit": "d" * 40},
            {"worker_sha256": "d" * 64},
            {"scope": {"origin": "http://evil.example:4173",
                       "project_sha256": SHA, "runtime_sha256": SHA}},
        ]:
            self.record.update(change)
            self.store()
            with self.subTest(change=change), self.assertRaises(ModuleError):
                self.accepted()
            self.setUp_base_only()

    def setUp_base_only(self):
        self.record = {
            "schema": 1, "profile_id": "a-room-ahead", "enabled": True,
            "module": "browser", "module_schema": 1,
            "permitted_actions": ["run-visual-check"],
            "scope": {"origin": "http://127.0.0.1:4173",
                      "project_sha256": SHA, "runtime_sha256": SHA},
            "worker_sha256": WORKER, "source_commit": COMMIT,
            "bridge_instance_id": INSTANCE, "drive_root_folder_id": DRIVE,
            "approval": "operator-reviewed-project",
        }
        self.store()

    def test_stale_profile_replaced_bytes_and_cross_root(self):
        original_sha = self.operation["profile_sha256"]
        p = self.private / "a-room-ahead.json"
        p.write_bytes(b'{"schema":1}')
        with self.assertRaises(ModuleError):
            self.accepted()
        self.assertEqual(self.operation["profile_sha256"], original_sha)
        self.store()
        os.chmod(p, 0o644)
        with self.assertRaises(ModuleError):
            self.accepted()
        p.chmod(0o600)
        p.unlink()
        p.symlink_to(self.private / "somewhere.json")
        with self.assertRaises(ModuleError):
            self.accepted()
        p.unlink()
        self.store()
        self.private.chmod(0o755)
        with self.assertRaises(ModuleError):
            self.accepted()
        self.private.chmod(0o700)
        with self.assertRaises(ModuleError):
            admit(self.operation, directory=self.agent_root, home=self.home,
                  allowed_root=self.agent_root, release_commit=COMMIT,
                  release_worker_sha256=WORKER,
                  bridge_instance_id=INSTANCE, drive_root_folder_id=DRIVE,
                  operation_id="module-op-alpha", effective_timeout=5)

    def test_unknown_profile_field_and_duplicate_json(self):
        self.record["secret"] = "surprise"
        self.store()
        with self.assertRaises(ModuleError):
            self.accepted()
        self.setUp_base_only()
        p = self.private / "a-room-ahead.json"
        p.write_bytes(b'{"schema":1,"schema":1}')
        self.operation["profile_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaises(ModuleError):
            self.accepted()

    def test_blender_inspection_binding(self):
        self.record.update(profile_id="scene-inspect", module="blender",
                           module_schema=2, permitted_actions=["inspect-scene", "inspect-object"],
                           scope={"project_id": "a" * 16, "scene": "Scene",
                                  "listener_sha256": SHA})
        raw = canonical(self.record)
        (self.private / "scene-inspect.json").write_bytes(raw)
        (self.private / "scene-inspect.json").chmod(0o600)
        self.operation = {"schema": 1, "action": "dispatch", "profile_id": "scene-inspect",
                          "profile_sha256": hashlib.sha256(raw).hexdigest(),
                          "module": "blender", "module_schema": 2,
                          "module_action": "inspect-object", "parameters": {"name": "Cube"}}
        prepared = self.accepted()
        self.assertEqual(prepared.effect, "read")
        self.assertEqual(prepared.record["scope"]["scene"], "Scene")


if __name__ == "__main__":
    unittest.main()
