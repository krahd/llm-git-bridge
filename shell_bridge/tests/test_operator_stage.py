"""Isolated checks for independent operator-only bridge staging."""
import importlib.util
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
                    stage.stage(home, home / "config.json", cfg, source, "c" * 40)

    def test_sync_preview_parses_live_remote_sha_and_never_changes_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            repo = root / "projects/llm-git-bridge"
            repo.mkdir(parents=True)
            source_commit = "a" * 40
            remote_commit = "b" * 40
            def fake_run(argv, **kwargs):
                if argv[:2] == ["/usr/bin/git", "ls-remote"]:
                    return remote_commit + "\trefs/heads/main"
                if argv[-3:] == ["remote", "get-url", "origin"]:
                    return "https://github.com/krahd/llm-git-bridge.git"
                if argv[-2:] == ["branch", "--show-current"]:
                    return "main"
                if argv[-3:] == ["status", "--porcelain", "--untracked-files=no"]:
                    return ""
                if argv[-2:] == ["rev-parse", "HEAD"]:
                    return source_commit
                raise AssertionError("unexpected command " + repr(argv))
            with patch.object(stage, "run", side_effect=fake_run):
                result = stage.source_sync_preview({"allowed_root": str(root)})
            self.assertEqual(result["local_commit"], source_commit)
            self.assertEqual(result["canonical_commit"], remote_commit)
            self.assertTrue(result["update_required"])

    def test_source_identity_is_pinned_to_live_canonical_main(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            repo = root / "projects/llm-git-bridge"
            repo.mkdir(parents=True)
            cfg = {"allowed_root": str(root)}
            def fake_run(argv, **kwargs):
                if argv[:2] == ["/usr/bin/git", "ls-remote"]:
                    return "f" * 40 + "\trefs/heads/main"
                if argv[-3:] == ["remote", "get-url", "origin"]:
                    return "https://github.com/krahd/llm-git-bridge.git"
                if argv[-2:] == ["branch", "--show-current"]:
                    return "main"
                if argv[-3:] == ["status", "--porcelain", "--untracked-files=no"]:
                    return ""
                if argv[-2:] == ["rev-parse", "HEAD"]:
                    return "a" * 40
                if argv[-2:] == ["rev-parse", "refs/remotes/origin/main"]:
                    return "a" * 40
                raise AssertionError("unexpected command " + str(argv))
            with patch.object(stage, "run", side_effect=fake_run):
                with self.assertRaisesRegex(stage.v6.Hold, "GitHub main is different"):
                    stage.source_snapshot(cfg)

    def test_only_operator_app_can_stage_and_no_service_is_started_by_ui(self):
        swift = (ROOT / "maintenance_app.swift").read_text("utf-8")
        self.assertIn("Stage checked-out release", swift)
        self.assertIn("Qualify release on Mac", swift)
        self.assertIn("Mac qualification recorded for exact source", swift)
        self.assertIn("verifyQualification(commit)", swift)
        self.assertIn("verifiedReleaseArtifact", swift)
        self.assertIn("v6_consolidate_sha256", swift)
        self.assertIn("conversation_workflows_sha256", swift)
        self.assertIn("Select this exact operator plan", swift)
        self.assertIn("migrate", swift)
        self.assertIn("fingerprint", swift)
        self.assertIn("Review rollback", swift)
        self.assertNotIn("launchctl bootstrap", swift)
        self.assertNotIn("workspace.py gc", swift)
        installer = (ROOT / "install.sh").read_text("utf-8")
        self.assertIn("Local Executor Maintenance.app", installer)
        self.assertIn("--upgrade-stage-only", (ROOT / "operator_stage.py").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
