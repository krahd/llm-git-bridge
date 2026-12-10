"""Adversarial offline broker lifecycle tests; no live inference is submitted."""
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import project_model_broker as b
import project_model_protocol as p
from local_model import ModelPolicy, request_identity


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.agent = self.home / "repo"
        self.agent.mkdir()
        self.root = self.home / "private"
        self.root.mkdir(mode=0o700)
        (self.root / ".review.lock").touch(mode=0o600)
        self.cfg = {"allowed_root": str(self.agent), "state_dir": str(self.home / "state"),
                    "bridge_instance_id": "fixture-instance", "drive_root_folder_id": "fixture-root",
                    "requests_folder_id": "fixture-requests", "results_folder_id": "fixture-results",
                    "remote": "fixture:", "base_path": "fixture"}
        self.model = ModelPolicy.parse({"schema": 2, "models": {"fixture:tag": "a"*64},
            "max_context": 4096, "max_output_tokens": 128, "max_prompt_bytes": 1024,
            "max_seconds": 60, "allow_explicit_thinking": True, "preapproved": True,
            "allow_chat_messages": True})
        self.policy = p.ProjectPolicy.parse({"schema": 1, "project_id": "fixture", "source_commit": "b"*40,
            "bundle_sha256": "c"*64, "driver_sha256": "d"*64, "runtime_sha256": "e"*64,
            "model": "fixture:tag", "digest": "a"*64, "context": 4096, "max_tokens": 128,
            "thinking": False, "temperature_milli": 700, "max_calls": 2,
            "max_total_prompt_bytes": 64, "max_reserved_tokens": 256,
            "max_receipt_bytes": 16384, "max_report_bytes": 2048, "max_step_seconds": 60,
            "plan": {"fixture": ["A", "C"]}})
        self.value = {"schema": 1, "action": "step", "project_id": "fixture",
                      "profile_sha256": "f"*64, "job_id": "job-1", "expected_receipts": 0}
        self.record = {"model_profile_sha256": "1"*64}
        self.context = (self.home, self.agent, self.root, self.model, self.record, self.policy)
        @contextmanager
        def lock(*args):
            yield self.context
        self.addCleanup(patch.stopall)
        patch.object(b, "context_lock", lock).start()
        patch.object(b, "load_context", return_value=self.context).start()
        self.runs = 0

    def driver(self, bridge_, cfg, context, value, receipts, timeout, on_spawn):
        self.runs += 1
        if receipts:
            return p.driver_next(self.policy, self.model, receipts, p.canonical({
                "schema": 1, "kind": "complete", "call_count": len(receipts), "report": {"ok": True}}))
        return p.driver_next(self.policy, self.model, receipts, p.canonical({
            "schema": 1, "kind": "next", "call": 1, "messages": [{"role": "user", "content": "test"}],
            "response_format": None}))

    def advance(self, **changes):
        value = {**self.value, **changes}
        plan = b.evaluation_plan(bridge, self.cfg, value)
        return b.advance(bridge, self.cfg, value, plan, 10, None, runner=self.driver)

    def receipt(self, request):
        q = request["trusted_operation"]["parameters"]
        result = {"schema": 1, "action": "generate", "request_schema": 2,
            "policy_sha256": self.model.identity, "request_sha256": request_identity(q, self.model),
            "model": q["model"], "digest": q["digest"], "context": q["context"],
            "max_tokens": q["max_tokens"], "thinking_setting": q["thinking"],
            "temperature_milli": q["temperature_milli"], "response_format": q["response_format"],
            "cloud_disabled": True, "done_reason": "stop", "content": "fixture", "thinking": "",
            "metrics": {"eval_count": 10}}
        return p.make_receipt(self.policy, self.model, 1, q, result)

    def test_pending_is_stable_and_one_exact_request_is_admissible(self):
        with patch.object(b, "verified_receipt", return_value=(None, "awaiting_exact_receipt")):
            first = self.advance()
            second = self.advance()
            self.assertEqual(self.runs, 1)
            self.assertEqual(first["pending_request_b64"], second["pending_request_b64"])
            raw = base64.b64decode(first["pending_request_b64"])
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            request = json.loads(raw)
            self.assertEqual(raw, b"\xef\xbb\xbf" + p.canonical(request))
            binding = request["project_model_binding"]
            with b.admit_inference(bridge, self.cfg, binding, raw):
                pass
            with self.assertRaises(ValueError):
                with b.admit_inference(bridge, self.cfg, binding, raw[3:]):
                    self.fail("removed BOM admitted")
            with self.assertRaises(ValueError):
                with b.admit_inference(bridge, self.cfg, binding, raw + b" "):
                    self.fail("changed bytes admitted")
            with self.assertRaises(ValueError):
                with b.admit_inference(bridge, self.cfg, {**binding, "call": 2}, raw):
                    self.fail("different call admitted")

    def test_terminal_receipt_advances_once_and_is_never_replayed(self):
        first = self.advance()
        request = json.loads(base64.b64decode(first["pending_request_b64"]))
        receipt = self.receipt(request)
        with patch.object(b, "verified_receipt", return_value=(receipt, "verified")):
            status = self.advance(action="status")
            self.assertEqual(status["disposition"], "verified")
            self.assertEqual(self.runs, 1)
            final = self.advance()
            self.assertEqual(final["disposition"], "complete")
            self.assertEqual(final["receipt_count"], 1)
            self.assertEqual(self.runs, 2)
            self.assertEqual(self.advance(action="status")["project_report"], final["project_report"])
            with self.assertRaises(ValueError):
                self.advance()
            self.assertEqual(self.advance(expected_receipts=1)["project_report"], final["project_report"])
            self.assertEqual(self.runs, 2)
        with self.assertRaises(ValueError):
            with b.admit_inference(bridge, self.cfg, request["project_model_binding"],
                                   base64.b64decode(first["pending_request_b64"])):
                self.fail("finished call admitted again")

    def test_indeterminate_call_preserves_intent_and_stops_driver(self):
        self.advance()
        with patch.object(b, "verified_receipt", return_value=(None, "blocked_indeterminate")):
            blocked = self.advance()
            self.assertEqual(blocked["disposition"], "blocked_indeterminate")
            self.assertNotIn("pending_request_b64", blocked)
            self.assertEqual(self.runs, 1)

    def test_admitted_but_unfinished_call_does_not_offer_resubmission(self):
        self.advance()
        with patch.object(b, "verified_receipt", return_value=(None, "awaiting_admitted_receipt")):
            blocked = self.advance()
            self.assertEqual(blocked["disposition"], "awaiting_admitted_receipt")
            self.assertNotIn("pending_request_b64", blocked)
            self.assertEqual(self.runs, 1)

    def test_typed_dispatch_and_binding_cannot_be_smuggled_into_shell(self):
        request = {"protocol": 1, "id": "request-1", "operation_id": "request-1",
                   "cwd": str(self.agent), "explanation": "fixture", "write_scope": "auto",
                   "project_model_evaluation": self.value}
        parsed = bridge.validate_request(request, "request-1.json", self.agent, 300)
        self.assertEqual(bridge.resolve_write_plan(parsed, self.cfg)["effective"], "project_model_evaluation")
        for changed in ({**request, "command": "echo forbidden"}, {**request, "stdin_b64": ""},
                        {**request, "project_model_binding": {"schema": 1, "project_id": "fixture",
                           "job_id": "job-1", "profile_sha256": "f"*64, "call": 1}}):
            with self.assertRaises(ValueError):
                bridge.validate_request(changed, "request-1.json", self.agent, 300)


if __name__ == "__main__":
    unittest.main()
