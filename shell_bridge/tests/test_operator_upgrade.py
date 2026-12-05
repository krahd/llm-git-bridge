"""Focused tests for the operator-facing upgrade entrypoint (no installation)."""
import hashlib
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "upgrade.sh"
COMMIT = "a" * 40
SOURCE = SCRIPT.read_text()
PY = SOURCE.split("# BEGIN UPGRADE PYTHON\n", 1)[1].split("# END UPGRADE PYTHON", 1)[0]
NS = {"__name__": "test_upgrade"}
exec(compile(PY, str(SCRIPT), "exec"), NS)


class UpgradeTests(unittest.TestCase):
    def test_shell_and_python_compile_and_executable(self):
        subprocess.run(["/bin/bash", "-n", str(SCRIPT)], check=True)
        self.assertTrue(SCRIPT.stat().st_mode & 0o111)
        self.assertNotIn("\x00", SOURCE)
        self.assertNotIn("g merge ", SOURCE)
        self.assertNotIn("g fetch ", SOURCE)

    def fixture(self, *, main=COMMIT, conclusion="success", missing=None):
        def fetch(path):
            if path == "/git/ref/heads/main":
                return {"object": {"sha": main}}
            if "/workflows/" in path:
                return {"workflow_runs": [{"head_sha": COMMIT, "head_branch": "main",
                    "event": "push", "status": "completed", "conclusion": conclusion,
                    "id": 12, "run_attempt": 2}]}
            self.assertEqual(path, "/actions/runs/12/attempts/2/jobs?per_page=100")
            return {"jobs": [{"name": name, "status": "completed", "conclusion": "success"}
                             for name in NS["REQUIRED_JOBS"] if name != missing]}
        return fetch

    def test_exact_main_all_jobs_pass(self):
        NS["qualified"](COMMIT, self.fixture())

    def test_stale_pending_or_missing_job_refused(self):
        for fetch in (self.fixture(main="b"*40), self.fixture(conclusion=None),
                      self.fixture(missing="bridge-v6-regressions"),
                      self.fixture(missing="maintenance-bootstrap-artifact"),
                      self.fixture(missing="deployment-rehearsal (3.11)"),
                      self.fixture(missing="deployment-rehearsal (3.13)")):
            with self.assertRaises(NS["Hold"]):
                NS["qualified"](COMMIT, fetch)

    def test_newer_failed_run_cannot_reuse_old_success(self):
        fixture = self.fixture()
        def fetch(path):
            result = fixture(path)
            if "workflow_runs" in result:
                result["workflow_runs"].append(dict(result["workflow_runs"][0], id=13,
                                                     conclusion="failure"))
            return result
        with self.assertRaisesRegex(NS["Hold"], "Latest exact-main"):
            NS["qualified"](COMMIT, fetch)

    def test_bootstrap_bytes_verified_before_compile(self):
        raw = b"def execute(commit):\n    pass\n"
        sha = hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
        entry = {"type":"file", "path":"shell_bridge/operator_bootstrap.py", "sha":sha}
        with patch.object(subprocess, "check_output", return_value=raw):
            self.assertIsNotNone(NS["verified_bootstrap"](COMMIT, lambda path: entry))
        with patch.object(subprocess, "check_output", return_value=raw+b"#modified"):
            with self.assertRaisesRegex(NS["Hold"], "blob"):
                NS["verified_bootstrap"](COMMIT, lambda path: entry)

    def test_curl_uses_system_tls_no_redirect_and_bounded(self):
        with patch.object(subprocess, "check_output", return_value=b"{}") as run:
            NS["get"]("/git/ref/heads/main")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["/usr/bin/curl", "-q"])
        self.assertNotIn("--insecure", argv)
        self.assertNotIn("--location", argv)
        self.assertIn("--max-time", argv)


if __name__ == "__main__":
    unittest.main()
