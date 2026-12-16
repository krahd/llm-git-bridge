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

    def test_grant_is_scoped_and_revocable(self):
        self.assertTrue(self.submit(self.request('first'), 'temporary'))
        self.assertTrue(self.submit(self.request('second', command='ls')))
        self.assertFalse(self.submit(self.request('third', key='two'), 'cancel'))
        rule, = bridge.permission_rules(self.root)
        with patch.object(bridge.time, 'time', return_value=rule['decided_at'] + 900):
            self.assertFalse(bridge.permission_rules(self.root))
        bridge.atomic_create(self.root / 'revoked' / (rule['payload_sha256'] + '.json'), b'{}')
        self.assertFalse(self.submit(self.request('fourth'), 'cancel'))

    def test_denial_persists_until_lifted(self):
        self.assertFalse(self.submit(self.request('first'), 'forever'))
        self.assertFalse(self.submit(self.request('second')))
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
            bridge.menu_decide(self.root, 'closed', pending['payload_sha256'], 'temporary')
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
