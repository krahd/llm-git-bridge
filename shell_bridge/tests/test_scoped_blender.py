import copy
import json
import unittest
from unittest.mock import patch

from shell_bridge import blender_inspection as blender
from shell_bridge.application_modules import ModuleError


SCOPE = blender.SceneScope('1234567890abcdef', 'Reviewed Scene')
OBJECT = {'name': 'Cube', 'type': 'MESH', 'location': [0, 0, 0],
          'rotation': [0, 0, 0], 'scale': [1, 1, 1], 'visible': True,
          'materials': ['Grey'], 'mesh': {'vertices': 8, 'polygons': 6}}
SNAPSHOT = {'name': SCOPE.scene, 'project_id': SCOPE.project_id,
            'snapshot_source': 'native', 'object_count': 1, 'objects_listed': 1,
            'objects_truncated': False, 'objects': [OBJECT],
            'material_fps': {'Unreviewed': 'private'}, 'materials_count': 200,
            'private_path': '/private/example.blend'}


def operation(action, **params):
    return {'name': 'blender', 'action': action,
            'parameters': {'schema': 2, 'action': action, **params}}


class ScopedBlenderTests(unittest.TestCase):
    def inspect(self, op, snapshot=SNAPSHOT):
        with patch.object(blender, '_exchange', return_value={'status': 'success', 'result': snapshot}) as exchange:
            result = json.loads(blender.inspect_scoped(op, scope=SCOPE))
            exchange.assert_called_once()
            self.assertEqual(exchange.call_args.args[0], {'type': 'get_world_state_snapshot', 'params': {}})
            return result

    def test_scene_projects_only_reviewed_scene_metadata(self):
        self.assertEqual(self.inspect(operation('inspect-scene')), {
            'name': SCOPE.scene, 'object_count': 1, 'truncated': False,
            'objects': [{'name': 'Cube', 'type': 'MESH', 'location': [0, 0, 0]}],
        })

    def test_object_read_uses_same_snapshot_not_global_lookup(self):
        self.assertEqual(self.inspect(operation('inspect-object', name='Cube')),
                         {'found': True, 'search_complete': True, 'object': OBJECT})
        self.assertEqual(self.inspect(operation('inspect-object', name='Outside')),
                         {'found': False, 'search_complete': True, 'object': None})
        truncated = dict(SNAPSHOT, object_count=2, objects_truncated=True)
        self.assertEqual(self.inspect(operation('inspect-object', name='Outside'), truncated),
                         {'found': False, 'search_complete': False, 'object': None})

    def test_scope_and_source_mismatch_refuse_disclosure(self):
        for snapshot in (dict(SNAPSHOT, project_id=None), dict(SNAPSHOT, project_id='fedcba0987654321'),
                         dict(SNAPSHOT, name='Other Scene'), dict(SNAPSHOT, snapshot_source='unknown')):
            with patch.object(blender, '_exchange', return_value={'status': 'success', 'result': snapshot}):
                with self.assertRaises(ModuleError):
                    blender.inspect_scoped(operation('inspect-scene'), scope=SCOPE)

    def test_native_mesh_snapshot_uses_vertex_and_polygon_counts(self):
        mesh = {'vertices': 8, 'polygons': 6}
        snapshot = dict(SNAPSHOT, objects=[dict(OBJECT, mesh=mesh)])
        inspected = self.inspect(operation('inspect-object', name='Cube'), snapshot)
        self.assertEqual(inspected['object']['mesh'], mesh)

    def test_unreviewed_scope_and_other_routes_never_connect(self):
        with patch.object(blender, '_exchange') as exchange:
            for op in (operation('inspect-scene', project_id=SCOPE.project_id),
                       operation('execute-code', code='ignored'),
                       {'name': 'blender', 'action': 'inspect-scene',
                        'parameters': {'schema': 1, 'action': 'inspect-scene'}}):
                with self.assertRaises(ModuleError):
                    blender.inspect_scoped(op, scope=SCOPE)
            with self.assertRaises(ModuleError):
                blender.inspect_scoped(operation('inspect-scene'), scope={'project_id': SCOPE.project_id})
            exchange.assert_not_called()
        with self.assertRaises(ModuleError):
            blender.SceneScope('', 'Scene')

    def test_malformed_inventory_and_object_are_rejected(self):
        invalid = [dict(SNAPSHOT, objects_listed=0), dict(SNAPSHOT, objects_truncated=True),
                   dict(SNAPSHOT, object_count=2, objects_listed=2, objects=[OBJECT, OBJECT])]
        for snapshot in invalid:
            with patch.object(blender, '_exchange', return_value={'status': 'success', 'result': snapshot}):
                with self.assertRaises(ModuleError):
                    blender.inspect_scoped(operation('inspect-scene'), scope=SCOPE)
        malformed = copy.deepcopy(SNAPSHOT)
        malformed['objects'][0]['visible'] = 'yes'
        with patch.object(blender, '_exchange', return_value={'status': 'success', 'result': malformed}):
            with self.assertRaises(ModuleError):
                blender.inspect_scoped(operation('inspect-object', name='Cube'), scope=SCOPE)


if __name__ == '__main__':
    unittest.main()
