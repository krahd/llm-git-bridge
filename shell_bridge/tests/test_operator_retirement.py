"""Operator retirement console: isolated metadata selection and handoff."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import operator_retirement as console


class RetirementConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.root = self.home / "repos"
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True)
        self.state = self.home / "state"
        self.jobs = self.state / "workspaces/jobs"
        self.jobs.mkdir(parents=True)
        self.receipts = self.state / "workspaces/receipts"
        self.receipts.mkdir()
        self.job = {"job_id":"test-job","repo":str(self.repo),"state":"integrated",
                    "integrated_at":"2000-01-01T00:00:00Z",
                    "remote_url":"https://github.com/example/project.git"}
        self.write(self.job)
        (self.receipts / "test-job.json").write_text("{}")

    def write(self, job):
        path = self.jobs / (job["job_id"] + ".json")
        path.write_text(json.dumps(job))
        path.chmod(0o600)
        return path

    def test_cleanup_policy_is_separate_local_revocable_and_bound(self):
        cfg = dict.fromkeys(console.stage.IDENTITY, "fixture")
        cfg["allowed_root"] = str(self.root)
        policy = console.stage.worktree_policy
        self.assertEqual(policy(self.home, cfg), "automatic")
        policy(self.home, cfg, "off")
        console.stage.bridge_update_policy(self.home, cfg, "automatic")
        self.assertEqual(policy(self.home, cfg), "off")
        policy(self.home, cfg, "automatic")
        self.assertEqual(policy(self.home, cfg), "automatic")
        with self.assertRaises(console.v6.Hold):
            policy(self.home, dict(cfg, bridge_instance_id="another"))
        self.assertEqual(policy(self.home, cfg, "off"), "off")
        path = console.stage.operator_parent(self.home) / "worktree-maintenance/policy.json"
        path.rename(path.with_suffix(".old"))
        path.symlink_to(path.with_suffix(".old"))
        with self.assertRaises(OSError):
            policy(self.home, cfg)

    def test_unverified_parent_cannot_enable_or_run(self):
        stage = console.stage
        with patch.object(stage.v6, "operator_mutation_guard", return_value=nullcontext()), \
             patch.object(stage, "read_current_config", return_value=(None, {})), \
             patch.object(stage, "require_bridge_menu", side_effect=stage.v6.Hold("not menu")), \
             patch.object(stage, "worktree_policy") as policy:
            for mode in (None, "automatic"):
                with self.assertRaisesRegex(stage.v6.Hold, "not menu"):
                    stage.bridge_worktree_maintenance(self.home, None, {}, None,
                                                     run_cleanup=mode is None, mode=mode)
            policy.assert_not_called()

    def test_disabled_policy_never_scans_or_pauses(self):
        stage = console.stage
        with patch.object(stage.v6, "operator_mutation_guard", return_value=nullcontext()), \
             patch.object(stage, "read_current_config", return_value=(None, {})), \
             patch.object(stage, "require_bridge_menu"), \
             patch.object(stage, "worktree_policy", return_value="off"), \
             patch.object(console, "automatic_pass") as run:
            self.assertEqual(stage.bridge_worktree_maintenance(
                self.home, None, {}, None, run_cleanup=True), {"mode": "off"})
            run.assert_not_called()

    def test_queued_request_prevents_pause(self):
        ctl = MagicMock()
        ctl.clean_work.return_value = {"queued": ["pending"]}
        with self.assertRaisesRegex(console.v6.Hold, "queued"):
            console._with_idle_pause(ctl, self.fail)
        ctl.execute.assert_not_called()

    def test_new_work_or_removal_failure_restores_only_our_hold(self):
        for queue in ([], ["arrived"]):
            with self.subTest(queue=queue):
                ctl = MagicMock()
                intent = {"nonce": "our-hold"}
                ctl.clean_work.return_value = {"queued": []}
                ctl.read_operation.return_value = intent, {}, True
                ctl.owner.return_value = 1, "drained"
                ctl.inspect.side_effect = lambda action, reviews=iter([
                    dict(step="hold", fingerprint="hold"),
                    dict(step="stop", intent=intent, work={"queued": queue}, fingerprint="stop"),
                    dict(step="bootstrap", intent=intent, fingerprint="resume"),
                    dict(step="bootstrap", intent=intent, fingerprint="resume"),
                ]): next(reviews)
                ctl.execute.return_value = intent
                action = MagicMock(side_effect=RuntimeError("failed removal"))
                with patch.object(console, "retirement_quiescence", return_value=nullcontext(1)), \
                     patch.object(console.v6, "wait_until", side_effect=lambda h, p, *_: self.assertTrue(p())):
                    with self.assertRaises(console.v6.Hold if queue else RuntimeError):
                        console._with_idle_pause(ctl, action)
                self.assertEqual(action.call_count, 0 if queue else 1)
                ctl.execute.assert_called_with("resume", "resume")
                self.assertEqual(ctl.execute.call_count, 2 if queue else 3)

    def test_rotation_skips_held_jobs_and_never_pauses_on_preflight_failure(self):
        ctl = MagicMock(home=self.home, root=self.root, state=self.state)
        ctl.read_operation.return_value = None, {}, False
        (console.stage.operator_parent(self.home) / "worktree-maintenance").mkdir(mode=0o700)
        (self.state / "workspaces/locks").mkdir()
        self.write(dict(self.job, job_id="other"))
        (self.receipts / "other.json").write_text("{}")
        with patch.object(console, "_automatic_review", side_effect=ValueError("dirty")), \
             patch.object(console, "_with_idle_pause") as pause:
            results = [console.automatic_pass(ctl, lambda: None)["summary"] for _ in range(3)]
            self.assertIn("other", results[0])
            self.assertIn("test-job", results[1])
            self.assertEqual(results[0], results[2])
            pause.assert_not_called()

    def test_only_modern_age_candidates_without_intent(self):
        for jid, flags in [("released", {"worktree_released_at":"yes"}),
                           ("intent", {"retirement_intent":{"job_id":"intent"}}),
                           ("legacy", {}), ("new", {"integrated_at":"2099-01-01T00:00:00Z"})]:
            self.write(dict(self.job, job_id=jid, **flags))
            if jid != "legacy":
                (self.receipts / (jid + ".json")).write_text("{}")
        result = console.candidates(self.home,self.root,self.state)
        self.assertEqual([x["job_id"] for x in result["candidates"]],["test-job"])
        self.assertEqual(result["total"],1)
        self.assertEqual(result["invalid"],0)

    def test_selection_is_bounded_and_cancellable(self):
        report=console.candidates(self.home,self.root,self.state)
        self.assertIsNone(console.choose(report,io.StringIO(),io.StringIO("\n")))
        self.assertEqual(console.choose(report,io.StringIO(),io.StringIO("1\n"))["job_id"],"test-job")
        for value in ("2","0","-1","1; rm","01"):
            with self.assertRaises(console.v6.Hold):
                console.choose(report,io.StringIO(),io.StringIO(value+"\n"))

    def test_candidate_path_cannot_inject_terminal_control_sequences(self):
        report={"candidates":[{"job_id":"test","repo":"/tmp/\x1b[2J",
            "integrated_at":"2000-01-01T00:00:00Z"}],"invalid":0,"truncated":False}
        output=io.StringIO()
        console.choose(report,output,io.StringIO("\n"))
        self.assertNotIn("\x1b",output.getvalue())
        self.assertIn("\\u001b",output.getvalue())

    def test_selection_handoff_has_no_prefilled_consent_or_legacy(self):
        selected=console.candidates(self.home,self.root,self.state)["candidates"][0]
        with patch.object(console.w,"gc_jobs",return_value=[]) as gc:
            console.retire_selected({"allowed_root":str(self.root)},self.state,selected)
            args=gc.call_args.args[0]
            self.assertEqual(args.job,"test-job")
            self.assertIsNone(args.confirm_job)
            self.assertTrue(args.interactive_confirm)
            self.assertFalse(args.allow_legacy)
            self.assertFalse(args.delete_remote_branch)
            self.assertEqual(args.expected_job_sha256, selected["job_sha256"])
            self.assertEqual(args.expected_release_commit, Path(console.__file__).resolve().parent.name)
        self.write(dict(self.job, changed=True))
        with patch.object(console.w,"gc_jobs") as gc:
            with self.assertRaisesRegex(console.v6.Hold,"metadata changed"):
                console.retire_selected({"allowed_root":str(self.root)},self.state,selected)
            gc.assert_not_called()

    def test_retirement_requires_exact_stopped_hold_and_empty_queue(self):
        import operator_quiescence as q
        commit = "a"*40
        release_dir = self.home / ".local/share/local-executor-bridge-releases" / commit
        cfg = {"allowed_root": str(self.root), "state_dir": str(self.state)}
        plan = {"release_commit": commit}
        release = {"manifest_sha256": "b"*64}
        intent = {"nonce": "c"*64, "marker_sha256": "d"*64, "initial_pid": 123}
        events = {"stop-intent": {"pid": 123}, "stopped": {"pid": 123}}
        ctl = MagicMock()
        ctl.read_operation.return_value = (intent, events, True)
        ctl.strict_census.return_value = ({"daemon_processes": {}, "approval_apps": [456]},
                                          {"loaded": False, "pid": None})
        ctl.clean_work.return_value = {"queued": []}
        with patch.object(console, "__file__", str(release_dir/"operator_retirement.py")), \
             patch.object(console, "installed_context", return_value=(cfg, self.state)), \
             patch.object(console.v6, "require_reconciled_runs"), \
             patch.object(console.stage, "plan_for", return_value=plan), \
             patch.object(console.v6, "verify_release", return_value=release), \
             patch.object(q, "Controller", return_value=ctl):
            with console.retirement_quiescence(self.home, self.state) as check:
                self.assertEqual(check()["nonce"], intent["nonce"])
                ctl.clean_work.side_effect = console.v6.Hold("active approval evidence")
                with self.assertRaisesRegex(console.v6.Hold, "active approval"):
                    check()
                ctl.clean_work.side_effect = None
                ctl.clean_work.return_value = {"queued": ["pending.json"]}
                with self.assertRaisesRegex(console.v6.Hold, "pending mailbox"):
                    check()
                ctl.clean_work.return_value = {"queued": []}
                ctl.read_operation.return_value = (intent, events, False)
                with self.assertRaisesRegex(console.v6.Hold, "hold changed"):
                    check()
            ctl.unowned_locks.assert_called_once()
            ctl.read_operation.return_value = (None, {}, False)
            with self.assertRaisesRegex(console.v6.Hold, "completed exact independent"):
                with console.retirement_quiescence(self.home, self.state):
                    self.fail("unowned stop was accepted")

    def test_native_parent_requires_exact_independent_app(self):
        release = self.home / ".local/share/local-executor-bridge-releases" / ("a"*40)
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(console.pwd, "getpwuid") as owner, \
             patch.object(console, "__file__", str(release/"operator_retirement.py")), \
             patch.object(console.v6, "verify_operator_context"), \
             patch.object(console, "installed_context", return_value=({"allowed_root":str(self.root)}, self.state)), \
             patch.object(console, "_native_parent_path", return_value=self.home/"unrelated"):
            owner.return_value.pw_dir = str(self.home)
            with self.assertRaisesRegex(console.v6.Hold, "direct parent"):
                console.require_native_parent()

    def test_native_parent_refuses_nested_and_mailbox_contexts(self):
        for key in ("_LOCAL_EXECUTOR_NESTED_VALIDATION", "CHATGPT_SHELL_BRIDGE_REQUEST_ID",
                    "LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID",
                    "LOCAL_EXECUTOR_CALLER_STATE_DIR",
                    "LOCAL_EXECUTOR_CALLER_DRIVE_ROOT_FOLDER_ID"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "1"}, clear=True), \
                 patch.object(console.v6, "verify_operator_context") as ancestry:
                with self.assertRaisesRegex(console.v6.Hold, "mailbox or nested context refused"):
                    console.require_native_parent()
                ancestry.assert_not_called()

    def test_native_command_never_reaches_selection_without_parent(self):
        with patch.object(console, "require_native_parent", side_effect=console.v6.Hold("not app")), \
             patch.object(console, "native_selection") as select:
            with self.assertRaisesRegex(console.v6.Hold, "not app"):
                console.native_main(["native-execute", "test-job", "a"*64, "b"*64])
            select.assert_not_called()

    def test_native_selection_refuses_noncanonical_transport(self):
        self.write(dict(self.job, remote_url="ext::unexpected-command"))
        selected = console.candidates(self.home, self.root, self.state)["candidates"][0]
        with patch.object(console.w, "gc_jobs") as gc:
            with self.assertRaisesRegex(console.v6.Hold, "canonical GitHub"):
                console.retire_selected({"allowed_root": str(self.root)}, self.state, selected)
            gc.assert_not_called()

    def test_no_arguments_accepted_and_release_must_be_versioned(self):
        with patch.object(console.sys,"argv",["console","--job","test-job"]), \
             patch.object(console.ret,"_require_operator") as gate:
            with self.assertRaisesRegex(console.v6.Hold,"no caller-supplied"):
                console.main()
            gate.assert_not_called()
        with self.assertRaisesRegex(console.v6.Hold,"immutable versioned"):
            console.installed_context(self.home,self.home / "source")

    def test_staged_only_release_cannot_authorize_retirement(self):
        release = self.home / ".local/share/local-executor-bridge-releases" / ("a" * 40)
        release.mkdir(parents=True)
        with patch.object(console.stage, "_config_path_is_private") as config:
            with self.assertRaisesRegex(console.v6.Hold, "canonical installation"):
                console.installed_context(self.home, release)
            config.assert_not_called()

    def test_installed_context_requires_matching_historical_health(self):
        commit = "a" * 40
        release = self.home / ".local/share/local-executor-bridge-releases" / commit
        release.mkdir(parents=True)
        (release.parent.parent / "local-executor-bridge").symlink_to(release)
        state = self.home / ".local/state/chatgpt-shell-bridge"
        state.mkdir(parents=True)
        cfg = {key: "value" for key in (*console.stage.IDENTITY, "shell")}
        cfg.update(state_dir=str(state), allowed_root=str(self.root))
        config_path = self.home / ".config/local-executor-bridge-releases" / commit / "config.json"
        manifest = {"operator_retirement_sha256": hashlib.sha256(b"artifact").hexdigest(),
                    "retirement_launcher_sha256": hashlib.sha256(b"artifact").hexdigest()}
        verified = {"config_path": config_path, "config": cfg, "manifest": manifest,
                    "manifest_sha256": "b" * 64, "plist_raw": b"artifact"}
        health = dict(cfg, build_source_commit=commit, build_manifest_sha256="b" * 64,
                      build_code_integrity="matches_manifest", publisher_pid=123)
        def private(path, limit):
            return json.dumps(cfg).encode() if path == config_path else b"artifact"
        with patch.object(console.stage, "_config_path_is_private", return_value=True), \
             patch.object(console.stage, "_private_evidence_bytes", side_effect=private), \
             patch.object(console.stage, "_operator_owned_directory"), \
             patch.object(console.stage, "verify_python"), \
             patch.object(console.stage, "require_qualification") as qualify, \
             patch.object(console.v6, "verify_release", return_value=verified), \
             patch.object(console.v6, "_owned_regular", side_effect=lambda *args: json.dumps(health).encode()):
            self.assertEqual(console.installed_context(self.home, release), (cfg, state))
            qualify.assert_called_once()
            qualify.reset_mock()
            health["build_manifest_sha256"] = "c" * 64
            with self.assertRaisesRegex(console.v6.Hold, "historical keeper health"):
                console.installed_context(self.home, release)
            qualify.assert_not_called()

    def test_installer_and_ui_use_fixed_manifest_bound_local_launcher(self):
        installer=(ROOT/"install.sh").read_text()
        app=(ROOT/"maintenance_app.swift").read_text()
        self.assertIn("retirement_launcher_sha256",installer)
        self.assertIn("operator_retirement_sha256",installer)
        self.assertIn("Retire One Workspace.command",installer)
        self.assertIn("native-preview",app)
        self.assertIn("native-execute",app)
        self.assertNotIn("activateFileViewerSelecting([launcher])",app)
        self.assertNotIn("launchctl bootout",app)
        self.assertNotIn("workspace.py gc",app)


if __name__ == "__main__":
    unittest.main()
