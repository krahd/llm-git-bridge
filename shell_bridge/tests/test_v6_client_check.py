"""Portable offline acceptance checks for v6 agent request/result envelopes."""
import hashlib
import base64
import importlib.util
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "skills" / "mac-git-bridge" / "scripts" / "v6_client_check.py"
spec = importlib.util.spec_from_file_location("v6_client_check", PATH)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class V6ClientCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.req = self.root / "client-check-001.json"
        self.request = {"protocol": 1, "id": "client-check-001", "cwd": "/Users/example/repos/demo",
                        "command": "git status --short", "explanation": "Inspect git status.",
                        "timeout_seconds": 30, "write_scope": "read_only"}
        self.req.write_text(json.dumps(self.request))

    def result(self, **changes):
        data = {"protocol": 1, "kind": "result", "id": self.request["id"], "status": "completed",
                "request_sha256": hashlib.sha256(self.req.read_bytes()).hexdigest(), "exit_code": 0}
        data.update(changes)
        p = self.root / "result" / self.req.name
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps(data))
        return p

    def test_healthy_request_and_result(self):
        self.assertEqual(checker.check_request(self.req)["id"], "client-check-001")
        self.assertTrue(checker.check_result(self.result(), self.req)["request_hash_verified"])

    def test_exact_request_is_read_once(self):
        result = self.result()
        original_load = checker._load
        calls = []
        def load(path, *args):
            if Path(path) == self.req:
                calls.append(path)
                if len(calls) > 1:
                    self.fail("request was read twice")
            return original_load(path, *args)
        with patch.object(checker, "_load", side_effect=load):
            self.assertTrue(checker.check_result(result, self.req)["request_hash_verified"])
        self.assertEqual(len(calls), 1)

    def test_nonfinite_json_and_nonboolean_flags_refused(self):
        self.request["unexpected"] = float("nan")
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "nonfinite"):
            checker.check_request(self.req)
        self.request.pop("unexpected")
        self.req.write_text(json.dumps(self.request))
        for flag in (None, 0, "", [], True):
            with self.assertRaisesRegex(checker.CheckError, "incomplete"):
                checker.check_result(self.result(aborted_by_daemon_shutdown=flag), self.req)

    def test_nonzero_exit_is_not_success(self):
        with self.assertRaisesRegex(checker.CheckError, "command failed"):
            checker.check_result(self.result(exit_code=2), self.req)

    def test_indeterminate_is_not_success(self):
        with self.assertRaisesRegex(checker.CheckError, "did not complete"):
            checker.check_result(self.result(status="indeterminate"), self.req)

    def test_digest_mismatch_is_rejected(self):
        with self.assertRaisesRegex(checker.CheckError, "hash"):
            checker.check_result(self.result(request_sha256="0" * 64), self.req)

    def test_duplicate_keys_rejected(self):
        self.req.write_text('{"id":"client-check-001","id":"client-check-001"}')
        with self.assertRaisesRegex(checker.CheckError, "duplicate JSON"):
            checker.check_request(self.req)

    def test_bad_explanation_rejected(self):
        self.request["explanation"] = " "
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "explanation"):
            checker.check_request(self.req)

    def test_boolean_timeout_rejected(self):
        self.request["timeout_seconds"] = True
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "timeout"):
            checker.check_request(self.req)

    def test_mismatched_filename_rejected(self):
        self.request["id"] = "other-id"
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "filename"):
            checker.check_request(self.req)

    def test_incomplete_result_rejected(self):
        with self.assertRaisesRegex(checker.CheckError, "incomplete"):
            checker.check_result(self.result(output_limited=True), self.req)

    def test_unhashable_scope_and_status_are_rejected(self):
        self.request["write_scope"] = []
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "write_scope"):
            checker.check_request(self.req)
        self.request["write_scope"] = "read_only"
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "status"):
            checker.check_result(self.result(status=[]), self.req)

    def test_trusted_operation_needs_id_and_auto_scope(self):
        self.request.pop("command")
        self.request["trusted_operation"] = {"name": "known", "action": "inspect"}
        self.request["operation_id"] = "unique-op-001"
        self.request["write_scope"] = "auto"
        self.req.write_text(json.dumps(self.request))
        self.assertEqual(checker.check_request(self.req)["id"], "client-check-001")
        self.request["write_scope"] = "repository"
        self.req.write_text(json.dumps(self.request))
        with self.assertRaisesRegex(checker.CheckError, "auto scope"):
            checker.check_request(self.req)

    def test_model_status_exact_stream_receipt(self):
        self.request.pop("command")
        params = {"schema": 1, "action": "status"}
        self.request.update(write_scope="auto", operation_id="model-status",
                            trusted_operation={"name": "local-model", "action": "status", "parameters": params})
        self.req.write_text(json.dumps(self.request))
        policy = "a"*64
        identity = hashlib.sha256(checker._canonical({"policy_sha256": policy, "request": params})).hexdigest()
        payload = {"schema": 1, "action": "status", "request_sha256": identity,
                   "policy_sha256": policy, "cloud_disabled": True, "models": []}
        raw = checker._canonical({"schema": 1, "event": "complete", "result": payload}) + b"\n"
        sha = hashlib.sha256(raw).hexdigest()
        receipt = dict(write_scope={"local_model_policy_sha256": policy, "local_model_request_sha256": identity},
                       local_model_result=payload, local_model_receipt_verified=True,
                       local_model_reconciliation_required=False, stdout_capture_failed=False,
                       timed_out=False, streams_incomplete=False, output_limited=False,
                       aborted_by_daemon_shutdown=False, stdout_b64=base64.b64encode(raw).decode(),
                       stdout_sha256=sha, stdout_bytes=len(raw), local_model_stream_bytes=len(raw),
                       local_model_stream_sha256=sha)
        self.assertTrue(checker.check_result(self.result(**receipt), self.req)["model_receipt_verified"])
        for changes in ({"local_model_stream_sha256": "0"*64},
                        {"local_model_result": dict(payload, models=[{"model": "forged"}])},
                        {"local_model_reconciliation_required": True}):
            with self.assertRaises(checker.CheckError):
                checker.check_result(self.result(**dict(receipt, **changes)), self.req)

    def test_cancel_receipt_is_request_not_verified_server_stop(self):
        self.request.pop("command")
        target = {"schema": 1, "action": "cancel", "target_request_id": "model-request",
                  "target_request_sha256": "a"*64, "target_operation_id": "model-op"}
        self.request.update(write_scope="auto", operation_id="cancel-op", local_model_control=target)
        self.req.write_text(json.dumps(self.request))
        receipt = dict(local_model_control=target, cancellation_requested=True,
                       server_stopped_verified=False, disposition="requested")
        self.assertFalse(checker.check_result(self.result(**receipt), self.req)["server_stopped_verified"])
        with self.assertRaises(checker.CheckError):
            checker.check_result(self.result(**dict(receipt, server_stopped_verified=True)), self.req)

    def test_good_health_and_wrong_version(self):
        health = self.root / "health.json"
        sample = {"bridge_version": "6", "build_code_integrity": "matches_manifest",
                  "drive_root_folder_id": "root", "requests_folder_id": "requests", "results_folder_id": "results",
                  "state": {"started_without_finished": 0}}
        health.write_text(json.dumps(sample))
        self.assertTrue(checker.check_health(health)["pinned_folders_present"])
        sample["bridge_version"] = "5"
        health.write_text(json.dumps(sample))
        with self.assertRaisesRegex(checker.CheckError, "not a v6"):
            checker.check_health(health)


if __name__ == "__main__":
    unittest.main()
