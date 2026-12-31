"""Safety regressions for operator-only exact-job worktree lifecycle cleanup."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workspace as w
import workspace_retirement as ret
import v6_consolidate as v6


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, check=True)


class RetireTests(unittest.TestCase):
    def setUp(self):
        # Disposable tests may exercise Git removal but never lock the real
        # operator vault or inspect the actual production journal.
        guard = patch.object(ret, "_operator_mutation", side_effect=lambda *a: nullcontext(
            (lambda: {"fixture_hold": "exact"}) if len(a) == 3 and a[2] else None))
        quiet = patch.object(ret, "_check_quiescent_state")
        guard.start(); quiet.start()
        self.addCleanup(guard.stop); self.addCleanup(quiet.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.seed = self.root / "seed"
        self.origin = self.root / "origin.git"
        self.repo = self.root / "repos" / "repo"
        self.repo.parent.mkdir()
        self.state = self.root / "state"
        run("git", "init", "-q", "-b", "main", str(self.seed))
        run("git", "-C", str(self.seed), "config", "user.name", "Test")
        run("git", "-C", str(self.seed), "config", "user.email", "test@example.invalid")
        (self.seed / ".bridge").mkdir()
        (self.seed / ".bridge" / "validation.json").write_text('{"schema":1,"command":"git diff --cached --check"}\n')
        (self.seed / "file.txt").write_text("first\n")
        run("git", "-C", str(self.seed), "add", ".")
        run("git", "-C", str(self.seed), "commit", "-qm", "first")
        run("git", "clone", "-q", "--bare", str(self.seed), str(self.origin))
        run("git", "clone", "-q", str(self.origin), str(self.repo))
        run("git", "-C", str(self.repo), "config", "user.name", "Test")
        run("git", "-C", str(self.repo), "config", "user.email", "test@example.invalid")
        self.job = w.create_job(argparse.Namespace(state_dir=str(self.state), repo=str(self.repo),
                resource="paper:one", remote="origin", target="main", job_id="single-retire-001",
                worktree_root=None, push_initial=True))
        self.wt = Path(self.job["worktree"])
        (self.wt / "file.txt").write_text("second\n")
        w.exec_job(argparse.Namespace(state_dir=str(self.state),job=self.job["job_id"],command="true",
                timeout=30,shell="/bin/bash",no_checkpoint=False,checkpoint_message=None))
        w.ready_job(argparse.Namespace(state_dir=str(self.state),job=self.job["job_id"],
                checkpoint=False,message=None))
        w.integrate_job(argparse.Namespace(state_dir=str(self.state),job=self.job["job_id"],
                message=None,validate=None,timeout=40,shell="/bin/bash"))
        self.job = w.load_job(self.state, self.job["job_id"])
        self.receipt = w._receipt_file(self.state, self.job["job_id"])
        self.assertTrue(self.receipt.exists())
        jobdata=json.loads(w.job_path(self.state,self.job["job_id"]).read_text())
        jobdata["integrated_at"]="2000-01-01T00:00:00Z"
        w.job_path(self.state,self.job["job_id"]).write_text(json.dumps(jobdata))

    def tearDown(self):
        self.tmp.cleanup()

    def _menu_pass(self, authorize=lambda: None, recheck=lambda: {"nonce": "fixed"}):
        import operator_retirement as menu
        from unittest.mock import MagicMock
        # Mirror the production layout where the journal is outside the repository root.
        home = self.root
        ctl = MagicMock(home=home, root=self.repo.parent, state=self.state, cfg=self._identity())
        ctl.read_operation.return_value = None, {}, False
        (menu.stage.operator_parent(ctl.home) / "worktree-maintenance").mkdir(exist_ok=True)
        # Use a local bare remote for real ls-remote, fetch, ancestry and receipt checks.
        import re
        with patch.dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1"), \
             patch.object(menu, "GITHUB_ORIGIN", re.compile(re.escape(str(self.origin)))), \
             patch.object(ret, "_check_handles"), \
             patch.object(menu, "_with_idle_pause", side_effect=lambda ctl, fn: fn(recheck)):
            return menu.automatic_pass(ctl, authorize)

    def _old_workspace(self, *, changed=False, link_only=False, state="active", idle=False):
        import hashlib
        import operator_retirement as menu

        # Leave the unrelated integrated fixture inside its retention window.
        w.atomic_json(w.job_path(self.state, self.job["job_id"]), self.job)
        job = w.create_job(argparse.Namespace(state_dir=str(self.state), repo=str(self.repo),
            resource="paper:old", remote="origin", target="main", job_id="old-job",
            worktree_root=None, push_initial=True))
        wt = Path(job["worktree"])
        if changed:
            (wt / "file.txt").write_text("historical work\n")
            w._checkpoint(self.state, job, "deliver old work")
            if link_only:
                w.git(self.repo, "checkout", "-q", "--detach", job["base_commit"])
                w.git(self.repo, "merge", "--no-ff", "-s", "ours", job["branch"], "-m", "link old history")
                w.git(self.repo, "push", "origin", "HEAD:refs/heads/main")
            else:
                w.git(wt, "push", "origin", "HEAD:refs/heads/main")
        job.update(created_at="2000-01-01T00:00:00Z", updated_at="2000-01-01T00:00:01Z", state=state)
        path = w.job_path(self.state, job["job_id"])
        w.atomic_json(path, job)
        for directory in (wt, Path(w.git(wt, "rev-parse", "--absolute-git-dir").stdout.strip())):
            for f in [directory, *directory.rglob("*")]:
                os.utime(f, (950000000, 950000000))
        selected = menu.stage.operator_parent(self.root) / "worktree-maintenance/historical-selection.json"
        selected.parent.mkdir(mode=0o700, exist_ok=True)
        raw = menu.historical_selection_bytes(
            self._identity(), {job["job_id"]: hashlib.sha256(path.read_bytes()).hexdigest()},
            allow_idle_duplicates=idle)
        w.atomic_json(selected, json.loads(raw))
        return wt, path, selected

    def _checkout_review(self, state):
        import operator_retirement as menu
        wt, path, previous = self._old_workspace(changed=True, state=state)
        job = json.loads(path.read_text())
        # The only remote copy of this commit is the job branch.
        w.git(self.repo, "push", "--force", "origin", job["base_commit"] + ":refs/heads/main")
        job["last_error"] = "validation failed"
        if state == "conflicted":
            job["overlap_paths"] = ["file.txt"]
        w.atomic_json(path, job)
        previous.unlink()
        selected = previous.with_name("checkout-selection.json")
        raw = menu.checkout_selection_bytes(
            self._identity(), {"old-job": v6.sha256(path.read_bytes())})
        w.atomic_json(selected, json.loads(raw))
        return wt, path, selected

    def test_checkout_only_releases_clean_conflict_without_claiming_delivery(self):
        wt, path, selected = self._checkout_review("conflicted")
        before = json.loads(path.read_text())
        result = self._menu_pass()
        self.assertIn("Retired worktree", result["summary"])
        self.assertFalse(result["continue_cleanup"])
        self.assertFalse(wt.exists())
        after = json.loads(path.read_text())
        proof = after["retirement_audit"]["historical_release"]
        self.assertEqual(proof["reason"], "branch_preserved")
        self.assertEqual(proof["previous_state"], "conflicted")
        self.assertEqual(proof["main"], before["base_commit"])
        self.assertEqual(after["last_error"], before["last_error"])
        self.assertEqual(after["overlap_paths"], before["overlap_paths"])
        self.assertIsNone(after["integration_commit"])
        self.assertFalse(w._receipt_file(self.state, "old-job").exists())
        w._verify_remote_branch(self.repo, str(self.origin), before["branch"], before["last_checkpoint"])

    def test_checkout_only_interrupted_job_honors_revocation_and_expiry(self):
        wt, path, selected = self._checkout_review("interrupted")
        doc = json.loads(selected.read_text())
        w.atomic_json(selected, dict(doc, created=1))
        self.assertIn("No eligible", self._menu_pass()["summary"])
        w.atomic_json(selected, doc)
        def revoke():
            selected.unlink()
            return {}
        self.assertIn("selection revoked", self._menu_pass(recheck=revoke)["summary"])
        self.assertTrue(wt.is_dir())
        self.assertNotIn("retirement_intent", json.loads(path.read_text()))

    def test_checkout_only_failed_job_kept_after_late_write(self):
        wt, path, selected = self._checkout_review("failed")
        def change():
            (wt / "new.txt").write_text("unique")
            return {}
        self.assertIn("Kept", self._menu_pass(recheck=change)["summary"])
        self.assertEqual((wt / "new.txt").read_text(), "unique")

    def test_checkout_only_stale_branch_preserved(self):
        wt, path, selected = self._checkout_review("active")
        job = json.loads(path.read_text())
        w.git(self.repo, "push", "origin", "--delete", job["branch"])
        self.assertIn("Kept", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())

    def test_checkout_only_reflog_must_be_preserved_on_branch(self):
        wt, path, selected = self._checkout_review("ready")
        log = Path(w.git(wt, "rev-parse", "--absolute-git-dir").stdout.strip()) / "logs/HEAD"
        saved = log.read_bytes()
        def add_entry(oid):
            log.write_bytes(saved + (oid + " " + oid + " checkout\n").encode())
            os.utime(log, (950000000, 950000000))
        add_entry("b" * 40)
        self.assertIn("additional local reflog", self._menu_pass()["summary"])
        add_entry(w.git(wt, "rev-parse", "HEAD~2").stdout.strip())
        self.assertIn("Retired worktree", self._menu_pass()["summary"])

    def _bytecode_checkout(self):
        wt, path, selected = self._checkout_review("interrupted")
        (self.repo / ".git/info/exclude").write_text("*.pyc\n")
        file = wt / "__pycache__/old.cpython-311.pyc"
        file.parent.mkdir()
        data = b"xx\r\n" + bytes(20)
        file.write_bytes(data)
        for f in (file, file.parent, wt):
            os.utime(f, (950000000, 950000000))
        return wt, path, selected, file, data

    def test_checkout_only_archives_ignored_bytecode_as_opaque_bytes(self):
        wt, path, selected, file, data = self._bytecode_checkout()
        self.assertIn("Retired worktree", self._menu_pass()["summary"])
        proof = json.loads(path.read_bytes())["retirement_audit"]["historical_release"]
        archive = selected.parent / ("bytecode-" + proof["cache_sha256"] + ".json")
        self.assertEqual(v6.sha256(archive.read_bytes()), proof["cache_sha256"])
        self.assertEqual(bytes.fromhex(json.loads(archive.read_bytes())[str(file.relative_to(wt))]), data)
        self.assertFalse(wt.exists())

    def test_checkout_only_preserves_source_on_archive_failure(self):
        wt, path, selected, file, data = self._bytecode_checkout()
        with patch("operator_retirement._save_cache", side_effect=OSError("disk full")):
            self.assertIn("disk full", self._menu_pass()["summary"])
        self.assertEqual(file.read_bytes(), data)
        self.assertNotIn("retirement_intent", json.loads(path.read_bytes()))

    def _review_fixture(self):
        import operator_retirement as menu
        from types import SimpleNamespace
        import re
        wt, job, previous = self._old_workspace(changed=True, state="interrupted")
        previous.unlink()
        for guard in (patch.object(menu, "GITHUB_ORIGIN", re.compile(re.escape(str(self.origin)))),
                      patch.dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")):
            guard.start()
            self.addCleanup(guard.stop)
        ctl = SimpleNamespace(home=self.root, root=self.repo.parent, state=self.state,
                              cfg=self._identity())
        row = dict(worktree=str(wt), repo=str(self.repo), job_id=wt.name,
                   head=w.git(wt, "rev-parse", "HEAD").stdout.strip())
        return menu, ctl, row, previous.with_name(menu._REVIEW_PLAN), job

    def _review_build(self):
        menu, ctl, row, grant, job = self._review_fixture()
        wt = Path(row["worktree"])
        with (self.repo / ".git/info/exclude").open("a") as stream:
            stream.write("/target/\n")
        rel = "target/debug/incremental/crate/example.o"
        src = wt / rel
        src.parent.mkdir(parents=True)
        (wt / "target/CACHEDIR.TAG").write_bytes(b"Signature: 8a477f597d28d172789f06886806bc55")
        src.write_bytes(b"binary")
        (src.parent / "other.o").write_bytes(b"unselected")
        os.utime(src, (950000000, 950000000))
        row.update(kind="build", files=[[rel, 6, menu.v6.sha256(b"binary"), ""]])
        key = menu.build_review(ctl, self.repo, wt, row["head"], row["files"])
        row.update(snapshot=menu._snapshot_id(key))
        menu._custody_write(grant, menu.review_plan_bytes(ctl.cfg, [row]))
        return src, grant.parent / ("build-" + row["snapshot"]), grant

    def test_reviewed_cmake_and_uv_evidence(self):
        menu, ctl, row, grant, job = self._review_fixture()
        wt = Path(row["worktree"])
        with (self.repo / ".git/info/exclude").open("a") as stream:
            stream.write("/build/\n/.uv-cache/\n/.venv/\n")
        target = "CMakeFiles/test.dir/asset.o"
        obj = "build/plugin-debug/" + target
        cached = ".uv-cache/archive-v0/example/file"
        kept = ".venv/lib/example/file"
        for rel in (obj, cached, kept):
            file = wt / rel
            file.parent.mkdir(parents=True)
            file.write_bytes(b"data")
            os.utime(file, (950000000, 950000000))
        tag = wt / ".uv-cache/CACHEDIR.TAG"
        tag.write_bytes(b"Signature: 8a477f597d28d172789f06886806bc55")
        script = (wt / obj).parent / "cmake_clean.cmake"
        script.write_text('file(REMOVE_RECURSE\n  "' + target + '"\n)\n')
        sha = menu.v6.sha256(b"data")
        files = [[obj, 4, sha, ""], [cached, 4, sha, kept]]
        self.assertEqual(len(menu.build_review(ctl, self.repo, wt, row["head"], files)["stamps"]), 2)
        (wt / kept).write_bytes(b"oops")
        with self.assertRaises(v6.Hold):
            menu.build_review(ctl, self.repo, wt, row["head"], files)
        script.write_text("file(REMOVE_RECURSE)\n")
        with self.assertRaises(v6.Hold):
            menu.build_review(ctl, self.repo, wt, row["head"], files[:1])

    def test_reviewed_cache_archive_round_trip_and_replay(self):
        import gzip
        src, dest, grant = self._review_build()
        self.assertIn("Archived", self._menu_pass()["summary"])
        self.assertFalse(src.exists())
        self.assertEqual((src.parent / "other.o").read_bytes(), b"unselected")
        self.assertEqual(gzip.decompress((dest / "0.gz").read_bytes()), b"binary")
        self.assertEqual(json.loads((dest / "complete.json").read_bytes())["files"], 1)
        src.write_bytes(b"new")
        self._menu_pass()
        self.assertEqual(src.read_bytes(), b"new")

    def test_reviewed_cache_changed_or_linked(self):
        src, dest, grant = self._review_build()
        src.rename(src.with_suffix(".keep"))
        src.symlink_to(src.with_suffix(".keep"))
        self.assertIn("held", self._menu_pass()["summary"])
        self.assertTrue(src.is_symlink())
        self.assertFalse(dest.exists())

    def test_reviewed_cache_revoke_at_drain(self):
        src, dest, grant = self._review_build()

        def revoke():
            grant.unlink()
            return {}
        self.assertIn("held", self._menu_pass(recheck=revoke)["summary"])
        self.assertEqual(src.read_bytes(), b"binary")
        self.assertFalse(dest.exists())

    def test_reviewed_cache_changed_during_archive(self):
        import operator_retirement as menu
        src, dest, grant = self._review_build()
        write = menu._custody_write

        def changed(path, data):
            write(path, data)
            if path.suffix == ".gz":
                src.write_bytes(b"unique")
        with patch.object(menu, "_custody_write", side_effect=changed):
            self.assertIn("held", self._menu_pass()["summary"])
        self.assertEqual(src.read_bytes(), b"unique")
        self.assertFalse((dest / "complete.json").exists())

    def test_reviewed_schedule_read_only_even_after_approval_expires(self):
        menu, ctl, row, grant, job = self._review_fixture()
        row.update(kind="recheck", due=1)
        raw = json.loads(menu.review_plan_bytes(ctl.cfg, [row]))
        raw["created"] = 1
        menu._custody_write(grant, json.dumps(raw).encode())
        before = job.read_bytes()
        self.assertIn("eligible_for_review", self._menu_pass()["summary"])
        self.assertTrue(Path(row["worktree"]).exists())
        self.assertEqual(job.read_bytes(), before)
        self.assertIsNone(menu._reviewed_pass(ctl, lambda: None))
        with self.assertRaises(v6.Hold):
            menu.review_plan_bytes(ctl.cfg, [dict(row, snapshot="f"*64)])

    def test_reviewed_schedule_waits_for_latest_activity(self):
        menu, ctl, row, grant, job = self._review_fixture()
        now = int(menu.time.time())
        row.update(kind="recheck", due=now + 100)
        menu._custody_write(grant, menu.review_plan_bytes(ctl.cfg, [row]))
        self.assertIsNone(menu._reviewed_pass(ctl, lambda: None))
        src = Path(row["worktree"]) / "notes"
        src.write_bytes(b"unique")
        with patch.object(menu.time, "time", return_value=now + 120):
            self.assertIn("deferred", self._menu_pass()["summary"])
            self.assertIsNone(menu._reviewed_pass(ctl, lambda: None))
        receipt = json.loads(next(grant.parent.glob("recheck-*.json")).read_bytes())
        self.assertGreaterEqual(receipt["next_due"], now + 30 * 86400)
        self.assertEqual(src.read_bytes(), b"unique")

    def test_reviewed_relocation_preserves_old_pointer(self):
        menu, ctl, row, grant, job = self._review_fixture()
        wt = Path(row["worktree"])
        original = (wt / ".git").read_bytes()
        data = json.loads(job.read_bytes())
        data["state"] = "integrated"
        w.atomic_json(job, data)
        repo = self.repo.parent / "projects" / self.repo.name
        repo.parent.mkdir()
        self.repo.rename(repo)
        key = menu.custody_review(ctl, repo, wt, wt.name, exception="relocated")[0]
        row.update(kind="relocated", repo=str(repo), snapshot=menu._snapshot_id(key))
        menu._custody_write(grant, menu.review_plan_bytes(ctl.cfg, [row]))
        self.assertIn("released", self._menu_pass()["summary"])
        dest = grant.parent / ("preserved-" + row["snapshot"])
        self.assertEqual((dest / "git-pointer").read_bytes(), original)
        self.assertEqual(json.loads(job.read_bytes())["repo"], str(self.repo))
        self.assertFalse(wt.exists())

    def test_reviewed_archived_child_requires_both_remote_tips(self):
        menu, ctl, row, grant, job = self._review_fixture()
        wt = Path(row["worktree"])
        branch = json.loads(job.read_bytes())["branch"]
        ref = "refs/heads/archive/recovery-20250101/" + branch
        (wt / "file.txt").write_text("extra work\n")
        w.git(wt, "commit", "-qam", "child")
        w.git(wt, "push", "origin", "HEAD:" + ref)
        for folder in (wt, Path(w.git(wt, "rev-parse", "--absolute-git-dir").stdout.strip())):
            for path in [folder, *folder.rglob("*")]:
                os.utime(path, (950000000, 950000000))
        key = menu.custody_review(ctl, self.repo, wt, wt.name, exception="archived", archive_ref=ref)[0]
        row.update(kind="archived", head=key["head"], snapshot=menu._snapshot_id(key), archive_ref=ref)
        menu._custody_write(grant, menu.review_plan_bytes(ctl.cfg, [row]))
        w.git(wt, "push", "origin", "HEAD:refs/heads/" + branch)
        self.assertIn("held", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())

    def _preservation_fixture(self, *, scratch=False):
        import operator_retirement as menu
        from types import SimpleNamespace
        import re
        wt, path, earlier = self._old_workspace(changed=True, state="interrupted")
        earlier.unlink()
        jid = "old-job"
        if scratch:
            wt = self.repo.parent / ".tmp-worktrees" / "scratch"
            wt.parent.mkdir()
            w.git(self.repo, "worktree", "add", "--detach", str(wt), w.JOB_BRANCH_PREFIX + jid)
            jid = None
        with (self.repo / ".git/info/exclude").open("a") as f:
            f.write("local.bin\n")
        (wt / "file.txt").write_bytes(b"staged")
        w.git(wt, "add", "file.txt")
        (wt / "file.txt").write_bytes(b"not yet staged")
        (wt / "local.bin").write_bytes(b"ignored")
        w.git(wt, "check-ignore", "local.bin")
        (wt / "notes").write_text("local note")
        (wt / "link").symlink_to("notes")
        admin = Path(w.git(wt, "rev-parse", "--absolute-git-dir").stdout.strip())
        if getattr(self, "_empty_head_log", False):
            (admin / "logs/HEAD").write_bytes(b"")
        for directory in (wt, admin):
            for f in [directory, *directory.rglob("*")]:
                os.utime(f, (950000000, 950000000), follow_symlinks=False)
        ctl = SimpleNamespace(home=self.root, root=self.repo.parent, state=self.state,
                              cfg=self._identity())
        guard = patch.object(menu, "GITHUB_ORIGIN", re.compile(re.escape(str(self.origin))))
        guard.start()
        self.addCleanup(guard.stop)
        git_env = patch.dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
        git_env.start()
        self.addCleanup(git_env.stop)
        key, inventory, _, _, objects = menu.custody_review(ctl, self.repo, wt, jid)
        self.assertIn(b"staged", objects.values())
        row = dict(repo=str(self.repo), worktree=str(wt), job_id=jid, snapshot=menu._snapshot_id(key))
        grant = earlier.with_name("preservation-selection.json")
        grant.write_bytes(menu.custody_selection_bytes(ctl.cfg, [row]))
        grant.chmod(0o600)
        return wt, path, grant, grant.parent / ("preserved-" + row["snapshot"])

    def test_preservation_custody_keeps_edits_index_links_and_ignored(self):
        wt, path, grant, archive = self._preservation_fixture()
        before = json.loads(path.read_bytes())
        self.assertIn("released old-job", self._menu_pass()["summary"])
        self.assertFalse(wt.exists())
        files = archive / "files"
        self.assertEqual((files / "file.txt").read_bytes(), b"not yet staged")
        self.assertEqual((files / "local.bin").read_bytes(), b"ignored")
        self.assertEqual((files / "notes").read_text(), "local note")
        self.assertTrue((files / "link").is_symlink())
        self.assertFalse((files / ".bridge/validation.json").exists())
        self.assertTrue((archive / "metadata/index").is_file())
        self.assertIn(b"staged", [p.read_bytes() for p in (archive / "objects").iterdir()])
        self.assertTrue((archive / "complete.json").is_file())
        self.assertEqual(json.loads(path.read_bytes())["state"], "retired")
        self.assertEqual(w.git(self.repo, "rev-parse", before["branch"]).stdout.strip(),
                         before["last_checkpoint"])
        self.assertIn("No eligible", self._menu_pass()["summary"])

    def test_preservation_custody_unlocked_scratch_detached_keeps_head(self):
        wt, path, grant, archive = self._preservation_fixture(scratch=True)
        before = path.read_bytes()
        self.assertIn("released scratch", self._menu_pass()["summary"])
        report = json.loads((archive / "complete.json").read_bytes())
        self.assertEqual(w.git(self.repo, "rev-parse", report["ref_prefix"] + report["head"])
                         .stdout.strip(), report["head"])
        self.assertEqual(path.read_bytes(), before)

    def test_preservation_custody_refuses_late_write(self):
        wt, path, grant, archive = self._preservation_fixture()
        def change():
            (wt / "notes").write_text("new user content")
            return {}
        self.assertIn("Kept", self._menu_pass(recheck=change)["summary"])
        self.assertEqual((wt / "notes").read_text(), "new user content")
        self.assertFalse(archive.exists())

    def test_preservation_custody_revoke_before_commit(self):
        wt, path, grant, archive = self._preservation_fixture()
        def revoke():
            grant.unlink()
            return {}
        self.assertIn("Kept", self._menu_pass(recheck=revoke)["summary"])
        self.assertTrue(wt.exists())
        self.assertFalse(archive.exists())

    def test_preservation_custody_no_replay_after_storage_error(self):
        wt, path, grant, archive = self._preservation_fixture()
        with patch("operator_retirement._custody_write", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(v6.Hold, "preservation evidence"):
                self._menu_pass()
        self.assertTrue(wt.is_dir())
        self.assertTrue(archive.is_dir())
        self.assertIn("No eligible", self._menu_pass()["summary"])

    def test_preservation_custody_moved_remote_is_not_delivery(self):
        wt, path, grant, archive = self._preservation_fixture()
        job = json.loads(path.read_bytes())
        w.git(self.repo, "push", "--force", "origin",
              job["base_commit"] + ":refs/heads/" + job["branch"])
        self.assertIn("Kept", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        self.assertFalse(archive.exists())

    def test_preservation_custody_interruption_after_rename_never_replays(self):
        wt, path, grant, archive = self._preservation_fixture()
        original = w.git
        def interrupt(repo, *args, **kwargs):
            if args[:2] == ("worktree", "unlock"):
                raise OSError("unavailable")
            return original(repo, *args, **kwargs)
        with patch.object(w, "git", side_effect=interrupt):
            with self.assertRaisesRegex(v6.Hold, "preservation evidence"):
                self._menu_pass()
        self.assertTrue((archive / "files/.bridge/validation.json").is_file())
        self.assertEqual((archive / "files/notes").read_text(), "local note")
        self.assertIn("retirement_intent", json.loads(path.read_bytes()))
        self.assertFalse((archive / "complete.json").exists())
        self.assertIn("No eligible", self._menu_pass()["summary"])

    def _pending_handover(self):
        import operator_retirement as menu
        wt, path, grant, archive = self._preservation_fixture()
        original = w.git
        def stop(repo, *args, **kwargs):
            if args[:2] == ("worktree", "unlock"):
                raise OSError("unavailable")
            return original(repo, *args, **kwargs)
        with patch.object(w, "git", side_effect=stop):
            with self.assertRaisesRegex(v6.Hold, "preservation evidence"):
                self._menu_pass()
        self.assertTrue((archive / "preservation-hold.json").is_file())
        self.assertIn("No eligible", self._menu_pass()["summary"])
        row = json.loads(grant.read_bytes())["rows"][0]
        row["handover"] = menu._snapshot_id([v6.sha256((archive / "intent.json").read_bytes()),
                                              v6.sha256(path.read_bytes())])
        grant.rename(grant.with_name("paused.json"))
        grant.write_bytes(menu.custody_selection_bytes(self._identity(), [row]))
        grant.chmod(0o600)
        return wt, path, grant, archive

    def test_preservation_custody_admin_case_requires_same_physical_parent(self):
        import operator_retirement as menu
        expected = self.repo / ".git/worktrees"
        self.assertTrue(menu._same_admin_parent(self.repo, expected / "record"))
        alternative = self.repo.with_name(self.repo.name.swapcase()) / ".git/worktrees"
        if alternative.exists():
            self.assertTrue(alternative.samefile(expected))
            self.assertTrue(menu._same_admin_parent(self.repo, alternative / "record"))
        else:
            alternative.mkdir(parents=True)
            self.assertFalse(menu._same_admin_parent(self.repo, alternative / "record"))
        self.assertTrue(expected.is_dir())
        with patch.object(Path, "samefile", return_value=False):
            self.assertFalse(menu._same_admin_parent(self.repo, expected / "record"))

    def test_preservation_custody_admin_refuses_redirected_directory(self):
        import operator_retirement as menu
        repo = self.root / "another"
        repo.mkdir()
        (repo / ".git").symlink_to(self.repo / ".git", target_is_directory=True)
        self.assertFalse(menu._same_admin_parent(repo, repo / ".git/worktrees/record"))

    def test_preservation_custody_verified_locked_handover(self):
        wt, path, grant, archive = self._pending_handover()
        before = (archive / "intent.json").read_bytes()
        self.assertIn("released old-job", self._menu_pass()["summary"])
        self.assertEqual(before, (archive / "intent.json").read_bytes())
        self.assertTrue((archive / "reconciliation.json").is_file())
        self.assertTrue((archive / "complete.json").is_file())
        self.assertEqual((archive / "files/file.txt").read_bytes(), b"not yet staged")
        self.assertFalse((archive / "files/.bridge/validation.json").exists())
        self.assertEqual(json.loads(path.read_bytes())["state"], "retired")
        self.assertIn("No eligible", self._menu_pass()["summary"])

    def test_preservation_custody_changed_handover_stops(self):
        wt, path, grant, archive = self._pending_handover()
        (archive / "files/notes").write_text("late edit")
        with self.assertRaisesRegex(v6.Hold, "preservation evidence"):
            self._menu_pass()
        self.assertTrue((archive / "recovery-hold.json").is_file())
        self.assertIn("No eligible", self._menu_pass()["summary"])
        self.assertEqual((archive / "files/notes").read_text(), "late edit")
        self.assertIn("locked", w.git(self.repo, "worktree", "list", "--porcelain").stdout)
        self.assertIn("retirement_intent", json.loads(path.read_bytes()))

    def test_preservation_custody_handover_refuses_reused_path(self):
        wt, path, grant, archive = self._pending_handover()
        wt.mkdir()
        (wt / "new").write_text("unrelated")
        with self.assertRaisesRegex(v6.Hold, "preservation evidence"):
            self._menu_pass()
        self.assertEqual((wt / "new").read_text(), "unrelated")
        self.assertTrue((archive / "files/.bridge/validation.json").is_file())
        self.assertFalse((archive / "reconciliation.json").exists())

    def test_preservation_custody_handover_refuses_modified_job(self):
        wt, path, grant, archive = self._pending_handover()
        job = json.loads(path.read_bytes())
        job["state"] = "integrated"
        w.save_job(self.state, job)
        with self.assertRaisesRegex(v6.Hold, "preservation evidence"):
            self._menu_pass()
        self.assertTrue((archive / "files/.bridge/validation.json").is_file())
        self.assertFalse((archive / "reconciliation.json").exists())

    def test_preservation_custody_waits_for_indexer_and_requires_clear_scan(self):
        import operator_retirement as menu
        with patch.object(ret, "_check_handles", side_effect=[
                w.WorkspaceError("busy"), w.WorkspaceError("busy"), None]) as check, \
             patch.object(menu.time, "sleep"):
            consent = Mock()
            self.assertTrue(menu._wait_for_readers(self.repo, consent))
            self.assertEqual(check.call_count, 3)
            self.assertEqual(consent.call_count, 4)
        with patch.object(ret, "_check_handles", side_effect=w.WorkspaceError("busy")), \
             patch.object(menu.time, "sleep"):
            with self.assertRaisesRegex(w.WorkspaceError, "busy"):
                menu._wait_for_readers(self.repo, consent)
            with self.assertRaisesRegex(v6.Hold, "revoked"):
                menu._wait_for_readers(self.repo, Mock(side_effect=v6.Hold("revoked")))

    def test_preservation_custody_handover_verifies_empty_reflog(self):
        import operator_quiescence as q
        with patch.object(self, "_empty_head_log", True, create=True):
            wt, path, grant, archive = self._pending_handover()
        log = archive / "metadata/logs-HEAD"
        self.assertEqual(log.read_bytes(), b"")
        with self.assertRaises(v6.Hold):
            q.private_read(log)
        self.assertIn("released old-job", self._menu_pass()["summary"])

    def test_preservation_custody_handover_requires_exact_retained_ctime(self):
        import operator_retirement as menu
        wt, path, grant, archive = self._pending_handover()
        note = archive / "files/notes"
        before = note.stat()
        note.chmod(0o400)
        note.chmod(before.st_mode & 0o777)
        record = json.loads((archive / "intent.json").read_bytes())
        fresh = ret.preservation_inventory(w, self.repo, archive / "files", record["evidence"]["head"])
        original = json.loads((archive / "inventory.json").read_bytes())
        self.assertNotEqual(original, fresh)
        row = json.loads(grant.read_bytes())["rows"][0]
        with self.assertRaises(v6.Hold):
            menu._retained_inventory_changes(original, fresh, row)
        row["retained_inventory"] = menu._snapshot_id(fresh)
        grant.write_bytes(menu.custody_selection_bytes(self._identity(), [row]))
        self.assertIn("released old-job", self._menu_pass()["summary"])
        decision = json.loads((archive / "reconciliation.json").read_bytes())
        self.assertEqual(decision["retained_ctime_ns"], {"notes": note.stat().st_ctime_ns})
        self.assertEqual(note.read_text(), "local note")

    def test_preservation_custody_rejects_changes_even_with_new_digest(self):
        import operator_retirement as menu
        import copy
        initial = {"paths": {"x": ["keep", "abc", list(range(10))],
                             "y": ["git", "abc", list(range(10))]},
                   "missing": [], "newest_ns": 42}
        for name, index in (("x", 1), ("x", 7), ("y", 8)):
            new = copy.deepcopy(initial)
            new["paths"][name][2][index] += 1
            row = {"handover": "a"*64, "retained_inventory": menu._snapshot_id(new)}
            with self.assertRaises(v6.Hold):
                menu._retained_inventory_changes(initial, new, row)

    def test_preservation_custody_lfs_requires_shared_content(self):
        import hashlib
        data = b"locally hydrated"
        digest = hashlib.sha256(data).hexdigest()
        pointer = (f"version https://git-lfs.github.com/spec/v1\n"
                   f"oid sha256:{digest}\nsize {len(data)}\n").encode()
        p = self.wt / "sample.bin"
        p.write_bytes(pointer)
        p.chmod(0o600)
        w.git(self.wt, "add", "sample.bin")
        w.git(self.wt, "commit", "-qm", "fixture pointer")
        head = w.git(self.wt, "rev-parse", "HEAD").stdout.strip()
        p.write_bytes(data)
        def review():
            return ret.preservation_inventory(w, self.repo, self.wt, head)
        self.assertEqual(review()["paths"][p.name][0], "keep")
        store = self.repo / ".git/lfs/objects" / digest[:2] / digest[2:4] / digest
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_bytes(data)
        self.assertEqual(review()["paths"][p.name][0], "lfs")
        store.write_bytes(b"x" * len(data))
        with self.assertRaisesRegex(w.WorkspaceError, "LFS payload"):
            review()

    def test_preservation_custody_keeps_new_bytes_even_after_handover(self):
        wt, path, grant, archive = self._preservation_fixture()
        discard = ret._discard_verified_copies
        def write_then_discard(workspace, root, inventory):
            (root / ".bridge/validation.json").write_text("new edit")
            return discard(workspace, root, inventory)
        with patch.object(ret, "_discard_verified_copies", side_effect=write_then_discard):
            self.assertIn("released", self._menu_pass()["summary"])
        self.assertEqual((archive / "files/.bridge/validation.json").read_text(), "new edit")

    def _identity(self):
        import operator_retirement as menu
        cfg = dict.fromkeys(menu.stage.IDENTITY, "fixture")
        cfg.update(state_dir=str(self.state), allowed_root=str(self.repo.parent))
        return cfg

    def _interrupted_checkout(self, checkout_only=False):
        import operator_retirement as menu
        from types import SimpleNamespace
        wt, path, selection = (self._checkout_review("failed") if checkout_only
                               else self._old_workspace(idle=True))
        original = w.git
        def interrupt(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                # Model Git dropping its registration with a nonempty folder
                # left behind by a concurrent Finder write. Only this fixture's
                # isolated disposable repository is touched.
                parked = self.root / "parked"
                wt.rename(parked)
                original(repo, "worktree", "prune", "--expire", "now")
                parked.rename(wt)
                (wt / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1fixture")
                raise w.WorkspaceError("interrupted")
            return original(repo, *args, **kwargs)
        with patch.object(w, "git", side_effect=interrupt):
            with self.assertRaisesRegex(v6.Hold, "interrupted worktree"):
                self._menu_pass()
        self.assertIn("retirement_intent", json.loads(path.read_text()))
        self.assertIn("No eligible", self._menu_pass()["summary"])
        ctl = SimpleNamespace(home=self.root, root=self.repo.parent, state=self.state,
                              cfg=self._identity())
        import re
        with patch.object(menu, "GITHUB_ORIGIN", re.compile(re.escape(str(self.origin)))), \
             patch.object(ret, "_check_handles"), patch.dict(os.environ, GIT_OPTIONAL_LOCKS="0"):
            raw = menu.archive_selection_bytes(ctl, "old-job")
        approval = selection.with_name("archive-selection.json")
        w.atomic_json(approval, json.loads(raw))
        return wt, path, approval

    def test_checkout_only_archive_retains_failure_after_partial_removal(self):
        wt, path, approval = self._interrupted_checkout(checkout_only=True)
        self.assertIn("Archived interrupted", self._menu_pass()["summary"])
        proof = json.loads(path.read_bytes())["retirement_audit"]["historical_release"]
        self.assertEqual(proof["reason"], "branch_preserved")
        self.assertEqual(proof["previous_state"], "failed")
        self.assertFalse(wt.exists())

    def test_history_archive_requires_separate_review_and_preserves_contents(self):
        wt, path, approval = self._interrupted_checkout()
        before = {p.name: p.read_bytes() for p in wt.iterdir() if p.is_file()}
        with patch.object(ret, "_remove_verified", side_effect=AssertionError("replayed removal")):
            self.assertIn("Archived interrupted", self._menu_pass()["summary"])
            self.assertIn("No eligible", self._menu_pass()["summary"])
        self.assertFalse(wt.exists())
        job = json.loads(path.read_text())
        self.assertEqual(job["state"], "retired")
        self.assertNotIn("retirement_intent", job)
        folder = Path(job["retirement_audit"]["recovery_directory"])
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertIn("retirement_intent", json.loads((folder / "review.json").read_text())["job"])
        self.assertEqual({p.name: p.read_bytes() for p in (folder / "checkout").iterdir()
                          if p.is_file()}, before)
        self.assertEqual(w.git(self.repo, "rev-parse", job["branch"]).stdout.strip(), job["last_checkpoint"])

    def test_history_archive_refuses_late_writes_and_revocation(self):
        wt, path, approval = self._interrupted_checkout()
        def late_write():
            (wt / "file.txt").write_text("unpublished")
            return {"nonce": "pause"}
        before = (wt / "file.txt").read_bytes()
        with self.assertRaisesRegex(v6.Hold, "unique recovery"):
            self._menu_pass(recheck=late_write)
        self.assertEqual((wt / "file.txt").read_text(), "unpublished")
        (wt / "file.txt").write_bytes(before)
        approval.unlink()
        self.assertIn("No eligible", self._menu_pass()["summary"])
        self.assertIn("retirement_intent", json.loads(path.read_text()))
        self.assertTrue(wt.is_dir())

    def test_history_archive_refuses_changed_pointer_or_nested_repo(self):
        wt, path, approval = self._interrupted_checkout()
        (wt / "nested/.git").mkdir(parents=True)
        with self.assertRaisesRegex(v6.Hold, "nested repository"):
            self._menu_pass()
        (wt / "nested/.git").rmdir()
        (wt / ".git").write_text("gitdir: /tmp/not-our-worktree\n")
        with self.assertRaisesRegex(v6.Hold, "unexpected Git pointer"):
            self._menu_pass()
        self.assertTrue(wt.exists())

    def test_history_archive_never_replays_existing_attempt(self):
        wt, path, approval = self._interrupted_checkout()
        data = json.loads(approval.read_text())
        destination = approval.parent / ("archive-" + data["job_sha256"])
        destination.mkdir(mode=0o700)
        (destination / "review.json").write_text("earlier attempt")
        with self.assertRaisesRegex(v6.Hold, "already attempted"):
            self._menu_pass()
        self.assertTrue(wt.is_dir())
        self.assertEqual((destination / "review.json").read_text(), "earlier attempt")
        w.atomic_json(approval, dict(data, created=1))
        self.assertIn("No eligible", self._menu_pass()["summary"])
        self.assertIn("retirement_intent", json.loads(path.read_text()))

    def test_history_archive_revocation_during_queue_census_stops_move(self):
        wt, path, approval = self._interrupted_checkout()
        def revoke():
            approval.unlink()
            return {"nonce": "fixed"}
        with self.assertRaisesRegex(v6.Hold, "approval revoked"):
            self._menu_pass(recheck=revoke)
        self.assertTrue(wt.exists())
        self.assertIn("retirement_intent", json.loads(path.read_text()))

    def test_history_direct_delivery_keeps_branches_without_fabricating_integration(self):
        wt, path, _ = self._old_workspace(changed=True)
        before = json.loads(path.read_text())
        self.assertIn("Retired worktree old-job", self._menu_pass()["summary"])
        job = json.loads(path.read_text())
        self.assertEqual(job["state"], "retired")
        self.assertIsNone(job["integration_commit"])
        self.assertFalse(w._receipt_file(self.state, "old-job").exists())
        proof = job["retirement_audit"]["historical_release"]
        self.assertEqual(proof["reason"], "direct_main_checkpoint")
        self.assertEqual(proof["previous_state"], "active")
        self.assertFalse(wt.exists())
        self.assertEqual(w.git(self.repo, "rev-parse", before["branch"]).stdout.strip(), before["last_checkpoint"])
        self.assertEqual(w._remote_ref(self.repo, "origin", before["branch"]), before["last_checkpoint"])
        args = argparse.Namespace(state_dir=str(self.state), job="old-job", repo=str(self.repo))
        for action in (w.exec_job, w.finish_job, w.ready_job, w.integrate_job, w.mark_reconciled):
            with self.assertRaisesRegex(w.WorkspaceError, "retired"):
                action(args)
        self.assertEqual(w.lifecycle_status(args)["released"], 1)

    def test_history_changed_remote_branch_keeps_checkout(self):
        wt, path, _ = self._old_workspace(idle=True)
        job = json.loads(path.read_text())
        w.git(self.repo, "push", "origin", "--delete", job["branch"])
        self.assertIn("Kept old-job", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        self.assertEqual(json.loads(path.read_text()), job)

    def test_history_final_lock_change_cannot_unlock_someone_elses_worktree(self):
        wt, path, _ = self._old_workspace(idle=True)
        def replace_lock():
            w.git(self.repo, "worktree", "unlock", str(wt))
            w.git(self.repo, "worktree", "lock", "--reason", "operator hold", str(wt))
            return {"nonce": "fixed"}
        self.assertIn("lock owner", self._menu_pass(recheck=replace_lock)["summary"])
        self.assertTrue(wt.exists())
        self.assertNotIn("retirement_intent", json.loads(path.read_text()))

    def test_history_side_parent_is_not_delivery(self):
        wt, path, _ = self._old_workspace(changed=True, link_only=True)
        self.assertIn("lacks direct delivery", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        self.assertEqual(json.loads(path.read_text())["state"], "active")

    def test_history_conflicts_stay_even_for_direct_checkpoint(self):
        wt, path, _ = self._old_workspace(changed=True, state="conflicted")
        self.assertIn("conflicted", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        self.assertEqual(json.loads(path.read_text())["state"], "conflicted")

    def test_history_idle_permission_cannot_override_failure_or_interruption(self):
        import hashlib
        wt, path, selected = self._old_workspace(idle=True, state="interrupted")
        self.assertIn("interrupted or failed", self._menu_pass()["summary"])
        w.atomic_json(path, dict(json.loads(path.read_text()), state="ready", last_error="command exited 1"))
        raw = json.loads(selected.read_text())
        raw["jobs"]["old-job"] = hashlib.sha256(path.read_bytes()).hexdigest()
        w.atomic_json(selected, raw)
        self.assertIn("interrupted or failed", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        self.assertNotIn("retirement_intent", json.loads(path.read_text()))

    def test_history_holds_replaced_repo_even_with_valid_job_digest(self):
        wt, path, _ = self._old_workspace(changed=True)
        with patch.object(w, "repo_root", return_value=self.seed):
            self.assertIn("historical repository changed", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        self.assertNotIn("retirement_intent", json.loads(path.read_text()))

    def test_idle_duplicate_needs_explicit_selection_and_stays_distinct(self):
        wt, path, selected = self._old_workspace(state="ready")
        self.assertIn("idle duplicate release not selected", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())
        w.atomic_json(selected, dict(json.loads(selected.read_text()), allow_idle_duplicates=True))
        self.assertIn("Retired worktree old-job", self._menu_pass()["summary"])
        job = json.loads(path.read_text())
        self.assertEqual(job["retirement_audit"]["historical_release"]["reason"], "idle_duplicate")
        self.assertIsNone(job["integration_commit"])
        self.assertFalse(wt.exists())

    def test_history_excludes_recent_activity_and_changed_selection(self):
        wt, path, selected = self._old_workspace(idle=True)
        (wt / "file.txt").touch()
        self.assertIn("recent file activity", self._menu_pass()["summary"])
        os.utime(wt / "file.txt", (950000000, 950000000))
        def revoke():
            selected.unlink()
            return {"nonce": "fixed"}
        self.assertIn("selection revoked", self._menu_pass(recheck=revoke)["summary"])
        self.assertTrue(wt.exists())
        self.assertNotIn("retirement_intent", json.loads(path.read_text()))

    def test_history_stale_expired_or_mismatched_scope_cannot_select_job(self):
        wt, path, selected = self._old_workspace(idle=True)
        raw = json.loads(selected.read_text())
        w.atomic_json(selected, dict(raw, identity={}))
        with self.assertRaises(v6.Hold):
            self._menu_pass()
        w.atomic_json(selected, dict(raw, created=1))
        self.assertIn("No eligible", self._menu_pass()["summary"])
        w.atomic_json(selected, raw)
        w.atomic_json(path, dict(json.loads(path.read_text()), resource="replacement"))
        self.assertIn("No eligible", self._menu_pass()["summary"])
        self.assertTrue(wt.exists())

    def test_menu_keeps_ignored_file_created_during_last_queue_check(self):
        (self.repo / ".git/info/exclude").write_text("late\n")
        def new_content():
            (self.wt / "late").write_text("local only")
            return {"nonce": "fixed"}
        self.assertIn("Kept", self._menu_pass(recheck=new_content)["summary"])
        self.assertEqual((self.wt / "late").read_text(), "local only")
        self.assertNotIn("retirement_intent", w.load_job(self.state, self.job["job_id"]))

    def test_apple_defaults_never_allow_unknown_origin_or_unexpected_helper(self):
        apple = "file:/Applications/Xcode.app/Contents/Developer/usr/share/git-core/gitconfig"
        with patch.object(ret.platform, "system", return_value="Darwin"):
            self.assertFalse(ret._apple_git_default("file:/tmp/gitconfig", "credential.helper", "osxkeychain"))
            self.assertFalse(ret._apple_git_default(apple, "credential.helper", "!custom"))
            self.assertFalse(ret._apple_git_default(apple, "core.hookspath", "hooks"))

    def test_menu_verifies_gitlinks_without_retiring_populated_submodules(self):
        link = self.wt / "empty-link"
        link.mkdir()
        w.git(self.wt, "update-index", "--add", "--cacheinfo",
              "160000," + self.job["base_commit"] + ",empty-link")
        w.git(self.wt, "commit", "-qm", "gitlink fixture")
        self.assertGreater(ret._check_checkout(w, self.repo, self.wt, automatic=True)["tracked"], 0)
        (link / "local").write_text("private data")
        with self.assertRaises(w.WorkspaceError):
            ret._check_checkout(w, self.repo, self.wt, automatic=True)

    def test_menu_disables_hooks_without_trusting_repository_commands(self):
        hook = self.repo / ".git/hooks/post-checkout"
        hook.write_text("#!/bin/sh\\nexit 1\\n")
        hook.chmod(0o700)
        with patch.dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath",
                        GIT_CONFIG_VALUE_0="/dev/null"):
            self.assertEqual(ret._git_bytes(self.wt, "rev-parse", "--git-path", "hooks").strip(),
                             b"/dev/null")
            ret._review_git_configuration(w, self.wt, self.root)
            w.git(self.repo, "config", "core.sshCommand", "unexpected")
            with self.assertRaises(w.WorkspaceError):
                ret._review_git_configuration(w, self.wt, self.root)

    def test_menu_cleanup_real_git_removal_retains_recovery_refs(self):
        result = self._menu_pass()
        self.assertIn("Retired worktree", result["summary"])
        self.assertFalse(self.wt.exists())
        self.assertTrue(self.receipt.is_file())
        self.assertTrue(w.load_job(self.state, self.job["job_id"])["worktree_released_at"])
        self.assertEqual(w.git(self.repo, "rev-parse", self.job["branch"]).stdout.strip(),
                         self.job["last_checkpoint"])
        self.assertEqual(w._remote_ref(self.repo, "origin", self.job["branch"]),
                         self.job["last_checkpoint"])

    def test_menu_revocation_before_removal_keeps_checkout(self):
        authorize = Mock(side_effect=[None, None, v6.Hold("consent withdrawn")])
        self.assertIn("consent withdrawn", self._menu_pass(authorize)["summary"])
        self.assertTrue(self.wt.exists())
        self.assertNotIn("retirement_intent", w.load_job(self.state, self.job["job_id"]))

    def test_menu_preserves_untracked_and_ignored_payloads(self):
        for name in ("untracked", "ignored"):
            path = self.wt / name
            path.write_text("unique")
            if name == "ignored":
                (self.repo / ".git/info/exclude").write_text("ignored\n")
            self.assertIn("Kept", self._menu_pass()["summary"])
            self.assertEqual(path.read_text(), "unique")
            path.unlink()

    def test_atomic_job_json_syncs_parent_directory(self):
        """A fsynced file without an fsynced rename is not a durable intent."""
        import stat
        observed = []
        original = os.fsync
        def spy(fd):
            observed.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return original(fd)
        target = self.state / "workspaces" / "jobs" / "sync-probe.json"
        with patch.object(w.os, "fsync", side_effect=spy):
            w.atomic_json(target, {"intent": "retiring"})
        self.assertEqual(json.loads(target.read_text()), {"intent": "retiring"})
        self.assertIn(False, observed)  # file fsync
        self.assertIn(True, observed)   # containing directory fsync

    def test_atomic_job_json_reports_ambiguous_directory_sync_failure(self):
        """Do not claim a durable intent if rename succeeded but dir sync failed."""
        import stat
        original = os.fsync
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("simulated directory fsync failure")
            return original(fd)
        target = self.state / "workspaces" / "jobs" / "sync-failure.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        with patch.object(w.os, "fsync", side_effect=fail_directory):
            with self.assertRaisesRegex(w.WorkspaceError, "durability is unverified"):
                w.atomic_json(target, {"intent": "retiring"})
        # After os.replace the file may be visible, but must not be reported durable.
        self.assertTrue(target.exists())

    def test_new_immutable_receipt_syncs_parent_directory(self):
        """A receipt must remain discoverable after power loss, not just fsync its bytes."""
        import stat
        observed = []
        original = os.fsync
        def spy(fd):
            observed.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return original(fd)
        job = dict(self.job)
        job["job_id"] = "receipt-directory-fsync"
        with patch.object(w.os, "fsync", side_effect=spy):
            w._write_terminal_receipt(
                self.state, job, policy_rev=job["base_commit"],
                policy_sha="f" * 64, candidate_tree=job["base_commit"])
        self.assertTrue(w._receipt_file(self.state, job["job_id"]).is_file())
        self.assertIn(False, observed)
        self.assertIn(True, observed)

    def test_immutable_receipt_directory_sync_error_is_not_success(self):
        """A visible but unpersisted receipt must not count as completed."""
        import stat
        original = os.fsync
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("simulated receipt directory sync failure")
            return original(fd)
        job = dict(self.job)
        job["job_id"] = "receipt-directory-failure"
        with patch.object(w.os, "fsync", side_effect=fail_directory):
            with self.assertRaisesRegex(w.WorkspaceError, "receipt durability is unverified"):
                w._write_terminal_receipt(
                    self.state, job, policy_rev=job["base_commit"],
                    policy_sha="f" * 64, candidate_tree=job["base_commit"])
        self.assertTrue(w._receipt_file(self.state, job["job_id"]).exists())

    def gc(self, **overrides):
        args=dict(state_dir=str(self.state),repo=str(self.repo),job=self.job["job_id"],
                  retention_days=14,allow_legacy=False,delete_remote_branch=False,
                  confirm_job=self.job["job_id"],enable_maintenance_gc=True)
        args.update(overrides)
        return w.gc_jobs(argparse.Namespace(**args))

    def test_native_review_digest_binds_exact_preservation_and_release(self):
        job = {"job_id":"exact", "last_remote_checkpoint":"a"*40,
               "integration_commit":"b"*40}
        repo = Path("/operator/repos/project")
        wt = repo / "checkout"
        identity = {"canonical_tip":"c"*40, "receipt_sha256":"d"*64}
        first = ret._native_review_digest(job, repo, wt, identity, "e"*64, "f"*40)
        self.assertEqual(first, ret._native_review_digest(job, repo, wt, identity, "e"*64, "f"*40))
        for changed in (
            ret._native_review_digest(job, repo, wt, {**identity,"canonical_tip":"0"*40}, "e"*64,"f"*40),
            ret._native_review_digest(job, repo, wt, identity,"0"*64,"f"*40),
            ret._native_review_digest(job, repo, wt, identity,"e"*64,"0"*40)):
            self.assertNotEqual(first["fingerprint"], changed["fingerprint"])

    def test_native_stale_review_refuses_before_intent_or_removal(self):
        digest = ret.hashlib.sha256(w.job_path(self.state,self.job["job_id"]).read_bytes()).hexdigest()
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"), \
             patch.object(ret, "_verify_native_selection"):
            with self.assertRaisesRegex(w.WorkspaceError, "native preservation review changed"):
                self.gc(confirm_job=None, interactive_confirm=True, native_review_sha256="0"*64,
                        expected_job_sha256=digest, expected_release_commit="a"*40,
                        allowed_root=str(self.root))
        self.assertTrue(self.wt.exists())
        self.assertFalse(w.load_job(self.state,self.job["job_id"]).get("retirement_intent"))

    def test_native_selected_metadata_is_rechecked_inside_job_lock(self):
        with patch.object(ret, "_require_operator"), \
             patch.object(ret, "_retire_locked") as retire:
            with self.assertRaisesRegex(w.WorkspaceError, "metadata changed under exact job lock"):
                self.gc(confirm_job=None, interactive_confirm=True,
                        expected_job_sha256="0"*64, expected_release_commit="a"*40,
                        allowed_root=str(self.root))
            retire.assert_not_called()
        self.assertTrue(self.wt.exists())

    def test_lifecycle_status_identifies_integrated_backlog(self):
        info=w.lifecycle_status(argparse.Namespace(state_dir=str(self.state),repo=str(self.repo)))
        self.assertEqual(info["integrated_retained"],1)
        self.assertEqual(info["retirement_eligible_by_age"],1)
        self.assertEqual(info["released"],0)
        self.assertTrue(self.wt.exists())

    def test_readonly_candidate_report_is_bounded_and_never_authorizes_gc(self):
        args = argparse.Namespace(state_dir=str(self.state), repo=str(self.repo),
                                  candidates=True, candidate_limit=10)
        report = w.lifecycle_status(args)
        self.assertEqual(report["candidate_total"], 1)
        self.assertFalse(report["candidates_truncated"])
        candidate = report["candidates"][0]
        self.assertEqual(candidate["job_id"], self.job["job_id"])
        self.assertTrue(candidate["receipt_present"])
        self.assertTrue(candidate["worktree_present"])
        self.assertFalse(candidate["preservation_verified"])
        self.assertFalse(candidate["retirement_authorized"])
        self.assertNotIn("worktree", candidate)
        self.assertTrue(self.wt.exists())

    def test_readonly_candidates_require_exact_repo_and_bounded_limit(self):
        no_repo = argparse.Namespace(state_dir=str(self.state), repo=None,
                                     candidates=True, candidate_limit=10)
        with self.assertRaisesRegex(w.WorkspaceError, "--repo is required"):
            w.lifecycle_status(no_repo)
        for limit in (0, 101, -1):
            args = argparse.Namespace(state_dir=str(self.state), repo=str(self.repo),
                                      candidates=True, candidate_limit=limit)
            with self.assertRaisesRegex(w.WorkspaceError, "candidate limit"):
                w.lifecycle_status(args)
        self.assertTrue(self.wt.exists())

    def test_remote_trusted_coordinator_exposes_inventory_but_not_gc(self):
        import importlib.util
        import types
        fake_ops=types.ModuleType("trusted_operations")
        fake_ops.TrustedOperationPolicyError=type("TrustedOperationPolicyError",(Exception,),{})
        fake_ops.registered_operation_from_config=lambda *a,**kw: None
        fake_ssh=types.ModuleType("ssh_pinned_helper")
        fake_ssh.SSHPolicyError=type("SSHPolicyError",(Exception,),{})
        fake_ssh.load_policy=lambda *a,**kw: None
        with patch.dict(sys.modules,{"trusted_operations":fake_ops,"ssh_pinned_helper":fake_ssh}):
            spec=importlib.util.spec_from_file_location("bridge_workspace_route_test",
                     Path(__file__).resolve().parents[1]/"bridge.py")
            module=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        base=f"python3 {module.WORKSPACE_COORDINATOR}"
        self.assertTrue(module._trusted_workspace_coordinator(
            base+f" lifecycle --repo {self.repo}",self.root,self.state))
        self.assertFalse(module._trusted_workspace_coordinator(
            base+f" gc --repo {self.repo} --job {self.job['job_id']} --enable-maintenance-gc",
            self.root,self.state))
        self.assertFalse(module._trusted_workspace_coordinator(
            base+" lifecycle --repo /tmp/outside-root",self.root,self.state))

    def test_lifecycle_reports_orphaned_registered_workspace_without_deleting(self):
        orphan=self.root/".worktrees"/self.job["repo_id"]/"orphan-from-crash"
        w.git(self.repo,"worktree","add","-b","ai/workspace/orphan-from-crash",str(orphan))
        report=w.lifecycle_status(argparse.Namespace(state_dir=str(self.state),repo=str(self.repo)))
        self.assertEqual(report["registered_workspace_worktrees"],2)
        self.assertEqual(report["registered_orphans"],1)
        self.assertEqual(report["registered_locked"],1)
        self.assertTrue(orphan.exists())

    def test_retire_requires_operator_terminal_even_with_consent(self):
        # The test must not depend on whether unittest was started in a real
        # Terminal (as on an operator Mac) or via captured CI output.
        with patch.object(ret.sys, "stdin", io.StringIO()):
            with self.assertRaisesRegex(w.WorkspaceError, "local interactive operator"):
                self.gc()
        self.assertTrue(self.wt.exists())

    def test_retire_refuses_loaded_bridge_even_with_interactive_terminal(self):
        # Independently prove the next fail-closed gate without depending on
        # the operator's real launchd state or stopping the production daemon.
        tty = Mock()
        tty.isatty.return_value = True
        with (
            patch.object(ret.sys, "stdin", tty),
            patch.object(ret.sys, "stdout", tty),
            patch.object(ret.platform, "system", return_value="Darwin"),
            patch.dict(os.environ, {"_LOCAL_EXECUTOR_NESTED_VALIDATION": ""}),
            patch.object(v6, "verify_operator_context"),
            patch.object(v6.Host, "launchctl_list",
                         return_value={"net.laurenzo.local-executor-bridge": 42}) as loaded,
        ):
            with self.assertRaisesRegex(w.WorkspaceError, "bridge LaunchAgent is loaded"):
                ret._require_operator(w)
            loaded.assert_called_once()
        self.assertTrue(self.wt.exists())

    def test_retire_exact_job_works_with_verified_disposable_git_repo(self):
        # Isolated test only: deliberately mock out the Mac-only operator gate.
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            result=self.gc()
        self.assertTrue(result[0]["retired"])
        self.assertFalse(self.wt.exists())
        self.assertTrue(self.receipt.exists())
        self.assertTrue(w.job_path(self.state,self.job["job_id"]).exists())
        self.assertTrue(w.load_job(self.state,self.job["job_id"])["worktree_released_at"])
        self.assertEqual(run("git","-C",str(self.repo),"rev-parse",self.job["branch"]).stdout.strip(),
                         self.job["last_checkpoint"])
        self.assertEqual(run("git","-C",str(self.repo),"ls-remote","origin",
                             f"refs/heads/{self.job['branch']}").stdout.split()[0],
                         self.job["last_checkpoint"])
        status=w.lifecycle_status(argparse.Namespace(state_dir=str(self.state),repo=str(self.repo)))
        self.assertEqual(status["released"],1)

    def test_retire_repeated_execution_does_not_delete_other_jobs(self):
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            self.gc()
            with self.assertRaisesRegex(w.WorkspaceError,"already released"):
                self.gc()
        self.assertTrue(self.receipt.exists())

    def test_malformed_exact_job_never_opens_a_lock_or_reads_metadata(self):
        with patch.object(ret, "_retirement_job_lock") as lock, patch.object(ret, "_load_exact_job") as load:
            for bad in ("../other", "a/b", "/tmp/file", "", "." * 129):
                with self.assertRaisesRegex(w.WorkspaceError, "exact safe"):
                    self.gc(job=bad, confirm_job=bad)
            lock.assert_not_called()
            load.assert_not_called()
        self.assertTrue(self.wt.exists())

    def test_symlinked_job_lock_and_metadata_refused_without_touching_target(self):
        lock = self.state / "workspaces/locks" / ("job-" + self.job["job_id"] + ".lock")
        protected = self.root / "protected"
        protected.write_text("preserve")
        lock.unlink(missing_ok=True)
        lock.symlink_to(protected)
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError, "cannot acquire exact"):
                self.gc()
        self.assertEqual(protected.read_text(),"preserve")
        lock.unlink()
        path = w.job_path(self.state,self.job["job_id"])
        original = path.read_bytes()
        path.unlink()
        target = self.root / "original-job.json"
        target.write_bytes(original)
        path.symlink_to(target)
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError, "retirement inspection failed"):
                self.gc()
        self.assertEqual(target.read_bytes(),original)
        self.assertTrue(self.wt.exists())

    def test_linked_receipt_is_not_preservation_evidence(self):
        original = self.receipt.read_bytes()
        target = self.root / "other-receipt"
        os.link(self.receipt,target)
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"unsafe retirement metadata"):
                self.gc()
        self.assertEqual(target.read_bytes(),original)
        self.assertTrue(self.wt.exists())

    def test_failed_launchctl_query_is_not_evidence_of_unloaded_service(self):
        tty = Mock()
        tty.isatty.return_value = True
        with patch.object(ret.sys, "stdin", tty), patch.object(ret.sys, "stdout", tty), \
             patch.object(ret.platform, "system", return_value="Darwin"), \
             patch.dict(os.environ, {}, clear=True), patch.object(v6, "verify_operator_context"), \
             patch.object(v6.Host, "launchctl_list", side_effect=v6.Hold("query failed")):
            with self.assertRaisesRegex(w.WorkspaceError, "cannot establish"):
                ret._require_operator(w)

    def test_interactive_confirmation_refuses_prefilled_consent(self):
        with self.assertRaisesRegex(w.WorkspaceError, "prefilled"):
            self.gc(interactive_confirm=True)
        self.assertTrue(self.wt.exists())

    def test_interactive_cancellation_preserves_checkout_and_intent_absence(self):
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"), \
             patch.object(ret, "_interactive_confirmation",
                          side_effect=w.WorkspaceError("operator cancelled")) as review:
            with self.assertRaisesRegex(w.WorkspaceError, "operator cancelled"):
                self.gc(interactive_confirm=True, confirm_job=None)
            review.assert_called_once()
        self.assertTrue(self.wt.exists())
        self.assertFalse(w.load_job(self.state,self.job["job_id"]).get("retirement_intent"))

    def test_interactive_review_cannot_reuse_changed_job_metadata(self):
        def alter(*args):
            job = w.load_job(self.state, self.job["job_id"])
            job["review_race"] = True
            w.save_job(self.state, job)
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"), \
             patch.object(ret, "_interactive_confirmation", side_effect=alter):
            with self.assertRaisesRegex(w.WorkspaceError, "identity changed"):
                self.gc(interactive_confirm=True, confirm_job=None)
        self.assertTrue(self.wt.exists())

    def test_interactive_review_cannot_reuse_changed_ignored_finder_content(self):
        common = Path(w.git(self.wt, "rev-parse", "--git-common-dir").stdout.strip())
        with (common / "info" / "exclude").open("a") as stream:
            stream.write("\n.DS_Store\n")
        finder = self.wt / ".DS_Store"
        finder.write_bytes(b"\x00\x00\x00\x01Bud1old")
        def alter(*args):
            finder.write_bytes(b"\x00\x00\x00\x01Bud1new")
        # LaunchServices can stamp com.apple.provenance on fixture files.
        # Exercise the byte race after a successful metadata inspection.
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"), \
             patch.object(ret, "_safe_finder_xattrs") as inspect_attrs, \
             patch.object(ret, "_interactive_confirmation", side_effect=alter):
            with self.assertRaisesRegex(w.WorkspaceError, "preservation evidence changed"):
                self.gc(interactive_confirm=True, confirm_job=None)
        self.assertEqual(inspect_attrs.call_count, 2)
        inspect_attrs.assert_called_with(w, finder)
        self.assertTrue(self.wt.exists())
        self.assertEqual(finder.read_bytes(), b"\x00\x00\x00\x01Bud1new")
        self.assertFalse(w.load_job(self.state, self.job["job_id"]).get("retirement_intent"))

    def test_unexpected_finder_attributes_refuse_retirement(self):
        common = Path(w.git(self.wt, "rev-parse", "--git-common-dir").stdout.strip())
        with (common / "info" / "exclude").open("a") as stream:
            stream.write("\n.DS_Store\n")
        finder = self.wt / ".DS_Store"
        finder.write_bytes(b"\x00\x00\x00\x01Bud1data")
        if sys.platform == "darwin":
            run("/usr/bin/xattr", "-w", "org.example.retirement-test", "preserve", str(finder))
        else:
            os.setxattr(finder, "user.retirement-test", b"preserve")
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"), \
             patch.object(ret, "_interactive_confirmation") as review:
            with self.assertRaisesRegex(w.WorkspaceError, "unexpected Finder metadata attributes"):
                self.gc(interactive_confirm=True, confirm_job=None)
        review.assert_not_called()
        self.assertEqual(finder.read_bytes(), b"\x00\x00\x00\x01Bud1data")
        self.assertFalse(w.load_job(self.state, self.job["job_id"]).get("retirement_intent"))

    def test_interactive_review_cannot_reuse_changed_receipt_bytes(self):
        def alter(*args):
            self.receipt.write_bytes(self.receipt.read_bytes() + b"\n")
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"), \
             patch.object(ret, "_interactive_confirmation", side_effect=alter):
            with self.assertRaisesRegex(w.WorkspaceError, "preservation evidence changed"):
                self.gc(interactive_confirm=True, confirm_job=None)
        self.assertTrue(self.wt.exists())
        self.assertFalse(w.load_job(self.state, self.job["job_id"]).get("retirement_intent"))

    def test_volume_measurement_does_not_claim_exclusive_recovered_bytes(self):
        self.assertEqual(ret._volume_measurement(100, 80)["available_delta_bytes"], -20)
        self.assertEqual(ret._volume_measurement(None, 80)["status"], "unavailable")
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"), \
             patch.object(ret,"_volume_available",side_effect=[100,150]):
            result=self.gc()[0]
        self.assertEqual(result["metadata"]["volume_measurement"]["available_delta_bytes"],50)
        self.assertIn("not_exclusive",result["metadata"]["volume_measurement"]["attribution"])

    def test_wrong_confirmation_cannot_delete(self):
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"confirm-job"):
                self.gc(confirm_job="anything-else")
        self.assertTrue(self.wt.exists())

    def test_never_remote_delete_including_explicit_request(self):
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"remote branch deletion prohibited"):
                self.gc(delete_remote_branch=True)
        self.assertTrue(self.wt.exists())

    def test_missing_receipt_fails_closed_even_if_integrated(self):
        self.receipt.unlink()
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"missing historical receipt"):
                self.gc()
        self.assertTrue(self.wt.exists())

    def test_modern_missing_receipt_refused_despite_legacy_optin(self):
        self.receipt.unlink()
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"modern integration unexpectedly missing"):
                self.gc(allow_legacy=True)
        self.assertTrue(self.wt.exists())

    def test_legacy_integrated_without_receipt_retires_in_one_verified_operation(self):
        """Use real legacy-format Git trailers, not a mock of remote proof."""
        run("git", "-C", str(self.repo), "pull", "-q", "--ff-only", "origin", "main")
        job = w.load_job(self.state, self.job["job_id"])
        message = ("Bridge-Job-ID: " + job["job_id"] + "\n" +
                   "Bridge-Resource: " + job["resource"] + "\n" +
                   "Bridge-Base: " + job["base_commit"] + "\n" +
                   "Bridge-Checkpoint: " + job["last_checkpoint"])
        run("git", "-C", str(self.repo), "commit", "-q", "--allow-empty",
            "-m", "Historical integration without policy trailers", "-m", message)
        run("git", "-C", str(self.repo), "push", "-q", "origin", "main")
        job["integration_commit"] = run("git", "-C", str(self.repo),
                                        "rev-parse", "HEAD").stdout.strip()
        w.save_job(self.state, job)
        self.receipt.unlink()
        with patch.object(ret, "_require_operator"), patch.object(ret, "_check_handles"):
            result = self.gc(allow_legacy=True)
        self.assertTrue(result[0]["retired"])
        self.assertFalse(self.wt.exists())
        self.assertFalse(self.receipt.exists())  # Never forge a legacy receipt.
        self.assertFalse(result[0]["receipt_kept"])  # Never claim a nonexistent receipt survived.
        self.assertTrue(w.load_job(self.state, self.job["job_id"])["worktree_released_at"])
        self.assertEqual(run("git", "-C", str(self.repo), "ls-remote", "origin",
                             f"refs/heads/{job['branch']}").stdout.split()[0],
                         job["last_checkpoint"])

    def test_malformed_receipt_hard_blocker(self):
        self.receipt.write_text("this is not JSON")
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"invalid immutable integration receipt"):
                self.gc(allow_legacy=True)
        self.assertTrue(self.wt.exists())

    def test_ignored_file_preserved(self):
        (self.wt/".gitignore").write_text("secret.bin\n")
        (self.wt/"secret.bin").write_bytes(b"unrecorded")
        # .gitignore itself is untracked, which must already be sufficient.
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"dirty tracked or untracked"):
                self.gc()
        self.assertTrue((self.wt/"secret.bin").exists())

    def test_ignored_payload_in_existing_ignored_directory_preserved(self):
        (self.wt/"__pycache__").mkdir()
        (self.wt/"__pycache__"/"unique.wav").write_bytes(b"unique")
        # Ignore via .git/info/exclude so the worktree remains clean.
        common = Path(w.git(self.wt,"rev-parse","--git-common-dir").stdout.strip())
        with (common/"info"/"exclude").open("a") as out: out.write("\n__pycache__/\n")
        self.assertFalse(w._dirty(self.wt))
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"unexpected ignored content"):
                self.gc()
        self.assertTrue((self.wt/"__pycache__"/"unique.wav").exists())

    def test_integrated_but_later_committed_unintegrated_change_kept(self):
        (self.wt/"another.txt").write_text("never integrated")
        run("git","-C",str(self.wt),"add","another.txt")
        run("git","-C",str(self.wt),"commit","-qm","unique later")
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"registration, lock or HEAD mismatch"):
                self.gc()
        self.assertTrue((self.wt/"another.txt").exists())

    def test_remote_branch_advanced_preserved(self):
        temp=self.root/"other"
        run("git","clone","-q",str(self.origin),str(temp))
        run("git","-C",str(temp),"config","user.name","Other")
        run("git","-C",str(temp),"config","user.email","other@example.invalid")
        run("git","-C",str(temp),"checkout","-q","-B","new",self.job["last_checkpoint"])
        (temp/"new.txt").write_text("remote only")
        run("git","-C",str(temp),"add","new.txt")
        run("git","-C",str(temp),"commit","-qm","later work")
        run("git","-C",str(temp),"push","origin",f"HEAD:refs/heads/{self.job['branch']}")
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"remote checkpoint changed"):
                self.gc()
        self.assertTrue(self.wt.exists())

    def test_runtime_removal_error_relocks_and_preserves_state(self):
        old_git = w.git
        def fail_remove(repo,*args,**kwargs):
            if args[:2] == ("worktree","remove"):
                return subprocess.CompletedProcess(["git"], 1, "", "simulated")
            return old_git(repo,*args,**kwargs)
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"),\
             patch.object(w,"git",side_effect=fail_remove):
            with self.assertRaisesRegex(w.WorkspaceError,"ambiguous postcondition"):
                self.gc()
        registered=run("git","-C",str(self.repo),"worktree","list","--porcelain").stdout
        self.assertIn("locked",registered)
        self.assertTrue(self.wt.exists())
        self.assertFalse(w.load_job(self.state,self.job["job_id"]).get("worktree_released_at"))

    def test_crash_after_remove_before_metadata_commit_is_reconciled(self):
        original=w.save_job
        tripped=[False]
        def fail_final(state,job):
            if job.get("worktree_released_at") and not tripped[0]:
                tripped[0]=True
                raise OSError("simulated power loss while committing receipt")
            return original(state,job)
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"),\
             patch.object(w,"save_job",side_effect=fail_final):
            with self.assertRaisesRegex(w.WorkspaceError,"retirement inspection failed"):
                self.gc()
        self.assertFalse(self.wt.exists())
        interrupted=w.load_job(self.state,self.job["job_id"])
        self.assertIsNotNone(interrupted.get("retirement_intent"))
        self.assertIsNone(interrupted.get("worktree_released_at"))
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            result=self.gc()
        self.assertTrue(result[0].get("reconciled_after_interruption"))
        self.assertTrue(w.load_job(self.state,self.job["job_id"])["worktree_released_at"])
        self.assertTrue(self.receipt.exists())

    def test_crash_after_unlock_before_remove_restores_lock_and_rechecks(self):
        job=w.load_job(self.state,self.job["job_id"])
        job["retirement_intent"]={"job_id":job["job_id"],
            "checkpoint":job["last_remote_checkpoint"],
            "integration_commit":job["integration_commit"],"inspection":{}}
        w.save_job(self.state,job)
        w.git(self.repo,"worktree","unlock",str(self.wt))
        self.assertNotIn("locked",run("git","-C",str(self.repo),"worktree","list","--porcelain").stdout)
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            result=self.gc()
        self.assertTrue(result[0]["retired"])
        self.assertFalse(self.wt.exists())

    def test_new_workspace_defers_lfs_by_default(self):
        self.assertTrue(self.job.get("lfs_deferred"))
        with self.assertRaisesRegex(w.WorkspaceError,"explicitly hydrate"):
            w.ensure_job(argparse.Namespace(state_dir=str(self.state),repo=str(self.repo),
                resource="paper:one",remote="origin",target="main",
                job_id=self.job["job_id"],worktree_root=None,push_initial=True,
                hydrate_lfs=True))

    def test_integrate_uses_deferred_lfs_for_temporary_worktree_and_squash(self):
        """No hidden multi-GB LFS materialisation during canonical integration."""
        args = argparse.Namespace(state_dir=str(self.state), repo=str(self.repo),
            resource="paper:two", remote="origin", target="main",
            job_id="scratch-lfs-test", worktree_root=None, push_initial=True)
        job = w.create_job(args)
        wt = Path(job["worktree"])
        (wt / "file.txt").write_text("scratch-policy-change\n")
        w.exec_job(argparse.Namespace(state_dir=str(self.state),job=job["job_id"],
            command="true",timeout=30,shell="/bin/bash",no_checkpoint=False,checkpoint_message=None))
        w.ready_job(argparse.Namespace(state_dir=str(self.state),job=job["job_id"],
            checkpoint=False,message=None))
        real_run = w.run
        seen = []
        def record(argv, **kw):
            if "worktree" in argv and "add" in argv and ".integration" in str(argv):
                seen.append(("add", kw.get("env", {}).get("GIT_LFS_SKIP_SMUDGE")))
            if "merge" in argv and "--squash" in argv:
                seen.append(("merge", kw.get("env", {}).get("GIT_LFS_SKIP_SMUDGE")))
            return real_run(argv, **kw)
        with patch.object(w, "run", side_effect=record):
            integrated = w.integrate_job(argparse.Namespace(state_dir=str(self.state),
                job=job["job_id"],message=None,validate=None,timeout=40,shell="/bin/bash"))
        self.assertEqual(integrated["state"], "integrated")
        self.assertEqual(seen, [("add", "1"), ("merge", "1")])

    def test_explicit_hydrate_lfs_overrides_inherited_skip_smudge(self):
        """--hydrate-lfs is a real opt-in even if the operator environment skips LFS."""
        real_run = w.run
        observed = []
        def record(argv, **kw):
            if "worktree" in argv and "add" in argv:
                observed.append(kw.get("env", {}).get("GIT_LFS_SKIP_SMUDGE"))
            return real_run(argv, **kw)
        args = argparse.Namespace(state_dir=str(self.state), repo=str(self.repo),
            resource="paper:hydrated", remote="origin", target="main",
            job_id="explicit-hydration-test", worktree_root=None,
            push_initial=False, hydrate_lfs=True)
        with patch.dict(os.environ, {"GIT_LFS_SKIP_SMUDGE": "1"}):
            with patch.object(w, "run", side_effect=record):
                job = w.create_job(args)
        self.assertFalse(job["lfs_deferred"])
        self.assertEqual(observed, [None])

    def test_lfs_pointer_only_checkout_does_not_need_cache_object(self):
        import hashlib
        payload=b"unmaterialised-media"
        digest=hashlib.sha256(payload).hexdigest()
        pointer=(f"version https://git-lfs.github.com/spec/v1\n"
                 f"oid sha256:{digest}\nsize {len(payload)}\n").encode()
        (self.wt/".gitattributes").write_text("media.bin filter=lfs -text\n")
        (self.wt/"media.bin").write_bytes(pointer)
        run("git","-C",str(self.wt),"add",".gitattributes","media.bin")
        run("git","-C",str(self.wt),"commit","-qm","synthetic pointer-only checkout")
        # These disposable fixtures isolate LFS content verification from the
        # separate hook refusal gate. macOS Git LFS may install executable
        # hooks automatically during commit; do not relax the production gate.
        run("git","-C",str(self.repo),"config","core.hooksPath","/dev/null")
        info=ret._check_checkout(w,self.repo,self.wt)
        self.assertEqual(info["lfs_pointer_only"],1)
        self.assertEqual(info["verified_lfs_bytes"],0)

    def test_lfs_with_unverified_cache_is_preserved(self):
        import hashlib
        payload=b"original-media-content-not-a-pointer"
        digest=hashlib.sha256(payload).hexdigest()
        pointer=(f"version https://git-lfs.github.com/spec/v1\n"
                 f"oid sha256:{digest}\nsize {len(payload)}\n").encode()
        (self.wt/".gitattributes").write_text("media.bin filter=lfs -text\n")
        (self.wt/"media.bin").write_bytes(pointer)
        run("git","-C",str(self.wt),"add",".gitattributes","media.bin")
        run("git","-C",str(self.wt),"commit","-qm","synthetic LFS fixture")
        # These disposable fixtures isolate LFS content verification from the
        # separate hook refusal gate. macOS Git LFS may install executable
        # hooks automatically during commit; do not relax the production gate.
        run("git","-C",str(self.repo),"config","core.hooksPath","/dev/null")
        # We only exercise the content scanner, NOT GC, because this new commit
        # is intentionally not in the historical integration record.
        old=ret._git_bytes
        def filtered_status(path,*args,**kwargs):
            if args and args[0] == "status":
                return b""  # test just the LFS path, not a clean-filter integration
            return old(path,*args,**kwargs)
        (self.wt/"media.bin").write_bytes(payload)
        with patch.object(ret,"_git_bytes",side_effect=filtered_status):
            with self.assertRaisesRegex(w.WorkspaceError,"LFS payload"):
                ret._check_checkout(w,self.repo,self.wt)
        common=Path(w.git(self.wt,"rev-parse","--git-common-dir").stdout.strip())
        location=common/"lfs"/"objects"/digest[:2]/digest[2:4]/digest
        location.parent.mkdir(parents=True,exist_ok=True)
        location.write_bytes(payload)
        with patch.object(ret,"_git_bytes",side_effect=filtered_status):
            ok=ret._check_checkout(w,self.repo,self.wt)
        self.assertEqual(ok["lfs_objects"],1)
        self.assertEqual(ok["verified_lfs_bytes"],len(payload))
        location.write_bytes(b"tampered"+payload)
        with patch.object(ret,"_git_bytes",side_effect=filtered_status):
            with self.assertRaisesRegex(w.WorkspaceError,"LFS payload"):
                ret._check_checkout(w,self.repo,self.wt)

    def test_repository_command_configuration_held_before_status_or_fetch(self):
        run("git", "-C", str(self.repo), "config", "filter.custom.clean", "unexpected-command")
        with patch.object(ret, "_git_bytes", wraps=ret._git_bytes) as git:
            with self.assertRaisesRegex(w.WorkspaceError, "unreviewed Git filter"):
                ret._check_checkout(w, self.repo, self.wt)
            self.assertFalse(any(call.args[1] == "status" for call in git.call_args_list))
        run("git", "-C", str(self.repo), "config", "--unset", "filter.custom.clean")
        run("git", "-C", str(self.repo), "config", "core.sshCommand", "unexpected-command")
        with patch.object(w, "_remote_ref") as remote:
            with self.assertRaisesRegex(w.WorkspaceError, "unreviewed repository Git configuration"):
                ret._check_remote(w, self.state, self.job, self.repo, False)
            remote.assert_not_called()
        self.assertTrue(self.wt.exists())

    def test_active_git_hook_holds_before_checkout_status(self):
        common = Path(w.git(self.wt, "rev-parse", "--git-common-dir").stdout.strip())
        hook = common / "hooks/reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o700)
        with patch.object(ret, "_git_bytes", wraps=ret._git_bytes) as git:
            with self.assertRaisesRegex(w.WorkspaceError, "active or redirected"):
                ret._check_checkout(w, self.repo, self.wt)
            self.assertFalse(any(call.args[1] == "status" for call in git.call_args_list))
        self.assertTrue(self.wt.exists())

    def test_unknown_filtered_content_is_preserved(self):
        (self.wt/".gitattributes").write_text("file.txt filter=custom-tool\n")
        run("git","-C",str(self.wt),"add",".gitattributes")
        run("git","-C",str(self.wt),"commit","-qm","test unknown filter")
        with self.assertRaisesRegex(w.WorkspaceError,"unknown external filter"):
            ret._check_checkout(w,self.repo,self.wt)

    def test_changed_integration_policy_receipt_is_preserved(self):
        receipt=json.loads(self.receipt.read_text())
        receipt["policy_sha256"]="0"*64
        self.receipt.write_text(json.dumps(receipt))
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"policy/tree mismatch"):
                self.gc()
        self.assertTrue(self.wt.exists())

    def test_repository_wide_gc_disallowed(self):
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"exact --repo and --job"):
                self.gc(job=None)
        self.assertTrue(self.wt.exists())

    def test_still_within_retention_disallowed(self):
        data=json.loads(w.job_path(self.state,self.job["job_id"]).read_text())
        data["integrated_at"]=w.now_iso()
        w.job_path(self.state,self.job["job_id"]).write_text(json.dumps(data))
        with patch.object(ret,"_require_operator"), patch.object(ret,"_check_handles"):
            with self.assertRaisesRegex(w.WorkspaceError,"retention"):
                self.gc()
        self.assertTrue(self.wt.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
