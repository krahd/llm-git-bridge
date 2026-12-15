"""Operator-owned, exact application-module profile and request admission.

This module grants NO execution rights, network access or native profile writes.
Only the independent operator controller can create/revoke private records.
The running bridge must separately verify a pinned installed release, worker
identity, active process/service, sandbox scope and durable execution receipt.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

if __package__:
    from .application_modules import ModuleError, Registry, canonical, exact_fields, strict_json, text_field
    from .blender_inspection import BLENDER_SCOPED
    from .blender_edit import BLENDER_EDIT
    from .browser_visual import BROWSER_VISUAL
    from .mail_fixture import MAIL_FIXTURE
    from .module_catalog import APPLICATIONS, ReviewedProfile, prepare_module_operation
    from .module_permissions import ModuleIdentity, Choice, grant_reviewed
else:
    from application_modules import ModuleError, Registry, canonical, exact_fields, strict_json, text_field
    from blender_inspection import BLENDER_SCOPED
    from blender_edit import BLENDER_EDIT
    from browser_visual import BROWSER_VISUAL
    from mail_fixture import MAIL_FIXTURE
    from module_catalog import APPLICATIONS, ReviewedProfile, prepare_module_operation
    from module_permissions import ModuleIdentity, Choice, grant_reviewed

REGISTRY = APPLICATIONS
PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z", re.ASCII)
SHA = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
PROJECT = re.compile(r"[0-9a-f]{16}\Z", re.ASCII)
COMMIT = re.compile(r"[0-9a-f]{40}\Z", re.ASCII)
MAX_PROFILE = 32768
MAX_REQUEST = 131072


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _hash(value: object) -> str:
    if type(value) is not str or not SHA.fullmatch(value):
        raise ModuleError("invalid pinned digest")
    return value


def _id(value: object) -> str:
    if type(value) is not str or not PROFILE_ID.fullmatch(value):
        raise ModuleError("invalid profile id")
    return value


def _origin(value: object) -> str:
    if type(value) is not str or len(value) > 128:
        raise ModuleError("invalid browser origin")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ModuleError("invalid browser origin") from exc
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
            or parsed.netloc != f"127.0.0.1:{port}" or port is None
            or not 1024 <= port <= 65535 or parsed.path or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None):
        raise ModuleError("browser origin must be one numeric loopback listener")
    return value


def _scope(module: str, schema: int, value: object) -> dict:
    if module == "mail-fixture" and schema == 1:
        scope = exact_fields(value, {"synthetic"})
        if scope["synthetic"] is not True:
            raise ModuleError("mail fixture scope must remain synthetic")
        return {"synthetic": True}
    if module == "browser" and schema == 1:
        scope = exact_fields(value, {"origin", "project_sha256", "runtime_sha256"})
        return {"origin": _origin(scope["origin"]),
                "project_sha256": _hash(scope["project_sha256"]),
                "runtime_sha256": _hash(scope["runtime_sha256"])}
    if module == "blender" and schema == 2:
        scope = exact_fields(value, {"project_id", "scene", "listener_sha256"})
        if type(scope["project_id"]) is not str or not PROJECT.fullmatch(scope["project_id"]):
            raise ModuleError("Blender scope project id is invalid")
        return {"project_id": scope["project_id"],
                "scene": text_field(scope["scene"], 1024),
                "listener_sha256": _hash(scope["listener_sha256"])}
    if module == "blender" and schema == 3:
        scope = exact_fields(value, {"project_sha256", "scene", "runtime_sha256"})
        return {"project_sha256": _hash(scope["project_sha256"]),
                "scene": text_field(scope["scene"], 1024),
                "runtime_sha256": _hash(scope["runtime_sha256"])}
    raise ModuleError("unsupported module scope")


def parse_operation(value: object) -> dict:
    """A mailbox parameter is only a bounded *proposal*, never a grant."""
    raw = exact_fields(value, {"schema", "action", "profile_id", "profile_sha256",
                               "module", "module_schema", "module_action", "parameters"})
    if type(raw["schema"]) is not int or raw["schema"] != 1 or raw["action"] != "dispatch":
        raise ModuleError("unsupported module dispatch protocol")
    profile_id = _id(raw["profile_id"])
    profile_sha256 = _hash(raw["profile_sha256"])
    prepared = REGISTRY.prepare({"module": raw["module"], "schema": raw["module_schema"],
                                 "action": raw["module_action"], "parameters": raw["parameters"]})
    return {"schema": 1, "action": "dispatch", "profile_id": profile_id,
            "profile_sha256": profile_sha256, "module": prepared.module,
            "module_schema": prepared.schema, "module_action": prepared.action.name,
            "parameters": prepared.parameters()}


@dataclass(frozen=True)
class GrantedModule:
    profile_id: str
    sha256: str
    record: dict
    operation: dict
    effect: str
    max_seconds: int
    output_bytes: int
    normalised_sha256: str
    reviewed_grant: object


def _directory(directory: Path, home: Path, allowed_root: Path) -> None:
    # macOS temp homes may be provided through /var while resolve() yields
    # /private/var. Accept that system-level alias, NEVER a symlink inside the
    # reviewed owner's home directory.
    original_home, original_directory = Path(home), Path(directory)
    if (not original_home.is_absolute() or not original_directory.is_absolute()
            or not original_directory.is_relative_to(original_home)):
        raise ModuleError("module records are outside the agent-controlled root")
    relative = original_directory.relative_to(original_home)
    home = original_home.resolve()
    directory = home.joinpath(relative)
    allowed_root = Path(allowed_root).resolve()
    if (directory != original_directory.resolve()
            or directory.is_relative_to(allowed_root)
            or allowed_root.is_relative_to(directory)):
        raise ModuleError("module records are outside the agent-controlled root")
    current = home
    for part in relative.parts:
        current = current / part
        info = current.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or current.is_symlink()
                or (current == directory and info.st_mode & 0o077)):
            raise ModuleError("module profile directory is not owner-private")


def _private_bytes(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1 or
                not 0 < info.st_size <= limit):
            raise ModuleError("module profile file is not private and regular")
        data = bytearray()
        while len(data) <= limit:
            part = os.read(fd, min(8192, limit + 1 - len(data)))
            if not part:
                break
            data.extend(part)
        after = os.fstat(fd)
        if (len(data) != info.st_size
                or (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns)
                or (after.st_dev, after.st_ino) != (path.lstat().st_dev, path.lstat().st_ino)):
            raise ModuleError("module profile changed while being read")
        return bytes(data)
    finally:
        os.close(fd)


def parse_record(value: object) -> dict:
    p = exact_fields(value, {"schema", "profile_id", "enabled", "module", "module_schema",
                             "permitted_actions", "scope", "worker_sha256", "source_commit",
                             "bridge_instance_id", "drive_root_folder_id", "approval"})
    if type(p["schema"]) is not int or p["schema"] != 1 or p["enabled"] is not True:
        raise ModuleError("module profile is not enabled")
    profile_id = _id(p["profile_id"])
    module, schema = p["module"], p["module_schema"]
    if type(module) is not str or type(schema) is not int:
        raise ModuleError("invalid module profile selector")
    permitted = p["permitted_actions"]
    if (type(permitted) is not list or not permitted or len(permitted) > 8 or
            any(type(a) is not str for a in permitted) or len(set(permitted)) != len(permitted)):
        raise ModuleError("invalid permitted module actions")
    for action in permitted:
        if not any(module == m and schema == s and action == a
                   for m, s, a in (("browser", 1, "run-visual-check"),
                                   ("blender", 2, "inspect-scene"),
                                   ("blender", 2, "inspect-object"),
                                   ("blender", 3, "transform-and-render"),
                                   ("mail-fixture", 1, "health"),
                                   ("mail-fixture", 1, "search"),
                                   ("mail-fixture", 1, "list-unread"),
                                   ("mail-fixture", 1, "get-thread"))):
            raise ModuleError("unknown module action in enrolled profile")
    if (p["approval"] != "operator-reviewed-project" or
            type(p["source_commit"]) is not str or not COMMIT.fullmatch(p["source_commit"])):
        raise ModuleError("module profile does not name an approved source revision")
    return {"schema": 1, "profile_id": profile_id, "enabled": True,
            "module": module, "module_schema": schema, "permitted_actions": permitted,
            "scope": _scope(module, schema, p["scope"]),
            "worker_sha256": _hash(p["worker_sha256"]),
            "source_commit": p["source_commit"],
            "bridge_instance_id": text_field(p["bridge_instance_id"], 128),
            "drive_root_folder_id": text_field(p["drive_root_folder_id"], 128),
            "approval": "operator-reviewed-project"}


def admit(operation: object, *, directory: Path, home: Path, allowed_root: Path,
          release_commit: str, release_worker_sha256: str,
          bridge_instance_id: str, drive_root_folder_id: str,
          operation_id: str, effective_timeout: int) -> GrantedModule:
    """Validate an exact independent owner record and current release identity.

    This is solely admission. The actual listener/executable/runtime, effect,
    sandbox, budget, output receipts and module worker must be reverified by
    the supervising daemon immediately before execution.
    """
    parsed = parse_operation(operation)
    _directory(directory, home, allowed_root)
    path = directory / (parsed["profile_id"] + ".json")
    if path.is_symlink():
        raise ModuleError("module profile symlink forbidden")
    raw = _private_bytes(path, MAX_PROFILE)
    if _sha(raw) != parsed["profile_sha256"]:
        raise ModuleError("stale or altered reviewed module profile")
    record = parse_record(strict_json(raw))
    if (record["profile_id"] != parsed["profile_id"] or
            record["module"] != parsed["module"] or
            record["module_schema"] != parsed["module_schema"] or
            parsed["module_action"] not in record["permitted_actions"] or
            record["source_commit"] != release_commit or
            record["worker_sha256"] != release_worker_sha256 or
            record["bridge_instance_id"] != bridge_instance_id or
            record["drive_root_folder_id"] != drive_root_folder_id):
        raise ModuleError("module grant does not match the live source, mailbox or action")
    source_digest = _sha(canonical(parsed))
    resolved_identity = ModuleIdentity(
        record["module"], record["module_schema"], release_worker_sha256,
        parsed["profile_sha256"], _sha(canonical(record["scope"])),
        _sha(canonical({"bridge_instance_id": bridge_instance_id,
                        "drive_root_folder_id": drive_root_folder_id})))
    reviewed = frozenset(record["permitted_actions"])
    profile = ReviewedProfile(resolved_identity, reviewed, reviewed)
    prepared_operation = prepare_module_operation(
        {"name": parsed["module"], "action": parsed["module_action"],
         "parameters": {"schema": parsed["module_schema"],
                        "action": parsed["module_action"], **parsed["parameters"]}},
        profile, operation_id=operation_id,
        effective_timeout=effective_timeout,
        source_request_sha256=source_digest)
    reviewed_grant = grant_reviewed(
        prepared_operation, Choice.ALL_REVIEWED,
        recurring_actions=profile.recurring_actions, reviewed_actions=reviewed)
    if not reviewed_grant.matches(prepared_operation):
        raise ModuleError("current operation no longer matches its reviewed grant")
    prepared = prepared_operation.prepared
    return GrantedModule(record["profile_id"], parsed["profile_sha256"],
                         record, parsed, prepared.action.effect,
                         prepared.action.max_seconds, prepared.action.max_result_bytes,
                         prepared_operation.request_sha256, reviewed_grant)
