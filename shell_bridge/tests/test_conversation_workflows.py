"""Tests for fixed, operator-installed conversation execution recipes.

No test executes a daemon, installs a helper, contacts the network, or
retires a worktree.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "conversation_workflows.py"
spec = importlib.util.spec_from_file_location("conversation_workflows_under_test", SOURCE)
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)


class ConversationWorkflowTests(unittest.TestCase):
    def test_owner_census_observes_exact_release_and_rejects_other_owner(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            commit = "a"*40
            release = home / ".local/share/local-executor-bridge-releases" / commit
            raw = b"manifest"
            health = {"build_source_commit": commit, "build_code_integrity": "matches_manifest",
                      "build_manifest_sha256": hashlib.sha256(raw).hexdigest(),
                      "publisher_pid": 222, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            cfg = home / ".config/local-executor-bridge-releases" / commit / "config.json"
            proc = (f"222 /usr/bin/python3 {release}/bridge.py daemon --config {cfg}\n"
                    f"223 {release}/Local Executor Approval.app/Contents/MacOS/local-executor-approval\n")
            labels = "PID Status Label\n222 0 net.laurenzo.local-executor-bridge\n"
            def query(argv, **kwargs):
                return subprocess.CompletedProcess(argv, 0, proc if argv[0] == "/bin/ps" else labels, "")
            with patch.object(flow.sys, "platform", "darwin"), \
                 patch.object(flow.Path, "home", return_value=home), \
                 patch.object(flow, "__file__", str(release/"conversation_workflows.py")), \
                 patch.object(flow, "private_json_bytes", return_value=({"source_commit":commit}, raw)), \
                 patch.object(flow, "private_json", return_value=health), \
                 patch.object(flow.subprocess, "run", side_effect=query):
                result = flow._owner_census(health)
                self.assertTrue(result["single_expected_owner_observed"])
                self.assertEqual(result["expected_approval_app_count"], 1)
                self.assertNotIn(str(home), str(result))
                proc += "999 /some/other/bridge.py daemon --config /tmp/other.json\n"
                self.assertFalse(flow._owner_census(health)["single_expected_owner_observed"])
                proc = "222 /usr/bin/python3 " + str(release/"bridge.py") + " daemon --config " + str(cfg) + "\n"
                labels += "- 1 net.laurenzo.local-executor-bridge-stale\n"
                self.assertFalse(flow._owner_census(health)["single_expected_owner_observed"])

    def test_health_census_failure_is_not_success_or_raw_process_disclosure(self):
        with patch.object(flow, "private_json", return_value={"bridge_version":"6"}), \
             patch.object(flow, "_owner_census", side_effect=flow.Refused("private detail")):
            result = flow.read_health()
            self.assertEqual(result["owner_census"]["status"], "unavailable")
            self.assertFalse(result["owner_census"]["single_expected_owner_observed"])
            self.assertNotIn("private detail", str(result))

    def test_no_user_supplied_shell_or_paths_and_fixed_action_set(self):
        self.assertEqual(set(flow.ACTIONS), {
            "bridge-health", "bridge-disk", "bridge-worktrees",
            "bridge-core-tests", "bridge-mac-smoke", "bridge-static",
            "bridge-runtime-status", "bridge-config-status"
        })
        with self.assertRaisesRegex(flow.Refused, "exactly one action"):
            flow.main(["helper", "bridge-core-tests", "/tmp/approved", "python -c 'evil'"])
        with self.assertRaisesRegex(flow.Refused, "unregistered workflow"):
            flow.main(["helper", "shell", "/tmp"])
        self.assertNotIn("rm", flow.ACTIONS)
        self.assertNotIn("migrate", flow.ACTIONS)

    def test_root_is_operator_pinned_and_resolves_without_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            self.assertEqual(flow.fixed_root(str(root)), root)
            link = root.parent / (root.name + "-symlink")
            try:
                link.symlink_to(root)
                with self.assertRaisesRegex(flow.Refused, "redirected"):
                    flow.fixed_root(str(link))
            finally:
                link.unlink(missing_ok=True)
            with self.assertRaisesRegex(flow.Refused, "missing"):
                flow.fixed_root(str(root / "missing"))

    def test_canonical_snapshot_uses_fixed_public_source_and_no_local_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d).resolve()
            result = lambda stdout="": subprocess.CompletedProcess([], 0, stdout, "")
            with patch.object(flow.subprocess, "run", side_effect=[
                    result(), result("a" * 40), result(), result("a" * 40)]) as call:
                source, head = flow.canonical_source(parent)
            self.assertEqual(head, "a" * 40)
            self.assertEqual(source, parent / "source")
            self.assertIn(flow.CANONICAL_URL, call.call_args_list[0].args[0])
            self.assertEqual(call.call_args_list[0].kwargs["cwd"], parent)
            self.assertEqual(call.call_args_list[0].kwargs["env"]["GIT_CONFIG_GLOBAL"], "/dev/null")
            self.assertNotIn("SSH_AUTH_SOCK", call.call_args_list[0].kwargs["env"])

    @unittest.skipIf(os.environ.get("_LOCAL_EXECUTOR_NESTED_VALIDATION") == "1",
                     "direct process supervision requires host process census")
    def test_bridge_owned_child_does_not_start_an_escaping_session(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve()
            code = (
                "import conversation_workflows as flow, sys; from pathlib import Path; "
                "p=Path(sys.argv[1]); print(flow.run_bounded("
                "[sys.executable,'-c','print(42)'],p,{'PATH':flow.SAFE_PATH},"
                "20,p/'out.log',own_group=False))"
            )
            result = subprocess.run([sys.executable, "-c", code, str(base)],
                cwd=SOURCE.parent, start_new_session=True, capture_output=True,
                text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("'process_group_verified': True", result.stdout)
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            with patch.object(flow.os, "getpgrp", return_value=-1):
                with self.assertRaisesRegex(flow.Refused, "process group"):
                    flow.run_bounded([sys.executable, "-c", "pass"], base, {}, 10,
                                     base / "out.log", own_group=False)

    @unittest.skipIf(os.environ.get("_LOCAL_EXECUTOR_NESTED_VALIDATION") == "1",
                     "direct process supervision requires host process census")
    def test_same_group_residual_and_timeout_are_killed_even_if_term_ignored(self):
        child = ("import os,signal,sys,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                 "open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(25)")
        parent = """import pathlib,subprocess,sys,time
