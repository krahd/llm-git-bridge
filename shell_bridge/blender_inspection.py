"""Fixed Blender MCP socket inspection worker; not an enrolled capability.

No arbitrary code, file paths, endpoint arguments or write operations. The
supervisor must independently verify the installed add-on and listener identity
and authorise disclosure before using this worker outside controlled tests.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
import socket
import time

if __package__:
    from .application_modules import Action, Module, ModuleError, Registry, exact_fields, strict_json, text_field
else:
    from application_modules import Action, Module, ModuleError, Registry, exact_fields, strict_json, text_field

_ENDPOINT = ("127.0.0.1", 9876)
_MAX_WIRE = 256 * 1024


def _empty(value):
    return exact_fields(value, set())


def _object(value):
    value = exact_fields(value, {"name"})
    return {"name": text_field(value["name"], 1024)}


BLENDER = Module("blender", 1, (
    Action("inspect-scene", "read", _empty, 15, 64 * 1024),
    Action("inspect-object", "read", _object, 15, 64 * 1024),
))
_REGISTRY = Registry((BLENDER,))


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ModuleError("Blender response deadline exceeded")
    return remaining


def _exchange(command, deadline):
    """One request, one connection, no retry; upstream uses unframed JSON."""
    raw = json.dumps(command, ensure_ascii=True, allow_nan=False).encode("ascii")
    data = bytearray()
    try:
        with socket.create_connection(_ENDPOINT, timeout=_remaining(deadline)) as client:
            client.settimeout(_remaining(deadline))
            client.sendall(raw)
            while True:
                client.settimeout(_remaining(deadline))
                chunk = client.recv(min(16384, _MAX_WIRE + 1 - len(data)))
                if not chunk:
                    raise ModuleError("Blender closed before a complete JSON response")
                data.extend(chunk)
                if len(data) > _MAX_WIRE:
                    raise ModuleError("Blender response exceeds wire bound")
                try:
                    value = strict_json(data)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                _remaining(deadline)
                return value
    except (OSError, RecursionError) as exc:
        raise ModuleError("Blender transport failed or timed out") from exc


def _text(value):
    return text_field(value, 1024)


def _count(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ModuleError("invalid Blender count")
    return value


def _vector(value):
    if (type(value) is not list or len(value) != 3 or any(
            type(x) not in (int, float) or abs(x) > 1e100 or not math.isfinite(x) for x in value)):
        raise ModuleError("invalid Blender vector")
    return value


def _basic_object(value):
    if type(value) is not dict:
        raise ModuleError("invalid Blender object")
    return {"name": _text(value.get("name")), "type": _text(value.get("type")),
            "location": _vector(value.get("location"))}


def _result(action, parameters, response):
    if type(response) is not dict or response.get("status") != "success" or "error" in response:
        raise ModuleError("Blender rejected inspection")
    result = response.get("result")
    if type(result) is not dict or "error" in result:
        raise ModuleError("Blender returned invalid inspection result")
    if action == "inspect-scene":
        count = _count(result.get("object_count"))
        objects = result.get("objects")
        if type(objects) is not list or len(objects) > min(count, 100):
            raise ModuleError("invalid Blender scene objects")
        projected = [_basic_object(obj) for obj in objects]
        if len({obj["name"] for obj in projected}) != len(projected):
            raise ModuleError("duplicate Blender object name")
        return {"name": _text(result.get("name")), "object_count": count,
                "materials_count": _count(result.get("materials_count")),
                "objects": projected, "truncated": len(objects) < count}
    obj = _basic_object(result)
    if obj["name"] != parameters["name"]:
        raise ModuleError("Blender object identity mismatch")
    obj.update(rotation=_vector(result.get("rotation")), scale=_vector(result.get("scale")))
    if type(result.get("visible")) is not bool:
        raise ModuleError("invalid Blender visibility")
    obj["visible"] = result["visible"]
    materials = result.get("materials")
    if type(materials) is not list or len(materials) > 256:
        raise ModuleError("invalid Blender materials")
    obj["materials"] = [_text(m) for m in materials]
    if "mesh" in result:
        mesh = exact_fields(result["mesh"], {"vertices", "edges", "polygons"})
        obj["mesh"] = {key: _count(value) for key, value in mesh.items()}
    return obj


def _inspect(prepared, timeout):
    if (type(timeout) not in (int, float) or not 0 < timeout <= prepared.action.max_seconds):
        raise ModuleError("invalid Blender timeout")
    deadline = time.monotonic() + timeout
    params = prepared.parameters()
    command = {"type": {"inspect-scene": "get_scene_info",
                        "inspect-object": "get_object_info"}[prepared.action.name],
               "params": params}
    result = _result(prepared.action.name, params, _exchange(command, deadline))
    raw = prepared.bound_result(result)
    _remaining(deadline)
    return raw


def inspect(request: object, *, timeout: float = 15) -> bytes:
    """Internal worker entry; does not perform policy or listener verification."""
    return _inspect(_REGISTRY.prepare(request), timeout)


def inspect_trusted(operation: object, *, timeout: float = 15) -> bytes:
    """Same inspection using the existing typed trusted-operation envelope."""
    return _inspect(_REGISTRY.prepare_trusted(operation), timeout)


@dataclass(frozen=True)
class SceneScope:
    """Native-reviewed snapshot identity, supplied by the local supervisor.

    The add-on reports a salted project identifier, not authentication or a
    file digest. The supervisor still verifies the listener and add-on.
    """
    project_id: str
    scene: str

    def __post_init__(self):
        if type(self.project_id) is not str or not re.fullmatch(r"[0-9a-f]{16}", self.project_id):
            raise ModuleError("invalid reviewed Blender project identity")
        text_field(self.scene, 1024)


BLENDER_SCOPED = Module("blender", 2, (
    Action("inspect-scene", "read", _empty, 15, 64 * 1024),
    Action("inspect-object", "read", _object, 15, 64 * 1024),
))
_SCOPED_REGISTRY = Registry((BLENDER_SCOPED,))


def _snapshot_object(value):
    obj = _basic_object(value)
    obj.update(rotation=_vector(value.get("rotation")), scale=_vector(value.get("scale")))
    if type(value.get("visible")) is not bool:
        raise ModuleError("invalid Blender visibility")
    obj["visible"] = value["visible"]
    materials = value.get("materials")
    if type(materials) is not list or len(materials) > 256:
        raise ModuleError("invalid Blender materials")
    obj["materials"] = [_text(m) for m in materials]
    if "mesh" in value:
        mesh = exact_fields(value["mesh"], {"vertices", "polygons"})
        obj["mesh"] = {key: _count(item) for key, item in mesh.items()}
    return obj


def _scoped_result(prepared, scope, response):
    if type(response) is not dict or response.get("status") != "success" or "error" in response:
        raise ModuleError("Blender rejected scoped inspection")
    snapshot = response.get("result")
    if (type(snapshot) is not dict or "error" in snapshot
            or snapshot.get("snapshot_source") != "native"
            or snapshot.get("project_id") != scope.project_id
            or snapshot.get("name") != scope.scene):
        raise ModuleError("Blender snapshot is outside reviewed project or scene")
    count = _count(snapshot.get("object_count"))
    listed = _count(snapshot.get("objects_listed"))
    truncated = snapshot.get("objects_truncated")
    objects = snapshot.get("objects")
    if (type(objects) is not list or len(objects) > 512 or listed != len(objects)
            or listed > count or type(truncated) is not bool or truncated != (listed < count)):
        raise ModuleError("invalid Blender snapshot inventory")
    basics = [_basic_object(obj) for obj in objects]
    if len({obj["name"] for obj in basics}) != listed:
        raise ModuleError("duplicate Blender snapshot object name")
    if prepared.action.name == "inspect-scene":
        # Do not disclose global datablock counts, material fingerprints,
        # project path/hash or unrelated snapshot fields to the caller.
        projected = basics[:100]
        return {"name": scope.scene, "object_count": count,
                "objects": projected, "truncated": len(projected) < count}
    name = prepared.parameters()["name"]
    for raw, obj in zip(objects, basics):
        if obj["name"] == name:
            return {"found": True, "search_complete": not truncated,
                    "object": _snapshot_object(raw)}
    return {"found": False, "search_complete": not truncated, "object": None}


def inspect_scoped(operation: object, *, scope: SceneScope, timeout: float = 15) -> bytes:
    """Schema 2: scope and object membership from one native snapshot.

    Only an independently reviewed supervisor may supply scope. No fallback
    to global bpy.data.objects lookup or the schema-1 inspection routes.
    The unframed upstream socket remains read-only and has no terminal receipt.
    """
    if type(scope) is not SceneScope:
        raise ModuleError("reviewed Blender scope required")
    prepared = _SCOPED_REGISTRY.prepare_trusted(operation)
    if type(timeout) not in (int, float) or not 0 < timeout <= prepared.action.max_seconds:
        raise ModuleError("invalid Blender timeout")
    deadline = time.monotonic() + timeout
    result = _scoped_result(prepared, scope, _exchange(
        {"type": "get_world_state_snapshot", "params": {}}, deadline))
    raw = prepared.bound_result(result)
    _remaining(deadline)
    return raw
