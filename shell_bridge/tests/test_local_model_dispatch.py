"""Typed local-model dispatcher regression tests; no production authority."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import local_model


class ModelDispatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.policy = local_model.ModelPolicy.parse({
            "schema": 1, "models": {"model:tag": "a"*64}, "max_context": 4096,
            "max_output_tokens": 256, "max_prompt_bytes": 1024, "max_seconds": 60,
            "allow_explicit_thinking": True, "preapproved": True})
        self.cfg = {"allowed_root": str(self.root), "state_dir": str(self.root / "state")}
        self.request = {"protocol": 1, "id": "model-test", "operation_id": "model-operation",
                        "cwd": str(self.root), "explanation": "Run enrolled inference",
                        "timeout_seconds": 30, "trusted_operation": {
                        "name": "local-model", "action": "generate", "parameters": {
                            "schema": 1, "action": "generate", "model": "model:tag",
                            "digest": "a"*64, "prompt": "first", "context": 2048,
                            "max_tokens": 64, "thinking": None}}}
        self.operation = SimpleNamespace(name="local-model", executable_sha256="b"*64,
                                         permitted_roots=(self.root,),
                                         permitted_actions=("status", "generate"))

    def validate(self, raw):
        return bridge.validate_request(raw, "model-test.json", self.root, 300)

    def test_typed_request_cannot_smuggle_command_or_stdin(self):
        for extra in ({"command": "echo bad"}, {"stdin_b64": ""}, {"write_scope": "system"},
                      {"operation_id": None}):
            with self.assertRaises(ValueError):
                self.validate(dict(self.request, **extra))
        self.assertEqual(self.validate(self.request)["stdin"], b"")

    def test_journal_identity_binds_prompt_and_policy(self):
        with patch.object(bridge, "registered_operation_from_config", return_value=self.operation), \
             patch.object(bridge, "local_model_policy_for_release", return_value=(self.policy, "c"*64, {"executable": "/Applications/Ollama.app/ollama", "sha256": "d"*64})):
            request = self.validate(self.request)
            plan = bridge.resolve_write_plan(request, self.cfg)
            self.assertFalse(plan["allow_network"])
            self.assertEqual(plan["network_scope"], "ollama_loopback_only")
            self.assertIsNone(plan["confirmation_category"])
            first = bridge.canonical_operation_payload(request, self.cfg)
            self.request["trusted_operation"]["parameters"]["prompt"] = "different"
            second = bridge.canonical_operation_payload(self.validate(self.request), self.cfg)
            self.assertNotEqual(first, second)
            with self.assertRaises(ValueError):
                bridge.resolve_write_plan(self.validate(dict(self.request, timeout_seconds=61)), self.cfg)

    def test_missing_owner_registration_refuses(self):
        with self.assertRaises(ValueError):
            bridge.resolve_write_plan(self.validate(self.request), self.cfg)

    def test_cancel_control_cannot_supply_process_or_executable(self):
        control = {"schema": 1, "action": "cancel", "target_request_id": "other",
                   "target_request_sha256": "a"*64, "target_operation_id": "other-op"}
        request = dict(self.request)
        del request["trusted_operation"]
        request["local_model_control"] = control
        with patch.object(bridge, "local_model_control_context", return_value="b"*64):
            self.assertEqual(bridge.resolve_write_plan(self.validate(request), self.cfg)["effective"],
                             "local_model_control")
        for extra in ({"command": "kill 123"}, {"stdin_b64": ""}, {"operation_id": None},
                      {"trusted_operation": self.request["trusted_operation"]},
                      {"local_model_control": dict(control, pid=123)}):
            with self.assertRaises(ValueError):
                self.validate(dict(request, **extra))

    def test_model_parameters_cannot_extend_other_trusted_operations(self):
        invalid = dict(self.request, trusted_operation={"name": "conversation-workflows",
                       "action": "bridge-health", "parameters": {}})
        with self.assertRaises(ValueError):
            self.validate(invalid)


if __name__ == "__main__":
    unittest.main()
