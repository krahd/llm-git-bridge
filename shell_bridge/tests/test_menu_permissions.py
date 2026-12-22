import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'shell_bridge'))
sys.path.insert(0, str(ROOT / 'skills/mac-git-bridge/scripts'))
import bridge
import v6_consolidate
from sign_request import sign_request


class PermissionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.cwd = self.home / 'work'
        self.cwd.mkdir()
        self.state = self.home / 'state'
        self.root = self.state / 'approvals/menu-v1'
        self.cfg = dict(remote='x:', base_path='Bridge', state_dir=str(self.state),
                        allowed_root=str(self.cwd), max_timeout_seconds=30, shell=bridge.DEFAULT_SHELL,
                        bridge_menu_schema=1, conversation_permission_schema=1,
                        operator_confirmation_mode='reject', operator_confirmation_timeout_seconds=2)

    def request(self, identifier, key='one', command='pwd'):
        request = dict(protocol=1, id=identifier, cwd=str(self.cwd), command=command,
                       explanation='Check the working directory.', timeout_seconds=10, write_scope='read_only')
        return sign_request(request, self.home / key) if key else request

    def submit(self, request, choice=None):
        identifier = request['id']
        def launch(cfg):
            self.assertIsNotNone(choice)
            pending = json.loads((self.root / 'pending' / (identifier + '.json')).read_bytes())
            self.assertIn(identifier, v6_consolidate.approval_activity(self.state, time.time())['unexpired'])
            if choice == 'unavailable':
                return 'launch_failed'
            bridge.menu_decide(self.root, identifier, pending['payload_sha256'], choice)
            with self.assertRaises(ValueError):
                bridge.menu_decide(self.root, identifier, pending['payload_sha256'], 'allow')
            return 'launch_requested'
        def receive(remote, base, leaf, local):
            Path(local).write_text(json.dumps(request))
        with patch.object(bridge.sys, 'platform', 'darwin'), patch.object(bridge, 'copy_from_remote', receive), \
             patch.object(bridge, 'copy_to_remote'), patch.object(bridge, 'delete_remote'), \
             patch.object(bridge, 'launch_idle_approval_app', launch), patch.object(bridge, 'run_shell',
             return_value={'exit_code': 0, 'timed_out': False}) as shell:
            bridge.process_one(identifier + '.json', self.cfg)
        folder = self.state / 'requests' / identifier
        self.assertEqual(shell.called, (folder / 'started.json').exists())
        return shell.called

    def test_approval_is_exactly_one_request(self):
        self.assertTrue(self.submit(self.request('first'), 'allow'))
        self.assertFalse(self.submit(self.request('second', command='ls'), 'cancel'))
        self.assertFalse(self.submit(self.request('third'), 'cancel'))
        self.assertEqual(bridge.permission_rules(self.root), [])

    def test_permission_expires_before_started(self):
        original = bridge.request_operator_confirmation

        def expire_after_review(**kwargs):
            result = original(**kwargs)
            self.assertTrue(result["approved"])
            return dict(result, expires_at=0)

        with patch.object(bridge, "request_operator_confirmation", expire_after_review):
            self.assertFalse(self.submit(self.request("expired"), "allow"))
        self.assertFalse((self.state / "requests/expired/started.json").exists())

    def test_scope_binds_signed_exact_command_and_input(self):
        request = dict(conversation_key="key", cwd=self.cwd, stdin=b"one", timeout=10)
        plan = dict(effective="read_only", allow_network=False)
        scope = lambda cmd: bridge.permission_context(request, plan, "conversation_read_only", cmd)["scope_id"]
        first = scope("pwd")
        self.assertNotEqual(first, scope("ls"))
        request["stdin"] = b"two"
        self.assertNotEqual(first, scope("pwd"))

    def test_native_review_prioritises_effect_and_no_reusable_allowance(self):
        source = (ROOT / "shell_bridge/approval_gui.swift").read_text()
        review = source.split("private func reviewRequest(", 1)[1].split("private func closeReview", 1)[0]
        self.assertLess(review.index("WHAT THE AGENT"), review.index("TECHNICAL IDENTIFIERS"))
        self.assertLess(review.index("ACCESS AND EFFECT"), review.index("EXACT ACTION"))
        self.assertIn("Allow once applies only to this request", review)
        self.assertNotIn("Allow all in scope", review)
        self.assertIn("contents.textContainer?.widthTracksTextView = true", review)
        model = source.split("private func previewModel(", 1)[1].split("private func enableModels", 1)[0]
        self.assertNotIn("prettyPrinted", model)
        self.assertIn("readablePolicy(value)", model)

    def test_native_maintenance_controls_preserve_both_verified_paths(self):
        gui = (ROOT / "shell_bridge/approval_gui.swift").read_text()
        verification = gui.split("for name in [", 1)[1].split("guard let asset", 1)[0]
        for helper in ("operator_retirement", "workspace", "workspace_retirement",
                       "local_model", "project_model_protocol", "project_model_profiles",
                       "project_model_broker"):
            self.assertIn('"' + helper + '"', verification)
        for method in ("prepareUpdate", "reviewInterruptedUpdate"):
            section = gui.split("private func " + method + "(", 1)[1].split("private func ", 1)[0]
            self.assertIn("readablePolicy(value)", section)
            self.assertNotIn("prettyPrinted", section)
        stage = (ROOT / "shell_bridge/operator_stage.py").read_text()
        self.assertIn('"bridge-worktree-auto", "bridge-worktree-policy"', stage)
        self.assertIn('"bridge-update-reconcile", "menu-permission"', stage)
        self.assertIn("bridge.menu_decide(root", stage)
        self.assertIn("bridge_worktree_maintenance(home, cfg_path", stage)

    def test_reusable_grants_are_refused(self):
        self.assertFalse(self.submit(self.request('first'), 'unavailable'))
        pending = json.loads((self.root / 'pending/first.json').read_bytes())
        with self.assertRaisesRegex(ValueError, 'invalid decision'):
            bridge.menu_decide(self.root, 'first', pending['payload_sha256'], 'temporary')
        self.assertEqual(bridge.permission_rules(self.root), [])

    def test_denial_persists_until_lifted(self):
        self.assertFalse(self.submit(self.request('first'), 'forever'))
        self.assertFalse(self.submit(self.request('second')))
        self.assertTrue(self.submit(self.request('different', command='ls'), 'allow'))
        rule, = bridge.permission_rules(self.root)
        bridge.atomic_create(self.root / 'revoked' / (rule['payload_sha256'] + '.json'), b'{}')
        self.assertTrue(self.submit(self.request('third'), 'allow'))
        self.assertFalse(self.submit(self.request('fourth'), 'cancel'))

    def test_unsigned_and_tampered_requests_cannot_borrow_grants(self):
        request = self.request('first')
        request['command'] = 'ls'
        with self.assertRaisesRegex(ValueError, 'signature'):
            bridge.conversation_identity(request)
        self.assertFalse(self.submit(self.request('prohibited', command='gh repo create example --public')))
        self.assertFalse(self.submit(self.request('unsigned', key=None, command='git reset --hard'), 'cancel'))

    def test_unsigned_client_can_explicitly_request_a_folder_search(self):
        request = self.request('unsigned-search', key=None, command='ls')
        request['permission_requested'] = True
        self.assertTrue(self.submit(request, 'allow'))
        approvals = v6_consolidate.approval_activity(self.state, time.time())
        self.assertEqual(approvals['pending'], 1)
        self.assertEqual(approvals['unexpired'], [])

    def test_closed_request_cannot_create_a_standing_rule(self):
        self.assertFalse(self.submit(self.request('closed'), 'unavailable'))
        pending = json.loads((self.root / 'pending/closed.json').read_bytes())
        with self.assertRaisesRegex(ValueError, 'review changed or expired'):
            bridge.menu_decide(self.root, 'closed', pending['payload_sha256'], 'forever')
        self.assertEqual(bridge.permission_rules(self.root), [])

    def test_trusted_actions_and_roots_are_distinct(self):
        request = dict(conversation_key='key', cwd=self.cwd, stdin=b'')
        plan = dict(effective='trusted_operation', allow_network=True)
        def scope(command):
            return bridge.permission_context(request, plan, 'trusted_operation', command)['scope_id']
        self.assertNotEqual(scope('deploy'), scope('publish'))
        initial = scope('deploy')
        plan['write_roots'] = [self.home]
        self.assertNotEqual(initial, scope('deploy'))
