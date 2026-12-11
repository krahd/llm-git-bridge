"""The project replay protocol grants no filesystem, process or network authority."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_model as lm
import project_model_protocol as p


class ProjectProtocolTests(unittest.TestCase):
    def setUp(self):
        self.model = lm.ModelPolicy.parse({"schema": 2, "models": {"fixture:tag": "a"*64},
            "max_context": 4096, "max_output_tokens": 128, "max_prompt_bytes": 1024,
            "max_seconds": 60, "allow_explicit_thinking": True, "preapproved": True,
            "allow_chat_messages": True})
        self.raw = {"schema": 1, "project_id": "fixture", "source_commit": "b"*40,
            "bundle_sha256": "c"*64, "driver_sha256": "d"*64, "runtime_sha256": "e"*64,
            "model": "fixture:tag", "digest": "a"*64, "context": 4096, "max_tokens": 128,
            "thinking": False, "temperature_milli": 700, "max_calls": 2,
            "max_total_prompt_bytes": 64, "max_reserved_tokens": 256,
            "max_receipt_bytes": 16384, "max_report_bytes": 2048, "max_step_seconds": 60,
            "plan": {"fixture": ["A", "C"]}}
        self.policy = p.ProjectPolicy.parse(self.raw)
        self.next = {"schema": 1, "kind": "next", "call": 1,
            "messages": [{"role": "system", "content": "system"},
                         {"role": "user", "content": "test"}],
            "response_format": "json"}

    def receipt(self, event, previous=()):
        proposed = p.driver_next(self.policy, self.model, list(previous), p.canonical(event))
        request = proposed["request"]
        result = {"schema": 1, "action": "generate", "request_schema": 2,
            "policy_sha256": self.model.identity, "request_sha256": proposed["request_sha256"],
            "model": request["model"], "digest": request["digest"], "context": request["context"],
            "max_tokens": request["max_tokens"], "thinking_setting": request["thinking"],
            "response_format": request["response_format"], "temperature_milli": request["temperature_milli"],
            "cloud_disabled": True, "done_reason": "stop", "content": '{"answer":1}',
            "thinking": "private reasoning", "metrics": {"eval_count": 10}}
        return p.make_receipt(self.policy, self.model, event["call"], request, result)

    def test_exact_role_preservation_and_private_reasoning_not_exposed(self):
        receipt = self.receipt(self.next)
        value = json.loads(p.driver_envelope(self.policy, self.model, "job-1", [receipt]))
        self.assertEqual(value["receipts"][0]["request"]["messages"], self.next["messages"])
        self.assertEqual(value["receipts"][0]["request"]["temperature_milli"], 700)
        self.assertNotIn("thinking", value["receipts"][0])
        self.assertNotIn("private reasoning", json.dumps(value))
        self.assertEqual(value["receipts"][0]["result_sha256"], receipt["result_sha256"])
        result = p.driver_next(self.policy, self.model, [receipt], p.canonical({
            "schema": 1, "kind": "complete", "call_count": 1, "report": {"value": "data"}}))
        self.assertEqual(result["kind"], "complete")
        self.assertEqual(result["call_count"], 1)

    def test_no_options_paths_or_model_override_in_driver_output(self):
        for event in (dict(self.next, model="other:tag"), dict(self.next, command="anything"),
                      dict(self.next, call=True), dict(self.next, call=2),
                      dict(self.next, messages=[{"role": "tool", "content": "x"}]),
                      dict(self.next, response_format={"type": "object"})):
            with self.assertRaises(lm.ModelPolicyError):
                p.driver_next(self.policy, self.model, [], p.canonical(event))

    def test_cumulative_reservation_and_no_implicit_repeat(self):
        first = self.receipt(self.next)
        second = self.receipt(dict(self.next, call=2), [first])
        self.assertEqual(p.validate_ledger(self.policy, self.model, [first, second])["reserved_tokens"], 256)
        with self.assertRaises(lm.ModelPolicyError):
            p.driver_next(self.policy, self.model, [first, second], p.canonical(dict(self.next, call=3)))
        with self.assertRaises(lm.ModelPolicyError):
            p.driver_next(self.policy, self.model, [first], p.canonical(self.next))
        with self.assertRaises(lm.ModelPolicyError):
            p.driver_next(self.policy, self.model, [first], p.canonical(dict(self.next, call=2,
                messages=[{"role": "user", "content": "x"*64}])))

    def test_tampered_receipt_and_inconsistent_report_refused(self):
        first = self.receipt(self.next)
        for changed in (dict(first, result_sha256="0"*64),
                        dict(first, result=dict(first["result"], model="other:tag")),
                        dict(first, call=True), dict(first, request_sha256="0"*64)):
            with self.assertRaises(lm.ModelPolicyError):
                p.validate_ledger(self.policy, self.model, [changed])
        with self.assertRaises(lm.ModelPolicyError):
            p.driver_next(self.policy, self.model, [first], p.canonical({
                "schema": 1, "kind": "complete", "call_count": 0, "report": {}}))

    def test_legacy_profile_and_malformed_events_fail_closed(self):
        legacy = self.model.as_dict()
        legacy["schema"] = 1
        legacy.pop("allow_chat_messages")
        with self.assertRaises(lm.ModelPolicyError):
            p.driver_envelope(self.policy, lm.ModelPolicy.parse(legacy), "job", [])
        for raw in (b'{"schema":1,"schema":1}', b'{"a":NaN}', b'[]', b''):
            with self.assertRaises(lm.ModelPolicyError):
                p.decode(raw)

    def test_profile_is_immutable_and_exact(self):
        before = self.policy.identity
        self.raw["plan"]["fixture"].append("B")
        self.assertEqual(self.policy.identity, before)
        self.assertEqual(self.policy.as_dict()["plan"], {"fixture": ["A", "C"]})
        for delta in ({"runtime_sha256": "floating"}, {"max_calls": True},
                      {"max_step_seconds": 271}, {"executable": "/bin/sh"}):
            with self.assertRaises(lm.ModelPolicyError):
                p.ProjectPolicy.parse(dict(self.raw, **delta))


if __name__ == "__main__":
    unittest.main()
