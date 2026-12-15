"""Typed interaction plans for a locally enrolled browser application.

The runner must pin the application origin, isolate the browser context and
deny requests outside that origin. A plan contains no endpoint, code, shell
command, browser options, executable path, credential or output path.
"""
from __future__ import annotations

if __package__:
    from .application_modules import Action, Module, ModuleError, exact_fields, text_field
else:
    from application_modules import Action, Module, ModuleError, exact_fields, text_field


_ROLES = frozenset({"button", "checkbox", "link", "tab", "textbox"})
_KEYS = frozenset({
    "ArrowDown", "ArrowLeft", "ArrowRight", "ArrowUp", "Enter", "Escape",
    "Space", "Tab", "KeyA", "KeyD", "KeyE", "KeyS", "KeyW",
})


def _step(value: object) -> dict:
    if type(value) is not dict:
        raise ModuleError("invalid browser step")
    kind = value.get("kind")
    if kind == "open":
        step = exact_fields(value, {"kind", "path"})
        path = text_field(step["path"], 512)
        if (not path.startswith("/") or path.startswith("//")
                or any(c in path for c in ("\\", "%", "#", "?", ":"))
                or any(c.isspace() or ord(c) < 32 for c in path)
                or any(part in {".", ".."} for part in path.split("/"))):
            raise ModuleError("browser path must stay within the enrolled origin")
        return {"kind": kind, "path": path}
    if kind in ("click-role", "expect-visible"):
        step = exact_fields(value, {"kind", "role", "name"})
        role = text_field(step["role"], 16)
        if role not in _ROLES:
            raise ModuleError("unsupported browser role")
        return {"kind": kind, "role": role, "name": text_field(step["name"], 160)}
    if kind == "press-key":
        step = exact_fields(value, {"kind", "key"})
        key = text_field(step["key"], 16)
        if key not in _KEYS:
            raise ModuleError("unsupported browser key")
        return {"kind": kind, "key": key}
    if kind == "capture":
        return exact_fields(value, {"kind"})
    raise ModuleError("unsupported browser interaction")


def _visual_plan(value: object) -> dict:
    steps = exact_fields(value, {"steps"})["steps"]
    if type(steps) is not list or not 2 <= len(steps) <= 40:
        raise ModuleError("browser visual plan must have between two and 40 steps")
    prepared = [_step(step) for step in steps]
    if prepared[0]["kind"] != "open" or any(step["kind"] == "open" for step in prepared[1:]):
        raise ModuleError("browser visual plan requires one initial navigation")
    if not 1 <= sum(step["kind"] == "capture" for step in prepared) <= 6:
        raise ModuleError("browser visual plan requires one to six evidence captures")
    return {"steps": prepared}


BROWSER_VISUAL = Module("browser", 1, (
    Action("run-visual-check", "application-mutation", _visual_plan, 120, 64 * 1024),
))
