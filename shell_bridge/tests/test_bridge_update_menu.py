"""Bridge update policy and exact-release admission regressions."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import operator_stage as stage


class BridgeUpdateMenuTests(unittest.TestCase):
    def test_timer_recovers_unread_preference_after_activation_guard(self):
        source = (Path(__file__).resolve().parents[1] / "approval_gui.swift").read_text()
        tick = source.split("withTimeInterval: 900, repeats: true)", 1)[1].split("DispatchQueue.main", 1)[0]
        self.assertIn("!self.updateBusy, self.updatePanel == nil", tick)
        self.assertIn("if self.cleanupMode == nil { self.refreshUpdatePolicy() }", tick)
        self.assertIn("else { self.checkAutomaticUpdates() }", tick)
        self.assertNotIn("setCleanupMode", tick)
        self.assertNotIn("bridge-worktree-auto", tick)

    def test_reviewed_and_automatic_preparation_use_qualified_target(self):
        self.cfg['operator_approval_app'] = str(self.home / 'installed/Local Executor Approval.app')
        plan = {'release_dir': str(self.home / self.commit), 'release_commit': self.commit}
        report = {'kind': 'maintenance_activation', 'commit': self.commit,
                  'fingerprint': 'c' * 64, 'drain_supported': True}
        target = SimpleNamespace(cfg=self.cfg)
        with patch.object(stage, 'require_bridge_menu'), \
             patch.object(stage, 'bridge_update_vault', return_value=self.vault), \
             patch.object(stage, 'canonical_sha', return_value=self.commit), \
             patch.object(stage, 'require_deployment_ci') as ci, \
             patch.object(stage, 'bridge_update_plan', return_value=plan), \
             patch.object(stage.v6, 'require_reconciled_runs'), \
             patch.object(stage.v6, 'verify_single_owner'), \
             patch.object(stage, 'stage'), patch.object(stage, 'qualify_reviewed') as qualify, \
             patch.object(stage, 'read_current_config', return_value=(self.cfg_path, self.cfg)), \
             patch.object(stage, 'activation_review', return_value=(report, None, target)):
            for automatic in (False, True):
                if automatic:
                    stage.bridge_update_policy(self.home, self.cfg, 'automatic')
                result = stage.prepare_bridge_update(self.home, self.cfg_path, self.cfg, None, None,
                                                     automatic=automatic)
                self.assertEqual(result, report)
                ci.assert_called_with(self.commit)
                qualify.assert_called_with(self.home, self.cfg, plan)
            self.assertEqual(qualify.call_count, 2)
            self.assertEqual(stage.prepare_bridge_update(self.home, self.cfg_path, self.cfg, None, None,
                                                         automatic=True)['kind'], 'bridge_update_attempted')

    def test_bootstrap_success_keeps_a_menu_and_review_follows_active_space(self):
        source = (Path(__file__).resolve().parents[1] / 'approval_gui.swift').read_text()
        present = source.split('private func presentUpdateReview(', 1)[1].split('private func cancelUpdateReview', 1)[0]
        self.assertIn('.moveToActiveSpace', present)
        self.assertIn('panel.hidesOnDeactivate = false', present)
        self.assertIn('panel.orderFrontRegardless()', present)
        self.assertIn('if success && self.bootstrapUpdate { self.startMenu() }', source)
        startup = source.split('private func startMenu()', 1)[1].split('func menuWillOpen', 1)[0]
        self.assertLess(startup.index('bootstrapUpdate = false'), startup.index('NSStatusBar.system.statusItem'))
        self.assertIn('guard statusItem == nil', startup)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "work"
        self.root.mkdir()
        self.vault = self.home / "update-attempts"
        self.vault.mkdir(mode=0o700)
        self.cfg = dict.fromkeys(stage.IDENTITY, "fixture")
        self.cfg["allowed_root"] = str(self.root)
        self.cfg_path = self.home / ("a" * 40) / "config.json"
        self.commit = "b" * 40

    def test_review_is_default_and_mode_remains_bound_to_local_identity(self):
        with patch.object(stage, "bridge_update_vault", return_value=self.vault):
            self.assertEqual(stage.bridge_update_policy(self.home, self.cfg), "review")
            stage.bridge_update_policy(self.home, self.cfg, "automatic")
            self.assertEqual(stage.bridge_update_policy(self.home, self.cfg), "automatic")
            with self.assertRaisesRegex(stage.v6.Hold, "mismatched"):
                stage.bridge_update_policy(self.home, dict(self.cfg, drive_root_folder_id="other"))
            stage.bridge_update_policy(self.home, self.cfg, "review")
            self.assertEqual(stage.bridge_update_policy(self.home, self.cfg), "review")

    def test_symlinked_standing_policy_fails_closed(self):
        external = self.home / "redirected"
        external.write_text(json.dumps({"mode": "automatic"}))
        (self.vault / "policy.json").symlink_to(external)
        with patch.object(stage, "bridge_update_vault", return_value=self.vault):
            with self.assertRaises(OSError):
                stage.bridge_update_policy(self.home, self.cfg)

    def test_auto_without_local_authorization_never_checks_network(self):
        with patch.object(stage, "require_bridge_menu"), \
             patch.object(stage, "bridge_update_vault", return_value=self.vault), \
             patch.object(stage, "canonical_sha") as canonical:
            result = stage.prepare_bridge_update(self.home, self.cfg_path, self.cfg, None,
                                                 None, automatic=True)
        self.assertEqual(result["kind"], "bridge_update_disabled")
        canonical.assert_not_called()

    def test_failed_automatic_qualification_is_never_retried(self):
        released = self.home / ".local/share/local-executor-bridge-releases" / self.commit
        with patch.object(stage, "require_bridge_menu"), \
             patch.object(stage, "bridge_update_vault", return_value=self.vault), \
             patch.object(stage, "canonical_sha", return_value=self.commit), \
             patch.object(stage, "require_deployment_ci"), \
             patch.object(stage, "bridge_update_plan", return_value={"release_dir": str(released)}), \
             patch.object(stage.v6, "require_reconciled_runs"), \
             patch.object(stage.v6, "verify_single_owner"), \
             patch.object(stage, "stage"), \
             patch.object(stage, "qualify_reviewed", side_effect=stage.v6.Hold("injected lane failure")) as qualify:
            stage.bridge_update_policy(self.home, self.cfg, "automatic")
            with self.assertRaisesRegex(stage.v6.Hold, "injected lane failure"):
                stage.prepare_bridge_update(self.home, self.cfg_path, self.cfg, None, None, automatic=True)
            self.assertEqual(
                stage.prepare_bridge_update(self.home, self.cfg_path, self.cfg, None, None,
                                            automatic=True)["kind"],
                "bridge_update_attempted")
            qualify.assert_called_once()

    def test_auto_allows_release_paths_to_change_but_not_permissions(self):
        helper = {"executable": "/old/helper", "executable_sha256": "a" * 64,
                  "permitted_actions": ["status"], "permitted_roots": [str(self.root)]}
        old = dict(self.cfg, trusted_operations={"helper": helper}, operator_approval_app="/old/bridge.app")
        rebound = dict(helper, executable="/new/helper", executable_sha256="b" * 64)
        new = dict(old, trusted_operations={"helper": rebound}, operator_approval_app="/new/bridge.app")
        self.assertTrue(stage.automatic_config_unchanged(old, new))
        rebound["executable"] = "/other/helper"
        self.assertFalse(stage.automatic_config_unchanged(old, new))
        rebound["executable"] = "/new/helper"
        rebound["permitted_actions"] = ["status", "write"]
        self.assertFalse(stage.automatic_config_unchanged(old, new))

    def test_installed_menu_cannot_fall_back_to_legacy_command_approvals(self):
        cfg = dict(self.cfg, bridge_menu_schema=1, operator_confirmation_mode="dialog")
        with patch.object(bridge, "_launch_operator_approval_helper") as launch:
            result = bridge.request_operator_confirmation(
                request_id="request-123", cwd=self.root, command="command",
                category="trusted_operation", cfg=cfg, explanation="A test request.")
        self.assertFalse(result["approved"])
        self.assertEqual(result["mode"], "reject")
        launch.assert_not_called()
