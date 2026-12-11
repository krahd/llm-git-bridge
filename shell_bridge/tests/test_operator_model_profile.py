"""Native profile state transitions with substituted parent and model inventory."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_model
import operator_stage as stage


class OwnerModelProfileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name).resolve()
        self.root = self.home / "repos"
        self.root.mkdir()
        self.profile = self.home / "Library/Application Support/llm-git-bridge/local-model-profile.json"
        self.profile.parent.mkdir(parents=True)
        self.cfg_path = self.home / ".config/config.json"
        self.cfg = {"allowed_root": str(self.root), "drive_root_folder_id": "root-id",
                    "bridge_instance_id": "owner-instance"}
        self.commit = "a"*40
        self.service = {"pid": 100, "started": "fixture start",
                        "pin": {"executable": "/Applications/Ollama.app/ollama", "sha256": "e"*64}}
        import bridge
        patcher = patch.object(bridge, "local_model_service_identity", return_value=self.service)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.inventory = {"models": [{"name": "qwen4:tag", "digest": "b"*64, "size": 123},
                                      {"name": "remote:cloud", "digest": "c"*64, "size": 1}]}
        patcher = patch.object(stage, "verify_local_model_release", return_value=(self.profile, self.commit))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cloud_status = {"cloud": {"disabled": True, "source": "config"}}
        patcher = patch.object(local_model, "_ollama_json", side_effect=lambda route, *args:
                               self.cloud_status if route == "status" else self.inventory)
        patcher.start()
        self.addCleanup(patcher.stop)

    def preview(self, action):
        return stage.model_profile_preview(self.home, self.cfg_path, self.cfg, action)

    def apply(self, action, report):
        return stage.model_profile_apply(self.home, self.cfg_path, self.cfg, action, report["fingerprint"])

    def test_enrol_and_disable_preserve_history(self):
        review = self.preview("enable")
        self.assertFalse(self.profile.exists())
        self.assertEqual(review["new"]["policy"]["models"], {"qwen4:tag": "b"*64})
        result = self.apply("enable", review)
        record = json.loads(self.profile.read_bytes())
        policy = local_model.profile_policy(record, self.cfg)
        self.assertTrue(policy.preapproved)
        self.assertEqual(policy.schema, 2)
        self.assertTrue(policy.allow_chat_messages)
        self.assertEqual(result["status"], "local_model_profile_verified")
        history = self.profile.parent / "local-model-profile-history"
        self.assertEqual((history / (result["profile_sha256"] + ".json")).read_bytes(),
                         self.profile.read_bytes())
        with self.assertRaises(stage.v6.Hold):
            self.apply("enable", review)
        disabled = self.apply("disable", self.preview("disable"))
        self.assertIsNone(local_model.profile_policy(json.loads(self.profile.read_bytes()), self.cfg))
        self.assertEqual(len(list(history.glob("*.json"))), 2)
        self.assertNotEqual(disabled["profile_sha256"], result["profile_sha256"])

    def test_cloud_policy_must_be_disabled_before_owner_enrolment(self):
        self.cloud_status = {"cloud": {"disabled": False, "source": "none"}}
        with self.assertRaises(local_model.ModelPolicyError):
            self.preview("enable")
        self.assertFalse(self.profile.exists())

    def test_changed_inventory_invalidates_review(self):
        review = self.preview("enable")
        self.inventory["models"][0]["digest"] = "d"*64
        with self.assertRaises(stage.v6.Hold):
            self.apply("enable", review)
        self.assertFalse(self.profile.exists())

    def test_tampered_profile_has_no_valid_history(self):
        self.apply("enable", self.preview("enable"))
        record = json.loads(self.profile.read_bytes())
        record["policy"]["max_context"] = 32768
        self.profile.write_text(json.dumps(record))
        with self.assertRaises((stage.v6.Hold, OSError, ValueError)):
            self.preview("disable")

    def test_profile_cannot_be_reused_for_other_mailbox(self):
        record = self.preview("enable")["new"]
        with self.assertRaises(local_model.ModelPolicyError):
            local_model.profile_policy(record, dict(self.cfg, bridge_instance_id="other"))

    def test_duplicate_model_names_fail_closed(self):
        self.inventory["models"].append(dict(self.inventory["models"][0]))
        with self.assertRaises(local_model.ModelPolicyError):
            self.preview("enable")


if __name__ == "__main__":
    unittest.main()
