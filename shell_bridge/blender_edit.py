"""Fixed edit-and-render operation for an enrolled disposable Blender project.

Use in the reviewed Blender worker after the supervisor has isolated the
process, pinned the input project and prepared a private artifact directory.
The caller cannot choose a path, engine, add-on, script or executable.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import stat

if __package__:
    from .application_modules import Action, Module, ModuleError, exact_fields, text_field
else:
    from application_modules import Action, Module, ModuleError, exact_fields, text_field


def _transform(value: object) -> dict:
    params = exact_fields(value, {"object", "location"})
    location = params["location"]
    if (type(location) is not list or len(location) != 3
            or any(type(axis) not in (int, float) or not -10_000 <= axis <= 10_000
                   or not math.isfinite(axis) for axis in location)):
        raise ModuleError("invalid Blender location")
    return {"object": text_field(params["object"], 160), "location": [float(axis) for axis in location]}


BLENDER_EDIT = Module("blender", 3, (
    Action("transform-and-render", "filesystem-write", _transform, 120, 16 * 1024),
))


def _artifact(path: Path, limit: int) -> dict:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise ModuleError("invalid Blender artifact type or size")
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        if os.fstat(file.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise ModuleError("Blender artifact changed during verification")
    return {"name": path.name, "bytes": info.st_size, "sha256": digest}


def render_transform(bpy, plan, *, project: Path, scene_name: str, artifacts: Path) -> dict:
    """Transform a scene member, save a new project copy, render and reopen it."""
    if (Path(bpy.data.filepath).resolve() != project or bpy.context.scene.name != scene_name):
        raise ModuleError("Blender project or active scene differs from the enrolled scope")
    if (not artifacts.is_absolute() or artifacts.resolve(strict=True) != artifacts
            or artifacts == project.parent or not artifacts.is_dir() or any(artifacts.iterdir())):
        raise ModuleError("a new private Blender artifacts directory is required")
    directory = artifacts.stat()
    if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise ModuleError("Blender artifacts directory is not private")
    params = _transform(plan)
    scene = bpy.context.scene
    target = scene.objects.get(params["object"])
    if target is None or target.library is not None:
        raise ModuleError("Blender object is not an editable member of the enrolled scene")
    before = tuple(target.location)
    target.location = params["location"]
    saved_location = tuple(target.location)
    edited = artifacts / "edited.blend"
    image_path = artifacts / "render.png"
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 8
    scene.render.resolution_x = 320
    scene.render.resolution_y = 240
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = str(image_path)
    if bpy.ops.wm.save_as_mainfile(filepath=str(edited)) != {"FINISHED"}:
        raise ModuleError("Blender did not save the edited project")
    if bpy.ops.render.render(write_still=True) != {"FINISHED"}:
        raise ModuleError("Blender did not complete the render")
    if bpy.ops.wm.open_mainfile(filepath=str(edited), load_ui=False, use_scripts=False) != {"FINISHED"}:
        raise ModuleError("Blender did not reopen the edited project")
    reopened = bpy.context.scene.objects.get(params["object"])
    if (Path(bpy.data.filepath).resolve() != edited or bpy.context.scene.name != scene_name
            or reopened is None or tuple(reopened.location) != saved_location):
        raise ModuleError("Saved Blender object transform could not be verified")
    image = bpy.data.images.load(str(image_path), check_existing=False)
    if tuple(image.size) != (320, 240):
        raise ModuleError("Blender render dimensions differ from the reviewed operation")
    return {"before": list(before), "location": list(saved_location),
            "artifacts": [_artifact(edited, 512 << 20), _artifact(image_path, 16 << 20)],
            "resolution": list(image.size)}
