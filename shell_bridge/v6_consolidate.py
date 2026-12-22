#!/usr/bin/env python3
"""Single-owner consolidation of Local Executor Bridge v6 on one Mac.

Run ONLY from an interactive operator context on the Mac itself, never as a
request through any bridge mailbox. Subcommands:

  census                 read-only inventory of every bridge registration,
                         process, lock holder, journal, approval and queue.
  migrate --plan P --fingerprint F
                         stop and retire every bridge claimant, install the
                         staged, manifest-verified release as the one
                         production LaunchAgent and verify exclusive ownership.
  rollback-preview --run DIR
                         verify a sealed, pre-bootstrap recovery and display
                         exact actions and a review fingerprint.
  rollback --run DIR --fingerprint F
                         reverse only that verified, reviewed preparation.

The migration never deletes journals, approvals, configs, binaries or Git
state: registrations and superseded install directories are archived under
the run directory. Historical indeterminate receipts are listed in a
quarantine ledger; they are terminal and are never replayed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from collections.abc import Iterator
import fcntl
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shlex
import stat
import subprocess
import sys
import time

LABEL_RE = re.compile(
    r"(?:com\.tom\.chatgpt-shell-bridge(?:[-.][A-Za-z0-9._-]+)?"
    r"|io\.llm-git-bridge\.[A-Za-z0-9._-]+"
    r"|net\.laurenzo\.local-executor-bridge(?:[-.][A-Za-z0-9._-]+)?)\Z")
DAEMON_RE = re.compile(r"(?:^|/)bridge\.py\s+daemon(?:\s|$)")
APPROVAL_APP_RE = re.compile(r"/[^/]+\.app/Contents/MacOS/local-executor-approval$")
ID_RE = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")
MANIFEST_FILES = {
    "bridge_sha256": "bridge.py",
    "workspace_sha256": "workspace.py",
    "workspace_retirement_sha256": "workspace_retirement.py",
    "approval_helper_sha256": "approval_helper.py",
    "trusted_operations_sha256": "trusted_operations.py",
    "bridge_mailbox_inspector_sha256": "bridge_mailbox_inspector.py",
    "ssh_pinned_helper_sha256": "ssh_pinned_helper.py",
    "approval_app_info_sha256": "Local Executor Approval.app/Contents/Info.plist",
    "approval_app_executable_sha256":
        "Local Executor Approval.app/Contents/MacOS/local-executor-approval",
}
STOP_WAIT_SECONDS = 60
HEALTH_WAIT_SECONDS = 120
OPEN_FILE_QUERY = ("/usr/sbin/lsof", "-b", "-w", "-nP", "-F0pfnDi")


class Hold(RuntimeError):
    """A fail-closed stop: nothing further may be changed automatically."""


def _raise_walk_error(error: OSError) -> None:
    raise error


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256(path.read_bytes())


def parse_open_files(raw: str, pid: int | None = None) -> Iterator[tuple[int, str, tuple[int, int] | None]]:
    if not raw.startswith("p") or not raw.endswith("\0\n"):
        raise Hold("open-file census is missing or incomplete")
    current_pid = None
    saw_file = False
    for record in raw[:-2].split("\0\n"):
        fields = record.split("\0")
        tag, value = fields[0][:1], fields[0][1:]
        if tag == "p" and value.isdecimal() and int(value) > 0 and len(fields) == 1:
            current_pid = int(value)
            if pid is not None and current_pid != pid:
                raise Hold("open-file census returned an unexpected process")
            continue
        if tag != "f" or not value or current_pid is None:
            raise Hold("open-file census returned a malformed record")
        saw_file = True
        attributes = {field[0]: field[1:] for field in fields[1:] if field}
        device, inode = attributes.get("D", ""), attributes.get("i", "")
        identity = None
        if re.fullmatch(r"0x[0-9a-fA-F]+", device) and inode.isdecimal():
            identity = (int(device, 16), int(inode))
        yield current_pid, attributes.get("n", ""), identity
    if not saw_file:
        raise Hold("open-file census returned no file records")


class Host:
    """All interaction with the OS. Tests substitute a fake."""

    uid = os.getuid()

    def run(self, argv: list[str], timeout: int = 30, check: bool = True) -> str:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        if check and cp.returncode != 0:
            raise Hold(f"command failed: {argv[0]} {argv[1] if len(argv) > 1 else ''} "
                       f"rc={cp.returncode}")
        return cp.stdout

    def launchctl_list(self) -> dict[str, int | None]:
        out = {}
        for line in self.run(["/bin/launchctl", "list"]).splitlines():
            fields = line.split(None, 2)
            if len(fields) == 3 and LABEL_RE.fullmatch(fields[2]):
                out[fields[2]] = int(fields[0]) if fields[0].isdecimal() else None
        return out

    def disabled_labels(self) -> dict[str, bool]:
        out = {}
        raw = self.run(["/bin/launchctl", "print-disabled", f"gui/{self.uid}"])
        for match in re.finditer(r'"([^"]+)"\s*=>\s*(disabled|enabled|true|false)', raw):
            if LABEL_RE.fullmatch(match.group(1)):
                out[match.group(1)] = match.group(2) in ("disabled", "true")
        return out

    def processes(self) -> dict[int, tuple[int, int, str]]:
        out = {}
        raw = self.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,pgid=,command="])
        for line in raw.splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) == 4 and all(p.isdigit() for p in parts[:3]):
                out[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3])
        return out

    def open_files(self, pid: int | None = None) -> Iterator[tuple[int, str, tuple[int, int] | None]]:
        # On macOS ordinary lsof can block on stat of an unrelated SMB mount.
        # Nonblocking mode still reports vnode names, device IDs and inodes.
        argv = list(OPEN_FILE_QUERY)
        if pid is not None:
            argv += ["-p", str(pid)]
        return parse_open_files(self.run(argv), pid)

    def open_lock_files(self, pid: int) -> list[str]:
        return sorted({name for _, name, _ in self.open_files(pid) if name.endswith(".lock")})

    def lock_holders(self, directory: Path) -> list[str]:
        # +D performs its own blocking traversal. Match both the reported
        # pathname and the local vnode identity to retain hard-link detection.
        resolved = directory.resolve()
        identities = set()
        if resolved.exists():
            for parent, dirs, files in os.walk(resolved, onerror=_raise_walk_error):
                for path in (Path(parent), *(Path(parent) / name for name in dirs + files)):
                    info = path.lstat()
                    identities.add((info.st_dev, info.st_ino))
        roots = (directory, resolved)
        return sorted({f"p{pid}" for pid, name, identity in self.open_files()
                       if identity in identities or (
                           name.startswith("/") and any(Path(name).is_relative_to(root) for root in roots)
                       )})

    def remote_queue(self, remote: str, requests_folder_id: str) -> list[str]:
        if not re.fullmatch(r"[A-Za-z0-9_-]+:", remote) or not ID_RE.fullmatch(requests_folder_id):
            raise Hold("unsafe remote or pinned requests folder identity")
        raw = self.run(["rclone", "--drive-root-folder-id", requests_folder_id,
                        "--timeout", "20s", "lsf", remote, "--files-only",
                        "--max-depth", "1"], timeout=60)
        names = raw.splitlines()
        if len(names) > 4096 or any("/" in n or not n for n in names):
            raise Hold("remote request listing is malformed or unbounded")
        return sorted(n for n in names if n.endswith(".json"))

    @staticmethod
    def _canary_remote_args(remote, folder, name):
        if (not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9_-]+:", remote)
                or not isinstance(folder, str) or not ID_RE.fullmatch(folder)
                or not isinstance(name, str) or not re.fullmatch(r"upgrade-canary-[0-9a-f]{64}\.json", name)):
            raise Hold("invalid pinned upgrade canary location")
        return ["rclone", "--drive-root-folder-id", folder, "--timeout", "20s",
                "--retries", "1", "--low-level-retries", "1"]

    def canary_matches(self, remote, folder, name):
        args = self._canary_remote_args(remote, folder, name)
        rows = self.run([*args, "lsf", remote, "--files-only", "--max-depth", "1",
                         "--include", "/" + name], timeout=60).splitlines()
        if len(rows) > 1 or any(row != name for row in rows):
            raise Hold("upgrade canary mailbox identity is ambiguous")
        return len(rows)

    def canary_submit(self, remote, folder, name, path):
        args = self._canary_remote_args(remote, folder, name)
        # No retry after a possibly delivered upload. The caller persists
        # the exact immutable request before invoking this method.
        self.run([*args, "copyto", "--immutable", str(path), remote + name], timeout=60)

    def canary_read(self, remote, folder, name):
        args = self._canary_remote_args(remote, folder, name)
        cp = subprocess.run([*args, "cat", "--count", str((1 << 20) + 1), remote + name],
                            capture_output=True, timeout=60)
        if cp.returncode != 0 or not 0 < len(cp.stdout) <= 1 << 20:
            raise Hold("upgrade canary result is unavailable or oversized")
        return cp.stdout

    def user_temp_dir(self) -> Path:
        # launchd agents inherit the per-user Darwin TMPDIR, which may differ
        # from this operator shell's TMPDIR.
        value = self.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"]).strip()
        if not value.startswith("/"):
            raise Hold("cannot determine the per-user launchd temporary directory")
        return Path(value)

    def launchctl(self, *args: str, check: bool = True) -> str:
        return self.run(["/bin/launchctl", *args], check=check)

    def signal(self, pid: int, sig: int) -> None:
        os.kill(pid, sig)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> float:
        return time.time()


def _owned_regular(path: Path, limit: int = 1 << 20) -> bytes:
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
            or meta.st_mode & 0o022 or meta.st_size > limit):
        raise Hold(f"unsafe or oversized file: {path}")
    return path.read_bytes()


def _program_arguments(plist: dict) -> list[str]:
    args = plist.get("ProgramArguments")
    if isinstance(args, list) and all(isinstance(a, str) for a in args):
        return args
    program = plist.get("Program")
    return [program] if isinstance(program, str) else []


def _daemon_target(args: list[str]) -> tuple[str | None, str | None]:
    scripts = [i for i, a in enumerate(args) if a.endswith("/bridge.py")]
    if len(scripts) != 1:
        return None, None
    i = scripts[0]
    config = None
    for j, a in enumerate(args):
        if a == "--config" and j + 1 < len(args):
            config = args[j + 1]
        elif a.startswith("--config="):
            config = a.partition("=")[2]
    if i + 1 < len(args) and args[i + 1] == "daemon":
        return args[i], config
    return args[i], None


def _read_config(path: str | None) -> dict:
    if not path:
        return {}
    try:
        cfg = json.loads(_owned_regular(Path(path), 1 << 16))
    except (OSError, ValueError, Hold):
        return {"_unreadable": True}
    keys = ("bridge_instance_id", "drive_root_folder_id", "requests_folder_id",
            "results_folder_id", "remote", "base_path", "state_dir",
            "operator_approval_app")
    return {k: cfg.get(k) for k in keys if k in cfg} if isinstance(cfg, dict) else {"_unreadable": True}


def journal_activity(state_dir: Path, *, ledger: bool = False) -> dict:
    """Bounded scan of live-risk evidence. Never reads command bodies."""
    out = {"entries": 0, "active_markers": [], "started_unfinished": [],
           "indeterminate_finished": 0}
    ids = []
    root = state_dir / "requests"
    if root.is_symlink():
        raise Hold(f"linked journal: {root}")
    if not root.is_dir():
        return out
    for entry in os.scandir(root):
        out["entries"] += 1
        if out["entries"] > 500000:
            raise Hold("journal exceeds bounded census size")
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        folder = Path(entry.path)
        started, finished = folder / "started.json", folder / "finished.json"
        if (folder / "active.json").exists():
            out["active_markers"].append(entry.name)
        if started.exists() and not finished.exists():
            out["started_unfinished"].append(entry.name)
        if finished.is_file() and not finished.is_symlink():
            try:
                raw = finished.read_bytes()
                if json.loads(raw).get("status") == "indeterminate":
                    out["indeterminate_finished"] += 1
                    if ledger:
                        ids.append({"request_id": entry.name, "finished_sha256": sha256(raw)})
            except (OSError, ValueError, AttributeError):
                pass
    out["active_markers"].sort()
    out["started_unfinished"].sort()
    if ledger:
        out["indeterminate_ledger"] = sorted(ids, key=lambda r: r["request_id"])
    return out


def approval_activity(state_dir: Path, now: float) -> dict:
    out = {"pending": 0, "unexpired": [], "unverifiable": []}
    approvals = state_dir / 'approvals'
    for directory in (approvals, approvals / 'menu-v1'):
        if directory.is_symlink():
            raise Hold(f'linked approval directory: {directory}')
        _scan_pending(directory / 'pending', now, out, state_dir if directory != approvals else None)
    return out


def _scan_pending(pending, now, out, state_dir):
    if pending.is_symlink():
        raise Hold(f"linked approval directory: {pending}")
    if not pending.is_dir():
        return
    for path in sorted(pending.iterdir()):
        out["pending"] += 1
        try:
            record = json.loads(_owned_regular(path, 8 << 20))
            expires = float(record["expires_at"])
            if record.get("request_id") != path.stem or not math.isfinite(expires):
                raise ValueError("binding")
            if expires > now:
                if state_dir is not None:
                    finished = state_dir / "requests" / path.stem / "finished.json"
                    if finished.exists():
                        marker = json.loads(_owned_regular(finished))
                        if record["request_sha256"] == marker.get("request_sha256"):
                            continue
                out["unexpired"].append(path.stem)
        except (OSError, ValueError, KeyError, TypeError, Hold):
            out["unverifiable"].append(path.name)


def _is_infrastructure(pid: int, daemon_pid: int, procs: dict) -> bool:
    """Transport polls and the wake lease are not request work.

    rclone calls stay in the daemon's own process group, whereas every request
    command is spawned in a new session; a request that runs rclone therefore
    never matches. The wake lease is the daemon's direct caffeinate child.
    """
    ppid, pgid, cmd = procs[pid]
    try:
        argv0 = shlex.split(cmd)[0]
    except (ValueError, IndexError):
        return False
    if Path(argv0).name == "rclone" and pgid == daemon_pid:
        return True
    return argv0 == "/usr/bin/caffeinate" and ppid == daemon_pid


def work_descendants(pid: int, procs: dict[int, tuple[int, int, str]]) -> list[int]:
    return [c for c in descendants(pid, procs) if not _is_infrastructure(c, pid, procs)]


def descendants(pid: int, procs: dict[int, tuple[int, int, str]]) -> list[int]:
    found: set[int] = set()
    while True:
        nxt = {p for p, (ppid, pgid, _) in procs.items()
               if p != pid and (ppid == pid or ppid in found or pgid == pid)}
        if nxt <= found:
            return sorted(found)
        found |= nxt


def census(home: Path, host: Host, *, queues: bool = True) -> dict:
    now = host.now()
    agents = home / "Library" / "LaunchAgents"
    loaded = host.launchctl_list()
    disabled = host.disabled_labels()
    procs = host.processes()
    registrations = []
    for plist_path in sorted(agents.glob("*.plist")):
        try:
            raw = _owned_regular(plist_path, 1 << 16)
            plist = plistlib.loads(raw)
        except (OSError, ValueError, Hold, plistlib.InvalidFileException):
            if LABEL_RE.fullmatch(plist_path.stem):
                registrations.append({"file": str(plist_path), "label": None,
                                      "problem": "unparseable"})
            continue
        if not isinstance(plist, dict):
            continue
        label = plist.get("Label")
        args = _program_arguments(plist)
        script, config = _daemon_target(args)
        is_bridge = (isinstance(label, str) and LABEL_RE.fullmatch(label)) or (
            script is not None and config is not None)
        if not is_bridge:
            continue
        registrations.append({
            "file": str(plist_path), "label": label if isinstance(label, str) else None,
            "filename_matches_label": plist_path.stem == label,
            "run_at_load": bool(plist.get("RunAtLoad")),
            "keep_alive": bool(plist.get("KeepAlive")),
            "script": script, "config_path": config,
            "script_sha256": sha256_file(Path(script)) if script and Path(script).is_file() else None,
            "config": _read_config(config), "plist_sha256": sha256(raw),
        })
    by_label: dict[str, list[dict]] = {}
    for reg in registrations:
        by_label.setdefault(reg["label"] or "<none>", []).append(reg)
    services = {}
    for label in sorted(set(by_label) | set(loaded)):
        regs = by_label.get(label, [])
        pid = loaded.get(label)
        entry = {"label": label, "registrations": [r["file"] for r in regs],
                 "loaded": label in loaded, "pid": pid,
                 "disabled": disabled.get(label, False),
                 "duplicate_declarations": len(regs) > 1, "children": [],
                 "lock_files": []}
        if pid is not None and pid in procs:
            entry["command"] = procs[pid][2][:400]
            entry["children"] = work_descendants(pid, procs)
            entry["lock_files"] = host.open_lock_files(pid)
        services[label] = entry
    launchd_pids = {s["pid"] for s in services.values() if s["pid"]}
    daemons = {pid: cmd[:400] for pid, (_, _, cmd) in procs.items() if DAEMON_RE.search(cmd)}
    approval_apps = {pid: cmd[:400] for pid, (_, _, cmd) in procs.items()
                     if APPROVAL_APP_RE.search(cmd)}
    states = {}
    mailboxes = {}
    for reg in registrations:
        cfg = reg.get("config", {})
        state = cfg.get("state_dir")
        if isinstance(state, str) and state not in states:
            sp = Path(state).expanduser()
            states[state] = {"journal": journal_activity(sp),
                             "approvals": approval_activity(sp, now)}
        root = cfg.get("drive_root_folder_id")
        if isinstance(root, str):
            key = f"{cfg.get('remote')}|{root}|{cfg.get('requests_folder_id')}"
            mailboxes.setdefault(key, {"remote": cfg.get("remote"), "root": root,
                                       "requests_folder_id": cfg.get("requests_folder_id"),
                                       "labels": []})["labels"].append(reg["label"])
    if queues:
        for box in mailboxes.values():
            try:
                box["pending"] = host.remote_queue(box["remote"], box["requests_folder_id"])
            except Hold as exc:
                box["pending_error"] = str(exc)
    report = {
        "schema": 1, "kind": "bridge_consolidation_census", "observed_at": now,
        "registrations": registrations, "services": services,
        "unregistered_daemons": sorted(p for p in daemons if p not in launchd_pids),
        "daemon_processes": daemons, "approval_apps": approval_apps,
        "states": states, "mailboxes": mailboxes,
    }
    stable = {k: v for k, v in report.items() if k not in ("observed_at",)}
    for state in stable["states"].values():
        state["approvals"] = dict(state["approvals"])
    report["fingerprint"] = sha256(json.dumps(stable, sort_keys=True, default=str).encode())
    return report


def verify_operator_context(host: Host) -> None:
    procs = host.processes()
    pid = os.getpid()
    for _ in range(64):
        if pid <= 1:
            return
        if pid not in procs:
            raise Hold("cannot verify operator process ancestry")
        ppid, _, cmd = procs[pid]
        if DAEMON_RE.search(cmd):
            raise Hold("refusing service management from inside a bridge-executed request")
        pid = ppid
    raise Hold("operator process ancestry is unexpectedly deep")


def verify_release(plan: dict) -> dict:
    release = Path(plan["release_dir"]).expanduser()
    if release.is_symlink() or not release.is_dir():
        raise Hold("release directory missing or symlinked")
    manifest_raw = _owned_regular(release / "install-manifest.json", 1 << 16)
    manifest = json.loads(manifest_raw)
    if manifest.get("schema") != 1 or manifest.get("source_commit") != plan["release_commit"]:
        raise Hold("release manifest does not name the planned source commit")
    for key, rel in MANIFEST_FILES.items():
        path = release / rel
        if path.is_symlink() or not path.is_file() or manifest.get(key) != sha256_file(path):
            raise Hold(f"release file does not match manifest: {rel}")
    # An operator UI is not a mailbox owner. When a release declares such
    # artifacts, their bytes must nevertheless be intact before cutover.
    optional = {
        "conversation_workflows_sha256": "conversation_workflows.py",
        "local_model_sha256": "local_model.py",
        "project_model_protocol_sha256": "project_model_protocol.py",
        "project_model_profiles_sha256": "project_model_profiles.py",
        "project_model_broker_sha256": "project_model_broker.py",
        "module_catalog_py_sha256": "module_catalog.py",
        "module_permissions_py_sha256": "module_permissions.py",
        "application_modules_py_sha256": "application_modules.py",
        "application_module_profiles_py_sha256": "application_module_profiles.py",
        "application_module_dispatch_py_sha256": "application_module_dispatch.py",
        "application_module_native_py_sha256": "application_module_native.py",
        "browser_visual_py_sha256": "browser_visual.py",
        "browser_visual_worker_mjs_sha256": "browser_visual_worker.mjs",
        "blender_inspection_py_sha256": "blender_inspection.py",
        "blender_edit_py_sha256": "blender_edit.py",
        "mail_fixture_py_sha256": "mail_fixture.py",
        "v6_consolidate_sha256": "v6_consolidate.py",
        "operator_stage_sha256": "operator_stage.py",
        "operator_quiescence_sha256": "operator_quiescence.py",
        "operator_retirement_sha256": "operator_retirement.py",
        "retirement_launcher_sha256": "Retire One Workspace.command",
        "maintenance_app_info_sha256": "Local Executor Maintenance.app/Contents/Info.plist",
        "maintenance_app_executable_sha256":
            "Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance",
    }
    for key, rel in optional.items():
        if key in manifest:
            candidate = release / rel
            if candidate.is_symlink() or not candidate.is_file() or manifest[key] != sha256_file(candidate):
                raise Hold("declared operator maintenance asset differs from release manifest")
    plist_path = release / "launchagent.plist"
    raw_plist = _owned_regular(plist_path, 1 << 16)
    if manifest.get("launchagent_plist_sha256") != sha256(raw_plist):
        raise Hold("release LaunchAgent does not match manifest")
    plist = plistlib.loads(raw_plist)
    args = _program_arguments(plist)
    script, config = _daemon_target(args)
    if (plist.get("Label") != plan["keeper_label"] or script != str(release / "bridge.py")
            or not config):
        raise Hold("release LaunchAgent label/program does not match the plan")
    raw_cfg = _owned_regular(Path(config), 1 << 16)
    if manifest.get("config_sha256") != sha256(raw_cfg):
        raise Hold("release config does not match manifest")
    cfg = json.loads(raw_cfg)
    if "local_model_profile_schema" in cfg:
        model = cfg.get("trusted_operations", {}).get("local-model")
        if (type(cfg["local_model_profile_schema"]) is not int
                or cfg["local_model_profile_schema"] != 1
                or not isinstance(model, dict)
                or model != {"executable": str(release / "local_model.py"),
                             "executable_sha256": manifest.get("local_model_sha256"),
                             "permitted_roots": [cfg.get("allowed_root")],
                             "permitted_actions": ["status", "generate"]}
                or not isinstance(manifest.get("local_model_sha256"), str)):
            raise Hold("local-model descriptor differs from exact release policy")
    expected = {"drive_root_folder_id": plan["root_id"],
                "requests_folder_id": plan["requests_id"],
                "results_folder_id": plan["results_id"],
                "state_dir": plan["state_dir"]}
    for key, value in expected.items():
        if cfg.get(key) != value:
            raise Hold(f"release config {key} differs from the planned production identity")
    env = plist.get("EnvironmentVariables") or {}
    for key in ("LOCAL_EXECUTOR_BRIDGE_STATE_DIR", "CHATGPT_SHELL_BRIDGE_STATE_DIR"):
        if env.get(key) != plan["state_dir"]:
            raise Hold("release LaunchAgent state environment differs from production")
    app = cfg.get("operator_approval_app")
    if app != str(release / "Local Executor Approval.app"):
        raise Hold("release approval app is not the release's own bundle")
    return {"plist_path": plist_path, "plist_raw": raw_plist, "config_path": Path(config),
            "config": cfg, "manifest": manifest, "manifest_sha256": sha256(manifest_raw)}


class RunLog:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        self.path = run_dir / "events.jsonl"
        self.actions_path = run_dir / "recovery-actions.jsonl"

    @staticmethod
    def _append(path: Path, record: dict) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW |
                     os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "ab") as out:
            meta = os.fstat(out.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                    or meta.st_mode & 0o077 or meta.st_nlink != 1):
                raise Hold("unsafe operator action log")
            out.write((json.dumps(record, sort_keys=True, default=str) + "\n").encode())
            out.flush()
            os.fsync(out.fileno())
        _fsync_dir(path.parent)

    def event(self, name: str, **data) -> None:
        self._append(self.path, {"at": time.time(), "event": name, **data})
        print(f"[consolidate] {name} " + json.dumps(data, sort_keys=True, default=str)[:300],
              flush=True)

    def action(self, kind: str, **data) -> None:
        """Record a reversible filesystem action BEFORE relying on it."""
        self._append(self.actions_path, {"at": time.time(), "kind": kind, **data})


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_file(source: Path, dest_dir: Path, log: RunLog) -> Path:
    """Move a file without overwrite: link (no-replace), verify, then unlink."""
    expected = sha256_file(source)
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = dest_dir / source.name
    if target.exists() or target.is_symlink():
        raise Hold(f"archive target exists: {target}")
    log.action("link_then_unlink", source=str(source), target=str(target), sha256=expected)
    os.link(source, target, follow_symlinks=False)
    if sha256_file(target) != expected:
        raise Hold(f"archived copy unverifiable; original retained: {source}")
    _fsync_dir(dest_dir)
    os.unlink(source)
    _fsync_dir(source.parent)
    return target


def rename_aside(source: Path, target: Path, log: RunLog) -> None:
    if target.exists() or target.is_symlink():
        raise Hold(f"rename target exists: {target}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta = source.lstat()
    log.action("rename", source=str(source), target=str(target),
               device=meta.st_dev, inode=meta.st_ino, mode=stat.S_IFMT(meta.st_mode))
    os.rename(source, target)
    _fsync_dir(source.parent)
    _fsync_dir(target.parent)


def wait_until(host: Host, predicate, seconds: float, what: str) -> None:
    deadline = host.now() + seconds
    while True:
        if predicate():
            return
        if host.now() >= deadline:
            raise Hold(f"timed out waiting for {what}")
        host.sleep(0.5)


def _gate_live_work(report: dict, log: RunLog, phase: str, production_state: str) -> None:
    """Hold on anything a stop could abandon or a new owner could misjudge.

    Live children and unexpired approvals block for every service. Journal
    in-flight evidence blocks for the production journal, which the new owner
    inherits; retired journals keep their historical markers as evidence.
    """
    problems = []
    for label, svc in report["services"].items():
        if svc["children"]:
            problems.append(f"{label} has live child processes {svc['children']}")
    if production_state not in report["states"]:
        problems.append("production state directory is not referenced by any registration")
    for state, data in report["states"].items():
        if data["approvals"]["unexpired"]:
            problems.append(f"{state} has actionable approvals {data['approvals']['unexpired']}")
        if state != production_state:
            continue
        if data["journal"]["active_markers"] or data["journal"]["started_unfinished"]:
            problems.append(f"{state} has in-flight or unresolved STARTED requests")
        if data["approvals"]["unverifiable"]:
            problems.append(f"{state} has unverifiable approval records")
    if report["unregistered_daemons"]:
        problems.append(f"unregistered bridge daemons {report['unregistered_daemons']}")
    log.event("gate_live_work", phase=phase, problems=problems)
    if problems:
        raise Hold("; ".join(problems))


def stop_service(label: str, svc: dict, host: Host, log: RunLog, *, disable: bool) -> None:
    unit = f"gui/{host.uid}/{label}"
    if disable:
        host.launchctl("disable", unit)
        log.event("disabled", label=label)
    if svc["loaded"]:
        host.launchctl("bootout", unit, check=False)
        log.event("bootout_requested", label=label, pid=svc["pid"])
    wait_until(host, lambda: label not in host.launchctl_list(), STOP_WAIT_SECONDS,
               f"{label} to unload")
    if svc["pid"]:
        wait_until(host, lambda: svc["pid"] not in host.processes(), STOP_WAIT_SECONDS,
                   f"{label} pid {svc['pid']} to exit")
    log.event("stopped", label=label)


def require_qualified_release(plan: dict, release: dict, identity: dict) -> None:
    """Recheck the qualified release and runtime at the cutover boundary."""
    if (identity.get("source_commit") != plan["release_commit"] or
            identity.get("manifest_sha256") != release.get("manifest_sha256")):
        raise Hold("release manifest changed since direct Mac qualification")
    args = _program_arguments(plistlib.loads(release["plist_raw"]))
    if not args:
        raise Hold("qualified release has no interpreter")
    python = Path(args[0]).resolve(strict=True)
    if (str(python) != identity.get("python_path") or
            python != Path(sys.executable).resolve(strict=True) or
            sha256_file(python) != identity.get("python_sha256") or
            sys.version != identity.get("python_version") or
            os.uname().release != identity.get("kernel_release") or
            os.uname().machine != identity.get("machine")):
        raise Hold("release runtime changed since direct Mac qualification")


def migrate(plan: dict, fingerprint: str, home: Path, host: Host, *,
            qualified_identity: dict | None = None) -> dict:
    home = home.resolve()
    verify_operator_context(host)
    _canonical_recovery_plan(home, plan)
    _require_independent_vault(home, verify_release(plan))
    with operator_mutation_guard(home):
        return _migrate_locked(plan, fingerprint, home, host,
                               qualified_identity=qualified_identity)


def recovery_history_review(home: Path, vault: Path) -> list[dict]:
    """Metadata-only history status, using the same admission rule as migration."""
    entries = list(vault.iterdir())
    if len(entries) > 1000:
        raise Hold("operator recovery history requires bounded reconciliation")
    records = []
    for run in sorted(entries):
        if run.name == ".operator.lock":
            continue
        record = {"run": run.name, "status": "unresolved", "last_event": None}
        records.append(record)
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run.name):
            record["reason"] = "unknown recovery entry"
            continue
        try:
            _private_recovery_dir(home, run)
            events = _action_lines(_recovery_bytes(run / "events.jsonl"))
        except (OSError, ValueError, Hold):
            record["reason"] = "recovery evidence is missing, unsafe or unreadable"
            continue
        if (events[0].get("event") != "begin" or
                events[0].get("run_dir") != str(run)):
            record["reason"] = "unverified prior operator run"
            continue
        names = [row.get("event") for row in events]
        if isinstance(names[-1], str):
            record["last_event"] = names[-1][:100]
        if names[-1] in ("complete", "rollback_filesystem_restored"):
            record["status"] = "terminal"
            continue
        if (events[0].get("mutation_protocol") == 1 and
                "service_mutation_intent" not in names and
                not (run / "recovery-actions.jsonl").exists() and
                not (run / "rollback-started.json").exists() and
                all(n in ("begin", "gate_live_work") for n in names)):
            record["status"] = "preflight_only"
            continue
        record["reason"] = "prior mutation is not reconciled"
    return records


def require_reconciled_runs(home: Path) -> None:
    vault = recovery_vault(home)
    for record in recovery_history_review(home, vault):
        if record["status"] == "unresolved":
            raise Hold("unresolved prior operator run; preserve evidence: " +
                       record["run"] + " (" + record["reason"] + ")")


def require_no_quiescence(home: Path) -> None:
    """Do not invalidate a paused keeper's independent restoration evidence."""
    active = home / "Library/Application Support/llm-git-bridge/operator-quiescence/active"
    if os.path.lexists(active):
        raise Hold("independent quiescence operation is active; restore it before migration or rollback")
    upgrade = home / "Library/Application Support/llm-git-bridge/operator-upgrade/active"
    if os.path.lexists(upgrade):
        raise Hold("independent upgrade intent is active; reconcile it before another mutation")
    locks = home / ".local/state/local-executor-bridge-locks"
    if not os.path.lexists(locks):
        return
    if locks.is_symlink() or not locks.is_dir():
        raise Hold("mailbox lock directory cannot be verified")
    with os.scandir(locks) as entries:
        for count, entry in enumerate(entries):
            if count >= 4096:
                raise Hold("mailbox lock inventory exceeds safe bound")
            if entry.name.startswith("maintenance-") and entry.name.endswith(".json"):
                raise Hold("admission hold exists; reconcile independently before migration or rollback")


