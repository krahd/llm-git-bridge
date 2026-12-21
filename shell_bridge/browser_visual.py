"""Typed interaction plans for a locally enrolled browser application.

The runner must pin the application origin, isolate the browser context and
deny requests outside that origin. A plan contains no endpoint, code, shell
command, browser options, executable path, credential or output path.
"""
from __future__ import annotations

if __package__:
    from .application_modules import Action, Module, ModuleError, exact_fields, text_field, strict_json
else:
    from application_modules import Action, Module, ModuleError, exact_fields, text_field, strict_json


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


# This verifies a private local artifact receipt; it never creates a browser,
# grants filesystem access or treats a mailbox-supplied output path as trusted.
import hashlib
import os
from pathlib import Path
import stat

_VISUAL_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_VISUAL_MAX_BYTES = 16 * 1024 * 1024


def _visual_exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ModuleError("invalid browser evidence receipt schema")
    return value


def _visual_int(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ModuleError("invalid browser evidence count or dimension")
    return value


def _visual_private_file(directory: Path, name: str, limit: int) -> bytes:
    path = directory / name
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o077 or before.st_nlink != 1
                or not 0 < before.st_size <= limit):
            raise ModuleError("browser artifact is not private and regular")
        chunks, size = [], 0
        while size <= limit:
            data = os.read(descriptor, min(65536, limit + 1 - size))
            if not data:
                break
            chunks.append(data)
            size += len(data)
        after, named = os.fstat(descriptor), path.lstat()
        def identity(entry):
            return (entry.st_dev, entry.st_ino, entry.st_size, entry.st_uid,
                    entry.st_mode, entry.st_nlink, entry.st_mtime_ns,
                    entry.st_ctime_ns)
        if size != before.st_size or identity(before) != identity(after) or identity(after) != identity(named):
            raise ModuleError("browser artifact changed during verification")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def verify_visual_evidence(directory: Path, *, artifact_root: Path) -> dict:
    """Verify the sealed Node receipt and local files in an approved private root.

    This is independent of the Node writer, but not a supervisor. The caller
    must pin the trusted root, directory inode and browser process separately.
    No errors, paths or private project data are included in the return value.
    """
    directory, root = Path(directory), Path(artifact_root)
    if (not directory.is_absolute() or not root.is_absolute()
            or directory.parent != root
            or directory.resolve(strict=True) != directory
            or root.resolve(strict=True) != root):
        raise ModuleError("browser evidence directory is outside approved root")
    for item in (root, directory):
        info = item.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or item.is_symlink()):
            raise ModuleError("browser evidence directory is not owner-private")
    first = directory.stat()
    receipt_raw = _visual_private_file(directory, "receipt.json", 65536)
    receipt = _visual_exact(strict_json(receipt_raw), {"schema", "kind", "captures", "diagnostics"})
    if type(receipt["schema"]) is not int or receipt["schema"] != 1 or receipt["kind"] != "browser_visual_evidence":
        raise ModuleError("unknown browser evidence receipt")
    captures = receipt["captures"]
    if type(captures) is not list or not 1 <= len(captures) <= 6:
        raise ModuleError("invalid browser screenshot inventory")
    expected = {"receipt.json", "diagnostics.json"}
    total = 0
    for i, value in enumerate(captures, 1):
        item = _visual_exact(value, {"name", "bytes", "sha256", "width", "height"})
        name = "capture-" + str(i).zfill(2) + ".png"
        if item["name"] != name:
            raise ModuleError("browser screenshot order or name differs")
        expected.add(name)
        length = _visual_int(item["bytes"], 33, _VISUAL_MAX_BYTES)
        width = _visual_int(item["width"], 1, 8192)
        height = _visual_int(item["height"], 1, 8192)
        if type(item["sha256"]) is not str or len(item["sha256"]) != 64:
            raise ModuleError("invalid browser screenshot digest")
        raw = _visual_private_file(directory, name, _VISUAL_MAX_BYTES)
        if (len(raw) != length or hashlib.sha256(raw).hexdigest() != item["sha256"]
                or raw[:8] != _VISUAL_PNG_MAGIC or raw[8:12] != b"\x00\x00\x00\x0d"
                or raw[12:16] != b"IHDR"
                or int.from_bytes(raw[16:20], "big") != width
                or int.from_bytes(raw[20:24], "big") != height):
            raise ModuleError("browser screenshot does not match its receipt")
        total += length
    if total > _VISUAL_MAX_BYTES:
        raise ModuleError("browser screenshots exceed reviewed total budget")
    diag = _visual_exact(receipt["diagnostics"], {"name", "bytes", "sha256", "error_count", "blocked_requests"})
    if diag["name"] != "diagnostics.json" or type(diag["sha256"]) is not str:
        raise ModuleError("invalid browser diagnostics record")
    diag_len = _visual_int(diag["bytes"], 1, 16 * 1024)
    error_count = _visual_int(diag["error_count"], 0, 25)
    blocked = _visual_int(diag["blocked_requests"], 0, 2**53 - 1)
    raw = _visual_private_file(directory, "diagnostics.json", 16 * 1024)
    if len(raw) != diag_len or hashlib.sha256(raw).hexdigest() != diag["sha256"]:
        raise ModuleError("browser diagnostics digest differs")
    data = _visual_exact(strict_json(raw), {"errors", "blocked_requests"})
    if (type(data["errors"]) is not list or len(data["errors"]) != error_count
            or any(type(v) is not str or len(v) > 512 for v in data["errors"])
            or type(data["blocked_requests"]) is not int or data["blocked_requests"] != blocked):
        raise ModuleError("browser diagnostics do not match approved counts")
    if set(os.listdir(directory)) != expected:
        raise ModuleError("browser evidence directory contains unexpected files")
    end = directory.stat()
    if (first.st_dev, first.st_ino, first.st_uid, first.st_mode) != (end.st_dev, end.st_ino, end.st_uid, end.st_mode):
        raise ModuleError("browser evidence directory changed during verification")
    return {**receipt, "receipt_sha256": hashlib.sha256(receipt_raw).hexdigest()}
