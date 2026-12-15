"""Profiled application action admission inside the existing v6 journal.

The dispatcher currently enables only the separately approved synthetic
fixture as a harmless, network-free native integration canary. Browser and
Blender schemas are validated by the common contract, but are NOT executable
until their own process/listener/output supervisor and contained workers have
passed native qualification. This prevents a typed request from silently
becoming arbitrary local process or network authority.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

if __package__:
    from .application_module_profiles import ModuleError, admit, parse_operation, parse_record, _private_bytes, _directory, MAX_PROFILE
    from .application_modules import canonical, strict_json
    from .mail_fixture import run_trusted
else:
    from application_module_profiles import ModuleError, admit, parse_operation, parse_record, _private_bytes, _directory, MAX_PROFILE
    from application_modules import canonical, strict_json
    from mail_fixture import run_trusted

_RELEASE_FILES = (
    "application_modules.py", "module_catalog.py", "module_permissions.py", "application_module_profiles.py",
    "application_module_dispatch.py", "application_module_native.py", "browser_visual.py",
    "browser_visual_worker.mjs", "blender_inspection.py", "blender_edit.py",
    "mail_fixture.py",
)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def release_evidence(bridge, cfg) -> dict:
    """Hash the actual installed release before granting module authority."""
    install = Path(__file__).resolve().parent
    home = Path.home().resolve()
    release_parent = home / ".local/share/local-executor-bridge-releases"
    if (install.parent != release_parent or len(install.name) != 40
            or any(ch not in "0123456789abcdef" for ch in install.name)
            or Path(__file__).resolve() != install / "application_module_dispatch.py"):
        raise ModuleError("application module dispatcher is not an installed release")
    identity = bridge.installed_build_identity()
    if (identity["build_source_commit"] != install.name or
            identity["build_code_integrity"] != "matches_manifest"):
        raise ModuleError("installed application module release is not verified")
    raw_manifest = bridge._private_release_bytes(install / "install-manifest.json", home)
    if _sha(raw_manifest) != identity["build_manifest_sha256"]:
        raise ModuleError("application release manifest changed")
    manifest = json.loads(raw_manifest)
    for filename in _RELEASE_FILES:
        module_path = install / filename
        if (manifest.get(filename.replace(".", "_") + "_sha256") !=
                _sha(bridge._private_release_bytes(module_path, home, 1 << 20))):
            raise ModuleError("installed module worker differs from manifest: " + filename)
    active_config = home / ".config/local-executor-bridge-releases" / install.name / "config.json"
    raw_config = bridge._private_release_bytes(active_config, home, 1 << 20)
    if (manifest.get("config_sha256") != _sha(raw_config)
            or json.loads(raw_config) != cfg):
        raise ModuleError("active module config differs from installed release")
    return {"commit": install.name,
            "worker_sha256": manifest["application_module_dispatch_py_sha256"]}


def _admit_for_release(bridge, cfg, operation, operation_id, timeout):
    proof = release_evidence(bridge, cfg)
    home = Path.home().resolve()
    directory = home / ".config/local-executor-bridge/module-profiles"
    return admit(operation, directory=directory, home=home,
                 allowed_root=Path(cfg["allowed_root"]),
                 release_commit=proof["commit"],
                 release_worker_sha256=proof["worker_sha256"],
                 bridge_instance_id=cfg["bridge_instance_id"],
                 drive_root_folder_id=cfg["drive_root_folder_id"],
                 operation_id=operation_id, effective_timeout=timeout)


def discover_profiles(bridge, cfg) -> dict | None:
    """Advertise only independently enrolled, verified, executable actions.

    Never expose the profile filename, loopback origin, scene identity, worker
    path, process token, installed hash or a private resource root.
    """
    proof = release_evidence(bridge, cfg)
    home = Path.home().resolve()
    directory = home / ".config/local-executor-bridge/module-profiles"
    if not directory.is_dir():
        return None
    _directory(directory, home, Path(cfg["allowed_root"]))
    entries = sorted(directory.glob("*.json"))
    if len(entries) > 16:
        return None
    advertised = []
    for path in entries:
        try:
            raw = _private_bytes(path, MAX_PROFILE)
            profile = parse_record(strict_json(raw))
            if (path.name != profile["profile_id"] + ".json"
                    or profile["source_commit"] != proof["commit"]
                    or profile["worker_sha256"] != proof["worker_sha256"]
                    or profile["bridge_instance_id"] != cfg["bridge_instance_id"]
                    or profile["drive_root_folder_id"] != cfg["drive_root_folder_id"]
                    or profile["module"] != "mail-fixture"):
                continue
            advertised.append({
                "profile_id": profile["profile_id"],
                "profile_sha256": _sha(raw),
                "module": profile["module"],
                "module_schema": profile["module_schema"],
                "actions": list(profile["permitted_actions"]),
                "approval": "operator-reviewed-project",
                "effects": ["read"],
            })
        except (OSError, ModuleError, ValueError, TypeError, RecursionError):
            continue
    return {"schema": 1, "profiles": advertised,
            "resource_checks": "at_admission"} if advertised else None


def preview(bridge, cfg, operation, timeout: int, operation_id: str) -> dict:
    """Admission plan for a typed module operation, before STARTED."""
    grant = _admit_for_release(bridge, cfg, operation, operation_id, timeout)
    if timeout > grant.max_seconds:
        raise ModuleError("module request exceeds enrolled action deadline")
    # Never confuse a static schema with an authorised live Blender/Chromium
    # listener or filesystem mutator. These require separate effect isolation.
    if grant.record["module"] != "mail-fixture" or grant.effect != "read":
        raise ModuleError("module worker needs independent runtime and containment enrolment")
    return {
        "module_profile_sha256": grant.sha256,
        "module_operation_id": operation_id,
        "module_request_sha256": grant.normalised_sha256,
        "module_name": grant.record["module"],
        "module_schema": grant.record["module_schema"],
        "module_action": grant.operation["module_action"],
        "module_effect": grant.effect,
        "module_output_bytes": grant.output_bytes,
        "module_source_commit": grant.record["source_commit"],
        "module_scope": "synthetic_fixture_only",
    }


def execute(bridge, cfg, operation, expected_plan, timeout: int, operation_id: str) -> dict:
    """One known-effect action after durable STARTED, no second journal.

    Caller must have admitted and journalled the request through bridge.py.
    The same owner profile and installed code are rechecked here.
    """
    before = preview(bridge, cfg, operation, timeout, operation_id)
    if before != expected_plan:
        raise ModuleError("module profile or worker changed since admission")
    parsed = parse_operation(operation)
    prepared = {"name": parsed["module"], "action": parsed["module_action"],
                "parameters": {"schema": parsed["module_schema"],
                               "action": parsed["module_action"],
                               **parsed["parameters"]}}
    raw = run_trusted(prepared)
    if len(raw) > before["module_output_bytes"]:
        raise ModuleError("module result exceeds reviewed action bound")
    return {"exit_code": 0, "application_module_result": json.loads(raw),
            "application_module_result_sha256": _sha(raw),
            "application_module_profile_sha256": before["module_profile_sha256"],
            "application_module_request_sha256": before["module_request_sha256"],
            "application_module_effect": before["module_effect"],
            "application_module_source": "synthetic_only",
            "application_module_verified": True}