def _migrate_locked(plan: dict, fingerprint: str, home: Path, host: Host, *,
                    qualified_identity: dict | None = None, held_upgrade=None) -> dict:
    if held_upgrade is None:
        require_no_quiescence(home)
    else:
        from operator_quiescence import UpgradeHold
        if (type(held_upgrade) is not UpgradeHold or held_upgrade.home != home or
                held_upgrade.target.plan != plan or qualified_identity is None):
            raise Hold("invalid exact-release upgrade hold")
        held_upgrade.pre_stop()
    keeper = plan["keeper_label"]
    if not LABEL_RE.fullmatch(keeper):
        raise Hold("keeper label is not a bridge label")
    release = verify_release(plan)
    verify_operator_context(host)
    require_reconciled_runs(home)
    report = census(home, host)
    if report["fingerprint"] != fingerprint:
        raise Hold("live census changed since operator review; re-run census")
    if qualified_identity is not None:
        release = verify_release(plan)
        require_qualified_release(plan, release, qualified_identity)
    _require_independent_vault(home, release)
    canonical = Path(plan["canonical_install_link"])
    if canonical.is_symlink():
        target = Path(os.readlink(canonical))
        if (target.parent != Path(plan["release_dir"]).parent
                or not re.fullmatch(r"[a-f0-9]{40}", target.name)
                or not target.is_dir()):
            raise Hold("original canonical symlink is not a preserved versioned release")
    for reg in report["registrations"]:
        if (Path(reg["file"]).parent != home / "Library/LaunchAgents"
                or not LABEL_RE.fullmatch(reg.get("label") or "")
                or not re.fullmatch(r"[0-9a-f]{64}", reg.get("plist_sha256", ""))):
            raise Hold("unknown registration; reconcile before stopping any owner")
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = recovery_vault(home, create=True) / run_id
    run_dir.mkdir(mode=0o700, exist_ok=False)
    _fsync_dir(run_dir.parent)
    log = RunLog(run_dir)
    write_recovery_record(run_dir / "plan.json", plan)
    write_recovery_record(run_dir / "census-before.json", report)
    log.event("begin", run_dir=str(run_dir), fingerprint=fingerprint, keeper=keeper,
              release_commit=plan["release_commit"], mutation_protocol=1)
    # Preserve every registration and configuration byte-for-byte first.
    copies = run_dir / "copies"
    copies.mkdir(mode=0o700)
    for i, reg in enumerate(report["registrations"]):
        dest = copies / f"{i:02d}-{Path(reg['file']).name}"
        raw = _owned_regular(Path(reg["file"]), 1 << 16)
        if sha256(raw) != reg["plist_sha256"]:
            raise Hold("registration changed since census before archival")
        dest.write_bytes(raw)
        if reg.get("config_path") and Path(reg["config_path"]).is_file():
            (copies / f"{i:02d}-config.json").write_bytes(Path(reg["config_path"]).read_bytes())
    _fsync_dir(copies)
    _gate_live_work(report, log, "pre-stop", plan["state_dir"])
    if held_upgrade is not None:
        held_upgrade.bind_run(run_dir)
        held_upgrade.pre_stop(report)
    # Fsync the intent before even the first disable call. A crash between
    # a launchctl side effect and its acknowledgement cannot become a fresh
    # migration merely because the operator reviews a new census.
    log.event("service_mutation_intent")

    # 1) Labels without a running process first (respawn loops), so that no
    #    claimant can take the mailbox when a running owner later releases it.
    services = report["services"]
    order = sorted(services, key=lambda l: (services[l]["pid"] is not None, l == keeper, l))
    for label in order:
        if label == "<none>":
            continue
        stop_service(label, services[label], host, log, disable=True)
    for pid in report["approval_apps"]:
        log.event("stopping_old_approval_app", pid=pid)
        try:
            host.signal(pid, 15)
        except ProcessLookupError:
            pass
        wait_until(host, lambda p=pid: p not in host.processes(), STOP_WAIT_SECONDS,
                   f"approval app {pid} to exit")

    after = census(home, host)
    write_recovery_record(run_dir / "census-stopped.json", after)
    if after["daemon_processes"] or after["approval_apps"] or any(
            s["loaded"] for s in after["services"].values()):
        raise Hold("bridge processes or loaded services remain after stop")
    lock_dirs = [Path("/tmp") / f"chatgpt-shell-bridge-{host.uid}",
                 home / ".local" / "state" / "local-executor-bridge-locks"]
    lock_dirs.append(host.user_temp_dir() / f"chatgpt-shell-bridge-{host.uid}")
    for directory in lock_dirs:
        if host.lock_holders(directory):
            raise Hold(f"a process still holds a bridge lock in {directory}")
    _gate_live_work(after, log, "post-stop", plan["state_dir"])
    if held_upgrade is not None:
        held_upgrade.post_stop()
    if after["registrations"] != report["registrations"]:
        raise Hold("registrations changed while owners were stopping")
    ledger = journal_activity(Path(plan["state_dir"]), ledger=True)
    write_recovery_record(run_dir / "indeterminate-ledger.json",
        {"state_dir": plan["state_dir"], "note": "terminal historical receipts; never replayed",
         "receipts": ledger["indeterminate_ledger"]})
    log.event("ledger_written", indeterminate=ledger["indeterminate_finished"])

    # 2) Retire every registration file out of the auto-start directory.
    retired = run_dir / "retired-launchagents"
    for reg in report["registrations"]:
        source = Path(reg["file"])
        if sha256(_owned_regular(source, 1 << 16)) != reg["plist_sha256"]:
            raise Hold("registration changed since stopped census")
        archive_file(source, retired, log)
    log.event("registrations_archived", count=len(report["registrations"]))

    # 3) Install the release at the canonical paths clients use.
    canonical = Path(plan["canonical_install_link"]).expanduser()
    releases = canonical.parent / "local-executor-bridge-releases"
    if canonical.is_symlink():
        log.action("remove_symlink", path=str(canonical), target=os.readlink(canonical))
        canonical.unlink()
        _fsync_dir(canonical.parent)
    elif canonical.exists():
        rename_aside(canonical, releases / f"retired-{run_id}-{canonical.name}", log)
    log.action("create_symlink", path=str(canonical), target=str(release["plist_path"].parent))
    canonical.symlink_to(release["plist_path"].parent)
    _fsync_dir(canonical.parent)
    for legacy in plan.get("legacy_coordinator_dirs", []):
        legacy_path = Path(legacy).expanduser()
        if legacy_path.exists() or legacy_path.is_symlink():
            rename_aside(legacy_path, releases / f"retired-{run_id}-{legacy_path.name}", log)
        log.action("create_dir", path=str(legacy_path))
        legacy_path.mkdir(mode=0o700)
        _fsync_dir(legacy_path.parent)
        shim = legacy_path / "workspace.py"
        log.action("create_symlink", path=str(shim), target=str(canonical / "workspace.py"))
        shim.symlink_to(canonical / "workspace.py")
        _fsync_dir(legacy_path)
    live_plist = home / "Library" / "LaunchAgents" / f"{keeper}.plist"
    if live_plist.exists() or live_plist.is_symlink():
        raise Hold("keeper registration still present after archival")
    log.action("create_file", path=str(live_plist), sha256=sha256(release["plist_raw"]))
    fd = os.open(live_plist, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(release["plist_raw"])
        handle.flush()
        os.fsync(handle.fileno())
    _fsync_dir(live_plist.parent)
    log.event("release_installed", canonical=str(canonical))
    seal_prebootstrap_recovery(run_dir, home, plan, release, log)

    # 4) Record the irreversible boundary BEFORE enabling any owner.
    if held_upgrade is not None:
        held_upgrade.validate_marker()
    log.event("point_of_no_automatic_return")
    host.launchctl("enable", f"gui/{host.uid}/{keeper}")
    host.launchctl("bootstrap", f"gui/{host.uid}", str(live_plist))
    log.event("bootstrapped", label=keeper)
    result = verify_single_owner(plan, home, host, log, run_dir)
    if held_upgrade is not None:
        from operator_quiescence import verify_upgrade_canary
        result.update(held_upgrade.finish(result))
        result.update(verify_upgrade_canary(held_upgrade, result["keeper_pid"]))
    log.event("complete", **result)
    if held_upgrade is not None:
        held_upgrade.archive()
    return {"run_dir": str(run_dir), **result}


def verify_single_owner(plan: dict, home: Path, host: Host, log: RunLog | None = None,
                        run_dir: Path | None = None) -> dict:
    keeper = plan["keeper_label"]
    release_dir = Path(plan["release_dir"]).expanduser()
    health_path = Path(plan["state_dir"]) / "health.json"
    release = verify_release(plan)
    cfg = release["config"]
    identity_fields = ("remote", "base_path", "drive_root_folder_id",
                       "requests_folder_id", "results_folder_id", "bridge_instance_id",
                       "allowed_root", "state_dir")

    def healthy() -> bool:
        loaded = host.launchctl_list()
        pid = loaded.get(keeper)
        if pid is None:
            return False
        try:
            health = json.loads(_owned_regular(health_path, 1 << 20))
            if not isinstance(health, dict) or health.get("kind") != "shell_bridge_health":
                return False
            updated = dt.datetime.fromisoformat(health["updated_at"].replace("Z", "+00:00"))
            if updated.tzinfo is None:
                return False
            age = host.now() - updated.timestamp()
            interval = float(cfg.get("health_seconds", 60))
            transport = float(cfg.get("rclone_timeout_seconds", 30))
            if not -5 <= age <= max(2*interval, interval+transport+10):
                return False
        except (OSError, ValueError, TypeError, KeyError, AttributeError, Hold, OverflowError):
            return False
        return (health.get("publisher_pid") == pid
                and health.get("build_source_commit") == plan["release_commit"]
                and health.get("build_manifest_sha256") == release["manifest_sha256"]
                and health.get("build_code_integrity") == "matches_manifest"
                and all(health.get(k) == cfg.get(k) for k in identity_fields))
    wait_until(host, healthy, HEALTH_WAIT_SECONDS, "fresh PID-bound release health")
    report = census(home, host, queues=False)
    loaded = {l: s for l, s in report["services"].items() if s["loaded"]}
    if list(loaded) != [keeper]:
        raise Hold(f"loaded bridge services are not exactly the keeper: {sorted(loaded)}")
    pid = loaded[keeper]["pid"]
    if list(report["daemon_processes"]) != [pid]:
        raise Hold("bridge daemon processes are not exactly the keeper's PID")
    live = home / "Library/LaunchAgents" / (keeper + ".plist")
    if (loaded[keeper]["registrations"] != [str(live)] or loaded[keeper]["disabled"]
            or _owned_regular(live, 1 << 16) != release["plist_raw"]):
        raise Hold("keeper registration differs from the verified release")
    process = host.processes().get(pid)
    if (process is None or _daemon_target(shlex.split(process[2])) !=
            (str(release_dir / "bridge.py"), str(release["config_path"]))):
        raise Hold("running keeper is not executing the release and configuration")
    if not healthy() or host.launchctl_list().get(keeper) != pid:
        raise Hold("keeper health or PID changed during verification")
    if verify_release(plan)["manifest_sha256"] != release["manifest_sha256"]:
        raise Hold("release manifest changed during owner verification")
    durable = home / ".local" / "state" / "local-executor-bridge-locks"
    held = [f for f in loaded[keeper]["lock_files"]
            if Path(f).parent == durable and Path(f).suffix == ".lock"]
    if not held:
        raise Hold("keeper does not hold the durable mailbox locks")
    for svc_label, svc in report["services"].items():
        if svc_label != keeper and svc["registrations"]:
            raise Hold(f"obsolete registration remains: {svc_label}")
    result = {"keeper_pid": pid, "durable_locks_held": len(held),
              "release_commit": plan["release_commit"],
              "manifest_sha256": release["manifest_sha256"]}
    if run_dir is not None:
        (run_dir / "census-after.json").write_text(json.dumps(report, indent=2, sort_keys=True, default=str))
    if log is not None:
        log.event("verified_single_owner", **result)
    return result


RECOVERY_LIMIT = 8 << 20
RECOVERY_FILES = ("plan.json", "census-before.json", "census-stopped.json",
                  "recovery-actions.jsonl", "indeterminate-ledger.json")


@contextmanager
def _open_recovery_vault_for_review(home: Path, root: Path):
    """Pin the one managed vault via directory FDs; never follow symlinks."""
    home = home.resolve(strict=True)
    vault = home / "Library/Application Support/llm-git-bridge/consolidation"
    if (not root.is_absolute() or root.resolve(strict=True) != root
            or vault.is_relative_to(root) or root.is_relative_to(vault)):
        raise Hold("operator recovery vault overlaps agent root or root is redirected")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(home, flags)
    try:
        for part in vault.relative_to(home).parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            meta = os.fstat(fd)
            if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
                raise Hold("unsafe recovery path owner or writable ancestor: " + part)
        meta = os.fstat(fd)
        mode = stat.S_IMODE(meta.st_mode)
        if mode not in (0o700, 0o755):
            raise Hold("unsupported recovery vault mode: " + oct(mode))
        if vault.resolve(strict=True) != vault:
            raise Hold("recovery vault redirected")
        actual = vault.lstat()
        if (actual.st_dev, actual.st_ino) != (meta.st_dev, meta.st_ino):
            raise Hold("recovery vault identity changed")
        yield vault, fd, meta
    finally:
        os.close(fd)


def _vault_permission_report(vault: Path, meta) -> dict:
    report = {"kind": "recovery_vault_permissions", "path": str(vault),
              "device": meta.st_dev, "inode": meta.st_ino, "owner": meta.st_uid,
              "group": meta.st_gid, "current_mode": format(stat.S_IMODE(meta.st_mode), "04o"),
              "target_mode": "0700",
              "effect": "Tighten only this directory; no recursive changes, no service changes."}
    report["fingerprint"] = sha256(json.dumps(report, sort_keys=True).encode())
    return report


def recovery_permissions_preview(home: Path, root: Path) -> dict:
    with _open_recovery_vault_for_review(home, root) as (vault, fd, meta):
        report = _vault_permission_report(vault, meta)
        # History is advisory here: permission review binds the inode/mode;
        # migration independently rechecks every run under its mutation lock.
        report["history"] = recovery_history_review(home.resolve(), vault)
        report["history_all_reconciled"] = all(
            item["status"] != "unresolved" for item in report["history"])
        return report


def repair_recovery_permissions(home: Path, root: Path, fingerprint: str) -> dict:
    with _open_recovery_vault_for_review(home, root) as (vault, fd, meta):
        report = _vault_permission_report(vault, meta)
        if report["fingerprint"] != fingerprint:
            raise Hold("recovery permission review is stale; no change made")
        # No service control or journal edit. Only narrow an existing
        # operator-owned 0755 directory to 0700, on the reviewed inode.
        if stat.S_IMODE(meta.st_mode) == 0o755:
            os.fchmod(fd, 0o700)
            os.fsync(fd)
        after = os.fstat(fd)
        current = vault.lstat()
        if (stat.S_IMODE(after.st_mode) != 0o700
                or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino)
                or after.st_uid != meta.st_uid or after.st_gid != meta.st_gid):
            raise Hold("recovery permission change requires reconciliation")
        _private_recovery_dir(home.resolve(), vault)
        return {"status": "recovery_permissions_verified", "path": str(vault),
                "mode": "0700", "changed": report["current_mode"] == "0755",
                "service_changes": False,
                "history": recovery_history_review(home.resolve(), vault)}


