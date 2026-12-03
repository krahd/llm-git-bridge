"""Isolated checks for independent operator-only bridge staging."""
import importlib.util
import hashlib
import plistlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("operator_stage_tested", ROOT / "operator_stage.py")
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)


class OperatorStageTests(unittest.TestCase):
    def test_staging_plan_has_one_production_owner_and_pinned_identity(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            cfg = {
                "drive_root_folder_id": "root_id_01",
                "requests_folder_id": "request_id_01",
                "results_folder_id": "result_id_01",
                "state_dir": str(home / ".local/state/chatgpt-shell-bridge"),
            }
            p = stage.plan_for(home, cfg, "b" * 40)
            self.assertEqual(p["keeper_label"], "net.laurenzo.local-executor-bridge")
            self.assertEqual(p["root_id"], cfg["drive_root_folder_id"])
            self.assertEqual(p["release_commit"], "b" * 40)
            self.assertEqual(p["state_dir"], cfg["state_dir"])

    def test_missing_config_and_symlink_fail_before_staging(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            with self.assertRaises((FileNotFoundError, stage.v6.Hold)):
                stage.read_current_config(home)
            path = home / ".config/local-executor-bridge/config.json"
            path.parent.mkdir(parents=True)
            target = home / "actual-config.json"
            target.write_text("{}")
            path.symlink_to(target)
            with self.assertRaises((OSError, stage.v6.Hold)):
                stage.read_current_config(home)

    def test_staging_refuses_existing_artifacts_before_clone_or_service_changes(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            cfg = {
                "state_dir": str(home / ".local/state/chatgpt-shell-bridge"),
                "drive_root_folder_id": "root",
                "requests_folder_id": "reqs",
                "results_folder_id": "results",
            }
            source = home / "source"
            source.mkdir()
            plan = stage.plan_for(home, cfg, "c" * 40)
            Path(plan["release_dir"]).mkdir(parents=True)
            with patch.object(stage, "run", side_effect=AssertionError("must not execute")):
                with self.assertRaisesRegex(stage.v6.Hold, "already staged"):
                    stage.stage(home, home / "config.json", cfg, "c" * 40)

    def test_canonical_preview_parses_exact_public_main_ref(self):
        with patch.object(stage, "run", return_value="b" * 40 + "\trefs/heads/main") as call:
            self.assertEqual(stage.canonical_sha(), "b" * 40)
        self.assertIn(stage.CANONICAL_URL, call.call_args.args[0])
        for bad in ("", "b" * 40 + "\trefs/heads/other",
                    "a" * 40 + "\trefs/heads/main\n" + "b" * 40 + "\trefs/heads/main"):
            with patch.object(stage, "run", return_value=bad):
                with self.assertRaises(stage.v6.Hold):
                    stage.canonical_sha()

    def test_private_snapshot_refuses_changed_remote_before_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d).resolve()
            with patch.object(stage, "run", side_effect=["", "b" * 40]) as call:
                with self.assertRaisesRegex(stage.v6.Hold, "main moved"):
                    stage.snapshot(parent, "a" * 40)
            self.assertEqual(call.call_count, 2)
            self.assertIn(stage.CANONICAL_URL, call.call_args_list[0].args[0])
            self.assertNotIn("checkout", call.call_args_list[-1].args[0])

    def test_loaded_versioned_config_not_stale_alias(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            commit = "a" * 40
            config = home / ".config/local-executor-bridge-releases" / commit / "config.json"
            state = home / ".local/state/chatgpt-shell-bridge"
            root = home / "repos"
            code = home / ".local/share/local-executor-bridge-releases" / commit / "bridge.py"
            plist = home / "Library/LaunchAgents" / (stage.KEEPER + ".plist")
            root.mkdir()
            def private(path, data):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(0o600)
            cfg = dict(zip(stage.IDENTITY, ("drive:", "Bridge", "root", "reqs", "results",
                                           "instance", str(state), str(root))))
            cfg["shell"] = "/bin/zsh"
            private(config, json.dumps(cfg).encode())
            private(code, b"installed bridge")
            manifest = json.dumps({"source_commit": commit,
                "bridge_sha256": hashlib.sha256(code.read_bytes()).hexdigest()}).encode()
            private(code.parent / "install-manifest.json", manifest)
            argv = ["/usr/bin/python3", str(code), "daemon", "--config", str(config)]
            private(plist, plistlib.dumps({"Label": stage.KEEPER, "ProgramArguments": argv}))
            health = dict(cfg, publisher_pid=42, build_source_commit=commit,
                build_code_integrity="matches_manifest",
                build_manifest_sha256=hashlib.sha256(manifest).hexdigest())
            private(state / "health.json", json.dumps(health).encode())
            class Host:
                def launchctl_list(self):
                    return {stage.KEEPER: 42}
                def processes(self):
                    return {42: (1, 42, " ".join(argv))}
            actual_path, actual = stage.read_current_config(home, Host())
            self.assertEqual(actual_path, config)
            self.assertEqual(actual, cfg)
            health["publisher_pid"] = 43
            private(state / "health.json", json.dumps(health).encode())
            with self.assertRaisesRegex(stage.v6.Hold, "health does not identify"):
                stage.read_current_config(home, Host())

    def test_reviewed_migration_binds_bytes_identity_and_private_vault(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            commit = "a" * 40
            cfg = dict(zip(stage.IDENTITY, ("drive:", "Bridge", "root", "reqs", "results",
                                           "instance", str(home / "state"), str(home / "repos"))))
            cfg["shell"] = "/bin/zsh"
            vault = stage.private_dir(stage.operator_parent(home) / "operator-plans")
            path = vault / "review.json"
            plan = stage.plan_for(home, cfg, commit)

            def write(value):
                raw = json.dumps(value).encode()
                path.write_bytes(raw)
                path.chmod(0o600)
                return hashlib.sha256(raw).hexdigest()

            digest = write(plan)
            with patch.object(stage.v6, "verify_release",
                              side_effect=AssertionError("must reject before reading release")):
                altered = dict(plan, canonical_install_link=str(home / "other"))
                new_digest = write(altered)
                with self.assertRaisesRegex(stage.v6.Hold, "bytes changed"):
                    stage.reviewed_migration_plan(home, cfg, commit, path, digest)
                with self.assertRaisesRegex(stage.v6.Hold, "canonical live keeper"):
                    stage.reviewed_migration_plan(home, cfg, commit, path, new_digest)
                digest = write(plan)
                path.chmod(0o644)
                with self.assertRaisesRegex(stage.v6.Hold, "private owned"):
                    stage.reviewed_migration_plan(home, cfg, commit, path, digest)
                path.chmod(0o600)
                vault.chmod(0o755)
                with self.assertRaisesRegex(stage.v6.Hold, "private and owned"):
                    stage.reviewed_migration_plan(home, cfg, commit, path, digest)
                vault.chmod(0o700)
                raw = b'{"keeper_label":"x","keeper_label":"y"}'
                path.write_bytes(raw)
                with self.assertRaisesRegex(stage.v6.Hold, "duplicate reviewed"):
                    stage.reviewed_migration_plan(home, cfg, commit, path,
                                                  hashlib.sha256(raw).hexdigest())

            digest = write(plan)
            expected_config = home / ".config/local-executor-bridge-releases" / commit / "config.json"
            expected_config.parent.mkdir(parents=True)
            expected_config.write_text("{}")
            expected_config.chmod(0o600)
            release = {"config_path": expected_config, "config": cfg.copy()}
            with patch.object(stage.v6, "verify_release", return_value=release), patch.object(stage, "verify_python"):
                self.assertEqual(stage.reviewed_migration_plan(home, cfg, commit, path, digest), plan)
                release["config"]["allowed_root"] = str(home / "other")
                with self.assertRaisesRegex(stage.v6.Hold, "staged config differs"):
                    stage.reviewed_migration_plan(home, cfg, commit, path, digest)

    def test_only_operator_app_can_stage_and_no_service_is_started_by_ui(self):
        swift = (ROOT / "maintenance_app.swift").read_text("utf-8")
        self.assertIn("Stage canonical GitHub release", swift)
        self.assertIn("Qualify release on Mac", swift)
        self.assertIn("Mac qualification recorded for exact source", swift)
        self.assertIn("verifyQualification(commit)", swift)
        self.assertIn("verifiedReleaseArtifact", swift)
        self.assertIn("v6_consolidate_sha256", swift)
        self.assertIn("operator_stage_sha256", swift)
        self.assertIn("Select this exact operator plan", swift)
        self.assertIn("migrate-reviewed", swift)
        self.assertIn('"--plan-sha256", digest', swift)
        self.assertIn("fingerprint", swift)
        self.assertIn("Review rollback", swift)
        self.assertNotIn("launchctl bootstrap", swift)
        self.assertNotIn("workspace.py gc", swift)
        installer = (ROOT / "install.sh").read_text("utf-8")
        self.assertIn("Local Executor Maintenance.app", installer)
        self.assertIn("--upgrade-stage-only", (ROOT / "operator_stage.py").read_text("utf-8"))
        self.assertIn('"qualify", "--expected", commit, "--action", action', swift)
        self.assertNotIn("syncSource", swift)


if __name__ == "__main__":
    unittest.main()
