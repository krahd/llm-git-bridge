import json
import socket
import threading
import time
import unittest
from unittest.mock import patch
from shell_bridge.application_modules import Action, Module, ModuleError, Registry
from shell_bridge import blender_inspection as blender


def request(action, parameters=None):
    return {"module": "blender", "schema": 1, "action": action,
            "parameters": {} if parameters is None else parameters}


class RegistryTests(unittest.TestCase):
    def test_resolve_and_freeze(self):
        registry = Registry((blender.BLENDER,))
        req = request("inspect-object", {"name": "Cube"})
        prepared = registry.prepare(req)
        req["parameters"]["name"] = "changed"
        self.assertEqual(prepared.parameters(), {"name": "Cube"})
        self.assertEqual(prepared.action.effect, "read")
        with self.assertRaises(ModuleError):
            prepared.bound_result("x" * 65536)

    def test_reject_unknown_and_authority_fields(self):
        registry = Registry((blender.BLENDER,))
        for req in (request("execute-code"), request("inspect-scene", {"host": "other"}),
                    request("inspect-object", {"name": "x", "filepath": "/tmp/x"}),
                    dict(request("inspect-scene"), schema=True),
                    dict(request("inspect-scene"), schema=2),
                    dict(request("inspect-scene"), module="mail"),
                    dict(request("inspect-scene"), endpoint="localhost"),
                    request("inspect-object", {"name": "\ud800"}),
                    request("inspect-object", {"name": "x" * 1025})):
            with self.subTest(req=repr(req)), self.assertRaises(ModuleError):
                registry.prepare(req)

    def test_invalid_declarations(self):
        with self.assertRaises(ModuleError):
            Registry((blender.BLENDER, blender.BLENDER))
        with self.assertRaises(ModuleError):
            Module("test", True, blender.BLENDER.actions)
        with self.assertRaises(ModuleError):
            Action("test", "arbitrary", lambda _: {}, 1, 1)


SCENE = {"name": "Scène", "object_count": 2, "materials_count": 1,
         "objects": [{"name": "Cube", "type": "MESH", "location": [0, 1, 2],
                      "unreviewed": "not returned"}]}
OBJECT = {"name": "Cube", "type": "MESH", "location": [0, 1, 2],
          "rotation": [0, 0, 0], "scale": [1, 1, 1], "visible": True,
          "materials": ["Grey"], "mesh": {"vertices": 8, "edges": 12, "polygons": 6}}


class SocketTests(unittest.TestCase):
    def exchange(self, req, chunks, timeout=2):
        received = []
        failures = []
        original = socket.create_connection
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(3)
            address = server.getsockname()

            def respond():
                try:
                    with server.accept()[0] as client:
                        client.settimeout(3)
                        data = b""
                        while True:
                            part = client.recv(4096)
                            if not part:
                                raise AssertionError("missing command")
                            data += part
                            try:
                                received.append(json.loads(data))
                                break
                            except json.JSONDecodeError:
                                continue
                        for chunk in chunks:
                            if isinstance(chunk, float):
                                time.sleep(chunk)
                            else:
                                client.sendall(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as exc:
                    failures.append(exc)

            thread = threading.Thread(target=respond, daemon=True)
            thread.start()

            def connect(target, *, timeout):
                self.assertEqual(target, ("127.0.0.1", 9876))
                return original(address, timeout=timeout)

            try:
                with patch.object(blender.socket, "create_connection", side_effect=connect) as connect_mock:
                    return blender.inspect(req, timeout=timeout)
            finally:
                thread.join(4)
                self.assertFalse(thread.is_alive())
                self.assertFalse(failures, failures)
                self.assertEqual(connect_mock.call_count, 1)
                self.assertEqual(len(received), 1)
                expected = {"inspect-scene": "get_scene_info", "inspect-object": "get_object_info"}
                self.assertEqual(received[0], {"type": expected[req["action"]], "params": req["parameters"]})

    def test_fragmented_unicode_scene_and_minimal_result(self):
        raw = json.dumps({"status": "success", "result": SCENE}, ensure_ascii=False).encode()
        split = raw.index("è".encode()) + 1
        result = json.loads(self.exchange(request("inspect-scene"), [raw[:split], 0.02, raw[split:]]))
        self.assertEqual(result["name"], "Scène")
        self.assertTrue(result["truncated"])
        self.assertNotIn("unreviewed", result["objects"][0])

    def test_object_identity_and_mesh(self):
        raw = json.dumps({"status": "success", "result": OBJECT}).encode()
        result = json.loads(self.exchange(request("inspect-object", {"name": "Cube"}), [raw]))
        self.assertEqual(result, OBJECT)
        with self.assertRaises(ModuleError):
            self.exchange(request("inspect-object", {"name": "Other"}), [raw])

    def test_bad_envelopes(self):
        for raw in (b'{"status":"error","message":"secret"}',
                    b'{"status":"success","result":{"error":"secret"}}',
                    b'{"status":"success","status":"success","result":{}}',
                    b'{"status":"success","result":{"x":NaN}}',
                    b'{"status":"success","result":', b' ' * (256 * 1024 + 1)):
            with self.subTest(raw=raw[:60]), self.assertRaises(ModuleError):
                self.exchange(request("inspect-scene"), [raw])

    def test_deadline_and_no_retry(self):
        with self.assertRaises(ModuleError):
            self.exchange(request("inspect-scene"), [0.3, b'{}'], timeout=0.1)

    def test_invalid_requests_never_connect(self):
        with patch.object(blender.socket, "create_connection") as connection:
            for req in (request("execute-code"), request("inspect-scene", {"path": "x"})):
                with self.assertRaises(ModuleError):
                    blender.inspect(req)
            connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
