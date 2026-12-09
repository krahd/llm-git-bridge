"""Advisory proposals are journalled data, never maintenance commands."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import operator_stage


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.root = self.home / "repo"
        self.root.mkdir()
        self.state = self.home / "state"
        self.state.mkdir(mode=0o700)
        self.cfg = {"allowed_root": str(self.root), "state_dir": str(self.state),
                    "bridge_instance_id": "test-instance", "drive_root_folder_id": "test-root"}
        self.identity = {"build_source_commit": "a"*40, "build_manifest_sha256": "b"*64}
        self.request = {"protocol": 1, "id": "update-test", "operation_id": "update-operation",
                        "cwd": str(self.root), "explanation": "Propose qualified release",
                        "maintenance_proposal": {"schema": 1, "action": "propose-update",
                                                 "current_commit": "a"*40, "target_commit": "c"*40}}
        ctx = patch.object(bridge, "update_proposal_context", return_value=(self.state, self.identity))
        ctx.start()
        self.addCleanup(ctx.stop)

    def validate(self, raw):
        return bridge.validate_request(raw, "update-test.json", self.root, 300)

    def test_proposal_cannot_be_command_or_broaden_authority(self):
        for delta in ({"command": "launchctl"}, {"trusted_operation": {}}, {"stdin_b64": ""},
                      {"write_scope": "system"}, {"operation_id": None}):
            with self.assertRaises(ValueError):
                self.validate(dict(self.request, **delta))
        v = self.validate(self.request)
        plan = bridge.resolve_write_plan(v, self.cfg)
        self.assertEqual(plan["effective"], "maintenance_proposal")
        self.assertFalse(plan["service_changes"])
        self.assertFalse(plan["allow_network"])
        self.assertIsNone(plan["confirmation_category"])

    def test_stale_source_and_target_digest_bind_identity(self):
        v = self.validate(self.request)
        first = bridge.canonical_operation_payload(v, self.cfg)
        self.request["maintenance_proposal"]["target_commit"] = "d"*40
        self.assertNotEqual(first, bridge.canonical_operation_payload(self.validate(self.request), self.cfg))
        self.request["maintenance_proposal"]["current_commit"] = "e"*40
        with self.assertRaises(ValueError):
            bridge.resolve_write_plan(self.validate(self.request), self.cfg)

    def test_latest_pointer_does_not_collide_with_request_id(self):
        raw = dict(self.request, id="latest")
        v = bridge.validate_request(raw, "latest.json", self.root, 300)
        plan = bridge.resolve_write_plan(v, self.cfg)
        receipt = bridge.publish_update_proposal(v, "1"*64, self.cfg, plan)
        record = self.state / "maintenance-proposals/proposal-latest.json"
        self.assertTrue(record.is_file())
        first = record.read_bytes()
        second = self.validate(self.request)
        bridge.publish_update_proposal(second, "2"*64, self.cfg, plan)
        self.assertEqual(record.read_bytes(), first)
        self.assertEqual(receipt["proposal_id"], "latest")

    def test_exact_journal_receipt_required_before_independent_preview(self):
        v = self.validate(self.request)
        plan = bridge.resolve_write_plan(v, self.cfg)
        raw = json.dumps(self.request).encode()
        sha = hashlib.sha256(raw).hexdigest()
        receipt = bridge.publish_update_proposal(v, sha, self.cfg, plan)
        self.assertFalse(receipt["service_changes"])
        folder = self.state / "requests" / v["id"]
        folder.mkdir(parents=True)
        bridge.atomic_write(folder / "request.json", raw)
        bridge.atomic_write(folder / "started.json", json.dumps({"request_sha256": sha}).encode())
        with patch.object(operator_stage, "canonical_sha", return_value="c"*40), \
             patch.object(operator_stage, "require_deployment_ci") as ci:
            with self.assertRaises(OSError):
                operator_stage.preview_update_proposal(self.home, None, self.cfg)
            bridge.atomic_write(folder / "finished.json", json.dumps(
                {"request_sha256": sha, "status": "completed"}).encode())
            bridge.atomic_write(folder / "result.json", json.dumps(
                bridge.result_envelope(v["id"], sha, "completed", receipt)).encode())
            preview = operator_stage.preview_update_proposal(self.home, None, self.cfg)
            self.assertEqual(preview["target_commit"], "c"*40)
            self.assertFalse(preview["service_changes"])
            ci.assert_called_once_with("c"*40)
            with self.assertRaisesRegex(operator_stage.v6.Hold, "target changed"):
                operator_stage.preview_update_proposal(self.home, None, self.cfg, "d"*40)
            ci.assert_called_once_with("c"*40)
            with patch.object(operator_stage, "canonical_sha", return_value="d"*40):
                with self.assertRaises(operator_stage.v6.Hold):
                    operator_stage.preview_update_proposal(self.home, None, self.cfg)
        with self.assertRaises(FileExistsError):
            bridge.publish_update_proposal(v, sha, self.cfg, plan)


if __name__ == "__main__":
    unittest.main()
