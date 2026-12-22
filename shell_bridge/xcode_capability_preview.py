"""Non-executing, fail-closed qualification prototype for an exact Xcode action.

This module is intentionally NOT a mailbox operation or admission path. It
compiles a locally enrolled profile and an exact request into a review record.
Actual Xcode build scripts, signing and device access need independent macOS
qualification before a registered executor can consume this record.
"""
import hashlib
import json
from pathlib import Path
import re
import stat
import plistlib
import xml.etree.ElementTree as ET

SHA256 = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[A-Za-z0-9._-]{1,128}")
TEAM = re.compile(r"[A-Z0-9]{10}")
DEVICE = re.compile(r"[0-9A-Fa-f-]{8,64}")
PROFILE_KEYS = {"source", "source_sha256", "project", "scheme", "target", "product", "configuration",
                "team", "device", "bundle_id", "output", "xcodebuild",
                "xcodebuild_sha256", "devicectl", "devicectl_sha256"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest_file(path):
    require(path.is_file() and not path.is_symlink(), "expected regular file")
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for piece in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(piece)
    return h.hexdigest()


def tree_digest(root):
    """Hash paths, type, permissions and content; reject links/special files."""
    require(root.is_dir() and not root.is_symlink(), "invalid snapshot root")
    inventory = []
    for entry in sorted(root.rglob("*")):
        mode = entry.lstat().st_mode
        require(stat.S_ISREG(mode) or stat.S_ISDIR(mode), "snapshot contains link or special file")
        row = [entry.relative_to(root).as_posix(), stat.S_IMODE(mode)]
        row.append(digest_file(entry) if stat.S_ISREG(mode) else None)
        inventory.append(row)
    return hashlib.sha256(json.dumps(inventory, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def canonical_path(value):
    require(isinstance(value, str) and value.startswith("/") and "\x00" not in value,
            "absolute local path required")
    candidate = Path(value)
    require(str(candidate) == value and candidate.resolve(strict=True) == candidate,
            "noncanonical or redirected path")
    return candidate


def matches(regex, value):
    return isinstance(value, str) and bool(regex.fullmatch(value))


def preview(profile, request):
    require(type(profile) is dict and set(profile) == PROFILE_KEYS, "invalid enrolled profile")
    require(type(request) is dict and request.get("action") in {"build", "install"},
            "invalid capability action")
    action = request["action"]
    require(set(request) == ({"action"} if action == "build" else {"action", "artifact_sha256"}),
            "caller overrides/extra parameters refused")
    require(matches(TEAM, profile["team"]) and matches(DEVICE, profile["device"]) and
            all(matches(TOKEN, profile[k]) for k in ("scheme", "target", "product", "configuration", "bundle_id")),
            "invalid enrolled team, device, scheme, configuration or bundle ID")
    require(profile["configuration"] in {"Debug", "Release"}, "unsupported configuration")
    source, output = map(canonical_path, (profile["source"], profile["output"]))
    require(source.is_dir() and output.is_dir() and source != output and
            not source.is_relative_to(output) and not output.is_relative_to(source),
            "source and output must be separate")
    project_name = profile["project"]
    require(matches(TOKEN, project_name) and project_name.endswith(".xcodeproj"),
            "expected exact root-level Xcode project")
    project = canonical_path(str(source / project_name))
    require(project.is_dir() and (project / "project.pbxproj").is_file(),
            "missing Xcode project")
    scheme = project / "xcshareddata" / "xcschemes" / (profile["scheme"] + ".xcscheme")
    require(scheme.is_file() and not scheme.is_symlink(), "missing exact shared scheme")
    require(profile["product"].endswith(".app"), "expected application product")
    structure = ET.parse(scheme).getroot()
    refs = structure.findall("./BuildAction/BuildActionEntries/BuildActionEntry/BuildableReference")
    require(len(refs) == 1 and refs[0].get("BlueprintName") == profile["target"] and
            refs[0].get("BuildableName") == profile["product"] and
            refs[0].get("ReferencedContainer") == "container:" + project_name and
            matches(TOKEN, refs[0].get("BlueprintIdentifier")),
            "shared scheme does not match exact enrolled target/product/container")
    require(not structure.findall(".//PreActions") and not structure.findall(".//PostActions"),
            "scheme pre/post actions are outside this qualification prototype")
    require(matches(SHA256, profile["source_sha256"]) and tree_digest(source) == profile["source_sha256"],
            "enrolled source snapshot changed")
    tools = {}
    for name in ("xcodebuild", "devicectl"):
        path = canonical_path(profile[name])
        require(path.name == name and matches(SHA256, profile[name + "_sha256"]) and
                digest_file(path) == profile[name + "_sha256"], "enrolled Xcode tool changed")
        tools[name] = str(path)
    if action == "build":
        require(not any(output.iterdir()), "build output directory must be empty")
        argv = [tools["xcodebuild"], "-project", str(project), "-scheme", profile["scheme"],
                "-configuration", profile["configuration"], "-destination", "id=" + profile["device"],
                "-derivedDataPath", str(output), "DEVELOPMENT_TEAM=" + profile["team"],
                "-disableAutomaticPackageResolution", "build"]
        effect = "Build and sign the selected project. Xcode build phases may execute project code."
    else:
        require(matches(SHA256, request["artifact_sha256"]), "exact artifact digest required")
        apps = list(output.rglob("*.app"))
        require(len(apps) == 1 and apps[0].name == profile["product"], "exactly one enrolled app product required")
        app = canonical_path(str(apps[0]))
        require(tree_digest(app) == request["artifact_sha256"], "app artifact changed")
        info = app / "Info.plist"
        require(info.is_file() and not info.is_symlink(), "missing app Info.plist")
        with info.open("rb") as stream:
            metadata = plistlib.load(stream)
        require(metadata.get("CFBundleIdentifier") == profile["bundle_id"],
                "artifact bundle identifier mismatch")
        argv = [tools["devicectl"], "device", "install", "app", "--device", profile["device"], str(app)]
        effect = "Install the exact reviewed app; may replace an existing app on the selected device."
    record = {"kind": "xcode_capability_qualification_preview", "action": action,
              "effect": effect, "profile": profile, "request": request, "argv": argv,
              "cwd": str(source), "source_read_only": str(source), "output_root": str(output),
              "network_authorized": False, "execution_authorized": False,
              "qualification_required": [
                  "locally controlled immutable snapshot and output; re-verify before admission",
                  "verify actual resolved Xcode target, bundle identifier, signing team and device",
                  "prove bounded build-script subprocess, cache, signing/keychain and device IPC access",
                  "verify code signature and team of built bundle before separate install review",
                  "native review, one-time decision, journal and STARTED/replay tests",
              ]}
    record["fingerprint"] = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return record
