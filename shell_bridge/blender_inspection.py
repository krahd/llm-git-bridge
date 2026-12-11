"""Fixed Blender MCP socket inspection worker; not an enrolled capability.

No arbitrary code, file paths, endpoint arguments or write operations. The
supervisor must independently verify the installed add-on and listener identity
and authorise disclosure before using this worker outside controlled tests.
"""
from __future__ import annotations

import json
import math
import socket
import time

try:
    from .application_modules import Action, Module, ModuleError, Registry, exact_fields
except ImportError:  # Direct installed-worker imports.
    from application_modules import Action, Module, ModuleError, Registry, exact_fields

_ENDPOINT = ("127.0.0.1", 9876)
_MAX_WIRE = 256 * 1024


def _empty(value):
    return exact_fields(value, set())


def _object(value):
    value = exact_fields(value, {"name"})
    name = value["name"]
    if type(name) is not str or not name or "\x00" in name:
        raise ModuleError("invalid object name")
    try:
        size = len(name.encode("utf-8"))
    except UnicodeError as exc:
        raise ModuleError("invalid object name") from exc
    if size > 1024:
        raise ModuleError("object name exceeds bound")
    return {"name": name}


BLENDER = Module("blender", 1, (
    Action("inspect-scene", "read", _empty, 15, 64 * 1024),
    Action("inspect-object", "read", _object, 15, 64 * 1024),
))
_REGISTRY = Registry((BLENDER,))


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ModuleError("duplicate response field")
        value[key] = item
    return value


def _invalid_constant(_):
    raise ModuleError("non-finite response number")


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
                    value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                                       parse_constant=_invalid_constant)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                _remaining(deadline)
                return value
    except (OSError, RecursionError) as exc:
        raise ModuleError("Blender transport failed or timed out") from exc


def _text(value):
    if type(value) is not str or not value or len(value) > 1024 or "\x00" in value:
        raise ModuleError("invalid Blender text field")
    return value


def _count(value):
    if type(value) is not int or value < 0:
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
    if type(response) is not dict or response.get("status") != "success":
        raise ModuleError("Blender rejected inspection")
    result = response.get("result")
    if type(result) is not dict or "error" in result:
        raise ModuleError("Blender returned invalid inspection result")
    if action == "inspect-scene":
        count = _count(result.get("object_count"))
        objects = result.get("objects")
        if type(objects) is not list or len(objects) > min(count, 100):
            raise ModuleError("invalid Blender scene objects")
        return {"name": _text(result.get("name")), "object_count": count,
                "materials_count": _count(result.get("materials_count")),
                "objects": [_basic_object(obj) for obj in objects],
                "truncated": len(objects) < count}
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


def inspect(request: object, *, timeout: float = 15) -> bytes:
    """Internal worker entry; does not perform policy or listener verification."""
    prepared = _REGISTRY.prepare(request)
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
