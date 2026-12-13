"""Typed application declarations; resolution never grants authority.

The supervisor owns enrolment, approval, containment and durable identity.
The trusted-operation adapter uses the existing mailbox envelope, not a second
remote protocol. These declarations do not register an installed capability.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
from types import MappingProxyType
from typing import Callable, Mapping

_NAME = re.compile(r"[a-z][a-z0-9-]{1,63}\Z")


class ModuleError(ValueError):
    pass


def canonical(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=True, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ModuleError("invalid JSON value") from exc


def exact_fields(value: object, keys: set[str]) -> dict:
    if type(value) is not dict or set(value) != keys:
        raise ModuleError("invalid object fields")
    return value


def text_field(value: object, max_bytes: int) -> str:
    if type(value) is not str or not value or "\x00" in value:
        raise ModuleError("invalid text field")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise ModuleError("invalid text field") from exc
    if size > max_bytes:
        raise ModuleError("text field exceeds bound")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ModuleError("duplicate JSON field")
        result[key] = value
    return result


def _integer(value):
    if len(value.lstrip("-")) > 19:
        raise ModuleError("JSON integer exceeds bound")
    return int(value)


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ModuleError("non-finite JSON number")
    return result


def _constant(_):
    raise ModuleError("non-finite JSON number")


def strict_json(raw: bytes | bytearray) -> object:
    """Caller bounds wire bytes; incomplete JSON/UTF-8 remains distinguishable."""
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                      parse_int=_integer, parse_float=_float, parse_constant=_constant)


@dataclass(frozen=True)
class Action:
    name: str
    effect: str
    validate: Callable[[object], dict]
    max_seconds: int
    max_result_bytes: int

    def __post_init__(self):
        if (type(self.name) is not str or not _NAME.fullmatch(self.name)
                or type(self.effect) is not str
                or self.effect not in {"read", "compute", "application-mutation", "filesystem-write"}
                or not callable(self.validate)
                or type(self.max_seconds) is not int or not 1 <= self.max_seconds <= 300
                or type(self.max_result_bytes) is not int or not 1 <= self.max_result_bytes <= 16 * 1024 * 1024):
            raise ModuleError("invalid action declaration")


@dataclass(frozen=True)
class Module:
    name: str
    schema: int
    actions: tuple[Action, ...]

    def __post_init__(self):
        if (type(self.name) is not str or not _NAME.fullmatch(self.name)
                or type(self.schema) is not int or not 1 <= self.schema <= 65535
                or type(self.actions) is not tuple or not self.actions
                or any(type(a) is not Action for a in self.actions)
                or len({a.name for a in self.actions}) != len(self.actions)):
            raise ModuleError("invalid module declaration")


@dataclass(frozen=True)
class Prepared:
    module: str
    schema: int
    action: Action
    parameters_json: bytes

    def parameters(self) -> dict:
        return json.loads(self.parameters_json)

    def bound_result(self, result: object) -> bytes:
        raw = canonical(result)
        if len(raw) > self.action.max_result_bytes:
            raise ModuleError("module result exceeds declared bound")
        return raw


class Registry:
    """Reviewed declarations, not an installed capability catalogue."""

    def __init__(self, modules: tuple[Module, ...]):
        if (type(modules) is not tuple or any(type(m) is not Module for m in modules)
                or len({(m.name, m.schema) for m in modules}) != len(modules)):
            raise ModuleError("duplicate or invalid module declaration")
        self._modules: Mapping[tuple[str, int], Module] = MappingProxyType(
            {(m.name, m.schema): m for m in modules})

    def prepare(self, value: object) -> Prepared:
        request = exact_fields(value, {"module", "schema", "action", "parameters"})
        name, schema, action = request["module"], request["schema"], request["action"]
        if type(name) is not str or type(schema) is not int or type(action) is not str:
            raise ModuleError("invalid module request identity")
        module = self._modules.get((name, schema))
        if module is None:
            raise ModuleError("unknown module or schema")
        spec = next((a for a in module.actions if a.name == action), None)
        if spec is None:
            raise ModuleError("unsupported module action")
        parameters = spec.validate(request["parameters"])
        if type(parameters) is not dict:
            raise ModuleError("invalid normalised parameters")
        raw = canonical(parameters)
        if len(raw) > 128 * 1024:
            raise ModuleError("module parameters exceed bound")
        return Prepared(name, schema, spec, raw)

    def prepare_trusted(self, value: object) -> Prepared:
        """Decode only an existing trusted_operation's typed fields.

        The outer request, policy, installed worker and operation ID still
        require independent verification. A successful parse is not admission.
        """
        operation = exact_fields(value, {"name", "action", "parameters"})
        params = operation["parameters"]
        if type(params) is not dict or not {"schema", "action"} <= set(params):
            raise ModuleError("typed operation requires schema and action")
        if type(params["action"]) is not str or params["action"] != operation["action"]:
            raise ModuleError("typed operation action mismatch")
        return self.prepare({"module": operation["name"], "schema": params["schema"],
                             "action": operation["action"],
                             "parameters": {k: v for k, v in params.items()
                                            if k not in {"schema", "action"}}})
