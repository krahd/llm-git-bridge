"""Review and seal exact offline project driver bundles.

No source checkout code is executed during review. Only the independently
authenticated native controller may call publish_review or revoke. The daemon
can read and verify the resulting record, never enrol a project itself.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess

from project_model_protocol import (
    ProjectPolicy, canonical, decode, identifier, sha, driver_envelope,
)
from local_model import exact_keys, model_digest, require

MAX_FILE = 4 * 1024 * 1024
MAX_BUNDLE = 16 * 1024 * 1024
MAX_RUNTIME = 256 * 1024 * 1024
MAX_SPEC = 65536
REL = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\Z", re.ASCII)


def relative_name(value):
    require(type(value) is str and len(value) <= 256 and REL.fullmatch(value),
            "invalid relative bundle path")
    require(all(part not in (".", "..") for part in value.split("/")),
            "bundle traversal is prohibited")
    return value


def read_exact(path, limit, *, private=False, runtime=False):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path,
            "noncanonical or linked file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        owners = (0, os.getuid()) if runtime else (os.getuid(),)
        require(stat.S_ISREG(before.st_mode) and before.st_uid in owners and
                not before.st_mode & (0o077 if private else 0o022) and
                (runtime or before.st_nlink == 1) and before.st_size <= limit,
                "unsafe file ownership, mode, links or size")
        with os.fdopen(fd, "rb", closefd=False) as reader:
            raw = reader.read(limit + 1)
        def identity(st):
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                    st.st_ctime_ns, st.st_mode, st.st_uid, st.st_nlink)
        require(len(raw) == before.st_size <= limit and
                identity(before) == identity(os.fstat(fd)) == identity(path.lstat()),
                "file changed while being reviewed")
        return raw
    finally:
        os.close(fd)


def private_directory(path, home, agent_root, *, create=False):
    path, home, agent_root = map(Path, (path, home, agent_root))
    require(path.is_absolute() and home in path.parents and
            not path.is_relative_to(agent_root) and not agent_root.is_relative_to(path),
            "private project storage overlaps agent root")
    # Check each ancestor before creating anything; never follow a symlink.
    current = home
    for part in path.relative_to(home).parts:
        current = current / part
        if not os.path.lexists(current):
            require(create, "private project directory absent")
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
        st = current.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and
                not st.st_mode & (0o077 if current == path else 0o022),
                "unsafe project storage ancestor")
    require(path.resolve() == path, "project storage redirected")
    return path


def runtime_identity():
    # The specification cannot name an executable. Only one of these
    # administrator-installed Node paths is accepted in this protocol.
    for candidate in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
        if candidate.is_file():
            target = candidate.resolve(strict=True)
            require(target.is_relative_to(candidate.parent.parent) and
                    not target.is_relative_to(Path.home().resolve()) and
                    os.access(target, os.X_OK), "unsafe Node runtime")
            for parent in target.parents:
                st = parent.lstat()
                require(stat.S_ISDIR(st.st_mode) and st.st_uid in (0, os.getuid()) and
                        not st.st_mode & 0o022, "unsafe runtime ancestor")
            digest = sha(read_exact(target, MAX_RUNTIME, runtime=True))
            # Query only the independently installed binary, never source code.
            version = subprocess.run([str(target), "--version"], env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                                     capture_output=True, timeout=10, check=True)
            match = re.fullmatch(rb"v([0-9]+)\.([0-9]+)\.([0-9]+)\n?", version.stdout)
            require(match and (int(match[1]), int(match[2])) >= (22, 13),
                    "Node 22.13+ stable permission mode is required")
            require(sha(read_exact(target, MAX_RUNTIME, runtime=True)) == digest,
                    "Node runtime changed during verification")
            return {"path": str(target), "sha256": digest}
    raise ValueError("independently installed Node runtime unavailable")


def source_identity(directory, agent_root):
    # A Git identity is provenance, not a substitute for hashing actual bytes.
    # No hooks, network, Git credential helper, or source build is invoked.
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    def git(*args):
        result = subprocess.run(["/usr/bin/git", "-c", "core.fsmonitor=false",
                                 "-c", "core.hooksPath=/dev/null", "-C", str(directory), *args],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=10, check=True)
        require(len(result.stdout) < 4096, "unexpected Git provenance output")
        return result.stdout.decode("utf-8").strip()
    root = Path(git("rev-parse", "--show-toplevel")).resolve(strict=True)
    require(root.is_relative_to(agent_root) and directory.is_relative_to(root),
            "source checkout outside permitted root")
    commit = git("rev-parse", "--verify", "HEAD")
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "invalid checkout commit")
    # Do not run status or diff: repository-configured clean filters could
    # execute unreviewed code. The independently copied byte inventory is
    # authoritative even for generated files or a dirty source checkout.
    return commit


def review_spec(spec, agent_root, model_policy, model_profile_sha256, mailbox,
                *, runtime_lookup=runtime_identity, source_lookup=source_identity):
    spec, agent_root = Path(spec), Path(agent_root).resolve(strict=True)
    require(spec.is_absolute() and spec.is_relative_to(agent_root) and
            spec.resolve(strict=True) == spec, "spec must be inside permitted checkout")
    raw = read_exact(spec, MAX_SPEC)
    value = decode(raw, MAX_SPEC)
    exact_keys(value, ("schema", "driver", "files", "policy"))
    require(type(value["schema"]) is int and value["schema"] == 1, "unsupported bundle spec")
    driver = relative_name(value["driver"])
    require(driver.endswith(".mjs"), "only the reviewed Node ESM driver contract is supported")
    files = value["files"]
    require(type(files) is list and 1 <= len(files) <= 128, "invalid bundle file count")
    names = [relative_name(name) for name in files]
    require(len(set(names)) == len(names) and driver in names, "duplicate or missing bundle driver")
    # Refuse case-fold collisions on macOS and prefix conflicts on all hosts.
    folded = {name.casefold() for name in names}
    require(len(folded) == len(names) and
            not any("/".join(name.split("/")[:i]) in folded
                    for name in folded for i in range(1, len(name.split("/")))),
            "colliding bundle paths")
    data = {}
    total = 0
    for name in sorted(names):
        source = spec.parent / name
        require(source.resolve(strict=True) == source and source.is_relative_to(spec.parent),
                "linked or escaped bundle member")
        blob = read_exact(source, MAX_FILE)
        total += len(blob)
        require(total <= MAX_BUNDLE, "bundle exceeds reviewed byte limit")
        data[name] = blob
    inventory = [{"name": name, "sha256": sha(blob), "bytes": len(blob)} for name, blob in data.items()]
    runtime = runtime_lookup()
    exact_keys(runtime, ("path", "sha256"))
    model_digest(runtime["sha256"])
    require(type(runtime["path"]) is str and Path(runtime["path"]).is_absolute() and
            not Path(runtime["path"]).is_relative_to(agent_root), "runtime overlaps agent root")
    require(type(value["policy"]) is dict and
            not {"bundle_sha256", "driver_sha256", "runtime_sha256"} & value["policy"].keys(),
            "bundle hashes are calculated independently")
    require(value["policy"].get("source_commit") == source_lookup(spec.parent, agent_root),
            "declared source commit differs from checkout HEAD")
    policy = ProjectPolicy.parse({**value["policy"], "bundle_sha256": sha(canonical(inventory)),
                                  "driver_sha256": sha(data[driver]), "runtime_sha256": runtime["sha256"]})
    driver_envelope(policy, model_policy, "review", [])
    require(model_policy.preapproved, "project inference requires independently preapproved model policy")
    model_digest(model_profile_sha256)
    record = {"schema": 1, "mailbox": mailbox, "policy": policy.as_dict(),
              "model_profile_sha256": model_profile_sha256,
              "model_policy_sha256": model_policy.identity, "runtime": runtime,
              "driver": driver, "inventory": inventory, "previous_pointer_sha256": None}
    report = {"kind": "project_model_profile_review", "spec_sha256": sha(raw), "record": record,
              "network": "denied", "writes": "denied", "inference": "typed broker only"}
    return report, data


def storage(home, agent_root, *, create=False):
    return private_directory(Path(home) / "Library/Application Support/llm-git-bridge/project-model-profiles",
                             home, agent_root, create=create)


def read_record(root, project_id, expected_sha, home, agent_root):
    identifier(project_id)
    model_digest(expected_sha)
    current = private_directory(root / "current", home, agent_root)
    records = private_directory(root / "records", home, agent_root)
    pointer = decode(read_exact(current / (project_id + ".json"), MAX_SPEC, private=True), MAX_SPEC)
    exact_keys(pointer, ("schema", "project_id", "record_sha256", "enabled"))
    require(type(pointer["schema"]) is int and pointer["schema"] == 1 and
            pointer["project_id"] == project_id and pointer["enabled"] is True and
            pointer["record_sha256"] == expected_sha, "project profile revoked or changed")
    raw = read_exact(records / (expected_sha + ".json"), MAX_SPEC, private=True)
    require(sha(raw) == expected_sha, "project profile history changed")
    record = decode(raw, MAX_SPEC)
    exact_keys(record, ("schema", "mailbox", "policy", "model_profile_sha256",
                        "model_policy_sha256", "runtime", "driver", "inventory",
                        "previous_pointer_sha256"))
    if record["previous_pointer_sha256"] is not None:
        model_digest(record["previous_pointer_sha256"])
    require(type(record["schema"]) is int and record["schema"] == 1,
            "unsupported project profile record")
    policy = ProjectPolicy.parse(record["policy"])
    require(policy.as_dict()["project_id"] == project_id, "project identity changed")
    return record, policy


def verify_bundle(root, record, policy, home, agent_root, *, runtime_lookup=runtime_identity):
    p = policy.as_dict()
    require(record["runtime"] == runtime_lookup() and record["runtime"]["sha256"] == p["runtime_sha256"],
            "project runtime changed; re-enrol independently")
    bundle = private_directory(root / "bundles" / p["bundle_sha256"], home, agent_root)
    inventory = record["inventory"]
    require(type(inventory) is list and 1 <= len(inventory) <= 128 and
            sha(canonical(inventory)) == p["bundle_sha256"], "bundle inventory identity changed")
    expected = set()
    total = 0
    for item in inventory:
        exact_keys(item, ("name", "sha256", "bytes"))
        name = relative_name(item["name"])
        require(name not in expected, "duplicate bundle member")
        expected.add(name)
        raw = read_exact(bundle / name, MAX_FILE, private=True)
        total += len(raw)
        require(type(item["bytes"]) is int and item["bytes"] == len(raw) and
                item["sha256"] == sha(raw) and total <= MAX_BUNDLE, "sealed bundle member changed")
    actual = set()
    for directory, dirs, files in os.walk(bundle, followlinks=False):
        for child in dirs:
            node = Path(directory) / child
            require(not node.is_symlink(), "linked sealed bundle directory")
        for child in files:
            actual.add(str((Path(directory) / child).relative_to(bundle)))
            require(len(actual) <= 128, "unexpected bundle contents")
    require(actual == expected and record["driver"] in expected and
            sha(read_exact(bundle / record["driver"], MAX_FILE, private=True)) == p["driver_sha256"],
            "sealed driver or file inventory changed")
    return bundle


def publish_review(root, report, data, fingerprint, home, agent_root, *, runtime_lookup=runtime_identity):
    """Called only after native parent and exact review have been verified.

    Every immutable byte is written before the authoritative current pointer.
    A partial attempt preserves evidence but confers no usable authority.
    """
    from bridge import atomic_create, atomic_write
    require(sha(canonical(report)) == fingerprint, "project review fingerprint changed")
    record = report["record"]
    require(record["previous_pointer_sha256"] == report.get("previous_pointer_sha256"),
            "profile generation differs from reviewed pointer")
    policy = ProjectPolicy.parse(record["policy"])
    p = policy.as_dict()
    require(sorted(data) == sorted(item["name"] for item in record["inventory"]) and
            all(len(data[item["name"]]) == item["bytes"] and sha(data[item["name"]]) == item["sha256"]
                for item in record["inventory"]), "reviewed bundle bytes changed")
    private_directory(root, home, agent_root, create=True)
    lock_path = root / ".review.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and
                not st.st_mode & 0o077 and st.st_nlink == 1, "unsafe project profile lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(pointer_digest(root, p["project_id"], home, agent_root) ==
                report.get("previous_pointer_sha256"), "project pointer changed since review")
        bundle = private_directory(root / "bundles" / p["bundle_sha256"], home, agent_root, create=True)
        for name, blob in data.items():
            destination = bundle / relative_name(name)
            private_directory(destination.parent, home, agent_root, create=True)
            if not os.path.lexists(destination):
                atomic_create(destination, blob)
            require(read_exact(destination, MAX_FILE, private=True) == blob, "existing bundle differs")
        verify_bundle(root, record, policy, home, agent_root, runtime_lookup=runtime_lookup)
        records = private_directory(root / "records", home, agent_root, create=True)
        current = private_directory(root / "current", home, agent_root, create=True)
        raw = canonical(record)
        require(len(raw) <= MAX_SPEC, "profile record too large")
        digest = sha(raw)
        evidence = records / (digest + ".json")
        if not os.path.lexists(evidence):
            atomic_create(evidence, raw)
        require(read_exact(evidence, MAX_SPEC, private=True) == raw, "existing profile history differs")
        pointer = current / (p["project_id"] + ".json")
        atomic_write(pointer, canonical({"schema": 1, "project_id": p["project_id"],
                                        "record_sha256": digest, "enabled": True}))
        read_record(root, p["project_id"], digest, home, agent_root)
        return digest
    finally:
        os.close(fd)



def pointer_digest(root, project_id, home, agent_root):
    identifier(project_id)
    current = root / "current"
    if not os.path.lexists(current):
        return None
    private_directory(current, home, agent_root)
    path = current / (project_id + ".json")
    if not os.path.lexists(path):
        return None
    return sha(read_exact(path, MAX_SPEC, private=True))


def revoke_profile(root, project_id, expected_pointer, home, agent_root):
    from bridge import atomic_write, _open_model_lock
    identifier(project_id)
    model_digest(expected_pointer)
    with _open_model_lock(root / ".review.lock"):
        require(pointer_digest(root, project_id, home, agent_root) == expected_pointer,
                "project pointer changed since review")
        path = root / "current" / (project_id + ".json")
        value = decode(read_exact(path, MAX_SPEC, private=True))
        exact_keys(value, ("schema", "project_id", "record_sha256", "enabled"))
        require(value["project_id"] == project_id and value["enabled"] is True,
                "project already revoked or pointer invalid")
        read_record(root, project_id, value["record_sha256"], home, agent_root)
        raw = canonical({**value, "enabled": False})
        atomic_write(path, raw)
        require(read_exact(path, MAX_SPEC, private=True) == raw, "revocation not verified")
        return value["record_sha256"]
