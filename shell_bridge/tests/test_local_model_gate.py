"""Model gate durability and exact process-evidence parser tests."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge


class LocalModelGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.state = self.home / ".local/state/chatgpt-shell-bridge"
        self.state.mkdir(parents=True, mode=0o700)
        self.root = self.home / "repos"
        self.root.mkdir()
        self.cfg = {"state_dir": str(self.state), "allowed_root": str(self.root),
                    "drive_root_folder_id": "root", "bridge_instance_id": "instance"}
        self.request = {"id": "model-001", "operation_id": "op-001"}
        self.plan = {"local_model_profile_sha256": "a"*64, "local_model_request_sha256": "b"*64,
                     "local_model_policy_sha256": "c"*64}
        self.service = {"pid": 100, "started": "fixture",
                        "pin": {"executable": "/Applications/Ollama.app/ollama", "sha256": "c"*64}}
        p = patch.object(bridge.Path, "home", return_value=self.home)
        p.start()
        self.addCleanup(p.stop)

    def test_exact_loopback_listener_parser(self):
        self.assertEqual(bridge._model_listener_pid("p123\nf1\nn127.0.0.1:11434\n"), 123)
        self.assertEqual(bridge._model_listener_pid("p123\nn127.0.0.1:11434\nn[::1]:11434\n"), 123)
        for raw in ("", "p123\nn*:11434\n", "p123\nn127.0.0.1:11435\n",
                    "p123\nn127.0.0.1:11434\np124\nn127.0.0.1:11434\n",
                    "p123\nn[::1]:11434\n", "n127.0.0.1:11434\n"):
            with self.assertRaises(ValueError):
                bridge._model_listener_pid(raw)

    def test_active_attempt_survives_gate_release_and_blocks_next_generation(self):
        directory, gate = bridge.local_model_operation_gate(self.cfg)
        try:
            with self.assertRaises(BlockingIOError):
                bridge.local_model_operation_gate(self.cfg)
            raw = bridge.local_model_begin(directory, self.cfg, self.request, "d"*64,
                                           self.plan, self.service)
        finally:
            gate.close()
        directory, gate = bridge.local_model_operation_gate(self.cfg)
        try:
            self.assertEqual(bridge.local_model_active(directory, self.cfg)[1], raw)
            with self.assertRaises(ValueError):
                bridge.local_model_begin(directory, self.cfg, dict(self.request, id="other"),
                                         "e"*64, self.plan, self.service)
        finally:
            gate.close()

    def test_verified_completion_preserves_attempt_and_releases_pointer(self):
        directory, gate = bridge.local_model_operation_gate(self.cfg)
        try:
            raw = bridge.local_model_begin(directory, self.cfg, self.request, "d"*64,
                                           self.plan, self.service)
            result = self.state / "fixture-result.json"
            bridge.atomic_write(result.with_name("finished.json"), json.dumps({"status": "completed", "request_sha256": "d"*64}).encode())
            bridge.atomic_write(result, json.dumps({"status": "completed", "exit_code": 0,
                "request_sha256": "d"*64, "local_model_receipt_verified": False,
                "local_model_reconciliation_required": True}).encode())
            with self.assertRaises(ValueError):
                bridge.local_model_complete(directory, self.cfg, raw, result)
            self.assertTrue((directory/"active.json").exists())
            bridge.atomic_write(result, json.dumps({"status": "completed", "exit_code": 0,
                "id": self.request["id"], "request_sha256": "d"*64, "local_model_receipt_verified": True,
                "local_model_result": {"request_sha256": "b"*64},
                "local_model_reconciliation_required": False}).encode())
            bridge.local_model_complete(directory, self.cfg, raw, result)
            self.assertIsNone(bridge.local_model_active(directory, self.cfg)[0])
            self.assertEqual((directory/"intent-model-001.json").read_bytes(), raw)
            self.assertTrue((directory/"completed-model-001.json").exists())
        finally:
            gate.close()

    def test_durable_stream_capture_matches_exact_partial_bytes(self):
        path = self.state / "model-stream.ndjson"
        capture = bridge.LocalModelStreamCapture(path, 32)
        try:
            capture.append(b'{"first":1}\n')
            capture.append(b'{"torn":')
            self.assertEqual(path.read_bytes(), b'{"first":1}\n{"torn":')
            with self.assertRaises(ValueError):
                capture.append(b"x"*33)
        finally:
            capture.close()
        with self.assertRaises(FileExistsError):
            bridge.LocalModelStreamCapture(path, 32)
        self.assertEqual(path.read_bytes(), b'{"first":1}\n{"torn":')

    def test_exact_live_cancel_is_not_a_service_stop_and_cannot_adopt_another_attempt(self):
        directory, gate = bridge.local_model_operation_gate(self.cfg)
        event = None
        try:
            raw = bridge.local_model_begin(directory, self.cfg, self.request, "d"*64,
                                           self.plan, self.service)
            event = bridge.local_model_register_live(directory, self.cfg, raw)
            control = {"schema": 1, "action": "cancel", "target_request_id": self.request["id"],
                       "target_request_sha256": "d"*64, "target_operation_id": self.request["operation_id"]}
            cancel = {"id": "cancel-001", "local_model_control": control}
            plan = {"local_model_control": control, "current_manifest_sha256": "e"*64}
            with patch.object(bridge, "local_model_control_context", return_value="e"*64):
                bad = dict(control, target_request_sha256="f"*64)
                wrong = bridge.local_model_cancel(dict(cancel, local_model_control=bad), "a"*64,
                    self.cfg, dict(plan, local_model_control=bad))
                self.assertFalse(wrong["cancellation_requested"])
                self.assertFalse(event.is_set())
                result = bridge.local_model_cancel(cancel, "a"*64, self.cfg, plan)
                self.assertTrue(result["cancellation_requested"])
                self.assertFalse(result["server_stopped_verified"])
                self.assertTrue(event.is_set())
                self.assertTrue((directory/"cancel-model-001.json").exists())
                self.assertEqual(bridge.local_model_active(directory, self.cfg)[1], raw)
                bridge.local_model_unregister_live(event)
                self.assertFalse(bridge.local_model_cancel(cancel, "a"*64, self.cfg, plan)["cancellation_requested"])
        finally:
            if event is not None:
                bridge.local_model_unregister_live(event)
            gate.close()

    def test_supervised_cancel_reaps_only_its_own_child(self):
        cancelled = threading.Event()
        spawned = []
        def on_spawn(pid, started):
            spawned.append(pid)
            cancelled.set()
        receipt = bridge.run_shell(self.root, "unused", b"", 15, shell="/bin/sh",
            argv_override=[sys.executable, "-c", "import time; time.sleep(30)"],
            cancel_event=cancelled, on_spawn=on_spawn)
        self.assertEqual(len(spawned), 1)
        self.assertTrue(receipt["local_model_worker_cancelled"])
        self.assertFalse(receipt["timed_out"])
        self.assertFalse(receipt["streams_incomplete"])
        self.assertNotEqual(receipt["exit_code"], 0)

    def test_profile_lock_revocation_serializes_with_admission(self):
        directory, gate = bridge.local_model_operation_gate(self.cfg)
        try:
            path = directory / "profile.lock"
            native = bridge._open_model_lock(path, create=True)
            try:
                with self.assertRaises(BlockingIOError):
                    bridge._open_model_lock(path, shared=True)
            finally:
                native.close()
            admission = bridge._open_model_lock(path, shared=True)
            try:
                with self.assertRaises(BlockingIOError):
                    bridge._open_model_lock(path)
            finally:
                admission.close()
        finally:
            gate.close()


if __name__ == "__main__":
    unittest.main()