def _private_recovery_dir(home: Path, path: Path) -> None:
    if not path.is_absolute() or home not in path.parents or path.resolve() != path:
        raise Hold("redirected or foreign operator recovery directory")
    for node in (path, *path.parents):
        if node == home:
            break
        meta = node.lstat()
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & (0o077 if node == path else 0o022)):
            raise Hold("operator recovery directory is not private and owned: " + str(node) +
                       " (mode " + format(stat.S_IMODE(meta.st_mode), "04o") +
                       ", uid " + str(meta.st_uid) + ")")


def recovery_vault(home: Path, *, create: bool = False) -> Path:
    home = home.resolve()
    vault = home / "Library/Application Support/llm-git-bridge/consolidation"
    if create:
        current = home
        for part in vault.relative_to(home).parts:
            current = current / part
            try:
                current.mkdir(mode=0o700)
                _fsync_dir(current.parent)
            except FileExistsError:
                pass
            meta = current.lstat()
            if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid()
                    or meta.st_mode & 0o022):
                raise Hold("unsafe operator recovery ancestor")
    _private_recovery_dir(home, vault)
    return vault


def _require_independent_vault(home: Path, release: dict) -> None:
    root = release["config"].get("allowed_root")
    if root is None:  # Legacy direct-operator recovery fixtures/configs.
        return
    root = Path(root)
    vault = home / "Library/Application Support/llm-git-bridge/consolidation"
    if (not root.is_absolute() or root.resolve() != root
            or vault.is_relative_to(root) or root.is_relative_to(vault)):
        raise Hold("operator recovery vault overlaps the agent root")