p=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]])
while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.02)
time.sleep(float(sys.argv[3]))
"""
        for pause, timeout, message in ((".2", 20, "live process-group"),
                                        ("25", 8, "timed out")):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as d:
                base = Path(d).resolve()
                marker = base / "pid"
                with self.assertRaisesRegex(flow.Refused, message):
                    flow.run_bounded([sys.executable, "-c", parent, child, str(marker), pause],
                        base, {"PATH": flow.SAFE_PATH}, timeout, base / "out.log")
                pid = int(marker.read_text())
                row = flow.process_snapshot().get(pid)
                self.assertTrue(row is None or row[2].startswith("Z"), row)

    @unittest.skipIf(os.environ.get("_LOCAL_EXECUTOR_NESTED_VALIDATION") == "1",
                     "direct process supervision requires host process census")
    def test_observed_escape_holds_without_signalling_other_session(self):
        # The escaped fixture is self-limiting. Do not kill another process
        # group by PID guessing, even in the test cleanup.
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve()
            marker = base / "pid"
            child = ("import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); "
                     "time.sleep(6)")
            parent = """import pathlib,subprocess,sys,time
p=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]],start_new_session=True)
while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.02)
time.sleep(2)
"""
            try:
                with self.assertRaisesRegex(flow.Refused, "escaped the process group"):
                    flow.run_bounded([sys.executable, "-c", parent, child, str(marker)],
                        base, {"PATH": flow.SAFE_PATH}, 20, base / "out.log")
            finally:
                if marker.exists():
                    pid = int(marker.read_text())
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        row = flow.process_snapshot().get(pid)
                        if row is None or row[2].startswith("Z"):
                            break
                        time.sleep(.2)

    def test_darwin_empty_group_eperm_requires_residual_check_and_reap(self):
        from unittest.mock import Mock
        proc = Mock()
        with patch.object(flow.os, "killpg", side_effect=PermissionError), \
             patch.object(flow, "process_snapshot", return_value={}), \
             patch.object(flow.time, "sleep"):
            flow._stop_supervisor(proc, 123, True)
        proc.wait.assert_called_once_with(timeout=3)
        proc.kill.assert_not_called()

    def test_sandbox_is_not_a_host_wide_shell(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve()
            repo = base / "root/projects/llm-git-bridge"
            scratch = base / "scratch"
            profile = flow.profile(repo, scratch, base / "real-home")
            self.assertIn("(deny network*)", profile)
            self.assertIn("(deny file-write*)", profile)
            self.assertNotIn("allow network-", profile)
            self.assertNotIn('remote ip "*:', profile)
            self.assertIn('(subpath "' + str(scratch) + '")', profile)
            self.assertIn('(subpath "' + str(repo) + '")', profile)
            self.assertNotIn('(subpath "/")', profile)
            self.assertIn("deny file-read*", profile)

    def test_static_checks_parse_without_running_repo_source(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            for folder in ("src", "tests", "shell_bridge"):
                (repo / folder).mkdir()
            (repo / "src/example.py").write_text("x = 1\n")
            (repo / "shell_bridge/install.sh").write_text("#!/bin/bash\ntrue\n")
            result = flow.static_check(repo, "b" * 40)
            self.assertEqual(result["python_files_parsed"], 1)
            self.assertEqual(result["installer_syntax"], "passed")
            (repo / "src/example.py").write_text("def broken(:\n")
            with self.assertRaises(SyntaxError):
                flow.static_check(repo, "b" * 40)

    def test_tests_refuse_missing_seatbelt_without_unsandboxed_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(flow.sys, "platform", "linux"):
                with self.assertRaisesRegex(flow.Refused, "refusing unsandboxed"):
                    flow.run_tests("bridge-core-tests", Path(d), "c" * 40)

    @unittest.skipIf(os.environ.get("_LOCAL_EXECUTOR_NESTED_VALIDATION") == "1",
                     "direct process supervision requires host process census")
    def test_bounded_run_reports_nonzero_without_claiming_success(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            environment = {"PATH": flow.SAFE_PATH}
            output = flow.run_bounded(
                [sys.executable, "-c", "print('diagnostic'); raise SystemExit(5)"],
                base, environment, 10, base / "output.log")
            self.assertEqual(output["exit_code"], 5)
            self.assertFalse(output["passed"])
            self.assertTrue(output["process_group_verified"])
            self.assertFalse(output["arbitrary_descendant_containment_proven"])
            self.assertIn("diagnostic", output["tail"])
            self.assertLessEqual(output["log_bytes"], flow.MAX_LOG)

    def test_script_install_registration_is_opt_in(self):
        install = (SOURCE.parent / "install.sh").read_text("utf-8")
        self.assertIn('REGISTER_CONVERSATION_WORKFLOWS', install)
        self.assertIn('conversation_workflows.py', install)
        self.assertIn('cp "$SCRIPT_DIR/workspace_retirement.py" "$INSTALL_DIR/workspace_retirement.py"', install)
        self.assertIn("'workspace_retirement_sha256'", install)
        self.assertIn('refusing agent-writable helper registration', install)
        self.assertIn('"executable_sha256":hashlib.sha256(executable.read_bytes())', install)


    def test_runtime_status_never_runs_package_manager_or_returns_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.object(flow.sys, "platform", "darwin"), \
                 patch.object(flow, "trusted_binary", return_value=None) as binary, \
                 patch.object(flow.subprocess, "run") as run:
                report = flow.runtime_status(root)
            run.assert_not_called()
            self.assertFalse(report["mutations_performed"])
            self.assertFalse(report["package_manager_executed"])
            self.assertFalse(any(report["fixed_tool_prerequisites"].values()))
            self.assertGreaterEqual(binary.call_count, 5)
            self.assertNotIn(str(root), str(report))

    def test_config_status_rejects_tampered_manifest_and_redacts_private_fields(self):
        import hashlib
        import json
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home / "repos"
            root.mkdir()
            commit = "a" * 40
            install = home / ".local/share/local-executor-bridge-releases" / commit
            install.mkdir(parents=True)
            helper = install / "conversation_workflows.py"
            helper.write_text("fixed")
            config_dir = home / ".config/local-executor-bridge-releases" / commit
            config_dir.mkdir(parents=True)
            state = home / ".local/state/chatgpt-shell-bridge"
            state.mkdir(parents=True)
            def write(path, value):
                raw = json.dumps(value).encode()
                path.write_bytes(raw)
                path.chmod(0o600)
                return hashlib.sha256(raw).hexdigest()
            helper_digest = hashlib.sha256(helper.read_bytes()).hexdigest()
            cfg = {"allowed_root": str(root), "state_dir": str(state), "remote": "SECRET",
                   "trusted_operations": {"conversation-workflows": {
                       "executable": str(helper), "permitted_roots": [str(root)],
                       "permitted_actions": list(flow.ACTIONS), "executable_sha256": helper_digest}}}
            digest = write(config_dir / "config.json", cfg)
            manifest_digest = write(install / "install-manifest.json", {
                "source_commit": commit, "config_sha256": digest,
                "conversation_workflows_sha256": helper_digest})
            write(state / "health.json", {"build_source_commit": commit,
                  "build_manifest_sha256": manifest_digest, "build_code_integrity": "matches_manifest"})
            with patch.object(flow.Path, "home", return_value=home), patch.object(flow, "__file__", str(helper)):
                report = flow.config_status(root)
                self.assertTrue(report["configuration_matches_manifest"])
                self.assertNotIn("SECRET", str(report))
                self.assertNotIn(str(home), str(report))
                cfg["remote"] = "changed"
                write(config_dir / "config.json", cfg)
                with self.assertRaisesRegex(flow.Refused, "configuration identity mismatch"):
                    flow.config_status(root)

if __name__ == "__main__":
    unittest.main()
