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
    def test_no_user_supplied_shell_or_paths_and_fixed_action_set(self):
        self.assertEqual(set(flow.ACTIONS), {
            "bridge-health", "bridge-disk", "bridge-worktrees",
            "bridge-core-tests", "bridge-mac-smoke", "bridge-static"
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


if __name__ == "__main__":
    unittest.main()
