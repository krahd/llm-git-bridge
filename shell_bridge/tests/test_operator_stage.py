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
    def test_combined_preparation_refuses_stale_review_before_qualification(self):
        home = Path("/operator")
        cfg = {"allowed_root": "/operator/repos"}
        plan = {"release_commit": "a"*40}
        live = home / "live.json"
        with patch.object(stage, "preparation_preview", return_value={"fingerprint": "a"}), \
             patch.object(stage, "qualify_reviewed") as qualify:
            with self.assertRaisesRegex(stage.v6.Hold, "review changed"):
                stage.prepare_reviewed(home, cfg, plan, live, "b")
            qualify.assert_not_called()

    def test_combined_preparation_rechecks_effects_and_never_mutates_services(self):
        home = Path("/operator")
        cfg = {"allowed_root": "/operator/repos"}
        plan = {"release_commit": "a"*40}
        live = home / "live.json"
        identity = {"source_commit": plan["release_commit"]}
        recovery = {"current_mode": "0755", "history": [], "history_all_reconciled": True,
                    "fingerprint": "recovery"}
        entry = {"already_current": False, "fingerprint": "entry"}
        preview = {"fingerprint": "review", "identity": identity, "recovery": recovery,
                   "applications": entry, "already_installed": False}
        qualified = {"status": "qualified_verified", "identity": identity}
        with patch.object(stage, "preparation_preview", side_effect=[preview, preview]), \
             patch.object(stage, "qualify_reviewed", return_value=qualified), \
             patch.object(stage, "read_current_config", return_value=(live, cfg)), \
             patch.object(stage, "canonical_sha", return_value=plan["release_commit"]), \
             patch.object(stage.v6, "repair_recovery_permissions",
                          return_value={"status": "recovery_permissions_verified"}) as repair, \
             patch.object(stage.v6, "recovery_permissions_preview",
                          return_value={**recovery, "current_mode": "0700"}), \
             patch.object(stage, "install_applications_entry",
                          return_value={"status": "applications_entry_verified"}) as install, \
             patch.object(stage, "applications_entry_preview", return_value={"already_current": True}), \
             patch.object(stage, "require_qualification", return_value={"identity": identity}), \
             patch.object(stage.v6, "migrate") as migrate:
            result = stage.prepare_reviewed(home, cfg, plan, live, "review")
            self.assertEqual(result["status"], "prepared_verified")
            self.assertFalse(result["service_changes"])
            repair.assert_called_once_with(home, Path(cfg["allowed_root"]), "recovery")
            install.assert_called_once_with(home, Path(cfg["allowed_root"]), plan, "entry")
            migrate.assert_not_called()
        with patch.object(stage, "preparation_preview",
                          side_effect=[preview, {**preview, "fingerprint": "changed"}]), \
             patch.object(stage, "qualify_reviewed", return_value=qualified), \
             patch.object(stage, "read_current_config", return_value=(live, cfg)), \
             patch.object(stage, "canonical_sha", return_value=plan["release_commit"]), \
             patch.object(stage.v6, "repair_recovery_permissions") as repair, \
             patch.object(stage, "install_applications_entry") as install:
            with self.assertRaisesRegex(stage.v6.Hold, "effects changed"):
                stage.prepare_reviewed(home, cfg, plan, live, "review")
            repair.assert_not_called()
            install.assert_not_called()

    def test_combined_preparation_blocks_unresolved_history(self):
        home = Path("/operator")
        cfg = {"allowed_root": "/operator/repos"}
        plan = {"release_commit": "a"*40}
        with patch.object(stage, "qualification_identity", return_value={}), \
             patch.object(stage.v6, "recovery_permissions_preview",
                          return_value={"history_all_reconciled": False}), \
             patch.object(stage, "applications_entry_preview") as entry:
            with self.assertRaisesRegex(stage.v6.Hold, "unresolved recovery"):
                stage.preparation_preview(home, cfg, plan, home/"live.json")
            entry.assert_not_called()

    def test_applications_entry_create_update_and_stale_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home/"repos"
            root.mkdir()
            plans = []
            for commit in ("a"*40, "b"*40):
                release = home/".local/share/local-executor-bridge-releases"/commit
                (release/stage.APPLICATION_NAME).mkdir(parents=True)
                plans.append({"release_commit":commit,"release_dir":str(release)})
            with patch.object(stage,"verify_native_stage"):
                before = stage.applications_entry_preview(home,root,plans[0])
                self.assertFalse((home/"Applications").exists())
                first = stage.install_applications_entry(home,root,plans[0],before["fingerprint"])
                link = Path(first["path"])
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(),Path(first["target"]))
                again = stage.applications_entry_preview(home,root,plans[0])
                self.assertTrue(again["already_current"])
                second = stage.applications_entry_preview(home,root,plans[1])
                with self.assertRaisesRegex(stage.v6.Hold,"review changed"):
                    stage.install_applications_entry(home,root,plans[1],before["fingerprint"])
                self.assertEqual(link.resolve(),Path(first["target"]))
                result = stage.install_applications_entry(home,root,plans[1],second["fingerprint"])
                self.assertEqual(link.resolve(),Path(result["target"]))
                self.assertTrue(Path(first["target"]).is_dir())
                self.assertEqual(list(link.parent.iterdir()),[link])

    def test_applications_entry_refuses_foreign_app_and_redirected_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home/"repos"
            root.mkdir()
            commit = "a"*40
            release = home/".local/share/local-executor-bridge-releases"/commit
            (release/stage.APPLICATION_NAME).mkdir(parents=True)
            plan = {"release_commit":commit,"release_dir":str(release)}
            apps = home/"Applications"
            apps.mkdir()
            link = apps/stage.APPLICATION_NAME
            link.mkdir()
            sentinel = link/"user-data"
            sentinel.write_text("untouched")
            with patch.object(stage,"verify_native_stage"):
                with self.assertRaisesRegex(stage.v6.Hold,"unmanaged"):
                    stage.applications_entry_preview(home,root,plan)
                self.assertEqual(sentinel.read_text(),"untouched")
                apps.rename(home/"actual-applications")
                apps.symlink_to(home/"actual-applications")
                with self.assertRaisesRegex(stage.v6.Hold,"securely owned"):
                    stage.applications_entry_preview(home,root,plan)

    def test_direct_qualification_uses_short_private_checkout_and_temp_paths(self):
        import socket
        import conversation_workflows as flow
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve() / ("long-operator-home-" * 6)
            home.mkdir()
            root = home / "repos"
            root.mkdir()
            cfg = {"allowed_root": str(root)}
            seen = []
            def snapshot(parent, commit):
                source = parent / "source"
                source.mkdir()
                self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
                self.assertFalse(parent.is_relative_to(root))
                self.assertLessEqual(len(os.fsencode(source)), 55)
                seen.append(parent)
                return source
            def run_suite(argv, cwd, env, timeout, log):
                # Exercise the exact path shape of test_harness_protocol.py.
                with tempfile.TemporaryDirectory(prefix=".harness-test-", dir=cwd) as tmp:
                    path = Path(tmp) / "sock" / "harness.sock"
                    path.parent.mkdir()
                    self.assertLess(len(os.fsencode(path)), 104)
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                        listener.bind(str(path))
                self.assertEqual(env["TMPDIR"], env["TEMP"])
                self.assertEqual(env["TMPDIR"], env["TMP"])
                self.assertLessEqual(len(os.fsencode(env["TMPDIR"])), 55)
                self.assertNotIn("_LOCAL_EXECUTOR_NESTED_VALIDATION", env)
                self.assertEqual(argv[-2:], ["tests", "-q"])
                return {"passed": True, "exit_code": 0}
            with patch.object(stage, "plan_for"), patch.object(stage.v6, "verify_release"), \
                 patch.object(stage, "verify_python"), patch.object(stage, "snapshot", side_effect=snapshot), \
                 patch.object(flow, "run_bounded", side_effect=run_suite):
                result = stage.qualify(home, cfg, "a" * 40, "bridge-core-tests")
            self.assertTrue(result["passed"])
            self.assertEqual(len(seen), 1)
            self.assertFalse(seen[0].exists())

    def test_qualification_scratch_rejects_agent_root_ancestor(self):
        with self.assertRaisesRegex(stage.v6.Hold, "overlaps agent root"):
            with stage.qualification_scratch({"allowed_root": "/"}):
                self.fail("overlapping scratch accepted")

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
            home = Path(d).resolve()
            cfg = {
                "allowed_root": str(home / "repos"),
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

    def test_deployment_gate_requires_latest_exact_attempt_and_both_rehearsals(self):
        commit = "a" * 40
        green = {"head_sha": commit, "head_branch": "main", "event": "push",
                 "id": 10, "run_attempt": 1, "status": "completed", "conclusion": "success"}
        jobs = [{"name": n, "status": "completed", "conclusion": "success"}
                for n in stage.REQUIRED_RELEASE_JOBS]
        def fetch(path):
            if path == "/git/ref/heads/main":
                return {"object": {"sha": commit}}
            if "/workflows/" in path:
                return {"workflow_runs": runs}
            self.assertEqual(path, "/actions/runs/10/attempts/1/jobs?per_page=100")
            return {"jobs": current_jobs}
        runs = [green]
        current_jobs = jobs
        stage.require_deployment_ci(commit, fetch)
        for current_jobs in ([j for j in jobs if j["name"] != "deployment-rehearsal (3.11)"],
                             [j for j in jobs if j["name"] != "deployment-rehearsal (3.13)"],
                             jobs + [jobs[0]]):
            with self.assertRaises(stage.v6.Hold):
                stage.require_deployment_ci(commit, fetch)
        current_jobs = jobs
        runs = [green, dict(green, id=11, conclusion="failure")]
        with self.assertRaisesRegex(stage.v6.Hold, "latest exact-main"):
            stage.require_deployment_ci(commit, fetch)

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
        self.assertIn('("Update Bridge", #selector(updateBridge))', swift)
        self.assertIn("stageExactRelease(expectedCommit: target, continueUpgrade: true)", swift)
        self.assertIn("NSWorkspace.shared.open([candidate.plan], withApplicationAt: candidate.bundle", swift)
        handoff = swift.split("private func continueStagedUpdate(", 1)[1].split("// Closing an idle", 1)[0]
        self.assertIn("release.acceptsUpdatePlan(urls)", handoff)
        self.assertIn("!consumedUpdateHandoff", handoff)
        self.assertIn("NSApp.modalWindow == nil", handoff)
        self.assertIn("prepareReviewedJourney(stagedOnly: stagedOnly)", handoff)
        self.assertIn("locallyInitiated || !consumedUpdateHandoff", handoff)
        self.assertIn("hasOtherInstalledReleaseHint()", swift)
        self.assertIn('value["already_installed"] as? Bool == false', swift)
        self.assertIn("configuration.addsToRecentItems = false", swift)
        self.assertNotIn("prepare-reviewed", handoff)
        self.assertNotIn("activation-reviewed", handoff)
        self.assertNotIn("migrate-reviewed", handoff)
        self.assertIn("Prepare and migrate release", swift)
        self.assertIn("NSWindowDelegate", swift)
        self.assertIn("window.delegate = self", swift)
        self.assertIn("applicationShouldTerminateAfterLastWindowClosed", swift)
        self.assertIn("windowShouldClose", swift)
        self.assertIn(".terminateCancel", swift)
        self.assertIn('"prepare-preview"', swift)
        self.assertIn('"prepare-reviewed"', swift)
        self.assertIn("Qualify release on Mac", swift)
        self.assertIn("Mac qualification recorded for exact source", swift)
        self.assertIn("qualify-reviewed", swift)
        self.assertIn("require_qualification", (ROOT / "operator_stage.py").read_text("utf-8"))
        self.assertIn("verifiedReleaseArtifact", swift)
        self.assertIn("ReleaseIdentity.verify", swift)
        self.assertIn("sender.trackingClick", swift)
        self.assertIn("BoundedCapture", swift)
        self.assertIn('"verify-reviewed"', swift)
        self.assertNotIn("readDataToEndOfFile()", swift)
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
        self.assertIn('"qualify-reviewed", "--expected", commit', swift)
        self.assertNotIn("syncSource", swift)



class OperatorQualificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "repos"
        self.root.mkdir()
        self.parent = stage.operator_parent(self.home)
        self.cfg = {"allowed_root": str(self.root)}
        self.plan = {"release_commit": "a" * 40}
        self.identity = {"source_commit": "a" * 40, "manifest_sha256": "b" * 64,
                         "python_path": "/usr/bin/python3", "python_sha256": "c" * 64,
                         "python_version": "3.11.1 example", "macos_version": "27.1",
                         "macos_build": "x", "kernel_release": "x", "machine": "arm64"}

    def report(self, action):
        return {"action": action, "source_commit": self.identity["source_commit"],
                "python_version": "3.11.1",
                "environment": "direct operator Mac, isolated canonical snapshot, no nested bypass",
                "passed": True, "installer_syntax": "passed",
                "python_files_parsed": 10, "exit_code": 0,
                "process_group_verified": True,
                "arbitrary_descendant_containment_proven": False}

    def setup_mocks(self):
        a = patch.object(stage, "qualification_identity", return_value=self.identity)
        b = patch.object(stage, "qualify", side_effect=lambda home, cfg, commit, action: self.report(action))
        a.start()
        self.addCleanup(a.stop)
        mock = b.start()
        self.addCleanup(b.stop)
        return mock

    def test_identity_binds_manifest_interpreter_os_and_requires_assets(self):
        release_dir = self.home / ".local/share/local-executor-bridge-releases" / ("a" * 40)
        release_dir.mkdir(parents=True)
        plan = dict(self.plan, release_dir=str(release_dir))
        manifest = {k: "b" * 64 for k in ("conversation_workflows_sha256",
                    "v6_consolidate_sha256", "operator_stage_sha256", "operator_quiescence_sha256",
                    "maintenance_app_info_sha256", "maintenance_app_executable_sha256")}
        manifest.update(maintenance_python_path=str(Path(sys.executable).resolve()),
                        maintenance_python_sha256="e" * 64)
        release = {"manifest": manifest, "manifest_sha256": "d" * 64}
        with patch.object(stage.v6, "verify_release", return_value=release), \
             patch.object(stage.v6, "sha256_file", return_value="e" * 64), \
             patch.object(stage, "verify_python"), \
             patch.object(stage, "run", side_effect=["27.1", "27B123"]):
            identity = stage.qualification_identity(self.home, self.cfg, plan)
        self.assertEqual(identity["manifest_sha256"], "d" * 64)
        self.assertEqual(identity["python_path"], str(Path(sys.executable).resolve()))
        self.assertEqual(identity["python_sha256"], "e" * 64)
        self.assertEqual(identity["macos_build"], "27B123")
        manifest.pop("operator_stage_sha256")
        with patch.object(stage.v6, "verify_release", return_value=release), patch.object(stage, "verify_python"):
            with self.assertRaisesRegex(stage.v6.Hold, "requires all verified"):
                stage.qualification_identity(self.home, self.cfg, plan)

    def test_success_and_reuse(self):
        mock = self.setup_mocks()
        result = stage.qualify_reviewed(self.home, self.cfg, self.plan)
        self.assertEqual(result["status"], "qualified_verified")
        self.assertEqual(mock.call_count, 3)
        self.assertEqual(stage.require_qualification(self.home, self.cfg, self.plan)["identity"], self.identity)
        self.assertTrue(stage.qualify_reviewed(self.home, self.cfg, self.plan)["already_qualified"])
        self.assertEqual(mock.call_count, 3)

    def test_missing_or_changed_identity(self):
        self.setup_mocks()
        with self.assertRaisesRegex(stage.v6.Hold, "no direct Mac"):
            stage.require_qualification(self.home, self.cfg, self.plan)
        stage.qualify_reviewed(self.home, self.cfg, self.plan)
        for key in ("manifest_sha256", "python_sha256", "macos_build"):
            with patch.object(stage, "qualification_identity", return_value=dict(self.identity, **{key: "changed"})):
                with self.assertRaisesRegex(stage.v6.Hold, "no direct Mac"):
                    stage.require_qualification(self.home, self.cfg, self.plan)

    def test_failed_lane_surfaces_bounded_tail_without_passing_receipt(self):
        self.setup_mocks()
        def report(home, cfg, commit, action):
            result = self.report(action)
            if action == "bridge-core-tests":
                result.update(passed=False, exit_code=1,
                              tail="discard-prefix" + "x" * 9000 + "\nAF_UNIX path too long")
            return result
        with patch.object(stage, "qualify", side_effect=report):
            with self.assertRaises(stage.v6.Hold) as error:
                stage.qualify_reviewed(self.home, self.cfg, self.plan)
        self.assertIn("bridge-core-tests", str(error.exception))
        self.assertIn("Exit code: 1", str(error.exception))
        self.assertIn("AF_UNIX path too long", str(error.exception))
        self.assertNotIn("discard-prefix", str(error.exception))
        self.assertFalse(list((self.parent / "operator-qualifications").iterdir()))

    def test_failed_lane_and_changed_identity_do_not_publish(self):
        self.setup_mocks()
        with patch.object(stage, "qualify", side_effect=lambda home, cfg, commit, action: dict(self.report(action), passed=False)):
            with self.assertRaisesRegex(stage.v6.Hold, "qualification failed"):
                stage.qualify_reviewed(self.home, self.cfg, self.plan)
        self.assertFalse(list((self.parent / "operator-qualifications").iterdir()))
        with patch.object(stage, "qualification_identity", side_effect=[self.identity, dict(self.identity, python_sha256="changed")]):
            with self.assertRaisesRegex(stage.v6.Hold, "changed during"):
                stage.qualify_reviewed(self.home, self.cfg, self.plan)
        self.assertFalse(list((self.parent / "operator-qualifications").iterdir()))

    def test_unsafe_evidence_and_wrong_report(self):
        self.setup_mocks()
        path = Path(stage.qualify_reviewed(self.home, self.cfg, self.plan)["evidence_path"])
        path.chmod(0o644)
        with self.assertRaisesRegex(stage.v6.Hold, "private owned"):
            stage.require_qualification(self.home, self.cfg, self.plan)
        path.chmod(0o600)
        path.parent.chmod(0o755)
        with self.assertRaisesRegex(stage.v6.Hold, "private/owned"):
            stage.require_qualification(self.home, self.cfg, self.plan)
        path.parent.chmod(0o700)
        obj = json.loads(path.read_text())
        obj["reports"][1]["environment"] = "nested smoke"
        path.write_bytes(stage._canonical_json(obj))
        with self.assertRaisesRegex(stage.v6.Hold, "incomplete or failed"):
            stage.require_qualification(self.home, self.cfg, self.plan)

    def test_symlink_and_hardlink_rejected(self):
        self.setup_mocks()
        path = Path(stage.qualify_reviewed(self.home, self.cfg, self.plan)["evidence_path"])
        alt = path.with_name("alt.json")
        os.link(path, alt)
        with self.assertRaisesRegex(stage.v6.Hold, "private owned"):
            stage.require_qualification(self.home, self.cfg, self.plan)
        path.unlink()
        path.symlink_to(alt)
        with self.assertRaises(OSError):
            stage.require_qualification(self.home, self.cfg, self.plan)

    def test_root_overlap_rejected(self):
        self.setup_mocks()
        self.cfg["allowed_root"] = str(self.home / "Library")
        with self.assertRaisesRegex(stage.v6.Hold, "overlaps"):
            stage.qualify_reviewed(self.home, self.cfg, self.plan)

    def test_controller_rechecks_manifest_and_runtime(self):
        python = Path(sys.executable).resolve()
        release = {"manifest_sha256": "b" * 64,
                   "plist_raw": plistlib.dumps({"ProgramArguments": [str(python)]})}
        identity = dict(self.identity, python_path=str(python), python_version=sys.version,
                        kernel_release=os.uname().release, machine=os.uname().machine)
        with patch.object(stage.v6, "sha256_file", return_value=identity["python_sha256"]):
            stage.v6.require_qualified_release(self.plan, release, identity)
            with self.assertRaisesRegex(stage.v6.Hold, "manifest changed"):
                stage.v6.require_qualified_release(self.plan, dict(release, manifest_sha256="f" * 64), identity)
            with self.assertRaisesRegex(stage.v6.Hold, "runtime changed"):
                stage.v6.require_qualified_release(self.plan, release, dict(identity, python_sha256="f" * 64))


if __name__ == "__main__":
    unittest.main()

class NativeStageReceiptTests(unittest.TestCase):
    def test_native_startup_receipt_must_match_exact_commit(self):
        from types import SimpleNamespace
        commit = "a" * 40
        with patch.object(stage.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout="NATIVE_STAGED_VERIFIED "+commit+"\n", stderr="")) as run:
            stage.verify_native_stage(Path("/tmp"), Path("/tmp/release"), commit)
            self.assertEqual(run.call_args.args[0][-1], "--verify-staged")
        for response in (SimpleNamespace(returncode=3, stdout="", stderr="Directory rejected"),
                         SimpleNamespace(returncode=0, stdout="NATIVE_STAGED_VERIFIED "+("b"*40), stderr="")):
            with patch.object(stage.subprocess, "run", return_value=response):
                with self.assertRaises(stage.v6.Hold):
                    stage.verify_native_stage(Path("/tmp"), Path("/tmp/release"), commit)
