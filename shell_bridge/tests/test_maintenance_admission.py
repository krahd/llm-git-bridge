"""Persistent local admission holds: no service mutation or operator consent."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge as b


class MaintenanceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.root.chmod(0o700)
        self.cfg = {"drive_root_folder_id": "fixture_root",
                    "bridge_instance_id": "fixture_instance"}
        self.marker = self.root / ("maintenance-" + b._lock_digest("drive-mailbox:fixture_root") + ".json")
        p = patch.object(b, "_durable_lock_root", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)
        self.value = {"schema": 1, "kind": "operator_maintenance_hold",
                      **self.cfg, "nonce": "a" * 64}

    def write(self, raw):
        self.marker.write_bytes(raw)
        self.marker.chmod(0o600)

    def test_valid_hold_acknowledges_only_when_workers_finished(self):
        self.assertEqual(b._maintenance_admission(self.cfg, busy=False), {"state": "open"})
        raw = json.dumps(self.value).encode()
        self.write(raw)
        expected = {"nonce": "a"*64, "hold_sha256": hashlib.sha256(raw).hexdigest()}
        self.assertEqual(b._maintenance_admission(self.cfg, busy=True), {"state":"draining", **expected})
        self.assertEqual(b._maintenance_admission(self.cfg, busy=False), {"state":"drained", **expected})
        self.marker.unlink()
        self.assertEqual(b._maintenance_admission(self.cfg, busy=False), {"state":"open"})

    def test_invalid_hold_blocks_but_never_acknowledges_drained(self):
        for value in (b"{}", b'{"schema":1,"schema":1}', b"x"*4096,
                      json.dumps({**self.value, "bridge_instance_id":"wrong"}).encode(),
                      json.dumps({**self.value, "nonce":"bad"}).encode()):
            self.write(value)
            self.assertEqual(b._maintenance_admission(self.cfg, busy=False), {"state":"invalid_hold"})
        self.write(json.dumps(self.value).encode())
        self.marker.chmod(0o644)
        self.assertEqual(b._maintenance_admission(self.cfg, busy=False), {"state":"invalid_hold"})
        self.marker.unlink()
        self.marker.symlink_to(self.root / "missing")
        self.assertEqual(b._maintenance_admission(self.cfg, busy=False), {"state":"invalid_hold"})

    def test_once_cannot_admit_requests_under_hold(self):
        self.write(json.dumps(self.value).encode())
        lock = MagicMock()
        with patch.object(b, "load_config", return_value=self.cfg), \
             patch.object(b, "acquire_instance_lock", return_value=lock), \
             patch.object(b, "ensure_remote_dirs") as dirs, \
             patch.object(b, "process_one") as process:
            with self.assertRaises(SystemExit) as exc:
                b.once(Path("unused"))
            self.assertEqual(exc.exception.code, 75)
            dirs.assert_not_called()
            process.assert_not_called()
            lock.close.assert_called_once()

    def test_once_rechecks_hold_between_requests(self):
        lock = MagicMock()
        def finish_first(name, cfg):
            self.write(json.dumps(self.value).encode())
        with patch.object(b, "load_config", return_value=self.cfg), \
             patch.object(b, "acquire_instance_lock", return_value=lock), \
             patch.object(b, "ensure_remote_dirs"), \
             patch.object(b, "list_requests_cfg", return_value=["first.json","second.json"]), \
             patch.object(b, "process_one", side_effect=finish_first) as process:
            with self.assertRaises(SystemExit) as exc:
                b.once(Path("unused"))
            self.assertEqual(exc.exception.code, 75)
            process.assert_called_once_with("first.json", self.cfg)
            lock.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
