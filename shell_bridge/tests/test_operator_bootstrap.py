import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, mock_open
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("operator_bootstrap", ROOT / "operator_bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


class BootstrapTests(unittest.TestCase):
    def test_pinned_artifact_shell_and_embedded_python(self):
        command = bootstrap.render_command("a" * 40, (ROOT / "operator_bootstrap.py").read_text())
        self.assertIn(b"a" * 40, command)
        self.assertIn(b"--expected", command)
        self.assertNotIn(b"migrate-reviewed", command)
        self.assertNotIn(b"launchctl bootstrap", command)
        cp = subprocess.run(["/bin/bash", "-n"], input=command, capture_output=True)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        embedded = command.split(b"<<'BRIDGE_BOOTSTRAP_PY'\n", 1)[1].split(b"\nBRIDGE_BOOTSTRAP_PY\n", 1)[0]
        compile(embedded, "embedded", "exec")

    def test_invalid_commit_and_source_boundary_refused(self):
        with self.assertRaises(bootstrap.Hold):
            bootstrap.render_command("main", "")
        with self.assertRaises(bootstrap.Hold):
            bootstrap.render_command("a" * 40, "unbounded")

    def test_package_exact_checkout_and_executable_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.zip"
            with patch.object(bootstrap.subprocess, "check_output", return_value="a" * 40 + "\n"):
                bootstrap.package("a" * 40, path)
            with zipfile.ZipFile(path) as z:
                item = z.getinfo("Stage Bridge Update.command")
                self.assertEqual(item.create_system, 3)
                self.assertEqual((item.external_attr >> 16) & 0o777, 0o700)
                self.assertIn(b"a" * 40, z.read(item))
            with patch.object(bootstrap.subprocess, "check_output", return_value="b" * 40 + "\n"):
                with self.assertRaises(bootstrap.Hold):
                    bootstrap.package("a" * 40, Path(tmp) / "wrong.zip")

    def test_reject_non_mac_before_preflight(self):
        with patch.object(bootstrap.sys, "platform", "linux"), patch.object(bootstrap, "preflight") as p:
            with self.assertRaises(bootstrap.Hold):
                bootstrap.execute("a" * 40)
            p.assert_not_called()

    def test_stale_main_does_not_checkout_or_stage(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home / "repos"
            root.mkdir()
            with patch.object(bootstrap.sys, "platform", "darwin"), \
                 patch.object(bootstrap.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))), \
                 patch.object(bootstrap, "preflight", return_value=(root, Path("/usr/bin/python3"))), \
                 patch("builtins.open", mock_open(read_data="STAGE\n")), \
                 patch.object(bootstrap.subprocess, "run", side_effect=[
                     SimpleNamespace(returncode=0, stdout=""),
                     SimpleNamespace(returncode=0, stdout="b" * 40)]) as run:
                with self.assertRaisesRegex(bootstrap.Hold, "canonical main moved"):
                    bootstrap.execute("a" * 40)
                self.assertEqual(run.call_count, 2)
                self.assertIn("clone", run.call_args_list[0].args[0])
                self.assertNotIn("checkout", run.call_args_list[1].args[0])
