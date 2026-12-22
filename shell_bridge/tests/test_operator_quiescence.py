"""Controller state transitions with real durable files and a fake host."""
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import operator_quiescence as q
import v6_consolidate as v6


class QuiescenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cfg = dict(drive_root_folder_id="root_fixture", bridge_instance_id="instance_fixture",
                        remote="fixture:", base_path="bridge", allowed_root=str(self.home / "repos"),
                        state_dir=str(self.home / "journal"), requests_folder_id="requests_fixture")
        self.cfg["results_folder_id"] = "results_fixture"
        self.plan = dict(release_commit="a"*40, release_dir=str(self.home / "release"),
                         canonical_install_link=str(self.home / "canonical"))
        self.release = dict(manifest_sha256="b"*64, plist_raw=b"plist")
        self.host = MagicMock()
        self.host.uid = 501
        self.host.launchctl_list.return_value = {q.KEEPER: 123}
        self.ctl = q.Controller(self.home, self.plan, self.cfg, self.release, self.host)
        self.ctl.vault.parent.mkdir(parents=True)
        self.ctl.marker.parent.mkdir(parents=True)
        self.ctl.vault.parent.chmod(0o700)
        self.ctl.marker.parent.chmod(0o700)
        for name in ("validate_paths",):
            p = patch.object(self.ctl, name)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(q.stage, "_operator_owned_directory")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(self.ctl, "owner", side_effect=self.fake_owner)
        self.owner = p.start()
        self.addCleanup(p.stop)
        self.admission = "drained"
        self.census = {"daemon_processes": {123: "keeper"}}
        self.service = {"loaded": True, "pid": 123}
        self.ctl.strict_census = MagicMock(return_value=(self.census, self.service))
        self.ctl.clean_work = MagicMock(return_value={"journal": {}, "approvals": {}, "queued": []})
        self.ctl.stopped = MagicMock(return_value={"journal": {}, "approvals": {}, "queued": []})
        self.host.processes.return_value = {}
        self.host.launchctl.side_effect = self.launchctl

    def fake_owner(self, intent, present):
        return self.host.launchctl_list.return_value[q.KEEPER], self.admission if present else "open"

    def launchctl(self, action, *args):
        self.assertTrue(self.ctl.marker.is_file())
        if action == "bootout":
            self.assertTrue((self.ctl.active / "stop-intent.json").is_file())
            self.host.launchctl_list.return_value = {}
        elif action == "bootstrap":
            self.assertTrue((self.ctl.active / "resume-intent.json").is_file())
            self.host.launchctl_list.return_value = {q.KEEPER: 124}
        else:
            self.fail("unexpected launchctl action")

    def apply(self, action):
        return self.ctl.execute(action, self.ctl.inspect(action)["fingerprint"])

    def hold(self):
        self.assertEqual(self.apply("pause")["status"], "hold_created")
        intent, events, present = self.ctl.read_operation()
        self.assertTrue(present)
        self.assertEqual(events, {})
        self.assertEqual(q.marker_bytes(self.cfg, intent["nonce"]), self.ctl.marker.read_bytes())
        self.host.launchctl.assert_not_called()
        return intent

    def test_hold_drains_then_reviewed_stop_and_restore(self):
        intent = self.hold()
        self.admission = "draining"
        with self.assertRaises(v6.Hold):
            self.ctl.inspect("pause")
        self.host.launchctl.assert_not_called()
        self.admission = "drained"
        self.assertEqual(self.apply("pause")["status"], "stopped")
        self.assertTrue(self.ctl.marker.exists())
        self.assertEqual(self.apply("resume")["status"], "resumed")
        self.assertFalse(self.ctl.marker.exists())
        self.assertFalse(self.ctl.active.exists())
        archive = self.ctl.vault / ("completed-" + intent["nonce"])
        self.assertTrue((archive / "released.json").is_file())
        self.assertEqual([x.args[0] for x in self.host.launchctl.call_args_list],
                         ["bootout", "bootstrap"])

    def test_cancel_drain_without_stopping(self):
        self.hold()
        self.admission = "draining"
        self.assertEqual(self.apply("resume")["status"], "resumed")
        self.host.launchctl.assert_not_called()
        self.assertFalse(self.ctl.marker.exists())

    def test_menu_failure_restores_exact_owner_and_archives_once(self):
        import operator_retirement as menu
        from contextlib import nullcontext

        def fail_after_stop(recheck):
            self.assertEqual(self.host.launchctl_list(), {})
            self.assertTrue(self.ctl.marker.exists())
            raise ValueError("checkout changed")

        with patch.object(menu, "retirement_quiescence", return_value=nullcontext(None)):
            with self.assertRaisesRegex(ValueError, "checkout changed"):
                menu._with_idle_pause(self.ctl, fail_after_stop)
        self.assertEqual(self.host.launchctl_list(), {q.KEEPER: 124})
        self.assertFalse(self.ctl.marker.exists())
        self.assertFalse(self.ctl.active.exists())
        self.assertEqual(len(list(self.ctl.vault.glob("completed-*/released.json"))), 1)
        self.assertEqual([c.args[0] for c in self.host.launchctl.call_args_list],
                         ["bootout", "bootstrap"])

    def test_stop_intent_is_not_replayed(self):
        self.hold()
        self.host.launchctl.side_effect = OSError("ambiguous stop")
        with self.assertRaises(OSError):
            self.apply("pause")
        self.assertTrue(self.ctl.marker.exists())
        for action in ("pause", "resume"):
            with self.assertRaises(v6.Hold):
                self.ctl.inspect(action)
        self.host.launchctl.assert_called_once()

    def test_bootstrap_intent_is_not_replayed(self):
        self.hold()
        self.apply("pause")
        self.host.launchctl.side_effect = OSError("ambiguous bootstrap")
        with self.assertRaises(OSError):
            self.apply("resume")
        self.assertTrue(self.ctl.marker.exists())
        with self.assertRaises(v6.Hold):
            self.ctl.inspect("resume")
        self.assertEqual(self.host.launchctl.call_count, 2)

    def test_bootstrap_ack_lost_but_new_exact_owner_can_reconcile(self):
        self.hold()
        self.apply("pause")
        def lost_ack(action, *args):
            self.host.launchctl_list.return_value = {q.KEEPER: 124}
            raise OSError("lost bootstrap acknowledgement")
        self.host.launchctl.side_effect = lost_ack
        with self.assertRaises(OSError):
            self.apply("resume")
        self.assertEqual(self.apply("resume")["status"], "resumed")
        self.assertEqual(self.host.launchctl.call_count, 2)

    def test_review_drift_and_tampered_marker_hold(self):
        self.hold()
        review = self.ctl.inspect("pause")
        self.ctl.clean_work.return_value = {"queued": ["late.json"]}
        with self.assertRaises(v6.Hold):
            self.ctl.execute("pause", review["fingerprint"])
        self.host.launchctl.assert_not_called()
        self.ctl.marker.write_bytes(b"wrong")
        with self.assertRaises(v6.Hold):
            self.ctl.inspect("resume")
        self.assertTrue(self.ctl.marker.exists())

    def test_shared_migration_guard_refuses_active_hold_and_restoration(self):
        self.hold()
        with self.assertRaises(v6.Hold):
            v6.require_no_quiescence(self.home)
        self.apply("resume")
        v6.require_no_quiescence(self.home)

    def test_kernel_lock_evidence_rejects_busy_and_missing_lock(self):
        root = self.ctl.marker.parent
        self.ctl.lock_roots = MagicMock(return_value={root})
        for name in q.lock_names(self.cfg):
            q.create_private(root / name, b"fixture")
        with self.ctl.unowned_locks():
            pass
        path = root / sorted(q.lock_names(self.cfg))[0]
        with path.open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(v6.Hold):
                with self.ctl.unowned_locks():
                    self.fail("busy lock was accepted")
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            with self.ctl.unowned_locks():
                self.fail("missing lock was accepted")

    def test_private_marker_rejects_symlink_and_hardlink(self):
        path = self.ctl.marker
        other = path.with_name("other")
        q.create_private(other, b"fixture")
        path.symlink_to(other)
        with self.assertRaises(OSError):
            q.private_read(path)
        path.unlink()
        os.link(other, path)
        with self.assertRaises(v6.Hold):
            q.private_read(path)

    def test_unowned_marker_never_adopted(self):
        q.create_private(self.ctl.marker, b"unknown")
        with self.assertRaises(v6.Hold):
            self.ctl.inspect("pause")
        self.host.launchctl.assert_not_called()

    def test_interrupted_begin_can_close_without_new_marker(self):
        self.hold()
        self.ctl.marker.unlink()
        self.assertEqual(self.apply("resume")["status"], "resumed")
        self.host.launchctl.assert_not_called()

    def test_lost_removal_ack_recovers_without_second_unlink(self):
        self.hold()
        remove = self.ctl.remove_marker
        def lost(intent):
            remove(intent)
            raise OSError("lost removal acknowledgement")
        self.ctl.remove_marker = lost
        with self.assertRaises(OSError):
            self.apply("resume")
        self.assertFalse(self.ctl.marker.exists())
        self.assertEqual(self.apply("resume")["status"], "resumed")
        self.host.launchctl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
