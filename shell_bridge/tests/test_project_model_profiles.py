"""Bundle review is data-only and fail-closed."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from local_model import ModelPolicy
from project_model_profiles import review_spec, relative_name, private_directory, read_exact, storage, publish_review, read_record, verify_bundle, pointer_digest, revoke_profile
from project_model_protocol import sha, canonical


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.root = self.home / "repos"
        self.root.mkdir()
        self.spec = self.root / "spec.json"
        self.driver = self.root / "run.mjs"
        self.driver.write_text("console.log('data only')")
        self.model = ModelPolicy.parse({"schema": 2, "models": {"fixture:tag": "a"*64},
            "max_context": 4096, "max_output_tokens": 128, "max_prompt_bytes": 1024,
            "max_seconds": 60, "allow_explicit_thinking": True, "preapproved": True,
            "allow_chat_messages": True})
        self.value = {"schema": 1, "driver": "run.mjs", "files": ["run.mjs"],
            "policy": {"schema": 1, "project_id": "fixture", "source_commit": "b"*40,
                "model": "fixture:tag", "digest": "a"*64, "context": 4096, "max_tokens": 128,
                "thinking": False, "temperature_milli": 700, "max_calls": 2,
                "max_total_prompt_bytes": 64, "max_reserved_tokens": 256,
                "max_receipt_bytes": 16384, "max_report_bytes": 2048, "max_step_seconds": 60,
                "plan": {"fixture": ["A", "C"]}}}

    def review(self):
        self.spec.write_text(json.dumps(self.value))
        return review_spec(self.spec, self.root, self.model, "c"*64, {"fixture": True},
                           runtime_lookup=lambda: {"path": "/opt/homebrew/bin/node", "sha256": "d"*64},
                           source_lookup=lambda *_: "b"*40)

    def test_hashes_actual_bytes_and_preserves_plan(self):
        report, data = self.review()
        self.assertEqual(report["record"]["policy"]["driver_sha256"], sha(self.driver.read_bytes()))
        self.assertEqual(data["run.mjs"], self.driver.read_bytes())
        self.driver.write_text("different")
        changed, _ = self.review()
        self.assertNotEqual(changed["record"]["policy"]["bundle_sha256"],
                            report["record"]["policy"]["bundle_sha256"])

    def test_rejects_supplied_hashes_and_stale_source(self):
        self.value["policy"]["bundle_sha256"] = "d"*64
        with self.assertRaises(ValueError):
            self.review()
        del self.value["policy"]["bundle_sha256"]
        self.value["policy"]["source_commit"] = "e"*40
        with self.assertRaises(ValueError):
            self.review()

    def test_paths_links_and_collisions_refused(self):
        for value in ("../x", "/x", "x/../y", "x/./y", "x//y", ""):
            with self.assertRaises(ValueError):
                relative_name(value)
        self.value["files"].append("RUN.MJS")
        with self.assertRaises(ValueError):
            self.review()
        self.value["files"].pop()
        self.driver.unlink()
        self.driver.symlink_to(self.spec)
        with self.assertRaises(ValueError):
            self.review()

    def test_private_storage_is_outside_agent_root(self):
        with self.assertRaises(ValueError):
            private_directory(self.root / "state", self.home, self.root, create=True)
        path = private_directory(self.home / "safe" / "state", self.home, self.root, create=True)
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        file = path / "data"
        file.write_text("private")
        file.chmod(0o600)
        self.assertEqual(read_exact(file, 128, private=True), b"private")
        os.link(file, path / "alias")
        with self.assertRaises(ValueError):
            read_exact(file, 128, private=True)

    def test_publish_and_verify_exact_sealed_bundle(self):
        runtime = lambda: {"path": "/opt/homebrew/bin/node", "sha256": "d"*64}
        report, data = self.review()
        root = storage(self.home, self.root, create=True)
        digest = publish_review(root, report, data, sha(canonical(report)), self.home,
                                self.root, runtime_lookup=runtime)
        record, policy = read_record(root, "fixture", digest, self.home, self.root)
        bundle = verify_bundle(root, record, policy, self.home, self.root,
                               runtime_lookup=runtime)
        self.assertEqual((bundle / "run.mjs").read_bytes(), data["run.mjs"])
        self.driver.write_text("checkout changed")
        self.assertEqual((bundle / "run.mjs").read_bytes(), data["run.mjs"])
        (bundle / "run.mjs").write_text("sealed copy changed")
        with self.assertRaises(ValueError):
            verify_bundle(root, record, policy, self.home, self.root, runtime_lookup=runtime)

    def test_review_fingerprint_refuses_changed_report(self):
        report, data = self.review()
        root = storage(self.home, self.root, create=True)
        fingerprint = sha(canonical(report))
        report["record"]["policy"]["max_calls"] = 1
        with self.assertRaises(ValueError):
            publish_review(root, report, data, fingerprint, self.home, self.root)

    def test_revocation_and_reenrolment_never_revive_previous_jobs(self):
        runtime = lambda: {"path": "/opt/homebrew/bin/node", "sha256": "d"*64}
        report, data = self.review()
        root = storage(self.home, self.root, create=True)
        first = publish_review(root, report, data, sha(canonical(report)), self.home,
                               self.root, runtime_lookup=runtime)
        revoke_profile(root, "fixture", pointer_digest(root, "fixture", self.home, self.root),
                       self.home, self.root)
        with self.assertRaises(ValueError):
            read_record(root, "fixture", first, self.home, self.root)
        with self.assertRaises(ValueError):
            publish_review(root, report, data, sha(canonical(report)), self.home,
                           self.root, runtime_lookup=runtime)
        previous = pointer_digest(root, "fixture", self.home, self.root)
        report["previous_pointer_sha256"] = previous
        report["record"]["previous_pointer_sha256"] = previous
        second = publish_review(root, report, data, sha(canonical(report)), self.home,
                                self.root, runtime_lookup=runtime)
        self.assertNotEqual(first, second)
        self.assertTrue((root / "records" / (first + ".json")).is_file())
        with self.assertRaises(ValueError):
            read_record(root, "fixture", first, self.home, self.root)
        read_record(root, "fixture", second, self.home, self.root)
