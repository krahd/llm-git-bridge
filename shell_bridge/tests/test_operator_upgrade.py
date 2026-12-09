"""Adversarial tests of the native exact-release upgrade admission hold."""
import json
import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import operator_quiescence as q
import operator_stage as stage
import v6_consolidate as v6


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cfg = dict(drive_root_folder_id="root_fixture", bridge_instance_id="instance_fixture",
                        remote="fixture:", base_path="bridge", allowed_root=str(self.home / "repos"),
                        state_dir=str(self.home / "journal"), requests_folder_id="requests_fixture",
                        results_folder_id="results_fixture", shell="/bin/zsh")
        self.host = MagicMock()
        self.host.uid = 501
        self.host.launchctl_list.return_value = {q.KEEPER: 123}
        old_plan = stage.plan_for(self.home, self.cfg, "a"*40)
        new_plan = stage.plan_for(self.home, self.cfg, "c"*40)
        self.old_release = dict(manifest_sha256="b"*64, plist_raw=b"old", config=self.cfg)
        self.new_release = dict(manifest_sha256="d"*64, plist_raw=b"new", config=self.cfg)
        self.old = q.Controller(self.home, old_plan, self.cfg, self.old_release, self.host)
        self.target = q.Controller(self.home, new_plan, self.cfg, self.new_release, self.host)
        self.old.vault.parent.mkdir(parents=True)
        self.old.marker.parent.mkdir(parents=True)
        self.old.vault.parent.chmod(0o700)
        self.old.marker.parent.chmod(0o700)
        self.old.validate_paths = MagicMock()
        self.target.validate_paths = MagicMock()
        self.old.owner = MagicMock(side_effect=lambda intent, present: (123, "drained" if present else "open"))
        self.target.owner = MagicMock(side_effect=lambda intent, present: (124, "drained" if present else "open"))
        self.old.clean_work = MagicMock()
        self.target.clean_work = MagicMock()
        self.report = {"services": {q.KEEPER: {"loaded": True, "pid": 123}},
                       "daemon_processes": {123: "keeper"},
                       "registrations": [{"file": str(self.old.registration),
                                          "plist_sha256": v6.sha256(b"old")}],
                       "fingerprint": "e"*64}
        self.old.strict_census = MagicMock(return_value=(self.report, self.report["services"][q.KEEPER]))
        self.target.strict_census = MagicMock(return_value=({}, {}))
        for p in (patch.object(stage, "_operator_owned_directory"),
                  patch.object(v6, "verify_release", return_value=self.new_release)):
            p.start()
            self.addCleanup(p.stop)
        self.review = {"keeper_pid": 123, "fingerprint": "f"*64}
        self.hold = q.UpgradeHold(self.old, self.target, self.review)

    def target_health(self, pid):
        return {"state": "drained", "nonce": self.hold.intent["nonce"],
                "hold_sha256": self.hold.intent["marker_sha256"]}

    def test_exact_hold_and_immutable_intent_survive_until_target_verified(self):
        self.hold.begin()
        self.assertTrue(self.old.marker.exists())
        self.assertEqual(q.private_read(self.hold.active / "intent.json"), self.hold.raw)
        with self.assertRaises(v6.Hold):
            v6.require_no_quiescence(self.home)
        self.old.health = self.target_health
        self.hold.drain()
        self.hold.bind_run(self.home / "run")
        with self.assertRaises(FileExistsError):
            self.hold.bind_run(self.home / "second-run")
        self.host.launchctl_list.return_value = {q.KEEPER: 124}
        self.target.health = self.target_health
        result = {"keeper_pid": 124, "release_commit": self.target.plan["release_commit"],
                  "manifest_sha256": self.new_release["manifest_sha256"]}
        self.assertTrue(self.hold.finish(result)["admission_reopened"])
        self.assertTrue(self.hold.active.exists())
        self.hold.archive()
        self.assertFalse(self.old.marker.exists())
        self.assertFalse(self.hold.active.exists())
        archive = self.hold.vault / ("completed-" + self.hold.intent["nonce"])
        self.assertTrue((archive / "release-intent.json").is_file())
        self.assertTrue((archive / "released.json").is_file())
        self.host.launchctl.assert_not_called()
        v6.require_no_quiescence(self.home)

    def test_tampered_marker_wrong_owner_and_second_activation_fail_closed(self):
        self.hold.begin()
        second = q.UpgradeHold(self.old, self.target, self.review)
        with self.assertRaises(v6.Hold):
            second.begin()
        with self.assertRaises(v6.Hold):
            self.hold.pre_stop(dict(self.report, daemon_processes={999: "other"}))
        self.old.marker.write_bytes(b"tampered")
        with self.assertRaises(v6.Hold):
            self.hold.pre_stop()
        self.assertTrue(self.hold.active.exists())
        self.host.launchctl.assert_not_called()

    def test_wrong_target_never_opens_admission(self):
        self.hold.begin()
        with self.assertRaises(v6.Hold):
            self.hold.finish({"keeper_pid": 124, "release_commit": "e"*40,
                              "manifest_sha256": self.new_release["manifest_sha256"]})
        self.assertTrue(self.old.marker.exists())
        self.assertFalse((self.hold.active / "release-intent.json").exists())

    def test_lost_release_ack_preserves_intent_and_prevents_new_upgrade(self):
        self.hold.begin()
        self.host.launchctl_list.return_value = {q.KEEPER: 124}
        self.target.health = self.target_health
        remove = self.target.remove_marker
        def lost(intent):
            remove(intent)
            raise OSError("ambiguous marker removal")
        self.target.remove_marker = lost
        with self.assertRaises(OSError):
            self.hold.finish({"keeper_pid": 124, "release_commit": self.target.plan["release_commit"],
                              "manifest_sha256": self.new_release["manifest_sha256"]})
        self.assertFalse(self.old.marker.exists())
        self.assertTrue((self.hold.active / "release-intent.json").exists())
        with self.assertRaises(v6.Hold):
            v6.require_no_quiescence(self.home)

    def test_reconciliation_before_service_mutation_is_cancellation_only(self):
        self.hold.begin()
        with patch.object(v6, "require_reconciled_runs"):
            report, ctl, run = q.upgrade_reconciliation_preview(self.hold)
        self.assertEqual(report["step"], "cancel_before_mutation")
        self.assertIs(ctl, self.old)
        self.assertIsNone(run)
        self.assertTrue(self.old.marker.exists())
        self.host.launchctl.assert_not_called()

    def test_reconciliation_refuses_uncertain_intermediate_service_mutation(self):
        self.hold.begin()
        with patch.object(q, "upgrade_run", return_value=(self.home / "run",
                          [{"event": "service_mutation_intent"}], "f"*64)):
            with self.assertRaises(v6.Hold):
                q.upgrade_reconciliation_preview(self.hold)
        self.assertTrue(self.old.marker.exists())
        self.host.launchctl.assert_not_called()

    def test_sealed_inverse_requires_positive_kernel_locks_and_original_hold(self):
        self.hold.begin()
        run = self.home / "run"
        self.old.unowned_locks = MagicMock()
        with patch.object(v6, "recovery_snapshot", return_value=({"fingerprint": "a"*64}, [])) as snapshot:
            step, evidence = q.sealed_source_recovery(self.hold, run, ["rollback_prepared"], True)
            self.assertEqual(step, "sealed_rollback")
            self.assertEqual(evidence["fingerprint"], "a"*64)
            self.old.unowned_locks.assert_called_once()
            snapshot.assert_called_once_with(run, self.home, self.host, held_upgrade=self.hold)
            for names, present in [(["rollback_prepared"], False),
                                   (["rollback_prepared", "point_of_no_automatic_return"], True),
                                   (["rollback_prepared", "rollback_begin"], True)]:
                with self.assertRaises(v6.Hold):
                    q.sealed_source_recovery(self.hold, run, names, present)
            snapshot.assert_called_once()
        self.host.launchctl.assert_not_called()
        self.assertFalse(self.hold._recovery_locks_held)
        self.assertTrue(self.old.marker.exists())

    def test_restore_intent_cannot_be_replayed(self):
        self.hold.begin()
        run = self.home / "run"
        run.mkdir()
        (run / "rollback-started.json").write_text("{}")
        q.create_private(self.hold.active / "restore-source-intent.json",
                         q.canonical(q.restore_source_intent(self.hold, run)))
        step, evidence = q.sealed_source_recovery(
            self.hold, run, ["rollback_prepared", "rollback_filesystem_restored"], True)
        self.assertEqual(step, "verify_restored_source")
        self.assertIsNone(evidence)
        self.host.launchctl.assert_not_called()


    def prepare_canary_fixture(self):
        self.hold.begin()
        self.old.marker.unlink()
        self.host.launchctl_list.return_value = {q.KEEPER: 124}
        sha = "9"*64
        self.target.release["manifest"] = {"conversation_workflows_sha256": sha}
        self.target.cfg["preapproved_conversation_inspection"] = True
        self.target.cfg["trusted_operations"] = {"conversation-workflows": {
            "executable": str(Path(self.target.plan["release_dir"]) / "conversation_workflows.py"),
            "executable_sha256": sha, "permitted_actions": ["bridge-health"],
            "permitted_roots": [self.target.cfg["allowed_root"]]}}
        request = q.canary_request(self.hold)
        raw = q.canonical(request)
        folder = self.target.state / "requests" / request["id"]
        request_sha = v6.sha256(raw)
        stdout = q.canonical({"bridge_version": "6", "build_source_commit": self.target.plan["release_commit"],
                              "build_code_integrity": "matches_manifest",
                              "owner_census": {"status": "observed", "single_expected_owner_observed": True}})
        result = q.canonical({"protocol": 1, "kind": "result", "id": request["id"],
            "request_sha256": request_sha, "status": "completed", "exit_code": 0,
            "timed_out": False, "aborted_by_daemon_shutdown": False,
            "streams_incomplete": False, "output_limited": False,
            "write_scope": {"effective": "trusted_operation", "trusted_operation_name": "conversation-workflows",
                            "trusted_operation_action": "bridge-health", "trusted_operation_release_bound": True,
                            "trusted_operation_sha256": sha},
            "stdout_b64": base64.b64encode(stdout).decode(), "stdout_bytes": len(stdout),
            "stdout_sha256": v6.sha256(stdout)})
        def submit(*args):
            folder.mkdir(parents=True)
            for filename, data in (("request.json", raw),
                ("started.json", q.canonical({"request_sha256": request_sha})),
                ("finished.json", q.canonical({"status": "completed", "request_sha256": request_sha})),
                ("result.json", result)):
                q.create_private(folder / filename, data)
        self.host.canary_submit.side_effect = submit
        self.host.canary_matches.side_effect = lambda remote, folder_id, name: (
            int(folder.exists()) if folder_id == self.target.cfg["results_folder_id"] else 0)
        self.host.canary_read.return_value = result
        return request, result

    def test_canary_requires_actual_exact_journal_and_remote_bytes_and_no_replay(self):
        request, result = self.prepare_canary_fixture()
        receipt = q.verify_upgrade_canary(self.hold, 124)
        self.assertTrue(receipt["mailbox_canary_verified"])
        self.assertEqual(receipt["canary_request_id"], request["id"])
        self.host.canary_submit.assert_called_once()
        self.assertEqual(q.verify_upgrade_canary(self.hold, 124), receipt)
        self.host.canary_submit.assert_called_once()
        self.host.canary_read.return_value = result + b" "
        with self.assertRaisesRegex(v6.Hold, "remote and local"):
            q.verify_upgrade_canary(self.hold, 124)
        self.host.canary_submit.assert_called_once()

    def test_canary_ambiguous_submit_preserves_intent_without_replay(self):
        self.prepare_canary_fixture()
        self.host.canary_submit.side_effect = OSError("transport lost")
        with self.assertRaises(OSError):
            q.verify_upgrade_canary(self.hold, 124)
        self.assertTrue((self.hold.active / "canary-request.json").exists())
        with patch.object(v6, "wait_until", side_effect=v6.Hold("no terminal receipt")):
            with self.assertRaises(v6.Hold):
                q.verify_upgrade_canary(self.hold, 124)
        self.host.canary_submit.assert_called_once()
        self.assertFalse((self.hold.active / "canary-verified.json").exists())

    def test_config_delta_is_type_exact_and_rejects_unknown_or_identity_changes(self):
        new = dict(self.cfg, max_active_requests=2)
        delta = stage.activation_config_delta(self.cfg, new)
        self.assertFalse(delta["max_active_requests"]["before"]["present"])
        self.assertEqual(delta["max_active_requests"]["after"]["value"], 2)
        with self.assertRaises(v6.Hold):
            stage.activation_config_delta(self.cfg, dict(new, allowed_root="/"))
        with self.assertRaises(v6.Hold):
            stage.activation_config_delta(self.cfg, dict(new, unknown_permission=True))
        typed = stage.activation_config_delta(dict(new, max_active_requests=True),
                                              dict(new, max_active_requests=1))
        self.assertIn("max_active_requests", typed)


if __name__ == "__main__":
    unittest.main()