@contextmanager
def operator_mutation_guard(home: Path):
    vault = recovery_vault(home, create=True)
    fd = os.open(vault / ".operator.lock", os.O_RDWR | os.O_CREAT |
                 os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or meta.st_nlink != 1):
            raise Hold("unsafe operator mutation lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Hold("another independent operator mutation is running") from exc
        yield
    finally:
        os.close(fd)


def _recovery_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as inp:
        meta = os.fstat(inp.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or meta.st_nlink != 1
                or meta.st_size >= RECOVERY_LIMIT):
            raise Hold("unsafe or oversized recovery evidence")
        raw = inp.read(RECOVERY_LIMIT)
    if len(raw) >= RECOVERY_LIMIT:
        raise Hold("oversized recovery evidence")
    return raw


def _unique_recovery_object(pairs: list[tuple[str, object]]) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise Hold("duplicate key in recovery evidence")
        out[key] = value
    return out


def _decode_recovery(raw: bytes) -> dict:
    obj = json.loads(raw, object_pairs_hook=_unique_recovery_object)
    if not isinstance(obj, dict):
        raise Hold("invalid recovery evidence")
    return obj


def write_recovery_record(path: Path, obj: dict) -> None:
    raw = (json.dumps(obj, sort_keys=True, default=str) + "\n").encode()
    if len(raw) >= RECOVERY_LIMIT:
        raise Hold("oversized recovery record")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    _fsync_dir(path.parent)


def _canonical_recovery_plan(home: Path, plan: dict) -> None:
    commit = plan.get("release_commit", "")
    if (not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)
            or plan.get("keeper_label") != "net.laurenzo.local-executor-bridge"
            or plan.get("state_dir") != str(home / ".local/state/chatgpt-shell-bridge")
            or plan.get("release_dir") != str(home / ".local/share/local-executor-bridge-releases" / commit)
            or plan.get("canonical_install_link") != str(home / ".local/share/local-executor-bridge")
            or plan.get("legacy_coordinator_dirs") != [str(home / ".local/share/chatgpt-shell-bridge")]):
        raise Hold("recovery plan is not the canonical fixed production layout")


