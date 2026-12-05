"""Operator retirement console: isolated metadata selection and handoff."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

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
        self.write(dict(self.job, changed=True))
        with patch.object(console.w,"gc_jobs") as gc:
            with self.assertRaisesRegex(console.v6.Hold,"metadata changed"):
                console.retire_selected({"allowed_root":str(self.root)},self.state,selected)
            gc.assert_not_called()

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

    def test_installer_and_ui_use_fixed_manifest_bound_local_launcher(self):
        installer=(ROOT/"install.sh").read_text()
        app=(ROOT/"maintenance_app.swift").read_text()
        self.assertIn("retirement_launcher_sha256",installer)
        self.assertIn("operator_retirement_sha256",installer)
        self.assertIn("Retire One Workspace.command",installer)
        self.assertIn("activateFileViewerSelecting([launcher])",app)
        self.assertNotIn("launchctl bootout",app)
        self.assertNotIn("workspace.py gc",app)


if __name__ == "__main__":
    unittest.main()
