"""Owner-owned module profile review/apply and revocation contract."""
import json
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import application_module_native as native
from application_module_profiles import ModuleError
from application_modules import canonical, strict_json

COMMIT = "a"*40
WORKER = "b"*64


class ProfileNativeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)/"home"
        self.home.mkdir(mode=0o700)
        self.agent = Path(self.temp.name)/"repos"
        self.agent.mkdir(mode=0o700)
        self.cfg = {"allowed_root":str(self.agent),
                    "bridge_instance_id":"bridge-test",
                    "drive_root_folder_id":"mailbox-test"}
        self.addCleanup(patch.stopall)
        patch.object(native,"release_evidence",return_value={
            "commit": COMMIT,"worker_sha256":WORKER}).start()

    def preview(self, action):
        return native.preview(None,self.cfg,self.home,action)

    def apply(self, action, fingerprint):
        return native.apply(None,self.cfg,self.home,action,fingerprint)

    def test_enrol_revoke_reenrol_and_preserve_bytes(self):
        reviewed = self.preview("enable")
        self.assertEqual(reviewed["actions"],["health","search","list-unread","get-thread"])
        self.assertEqual(reviewed["network"],False)
        self.assertEqual(reviewed["external_account"],False)
        self.assertRegex(reviewed["fingerprint"],r"^[0-9a-f]{64}$")
        enabled = self.apply("enable",reviewed["fingerprint"])
        self.assertEqual(enabled["status"],"application_module_profile_verified")
        folder = self.home/".config/local-executor-bridge/module-profiles"
        path = folder/"synthetic-mail.json"
        first = path.read_bytes()
        self.assertEqual(hashlib.sha256(first).hexdigest(),enabled["profile_sha256"])
        self.assertEqual(strict_json(first)["enabled"],True)
        before = self.preview("disable")
        disabled = self.apply("disable",before["fingerprint"])
        self.assertEqual(disabled["action"],"disable")
        self.assertFalse(strict_json(path.read_bytes())["enabled"])
        history = folder/".history"/(hashlib.sha256(first).hexdigest()+".json")
        self.assertEqual(history.read_bytes(),first)
        reenable = self.preview("enable")
        self.apply("enable",reenable["fingerprint"])
        self.assertTrue(strict_json(path.read_bytes())["enabled"])
        self.assertEqual(history.read_bytes(),first)

    def test_stale_review_and_missing_profile_refuse(self):
        with self.assertRaises(ModuleError):
            self.preview("disable")
        r = self.preview("enable")
        with self.assertRaises(ModuleError):
            self.apply("enable","0"*64)
        self.assertFalse((self.home/".config/local-executor-bridge/module-profiles/synthetic-mail.json").exists())
        self.apply("enable",r["fingerprint"])
        with self.assertRaises(ModuleError):
            self.apply("enable",r["fingerprint"])
        with self.assertRaises(ModuleError):
            self.apply("disable",r["fingerprint"])

    def test_foreign_profile_tamper_refused_without_writing(self):
        r = self.preview("enable")
        self.apply("enable",r["fingerprint"])
        p = self.home/".config/local-executor-bridge/module-profiles/synthetic-mail.json"
        value = strict_json(p.read_bytes())
        value["profile_id"]="other"
        p.write_bytes(canonical(value))
        original = p.read_bytes()
        with self.assertRaises(ModuleError):
            self.preview("enable")
        self.assertEqual(p.read_bytes(),original)

    def test_directory_link_refused(self):
        base = self.home/".config/local-executor-bridge"
        base.mkdir(parents=True,mode=0o700)
        path = base/"module-profiles"
        foreign = self.home/"foreign"
        foreign.mkdir(mode=0o700)
        path.symlink_to(foreign,target_is_directory=True)
        with self.assertRaises(ModuleError):
            self.preview("enable")
        with self.assertRaises(ModuleError):
            self.apply("enable","a"*64)
        self.assertEqual(list(foreign.iterdir()),[])

    def test_released_identity_fails_closed(self):
        reviewed = self.preview("enable")
        with patch.object(native,"release_evidence",return_value={
            "commit":"c"*40,"worker_sha256":WORKER}):
            with self.assertRaises(ModuleError):
                self.apply("enable",reviewed["fingerprint"])
        with self.assertRaises(ModuleError):
            self.preview("remove")


if __name__=="__main__":
    unittest.main()