def _action_lines(raw: bytes) -> list[dict]:
    if not raw.endswith(b"\n"):
        raise Hold("incomplete recovery action log")
    rows = [_decode_recovery(line) for line in raw.splitlines()]
    if not rows or len(rows) > 4096:
        raise Hold("invalid recovery action count")
    return rows


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _exact_link(path: Path, target: str) -> None:
    if not path.is_symlink() or os.readlink(path) != target:
        raise Hold("recovery symlink identity changed: " + str(path))


def _exact_file(path: Path, digest: str) -> None:
    if sha256(_owned_regular(path, 1 << 16)) != digest:
        raise Hold("recovery file identity changed: " + str(path))


def _exact_archive(path: Path, row: dict) -> None:
    meta = path.lstat()
    if (meta.st_uid != os.getuid() or meta.st_dev != row.get("device")
            or meta.st_ino != row.get("inode") or stat.S_IFMT(meta.st_mode) != row.get("mode")):
        raise Hold("archived installation identity changed: " + str(path))


def _validated_inverse_actions(run_dir: Path, home: Path, plan: dict,
                               before: dict, release: dict, raw: bytes) -> list[dict]:
    """Validate the complete fixed action sequence and prepared filesystem before any inverse."""
    _canonical_recovery_plan(home, plan)
    rows = _action_lines(raw)
    remaining = iter(rows)
    actions = []

    def take(kind: str, **expected) -> dict:
        row = next(remaining, None)
        if (row is None or row.get("kind") != kind
                or any(row.get(k) != v for k, v in expected.items())):
            raise Hold("unexpected or missing recovery action: " + kind)
        actions.append(row)
        return row

    agents = home / "Library/LaunchAgents"
    canonical = Path(plan["canonical_install_link"])
    legacy = Path(plan["legacy_coordinator_dirs"][0])
    releases = canonical.parent / "local-executor-bridge-releases"
    new_release = Path(plan["release_dir"])
    live = agents / (plan["keeper_label"] + ".plist")
    # The operator-controlled archives must not traverse symlinked directories.
    for directory in (agents, canonical.parent, releases, run_dir / "retired-launchagents"):
        if directory.resolve() != directory or not directory.is_dir():
            raise Hold("recovery parent directory redirected")
        meta = directory.lstat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
            raise Hold("unsafe recovery parent directory")
    seen = set()
    for reg in before["registrations"]:
        original = Path(reg["file"])
        digest = reg["plist_sha256"]
        if (original.parent != agents or original.suffix != ".plist" or original in seen
                or not LABEL_RE.fullmatch(reg.get("label") or "")):
            raise Hold("foreign or duplicate registration in recovery census")
        seen.add(original)
        archived = run_dir / "retired-launchagents" / original.name
        take("link_then_unlink", source=str(original), target=str(archived), sha256=digest)
        _exact_file(archived, digest)
        if original != live and _exists(original):
            raise Hold("registration restored or replaced outside recovery")
    if not seen or set((run_dir / "retired-launchagents").iterdir()) != {
            run_dir / "retired-launchagents" / p.name for p in seen}:
        raise Hold("registration archive does not match original census")
    # Only these fixed installation paths may be reversed, in this order.
    position = len(actions)
    if position < len(rows) and rows[position]["kind"] == "remove_symlink":
        row = take("remove_symlink", path=str(canonical))
        target = row.get("target")
        if (not isinstance(target, str) or Path(target).parent != releases
                or not re.fullmatch(r"[a-f0-9]{40}", Path(target).name)
                or not Path(target).is_dir()):
            raise Hold("original canonical symlink is not a preserved versioned release")
    elif position < len(rows) and rows[position]["kind"] == "rename":
        old = releases / ("retired-" + run_dir.name + "-" + canonical.name)
        row = take("rename", source=str(canonical), target=str(old))
        _exact_archive(old, row)
    take("create_symlink", path=str(canonical), target=str(new_release))
    _exact_link(canonical, str(new_release))
    position = len(actions)
    if position < len(rows) and rows[position]["kind"] == "rename":
        old = releases / ("retired-" + run_dir.name + "-" + legacy.name)
        row = take("rename", source=str(legacy), target=str(old))
        _exact_archive(old, row)
    take("create_dir", path=str(legacy))
    shim = legacy / "workspace.py"
    take("create_symlink", path=str(shim), target=str(canonical / "workspace.py"))
    if legacy.is_symlink() or not legacy.is_dir() or set(legacy.iterdir()) != {shim}:
        raise Hold("legacy shim directory contains foreign data")
    _exact_link(shim, str(canonical / "workspace.py"))
    digest = sha256(release["plist_raw"])
    take("create_file", path=str(live), sha256=digest)
    _exact_file(live, digest)
    if next(remaining, None) is not None:
        raise Hold("extra recovery action")
    return actions


