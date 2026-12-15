"""Exact synthetic module dispatch through the existing request and journal plan."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import application_module_dispatch as dispatch
from application_module_profiles import ModuleError
from application_modules import canonical

COMMIT = "a" * 40
WORKER = "b" * 64


class SyntheticModuleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir(mode=0o700)
        self.agent = root / "repo"
        self.agent.mkdir(mode=0o700)
        self.directory = self.home / ".config/local-executor-bridge/module-profiles"
        self.directory.mkdir(parents=True, mode=0o700)
        (self.home / ".config").chmod(0o700)
        (self.home / ".config/local-executor-bridge").chmod(0o700)
        self.cfg = {"allowed_root": str(self.agent), "state_dir": str(root / "state"),
                    "bridge_instance_id": "bridge-test", "drive_root_folder_id": "root-test"}
        self.record = {
            "schema": 1, "profile_id": "synthetic-test", "enabled": True,
            "module": "mail-fixture", "module_schema": 1,
            "permitted_actions": ["health", "search"], "scope": {"synthetic": True},
            "worker_sha256": WORKER, "source_commit": COMMIT,
            "bridge_instance_id": "bridge-test", "drive_root_folder_id": "root-test",
            "approval": "operator-reviewed-project",
        }
        self.path = self.directory / "synthetic-test.json"
        self.save()
        self.original = {
            "protocol": 1, "id": "module-request-1",
            "cwd": str(self.agent),
            "explanation": "Inspect only reviewed synthetic fixture mail",
            "timeout_seconds": 1, "operation_id": "module-logical-1",
            "write_scope": "auto",
            "application_module": {
                "schema": 1, "action": "dispatch", "profile_id": "synthetic-test",
                "profile_sha256": hashlib.sha256(self.path.read_bytes()).hexdigest(),
                "module": "mail-fixture", "module_schema": 1,
                "module_action": "health", "parameters": {},
            },
        }
        self.addCleanup(patch.stopall)
        patch.object(dispatch, "release_evidence", return_value={
            "commit": COMMIT, "worker_sha256": WORKER}).start()
        patch.object(Path, "home", return_value=self.home).start()

    def save(self):
        raw = canonical(self.record)
        self.path.write_bytes(raw)
        self.path.chmod(0o600)

    def validate(self, source=None):
        raw = source or self.original
        return bridge.validate_request(raw, raw["id"] + ".json", self.agent, 60)

    def test_exact_source_and_owner_grant_through_existing_plan(self):
        validated = self.validate()
        plan = bridge.resolve_write_plan(validated, self.cfg)
        self.assertEqual(plan["effective"], "application_module")
        self.assertFalse(plan["allow_network"])
        self.assertIsNone(plan["confirmation_category"])
        self.assertEqual(plan["application_module_plan"]["module_name"], "mail-fixture")
        self.assertEqual(plan["application_module_plan"]["module_effect"], "read")
        self.assertEqual(plan["application_module_plan"]["module_operation_id"], "module-logical-1")
        finished = dispatch.execute(bridge, self.cfg, validated["application_module"],
                                    plan["application_module_plan"], 1, validated["operation_id"])
        self.assertEqual(finished["exit_code"], 0)
        self.assertTrue(finished["application_module_result"]["ok"])
        self.assertEqual(finished["application_module_result"]["source"], "synthetic")
        self.assertTrue(finished["application_module_verified"])
        self.assertRegex(finished["application_module_result_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(bridge.canonical_operation_payload(validated, self.cfg),
                         bridge.canonical_operation_payload(validated, self.cfg))

    def test_no_mixed_authority_or_unkeyed_action(self):
        for extra in (
            {"command": "echo unsafe"}, {"stdin_b64": "YQ=="},
            {"endpoint": "http://127.0.0.1:11434"},
            {"write_scope": "repository"}, {"write_scope": "system"},
            {"operation_id": None}, {"trusted_operation": {"name": "audit-helper", "action": "test"}},
            {"maintenance_proposal": {"schema": 1, "action": "propose-update"}},
            {"project_model_evaluation": {"schema": 1}},
            {"local_model_control": {"schema": 1}},
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.validate({**self.original, **extra})

    def test_modified_or_revoked_record_and_foreign_client_refused_before_started(self):
        original = self.validate()
        self.record["enabled"] = False
        self.save()
        with self.assertRaises(ModuleError):
            bridge.resolve_write_plan(original, self.cfg)
        self.record["enabled"] = True
        self.record["bridge_instance_id"] = "another"
        self.save()
        changed = {**self.original, "application_module": {
            **self.original["application_module"], "profile_sha256":
            hashlib.sha256(self.path.read_bytes()).hexdigest()}}
        with self.assertRaises(ModuleError):
            bridge.resolve_write_plan(self.validate(changed), self.cfg)

    def test_changed_profile_or_operation_between_plan_and_effect_refused(self):
        validated = self.validate()
        plan = bridge.resolve_write_plan(validated, self.cfg)["application_module_plan"]
        changed = {**validated["application_module"], "module_action": "search",
                   "parameters": {"query": "workshop"}}
        with self.assertRaises(ModuleError):
            dispatch.execute(bridge, self.cfg, changed, plan, 1, validated["operation_id"])
        self.record["enabled"] = False
        self.save()
        with self.assertRaises(ModuleError):
            dispatch.execute(bridge, self.cfg, validated["application_module"],
                             plan, 1, validated["operation_id"])

    def test_catalogue_never_advertises_unauthorised_targets(self):
        discovered = dispatch.discover_profiles(bridge, self.cfg)
        self.assertEqual(discovered["profiles"][0]["module"], "mail-fixture")
        self.assertEqual(discovered["profiles"][0]["actions"], ["health", "search"])
        self.assertNotIn("origin", json.dumps(discovered))
        self.assertNotIn("worker_sha256", json.dumps(discovered))
        self.record["enabled"] = False
        self.save()
        self.assertIsNone(dispatch.discover_profiles(bridge, self.cfg))

    def test_browser_and_blender_remain_inert_without_real_runtime_review(self):
        for module, schema, action, parameters, scope in (
            ("browser", 1, "run-visual-check",
             {"steps": [{"kind": "open", "path": "/"}, {"kind": "capture"}]},
             {"origin": "http://127.0.0.1:4173", "project_sha256": "c" * 64,
              "runtime_sha256": "d" * 64}),
            ("blender", 2, "inspect-scene", {},
             {"project_id": "a" * 16, "scene": "Scene", "listener_sha256": "c" * 64}),
            ("blender", 3, "transform-and-render", {"object": "Cube", "location": [0, 0, 0]},
             {"scene": "Scene", "project_sha256": "c" * 64, "runtime_sha256": "d" * 64}),
        ):
            self.record.update(module=module, module_schema=schema,
                               permitted_actions=[action], scope=scope)
            self.save()
            source = {**self.original, "application_module": {
                **self.original["application_module"], "profile_sha256":
                hashlib.sha256(self.path.read_bytes()).hexdigest(),
                "module": module, "module_schema": schema, "module_action": action,
                "parameters": parameters}}
            with self.subTest(module=module, schema=schema), self.assertRaisesRegex(
                    ModuleError, "runtime and containment"):
                bridge.resolve_write_plan(self.validate(source), self.cfg)


if __name__ == "__main__":
    unittest.main()
