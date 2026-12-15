"""Independent native enrolment for the synthetic application-module canary.

This module is callable ONLY from the operator-owned Maintenance controller.
It cannot enrol Blender/browser or make network endpoints available. It
creates one exact synthetic fixture profile after a native review fingerprint,
and revokes it by replacing the pointer with a disabled record. History of
the exact preceding profile is preserved outside the agent root.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

if __package__:
    from .application_modules import canonical, strict_json
    from .application_module_profiles import ModuleError, _private_bytes, parse_record
    from .application_module_dispatch import release_evidence
else:
    from application_modules import canonical, strict_json
    from application_module_profiles import ModuleError, _private_bytes, parse_record
    from application_module_dispatch import release_evidence

PROFILE_ID = "synthetic-mail"
_ACTIONS = ["health", "search", "list-unread", "get-thread"]


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _root(home: Path, create=False):
    home = Path(home).resolve()
    base = home / ".config/local-executor-bridge"
    folder = base / "module-profiles"
    for node in (home / ".config", base, folder):
        if not node.exists() and create:
            node.mkdir(mode=0o700)
        info = node.lstat()
        if (node.is_symlink() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o022
                or (node == folder and info.st_mode & 0o077)):
            raise ModuleError("native module profile directory is unsafe")
    return folder


def _read_previous(folder: Path):
    path = folder / (PROFILE_ID + ".json")
    if not path.exists() and not path.is_symlink():
        return None
    raw = _private_bytes(path, 32768)
    value = strict_json(raw)
    if type(value) is not dict or value.get("profile_id") != PROFILE_ID:
        raise ModuleError("existing synthetic module profile is foreign")
    if value.get("enabled") is True:
        parse_record(value)
    elif value.get("enabled") is not False:
        raise ModuleError("existing synthetic profile state is invalid")
    return raw


def _expected(bridge, cfg):
    proof = release_evidence(bridge, cfg)
    return {
        "schema": 1, "profile_id": PROFILE_ID, "enabled": True,
        "module": "mail-fixture", "module_schema": 1,
        "permitted_actions": list(_ACTIONS), "scope": {"synthetic": True},
        "worker_sha256": proof["worker_sha256"], "source_commit": proof["commit"],
        "bridge_instance_id": cfg["bridge_instance_id"],
        "drive_root_folder_id": cfg["drive_root_folder_id"],
        "approval": "operator-reviewed-project",
    }


def preview(bridge, cfg, home, action):
    if action not in ("enable", "disable"):
        raise ModuleError("unknown native module profile action")
    expected = _expected(bridge, cfg)
    folder = _root(home, create=False) if (Path(home).resolve() / ".config/local-executor-bridge/module-profiles").exists() else None
    old = _read_previous(folder) if folder else None
    if action == "disable" and (old is None or strict_json(old).get("enabled") is not True):
        raise ModuleError("synthetic module profile is not active")
    record = expected if action == "enable" else {**strict_json(old), "enabled": False}
    report = {
        "kind": "application_module_native_review",
        "action": action, "profile_id": PROFILE_ID,
        "release_commit": expected["source_commit"],
        "previous_sha256": _sha(old) if old else None,
        "next_sha256": _sha(canonical(record)),
        "effect": "enable read-only synthetic fixture" if action == "enable" else
                  "revoke exact synthetic fixture profile",
        "network": False, "external_account": False,
        "actions": list(_ACTIONS), "reviewed_profile": record,
    }
    return {**report, "fingerprint": _sha(canonical(report))}


def apply(bridge, cfg, home, action, fingerprint):
    if type(fingerprint) is not str or len(fingerprint) != 64:
        raise ModuleError("exact native review fingerprint required")
    home = Path(home).resolve()
    folder = _root(home, create=True)
    lock_path = folder / ".native-module.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ModuleError("native profile lock differs from reviewed identity")
        fcntl.flock(fd, fcntl.LOCK_EX)
        report = preview(bridge, cfg, home, action)
        if report["fingerprint"] != fingerprint:
            raise ModuleError("module profile review changed; no changes made")
        previous = _read_previous(folder)
        new_record = report["reviewed_profile"]
        raw = canonical(new_record)
        if previous is not None:
            history = folder / ".history"
            if not history.exists():
                history.mkdir(mode=0o700)
            if history.is_symlink() or history.stat().st_mode & 0o077:
                raise ModuleError("unsafe native module history")
            history_file = history / (_sha(previous) + ".json")
            if history_file.exists():
                if _private_bytes(history_file, 32768) != previous:
                    raise ModuleError("existing history differs from previous record")
            else:
                write_exclusive(history_file, previous)
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".synthetic-profile-", dir=folder)
        try:
            os.fchmod(tmp_fd, 0o600)
            with os.fdopen(tmp_fd, "wb") as writer:
                writer.write(raw)
                writer.flush()
                os.fsync(writer.fileno())
            os.replace(tmp_name, folder / (PROFILE_ID + ".json"))
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        dir_fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return {"status": "application_module_profile_verified",
                "action": action, "profile_id": PROFILE_ID,
                "profile_sha256": _sha(raw), "source_commit": new_record["source_commit"],
                "history_preserved": True}
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def write_exclusive(path: Path, raw: bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as writer:
            writer.write(raw)
            writer.flush()
            os.fsync(writer.fileno())
    finally:
        os.close(fd)