def seal_prebootstrap_recovery(run_dir: Path, home: Path, plan: dict,
                               release: dict, log: RunLog) -> None:
    evidence = {name: _recovery_bytes(run_dir / name) for name in RECOVERY_FILES}
    _validated_inverse_actions(run_dir, home, plan, _decode_recovery(evidence["census-before.json"]),
                               release, evidence["recovery-actions.jsonl"])
    write_recovery_record(run_dir / "rollback-prepared.json", {
        "schema": 1, "run_id": run_dir.name,
        "manifest_sha256": release["manifest_sha256"],
        "evidence": {name: sha256(raw) for name, raw in evidence.items()},
    })
    log.event("rollback_prepared")


def recovery_snapshot(run_dir: Path, home: Path, host: Host, *,
                      held_upgrade=None) -> tuple[dict, list[dict]]:
    verify_operator_context(host)
    home = home.resolve()
    owned_lock_pid = None
    if held_upgrade is not None:
        from operator_quiescence import UpgradeHold, upgrade_run
        if (type(held_upgrade) is not UpgradeHold or held_upgrade.home != home or
                held_upgrade.old.host is not host or not held_upgrade._recovery_locks_held or
                upgrade_run(held_upgrade)[0] != run_dir):
            raise Hold("sealed inverse lacks exact held upgrade kernel lock proof")
        held_upgrade.validate_marker()
        owned_lock_pid = "p" + str(os.getpid())
    vault = recovery_vault(home)
    if run_dir.parent != vault or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run_dir.name):
        raise Hold("not an exact managed recovery run")
    _private_recovery_dir(home, run_dir)
    report = census(home, host, queues=False)
    if (report["daemon_processes"] or report["approval_apps"]
            or any(s["loaded"] for s in report["services"].values())):
        raise Hold("stop and disable every bridge service before a filesystem rollback")
    if _exists(run_dir / "rollback-started.json"):
        raise Hold("rollback already attempted; preserve evidence")
    events_raw = _recovery_bytes(run_dir / "events.jsonl")
    events = _action_lines(events_raw)
    names = [row.get("event") for row in events]
    if (names[0] != "begin" or events[0].get("run_dir") != str(run_dir)
            or names[-1] != "rollback_prepared" or names.count("rollback_prepared") != 1
            or any(n in names for n in ("point_of_no_automatic_return", "bootstrapped",
                                       "complete", "rollback_begin", "rollback_step"))):
        raise Hold("ambiguous, post-bootstrap or already-attempted rollback; preserve evidence")
    evidence = {name: _recovery_bytes(run_dir / name) for name in RECOVERY_FILES}
    seal_raw = _recovery_bytes(run_dir / "rollback-prepared.json")
    seal = _decode_recovery(seal_raw)
    plan = _decode_recovery(evidence["plan.json"])
    _canonical_recovery_plan(home, plan)
    release = verify_release(plan)
    _require_independent_vault(home, release)
    expected = {"schema": 1, "run_id": run_dir.name,
                "manifest_sha256": release["manifest_sha256"],
                "evidence": {name: sha256(raw) for name, raw in evidence.items()}}
    if seal != expected:
        raise Hold("sealed recovery evidence changed")
    before = _decode_recovery(evidence["census-before.json"])
    stopped = _decode_recovery(evidence["census-stopped.json"])
    if (events[0].get("fingerprint") != before["fingerprint"]
            or events[0].get("release_commit") != plan["release_commit"]):
        raise Hold("run identity differs from original census/plan")
    disabled = host.disabled_labels()
    if any(disabled.get(label) is not True for label in before["services"]):
        raise Hold("all original bridge labels must remain disabled")
    live = home / "Library/LaunchAgents" / (plan["keeper_label"] + ".plist")
    if [r["file"] for r in report["registrations"]] != [str(live)]:
        raise Hold("unexpected registration appeared since preparation")
    for path, old in stopped["states"].items():
        if (journal_activity(Path(path)) != old["journal"]
                or approval_activity(Path(path), host.now()) != old["approvals"]
                or old["journal"]["started_unfinished"] or old["journal"]["active_markers"]
                or old["approvals"]["unexpired"] or old["approvals"]["unverifiable"]):
            raise Hold("journal or approval evidence changed since stop")
    ledger = _decode_recovery(evidence["indeterminate-ledger.json"])
    if (ledger.get("state_dir") != plan["state_dir"] or
            ledger.get("receipts") != journal_activity(Path(plan["state_dir"]),
                                                       ledger=True)["indeterminate_ledger"]):
        raise Hold("historical indeterminate ledger changed")
    for directory in (Path("/tmp") / f"chatgpt-shell-bridge-{host.uid}",
                      home / ".local/state/local-executor-bridge-locks",
                      host.user_temp_dir() / f"chatgpt-shell-bridge-{host.uid}"):
        if any(pid != owned_lock_pid for pid in host.lock_holders(directory)):
            raise Hold("bridge lock still held by another process")
    actions = _validated_inverse_actions(run_dir, home, plan, before, release,
                                        evidence["recovery-actions.jsonl"])
    fingerprint = sha256((sha256(events_raw) + sha256(seal_raw) +
                          report["fingerprint"]).encode())
    return {"kind": "prebootstrap_recovery_review", "run": str(run_dir),
            "release_commit": plan["release_commit"], "fingerprint": fingerprint,
            "actions": actions, "service_effect": "none; every label remains disabled",
            "preserves_journals": True}, actions


