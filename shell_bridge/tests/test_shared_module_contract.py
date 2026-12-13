import json
import unittest
from unittest.mock import patch

from shell_bridge.application_modules import Action, Module, ModuleError, Registry, exact_fields, strict_json, text_field
from shell_bridge import mail_fixture as mail
from shell_bridge import blender_inspection as blender


def typed(name, action, schema=1, **parameters):
    return {'name': name, 'action': action,
            'parameters': {'schema': schema, 'action': action, **parameters}}


class SharedContractTests(unittest.TestCase):
    def test_multiple_versions_are_distinct(self):
        action = Action('read', 'read', lambda p: exact_fields(p, set()), 1, 100)
        registry = Registry((Module('example', 1, (action,)), Module('example', 2, (action,))))
        for schema in (1, 2):
            self.assertEqual(registry.prepare_trusted(typed('example', 'read', schema)).schema, schema)
        for schema in (True, 0, 3, '1'):
            with self.assertRaises(ModuleError):
                registry.prepare_trusted(typed('example', 'read', schema))
        with self.assertRaises(ModuleError):
            Registry((Module('example', 1, (action,)), Module('example', 1, (action,))))

    def test_exact_envelope_and_immutable_parameters(self):
        registry = Registry((mail.MAIL_FIXTURE,))
        request = typed('mail-fixture', 'search', query='workshop')
        prepared = registry.prepare_trusted(request)
        request['parameters']['query'] = 'changed'
        self.assertEqual(prepared.parameters(), {'query': 'workshop', 'limit': 10})
        for operation in (
            typed('mail-fixture', 'search', query='x', action_override='get-thread'),
            dict(typed('mail-fixture', 'health'), executable='/tmp/unreviewed'),
            {'name': 'mail-fixture', 'action': 'search', 'parameters': {'schema': 1, 'action': 'get-thread'}},
            {'name': 'mail-fixture', 'action': 'health', 'parameters': {}},
            typed('mail', 'health'), typed('mail-fixture', 'send'),
            typed('mail-fixture', 'search', query='x', account='live'),
        ):
            with self.assertRaises(ModuleError):
                registry.prepare_trusted(operation)

    def test_mail_fixture_legacy_and_typed_results_agree(self):
        for legacy, action, params in (
            ('health', 'health', {}), ('search', 'search', {'query': 'WORKSHOP'}),
            ('list_unread', 'list-unread', {'limit': 1}),
            ('get_thread', 'get-thread', {'thread_id': 'thread-001'}),
            ('get_thread', 'get-thread', {'thread_id': 'unknown'}),
        ):
            expected = mail.dispatch({'protocol': 1, 'operation': legacy, **params})
            self.assertEqual(json.loads(mail.run_trusted(typed('mail-fixture', action, **params))), expected)
            self.assertEqual(expected['source'], 'synthetic')
        for key in ('schema', 'action', 'account', 'path', 'source'):
            self.assertFalse(mail.handle(json.dumps({'protocol': 1, 'operation': 'health', key: 'x'}).encode())['ok'])

    def test_strict_json_and_unicode(self):
        for raw in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":1e999}', b'{"x":12345678901234567890}'):
            with self.assertRaises(ModuleError):
                strict_json(raw)
        for value in ('\ud800', 'x\x00', 'x' * 5):
            with self.assertRaises(ModuleError):
                text_field(value, 4)
        self.assertEqual(text_field('é', 2), 'é')
        self.assertFalse(mail.handle(b'{"protocol":1,"operation":"search","query":"\\ud800"}')['ok'])


    def test_combined_catalogue_and_blender_typed_entry(self):
        registry = Registry((mail.MAIL_FIXTURE, blender.BLENDER))
        self.assertEqual(registry.prepare_trusted(typed('mail-fixture', 'health')).module, 'mail-fixture')
        request = typed('blender', 'inspect-scene')
        self.assertEqual(registry.prepare_trusted(request).module, 'blender')
        scene = {'name': 'Scene', 'object_count': 0, 'materials_count': 0, 'objects': []}
        with patch.object(blender, '_exchange', return_value={'status': 'success', 'result': scene}) as exchange:
            result = json.loads(blender.inspect_trusted(request))
            self.assertEqual(result, {**scene, 'truncated': False})
            self.assertEqual(exchange.call_args.args[0], {'type': 'get_scene_info', 'params': {}})
        with patch.object(blender, '_exchange') as exchange:
            with self.assertRaises(ModuleError):
                blender.inspect_trusted(typed('mail-fixture', 'health'))
            with self.assertRaises(ModuleError):
                blender.inspect_trusted(typed('blender', 'execute-code', code='ignored'))
            exchange.assert_not_called()

    def test_blender_projected_result_rejects_malformed_values(self):
        scene = {'name': 'Scene', 'object_count': 2, 'materials_count': 0, 'objects': []}
        obj = {'name': 'Cube', 'type': 'MESH', 'location': [0, 0, 0]}
        invalid = [dict(scene, name='\ud800'), dict(scene, object_count=2**53),
                   dict(scene, objects=[obj, obj]), dict(scene, objects=[dict(obj, location=[0, float('inf'), 0])])]
        request = typed('blender', 'inspect-scene')
        for value in invalid:
            with patch.object(blender, '_exchange', return_value={'status': 'success', 'result': value}):
                with self.assertRaises(ModuleError):
                    blender.inspect_trusted(request)

if __name__ == '__main__':
    unittest.main()