def rollback(run_dir: Path, home: Path, host: Host, fingerprint: str | None = None) -> None:
    """Reverse only a complete, reviewed pre-bootstrap preparation; never replay."""
    verify_operator_context(host)
    with operator_mutation_guard(home.resolve()):
        _rollback_locked(run_dir, home, host, fingerprint)


def _rollback_locked(run_dir: Path, home: Path, host: Host, fingerprint: str | None, *,
                     held_upgrade=None) -> None:
    if held_upgrade is None:
        require_no_quiescence(home)
    else:
        from operator_quiescence import UpgradeHold, upgrade_run
        if (type(held_upgrade) is not UpgradeHold or held_upgrade.home != home or
                held_upgrade.old.host is not host or upgrade_run(held_upgrade)[0] != run_dir):
            raise Hold("invalid exact-release upgrade recovery")
        held_upgrade.validate_marker()
    review, actions = recovery_snapshot(run_dir, home, host, **(
        {"held_upgrade": held_upgrade} if held_upgrade is not None else {}))
    if fingerprint != review["fingerprint"]:
        raise Hold("recovery review fingerprint is missing or stale")
    log = RunLog(run_dir)
    # Durable STARTED marker prevents any repeat after a crash or partial recovery.
    write_recovery_record(run_dir / "rollback-started.json", {"fingerprint": fingerprint})
    log.event("rollback_begin", fingerprint=fingerprint, actions=len(actions))
    for action in reversed(actions):
        kind = action["kind"]
        if kind == "create_symlink":
            path = Path(action["path"])
            _exact_link(path, action["target"])
            path.unlink()
            _fsync_dir(path.parent)
        elif kind == "create_file":
            path = Path(action["path"])
            _exact_file(path, action["sha256"])
            # Preserve the generated registration too, rather than discarding it.
            rollback_log = RunLog(run_dir)
            rollback_log.actions_path = run_dir / "rollback-actions.jsonl"
            archive_file(path, run_dir / "rollback-generated", rollback_log)
        elif kind == "create_dir":
            path = Path(action["path"])
            if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
                raise Hold("generated shim directory is no longer empty")
            path.rmdir()
            _fsync_dir(path.parent)
        elif kind == "remove_symlink":
            path = Path(action["path"])
            if _exists(path):
                raise Hold("canonical path occupied during recovery")
            path.symlink_to(action["target"])
            _fsync_dir(path.parent)
        elif kind == "rename":
            source, target = Path(action["source"]), Path(action["target"])
            _exact_archive(target, action)
            if _exists(source):
                raise Hold("original installation path occupied during recovery")
            os.rename(target, source)
            _fsync_dir(source.parent)
            _fsync_dir(target.parent)
        elif kind == "link_then_unlink":
            source, target = Path(action["source"]), Path(action["target"])
            _exact_file(target, action["sha256"])
            if _exists(source):
                raise Hold("original registration path occupied during recovery")
            # Restore independent bytes, not a hardlink to the preserved
            # archive. A live registration must have a single link.
            raw = _owned_regular(target, 1 << 16)
            if sha256(raw) != action["sha256"]:
                raise Hold("archived registration changed during inverse")
            fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            _exact_file(source, action["sha256"])
            _fsync_dir(source.parent)
        log.event("rollback_step", kind=kind, path=action.get("path") or action.get("source"))
    log.event("rollback_filesystem_restored",
              note="services remain disabled; reconcile and bootstrap ONE owner locally")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("census")
    c.add_argument("--no-queues", action="store_true")
    m = sub.add_parser("migrate")
    m.add_argument("--plan", required=True)
    m.add_argument("--fingerprint", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--plan", required=True)
    preview = sub.add_parser("rollback-preview")
    preview.add_argument("--run", required=True)
    r = sub.add_parser("rollback")
    r.add_argument("--run", required=True)
    r.add_argument("--fingerprint", required=True)
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print("HOLD: this operator tool only runs on the macOS host", file=sys.stderr)
        return 2
    host, home = Host(), Path.home()
    try:
        if args.cmd == "census":
            print(json.dumps(census(home, host, queues=not args.no_queues),
                             indent=2, sort_keys=True, default=str))
        elif args.cmd == "migrate":
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise Hold("direct recovery migration requires an interactive operator terminal")
            plan = json.loads(Path(args.plan).read_text())
            print(json.dumps(migrate(plan, args.fingerprint, home, host), indent=2))
        elif args.cmd == "verify":
            plan = json.loads(Path(args.plan).read_text())
            print(json.dumps(verify_single_owner(plan, home, host), indent=2))
        elif args.cmd == "rollback-preview":
            review, _ = recovery_snapshot(Path(args.run), home, host)
            print(json.dumps(review, indent=2, sort_keys=True))
        else:
            rollback(Path(args.run), home, host, args.fingerprint)
    except (Hold, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"CONSOLIDATION_HOLD: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
