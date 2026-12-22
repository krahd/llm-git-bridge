#!/usr/bin/env python3
"""Operator-local source staging and exact Mac qualification.

Never a mailbox action. Fetch public canonical GitHub main into an operator-
private snapshot; do not trust or modify an agent-writable source checkout.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import stat
import subprocess
import sys
import tempfile

import v6_consolidate as v6

CANONICAL_URL = "https://github.com/krahd/llm-git-bridge.git"
PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
KEEPER = "net.laurenzo.local-executor-bridge"
HASH = re.compile(r"[0-9a-f]{40}\Z")
ACTIONS = ("bridge-static", "bridge-core-tests", "bridge-mac-tests")
IDENTITY = ("remote", "base_path", "drive_root_folder_id", "requests_folder_id",
            "results_folder_id", "bridge_instance_id", "state_dir", "allowed_root")


def need(value: bool, reason: str) -> None:
    if not value:
        raise v6.Hold(reason)


def git_env(home: Path) -> dict[str, str]:
    return {"PATH": PATH, "HOME": str(home), "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/usr/bin/false", "PYTHONDONTWRITEBYTECODE": "1"}


def run(argv: list[str], *, timeout: int = 30, env: dict | None = None,
        cwd: Path = Path("/")) -> str:
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                        cwd=cwd, env=env or git_env(Path.home()))
    if cp.returncode != 0:
        raise v6.Hold("operator subprocess failed: " + argv[0] +
                      " (exit " + str(cp.returncode) + ")")
    need(len(cp.stdout) < 128000, "operator subprocess output exceeds limit")
    return cp.stdout.strip()


def _config_path_is_private(home: Path, path: Path) -> bool:
    if not path.is_absolute() or home not in path.parents or path.name != "config.json":
        return False
    config_root = home / ".config"
    if not (path.parent == config_root / "local-executor-bridge" or
            (path.parent.parent == config_root / "local-executor-bridge-releases"
             and HASH.fullmatch(path.parent.name))):
        return False
    for node in (path, *path.parents):
        if node == home:
            return True
        info = node.lstat()
        if info.st_uid != os.getuid() or stat.S_ISLNK(info.st_mode):
            return False
        if node == path:
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                return False
        elif not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
            return False
    return False


def read_current_config(home: Path, host: v6.Host | None = None) -> tuple[Path, dict]:
    """Follow the actually loaded keeper's private config, never a stale alias."""
    host = host or v6.Host()
    registration = home / "Library/LaunchAgents" / (KEEPER + ".plist")
    plist = plistlib.loads(v6._owned_regular(registration, 1 << 16))
    need(plist.get("Label") == KEEPER, "unexpected production registration label")
    script, config = v6._daemon_target(v6._program_arguments(plist))
    need(bool(script and config), "production registration has no fixed daemon/config")
    pid = host.launchctl_list().get(KEEPER)
    need(isinstance(pid, int) and pid > 0, "keeper is not loaded; use recovery procedure")
    process = host.processes().get(pid)
    need(process is not None and v6._daemon_target(shlex.split(process[2])) == (script, config),
         "live keeper process differs from its registration")
    path = Path(config)
    need(_config_path_is_private(home, path), "live production config is not private and managed")
    value = json.loads(v6._owned_regular(path, 1 << 16))
    need(isinstance(value, dict) and all(isinstance(value.get(k), str) and value[k]
         for k in (*IDENTITY, "shell")), "production identity incomplete")
    need(value["state_dir"] == str(home / ".local/state/chatgpt-shell-bridge"),
         "unexpected production journal directory")
    root = Path(value["allowed_root"])
    need(root.is_absolute() and root.is_dir() and root.resolve() == root,
         "allowed root is missing or redirected")
    health = json.loads(v6._owned_regular(Path(value["state_dir"]) / "health.json", 1 << 20))
    need(health.get("publisher_pid") == pid and health.get("build_code_integrity") == "matches_manifest",
         "production health does not identify the loaded keeper")
    need(all(health.get(k) == value[k] for k in IDENTITY),
         "production health/config identity mismatch")
    commit = health.get("build_source_commit")
    need(isinstance(commit, str) and HASH.fullmatch(commit) is not None,
         "invalid installed build identity")
    executable = Path(script).resolve()
    canonical = home / ".local/share/local-executor-bridge/bridge.py"
    versioned = home / ".local/share/local-executor-bridge-releases" / commit / "bridge.py"
    need(executable in (canonical, versioned) and executable.is_file(),
         "loaded bridge code is outside the recognised installed release")
    manifest_raw = v6._owned_regular(executable.parent / "install-manifest.json", 1 << 16)
    manifest = json.loads(manifest_raw)
    need(manifest.get("source_commit") == commit and
         hashlib.sha256(manifest_raw).hexdigest() == health.get("build_manifest_sha256") and
         manifest.get("bridge_sha256") == v6.sha256_file(executable),
         "loaded release does not match its reported manifest")
    return path, value


def canonical_sha() -> str:
    raw = run(["/usr/bin/git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
               "ls-remote", "--exit-code", CANONICAL_URL, "refs/heads/main"])
    lines = raw.splitlines()
    need(len(lines) == 1, "canonical main returned an unexpected ref set")
    parts = lines[0].split("\t")
    need(len(parts) == 2 and parts[1] == "refs/heads/main" and HASH.fullmatch(parts[0]),
         "invalid canonical main identity")
    return parts[0]


# This gate also covers the app's Stage action (which can bypass upgrade.sh).
REQUIRED_RELEASE_JOBS = {"bridge-v6-regressions", "core-repository-regressions",
                         "maintenance-bootstrap-artifact",
                         "deployment-rehearsal (3.11)", "deployment-rehearsal (3.13)"}


def release_api(path: str) -> dict:
    raw = run(["/usr/bin/curl", "-q", "--fail", "--silent", "--show-error",
               "--proto", "=https", "--connect-timeout", "10", "--max-time", "30",
               "--max-filesize", "128000", "-H", "Accept: application/vnd.github+json",
               "https://api.github.com/repos/krahd/llm-git-bridge" + path], timeout=35)
    value = json.loads(raw)
    need(isinstance(value, dict), "invalid release CI response")
    return value


def require_deployment_ci(commit: str, fetch=None) -> None:
    fetch = fetch or release_api
    need(HASH.fullmatch(commit) is not None, "invalid release CI source")
    need(fetch("/git/ref/heads/main")["object"]["sha"] == commit,
         "release CI source differs from canonical main")
    runs = fetch("/actions/workflows/bridge-v6-qualification.yml/runs?event=push&head_sha="
                 + commit + "&per_page=10")["workflow_runs"]
    exact = [r for r in runs if r.get("head_sha") == commit and
             r.get("head_branch") == "main" and r.get("event") == "push"]
    need(bool(exact), "no exact-main release CI")
    # Never fall back to an older green run if a newer run/attempt fails.
    latest = max(exact, key=lambda r: r.get("id", 0))
    rid, attempt = latest.get("id"), latest.get("run_attempt")
    need(type(rid) is int and rid > 0 and type(attempt) is int and attempt > 0 and
         latest.get("status") == "completed" and latest.get("conclusion") == "success",
         "latest exact-main release CI has not passed")
    jobs = fetch(f"/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100")["jobs"]
    for name in REQUIRED_RELEASE_JOBS:
        matches = [j for j in jobs if j.get("name") == name]
        need(len(matches) == 1 and matches[0].get("status") == "completed" and
             matches[0].get("conclusion") == "success",
             "required release job not verified: " + name)
    need(fetch("/git/ref/heads/main")["object"]["sha"] == commit,
         "canonical main changed during release CI review")


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    need(path.resolve() == path and info.st_uid == os.getuid() and
         stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o077,
         "operator directory must be private, owned and not redirected")
    return path


def snapshot(parent: Path, expected: str) -> Path:
    need(HASH.fullmatch(expected) is not None, "invalid reviewed source commit")
    dest = parent / "source"
    scratch_home = private_dir(parent / "git-home")
    env = git_env(scratch_home)
    run(["/usr/bin/git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
         "-c", "core.hooksPath=/dev/null", "clone", "--no-checkout", "--depth", "1",
         "--single-branch", "--branch", "main", "--no-tags", CANONICAL_URL, str(dest)],
        timeout=120, env=env, cwd=parent)
    git = lambda *args: run(["/usr/bin/git", "-C", str(dest),
                             "-c", "core.hooksPath=/dev/null", *args], env=env, cwd=parent)
    need(git("rev-parse", "HEAD") == expected,
         "canonical main moved since review; no source checkout or staging performed")
    git("checkout", "--detach", expected)
    need(git("rev-parse", "HEAD") == expected and
         git("status", "--porcelain=v1", "--untracked-files=no") == "",
         "private canonical snapshot did not verify")
    return dest


def plan_for(home: Path, cfg: dict, commit: str) -> dict:
    need(HASH.fullmatch(commit) is not None, "invalid release commit")
    return {
        "keeper_label": KEEPER,
        "root_id": cfg["drive_root_folder_id"],
        "requests_id": cfg["requests_folder_id"],
        "results_id": cfg["results_folder_id"],
        "state_dir": cfg["state_dir"],
        "release_dir": str(home / ".local/share/local-executor-bridge-releases" / commit),
        "release_commit": commit,
        "canonical_install_link": str(home / ".local/share/local-executor-bridge"),
        "legacy_coordinator_dirs": [str(home / ".local/share/chatgpt-shell-bridge")],
    }


def operator_parent(home: Path) -> Path:
    parent = home / "Library/Application Support/llm-git-bridge"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = parent.lstat()
    need(parent.resolve() == parent and stat.S_ISDIR(info.st_mode) and
         info.st_uid == os.getuid() and not info.st_mode & 0o022,
         "operator data parent is redirected or writable by others")
    return parent


def verify_python(release: dict, cfg: dict) -> None:
    args = v6._program_arguments(plistlib.loads(release["plist_raw"]))
    actual = Path(sys.executable).resolve()
    need(bool(args) and Path(args[0]).resolve() == actual and
         sys.version_info >= (3, 11), "staged runtime differs from qualifying interpreter")
    need(not actual.is_relative_to(Path(cfg["allowed_root"])),
         "qualifying Python is inside the agent-writable root")


def verify_native_stage(home: Path, release: Path, commit: str) -> None:
    """Run the actual staged binary's startup gate before reporting success."""
    executable = release / "Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance"
    result = subprocess.run([str(executable), "--verify-staged"], capture_output=True,
                            text=True, timeout=45, cwd=release, env=git_env(home))
    need(len(result.stdout) + len(result.stderr) < 16384,
         "native verification output exceeded bound")
    need(result.returncode == 0 and result.stdout.strip() == "NATIVE_STAGED_VERIFIED " + commit,
         "native maintenance verification failed; preserve staged artifacts: " +
         result.stderr.strip()[:4000])


APPLICATION_NAME = "Local Executor Maintenance.app"
BRIDGE_MENU_NAME = "Local Executor Bridge.app"
BRIDGE_MENU_BUNDLE = "Local Executor Approval.app"


def verify_bridge_menu(home: Path, release: Path, commit: str) -> None:
    executable = release / BRIDGE_MENU_BUNDLE / "Contents/MacOS/local-executor-approval"
    result = subprocess.run([str(executable), "--verify-bridge-menu"], capture_output=True,
                            text=True, timeout=45, cwd=release, env=git_env(home))
    need(result.returncode == 0 and result.stdout.strip() == "BRIDGE_MENU_VERIFIED " + commit
         and len(result.stdout) + len(result.stderr) < 16384,
         "staged bridge menu verification failed: " + result.stderr.strip()[:4000])


def _applications_directory(home: Path, root: Path, *, create=False):
    path = home / "Applications"
    need(home.resolve() == home and root.resolve(strict=True) == root and
         not path.is_relative_to(root) and not root.is_relative_to(path),
         "Applications entry overlaps agent root or home is redirected")
    if create:
        try:
            path.mkdir(mode=0o700)
            v6._fsync_dir(home)
        except FileExistsError:
            pass
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
         not info.st_mode & 0o022 and path.resolve() == path,
         "user Applications directory is not securely owned")
    return path, (info.st_dev, info.st_ino)


def applications_entry_preview(home: Path, root: Path, plan: dict, *, bridge_menu=False) -> dict:
    """Inspect one managed link; never adopt or overwrite a foreign app."""
    commit = plan["release_commit"]
    release = Path(plan["release_dir"])
    expected = home / ".local/share/local-executor-bridge-releases" / commit
    need(HASH.fullmatch(commit) is not None and release == expected,
         "Applications target is not an exact managed release")
    verify = verify_bridge_menu if bridge_menu else verify_native_stage
    name = BRIDGE_MENU_NAME if bridge_menu else APPLICATION_NAME
    bundle = BRIDGE_MENU_BUNDLE if bridge_menu else APPLICATION_NAME
    verify(home, release, commit)
    app_dir, identity = _applications_directory(home, root)
    link = app_dir / name
    target = release / bundle
    old = None
    if os.path.lexists(link):
        info = link.lstat()
        need(stat.S_ISLNK(info.st_mode) and info.st_uid == os.getuid(),
             "Applications name is occupied by an unmanaged item; it will not be replaced")
        previous = Path(os.readlink(link))
        base = previous.parent
        need(previous.is_absolute() and previous.name == bundle and
             base.parent == expected.parent and HASH.fullmatch(base.name) is not None and
             previous.resolve(strict=True) == previous,
             "Applications link is not an exact managed release; it will not be replaced")
        verify(home, base, base.name)
        old = {"target": str(previous), "device": info.st_dev, "inode": info.st_ino}
    report = {"kind": "maintenance_applications_entry", "path": str(link),
              "target": str(target), "commit": commit,
              "directory_identity": list(identity) if identity else None,
              "previous": old, "already_current": old is not None and old["target"] == str(target),
              "effect": "Create or update the user Applications link to the exact verified bundle."}
    report["fingerprint"] = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
    return report


def install_applications_entry(home: Path, root: Path, plan: dict, fingerprint: str, *,
                               bridge_menu=False) -> dict:
    """Serialize managed writers; atomically replace only a reviewed managed link."""
    parent = operator_parent(home)
    need(not parent.is_relative_to(root) and not root.is_relative_to(parent),
         "Applications entry lock overlaps agent root")
    fd = os.open(parent / ".applications-entry.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
             not info.st_mode & 0o077 and info.st_nlink == 1, "unsafe Applications entry lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise v6.Hold("another Applications entry operation is running") from exc
        menu_options = {"bridge_menu": True} if bridge_menu else {}
        report = applications_entry_preview(home, root, plan, **menu_options)
        name = BRIDGE_MENU_NAME if bridge_menu else APPLICATION_NAME
        need(report["fingerprint"] == fingerprint, "Applications entry review changed; no change made")
        app_dir, identity = _applications_directory(home, root, create=True)
        need(report["directory_identity"] is None or list(identity) == report["directory_identity"],
             "Applications directory changed")
        dirfd = os.open(app_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            meta = os.fstat(dirfd)
            need((meta.st_dev, meta.st_ino) == identity, "Applications directory identity changed")
            target = report["target"]
            old = report["previous"]
            def check_previous():
                if old is None:
                    try:
                        os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                    except FileNotFoundError:
                        return
                    raise v6.Hold("Applications name is no longer vacant")
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                need(stat.S_ISLNK(st.st_mode) and st.st_uid == os.getuid() and
                     (st.st_dev, st.st_ino) == (old["device"], old["inode"]) and
                     os.readlink(name, dir_fd=dirfd) == old["target"],
                     "Applications link changed after review")
            check_previous()
            if not report["already_current"]:
                if old is None:
                    os.symlink(target, name, dir_fd=dirfd)
                else:
                    # The operator lock serializes managed writers; same-user
                    # processes outside the controller are not a security boundary.
                    temp = ".local-executor-maintenance-" + os.urandom(16).hex()
                    os.symlink(target, temp, dir_fd=dirfd)
                    try:
                        check_previous()
                        os.replace(temp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
                    finally:
                        try:
                            st = os.stat(temp, dir_fd=dirfd, follow_symlinks=False)
                            if stat.S_ISLNK(st.st_mode) and os.readlink(temp, dir_fd=dirfd) == target:
                                os.unlink(temp, dir_fd=dirfd)
                        except FileNotFoundError:
                            pass
                os.fsync(dirfd)
        finally:
            os.close(dirfd)
        verified = applications_entry_preview(home, root, plan, **menu_options)
        need(verified["already_current"], "Applications entry did not verify")
        return {"status": "applications_entry_verified", "path": verified["path"],
                "commit": verified["commit"], "target": verified["target"],
                "changed": not report["already_current"]}
    finally:
        os.close(fd)


def prior_maintenance_entry(home, root, old_plan):
    directory, identity = _applications_directory(home, root)
    link = directory / APPLICATION_NAME
    expected = Path(old_plan["release_dir"]) / APPLICATION_NAME
    if not link.is_symlink() or os.readlink(link) != str(expected):
        return None
    info = link.lstat()
    need(info.st_uid == os.getuid() and expected.resolve(strict=True) == expected,
         "legacy Applications entry changed or is unsafe")
    return {"path": str(link), "target": str(expected), "directory": list(identity),
            "device": info.st_dev, "inode": info.st_ino}


def archive_prior_maintenance_entry(home, cfg, old_plan, reviewed):
    if reviewed is None:
        return
    root = Path(cfg["allowed_root"])
    need(prior_maintenance_entry(home, root, old_plan) == reviewed,
         "legacy Applications entry changed after review")
    vault = bridge_update_vault(home, cfg)
    archive = Path(tempfile.mkdtemp(prefix="retired-applications-entry-", dir=vault))
    v6._fsync_dir(vault)
    link = Path(reviewed["path"])
    os.rename(link, archive / APPLICATION_NAME)
    v6._fsync_dir(archive)
    v6._fsync_dir(link.parent)


def existing_staged_receipt(home: Path, cfg: dict, commit: str) -> dict:
    """Resume a fully verified inert stage, never recreate partial artifacts."""
    plan = plan_for(home, cfg, commit)
    path = home / "Library/Application Support/llm-git-bridge/operator-plans" / (commit + ".json")
    raw = v6._owned_regular(path, 64000)
    reviewed_migration_plan(home, cfg, commit, path, hashlib.sha256(raw).hexdigest())
    verify_native_stage(home, Path(plan["release_dir"]), commit)
    staged_config = home / ".config/local-executor-bridge-releases" / commit / "config.json"
    if json.loads(v6._owned_regular(staged_config, 1 << 16)).get("bridge_menu_schema") == 1:
        verify_bridge_menu(home, Path(plan["release_dir"]), commit)
    return {"status": "staged_verified", "commit": commit, "plan_path": str(path),
            "live_daemon_unchanged": True, "native_identity_verified": True,
            "native_approval_still_required": True, "already_staged": True}


def stage(home: Path, cfg_path: Path, cfg: dict, commit: str) -> dict:
    plan = plan_for(home, cfg, commit)
    release = Path(plan["release_dir"])
    config_dir = home / ".config/local-executor-bridge-releases" / commit
    root = Path(cfg["allowed_root"])
    for path in (release, config_dir, home / "Library/Application Support/llm-git-bridge",
                 Path(sys.executable).resolve()):
        need(not path.is_relative_to(root) and not root.is_relative_to(path),
             "operator staging resources overlap agent-writable root")
    need(not release.exists() and not release.is_symlink() and
         not config_dir.exists() and not config_dir.is_symlink(),
         "release already staged or has partial artifacts; inspect before retry")
    parent = operator_parent(home)
    scratch = private_dir(parent / "operator-snapshots")
    health_path = Path(cfg["state_dir"]) / "health.json"
    before = json.loads(v6._owned_regular(health_path, 1 << 20))
    before_cfg = hashlib.sha256(v6._owned_regular(cfg_path, 1 << 16)).hexdigest()
    with tempfile.TemporaryDirectory(prefix="stage-", dir=scratch) as temp:
        source = snapshot(Path(temp).resolve(), commit)
        stage_env = git_env(home)
        stage_env.update({
            "PATH": str(Path(sys.executable).parent) + ":" + PATH,
            "INSTALL_DIR": str(release), "CONFIG_DIR": str(config_dir),
            "PLIST": str(release / "launchagent.plist"),
            "STATE_DIR": cfg["state_dir"], "SOURCE_CONFIG_FILE": str(cfg_path),
            "RCLONE_REMOTE": cfg["remote"], "BASE_PATH": cfg["base_path"],
            "ALLOWED_ROOT": cfg["allowed_root"], "SHELL_BIN": cfg["shell"],
            "REGISTER_CONVERSATION_WORKFLOWS": "1",
        })
        run(["/bin/bash", str(source / "shell_bridge/install.sh"),
             "--upgrade-stage-only"], timeout=900, env=stage_env, cwd=source)
    verified_release = v6.verify_release(plan)
    verify_python(verified_release, cfg)
    after_path, after_cfg = read_current_config(home)
    after = json.loads(v6._owned_regular(health_path, 1 << 20))
    need(after_path == cfg_path and after_cfg == cfg and
         hashlib.sha256(v6._owned_regular(after_path, 1 << 16)).hexdigest() == before_cfg and
         all(before.get(k) == after.get(k) for k in
             ("publisher_pid", "build_source_commit", "build_manifest_sha256")),
         "live keeper changed during inert staging; reconcile before using candidate")
    vault = private_dir(parent / "operator-plans")
    path = vault / (commit + ".json")
    payload = (json.dumps(plan, sort_keys=True, indent=2) + "\n").encode()
    if path.exists():
        need(not path.is_symlink() and path.read_bytes() == payload,
             "existing plan differs; manual reconciliation required")
    else:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        v6._fsync_dir(vault)
    verify_native_stage(home, release, commit)
    if verified_release["config"].get("bridge_menu_schema") == 1:
        verify_bridge_menu(home, release, commit)
    return {"status": "staged_verified", "commit": commit, "plan_path": str(path),
            "live_daemon_unchanged": True, "native_identity_verified": True,
            "native_approval_still_required": True}


@contextmanager
def qualification_scratch(cfg: dict):
    """Use an owned short-lived checkout: macOS sockaddr_un has a 104-byte path.

    A checkout nested in Application Support is too long even if TMPDIR is
    short, because the harness socket fixtures live inside the checkout.
    Only this newly allocated private scratch is removed on exit.
    """
    base = Path("/tmp").resolve(strict=True)
    need(base == Path("/private/tmp") if sys.platform == "darwin" else base == Path("/tmp"),
         "unexpected system temporary directory")
    info = base.lstat()
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and
         bool(info.st_mode & stat.S_ISVTX), "system temporary directory is not protected")
    root = Path(cfg["allowed_root"]).resolve(strict=True)
    need(not base.is_relative_to(root), "system temporary directory overlaps agent root")
    with tempfile.TemporaryDirectory(prefix="lbq-", dir=base) as temp:
        parent = private_dir(Path(temp))
        need(not parent.is_relative_to(root) and not root.is_relative_to(parent),
             "qualification scratch overlaps agent root")
        # Leave enough space for the longest existing socket fixture and
        # conservative extra room, measured in filesystem bytes.
        need(len(os.fsencode(parent / "source")) <= 55 and
             len(os.fsencode(parent / "test-temp")) <= 55,
             "qualification scratch path leaves insufficient Unix socket space")
        yield parent


def qualify(home: Path, cfg: dict, commit: str, action: str) -> dict:
    """Full direct Mac suite, never a remotely triggered nested sandbox smoke."""
    need(action in ACTIONS, "unknown fixed qualification action")
    release = v6.verify_release(plan_for(home, cfg, commit))
    verify_python(release, cfg)
    import conversation_workflows as flow
    with qualification_scratch(cfg) as parent:
        source = snapshot(parent, commit)
        if action == "bridge-static":
            result = flow.static_check(source, commit)
        else:
            test_home = private_dir(parent / "test-home")
            test_tmp = private_dir(parent / "test-temp")
            env = git_env(test_home)
            env.update({"PATH": str(Path(sys.executable).parent) + ":" + PATH,
                        "TMPDIR": str(test_tmp), "TEMP": str(test_tmp), "TMP": str(test_tmp),
                        "PYTHONPATH": str(source / "src"), "LC_ALL": "C"})
            suite = "tests" if action == "bridge-core-tests" else "shell_bridge/tests"
            result = flow.run_bounded([sys.executable, "-m", "unittest", "discover",
                                       "-s", suite, "-q"], source, env, 900, parent / "suite.log")
        result.update({"action": action, "source_commit": commit,
                       "environment": "direct operator Mac, isolated canonical snapshot, no nested bypass",
                       "python_version": sys.version.split()[0]})
        return result


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        need(key not in result, "duplicate reviewed plan key")
        result[key] = value
    return result


def reviewed_migration_plan(home: Path, cfg: dict, commit: str, path: Path,
                            digest: str) -> dict:
    """Consume exact reviewed bytes and independently reconstruct the plan."""
    need(re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
         "invalid reviewed plan digest")
    vault = home / "Library/Application Support/llm-git-bridge/operator-plans"
    root = Path(cfg["allowed_root"])
    need(path.parent == vault and path.suffix == ".json" and
         not vault.is_relative_to(root) and not root.is_relative_to(vault),
         "reviewed plan is outside the independent operator vault")
    for node in (vault, *vault.parents):
        if node == home:
            break
        info = node.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
             not info.st_mode & (0o077 if node == vault else 0o022),
             "operator plan directory is not private and owned")
    need(vault.resolve() == vault, "operator plan vault is redirected")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
             not info.st_mode & 0o077 and info.st_size < 64000,
             "reviewed plan is not a private owned regular file")
        raw = handle.read(64000)
    need(len(raw) < 64000 and hashlib.sha256(raw).hexdigest() == digest,
         "reviewed plan bytes changed")
    plan = json.loads(raw, object_pairs_hook=_unique_object)
    need(plan == plan_for(home, cfg, commit),
         "reviewed plan differs from canonical live keeper identity")
    release = v6.verify_release(plan)
    expected_config = home / ".config/local-executor-bridge-releases" / commit / "config.json"
    need(release["config_path"] == expected_config and
         _config_path_is_private(home, expected_config),
         "staged config is outside the private reviewed release")
    need(all(release["config"].get(k) == cfg[k] for k in (*IDENTITY, "shell")),
         "staged config differs from live keeper identity")
    verify_python(release, cfg)
    return plan


def _operator_owned_directory(home: Path, path: Path, root: Path,
                              *, private_leaf: bool = False) -> None:
    need(path.is_absolute() and home in path.parents and
         not path.is_relative_to(root) and not root.is_relative_to(path),
         "operator evidence directory overlaps the agent root or leaves home")
    for node in (path, *path.parents):
        if node == home:
            break
        info = node.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
             not info.st_mode & (0o077 if private_leaf and node == path else 0o022),
             "operator evidence directory is not private/owned")
    need(path.resolve() == path, "operator evidence directory is redirected")


def _private_evidence_bytes(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
             not info.st_mode & 0o077 and info.st_nlink == 1 and info.st_size < limit,
             "qualification evidence is not a private owned regular file")
        raw = handle.read(limit)
    need(len(raw) < limit, "qualification evidence exceeds size limit")
    return raw


def _canonical_json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")


def qualification_identity(home: Path, cfg: dict, plan: dict) -> dict:
    """Bind direct Mac qualification to the exact staged release and runtime."""
    release_dir = Path(plan["release_dir"])
    root = Path(cfg["allowed_root"])
    _operator_owned_directory(home, release_dir, root)
    release = v6.verify_release(plan)
    verify_python(release, cfg)
    manifest = release["manifest"]
    need(all(
         re.fullmatch(r"[0-9a-f]{64}", str(manifest.get(k, ""))) for k in (
             "conversation_workflows_sha256", "v6_consolidate_sha256",
             "operator_stage_sha256", "operator_quiescence_sha256", "maintenance_app_info_sha256",
             "maintenance_app_executable_sha256")),
         "qualification requires all verified native maintenance assets")
    python = Path(sys.executable).resolve(strict=True)
    need(python.is_file() and not python.is_relative_to(root),
         "qualifying interpreter is missing or inside the agent root")
    need(manifest.get("maintenance_python_path") == str(python) and
         manifest.get("maintenance_python_sha256") == v6.sha256_file(python),
         "staged maintenance interpreter identity differs")
    version = run(["/usr/bin/sw_vers", "-productVersion"])
    build = run(["/usr/bin/sw_vers", "-buildVersion"])
    need(bool(version and build), "macOS version/build identity unavailable")
    return {
        "source_commit": plan["release_commit"],
        "manifest_sha256": release["manifest_sha256"],
        "python_path": str(python), "python_sha256": v6.sha256_file(python),
        "python_version": sys.version, "macos_version": version,
        "macos_build": build, "kernel_release": os.uname().release,
        "machine": os.uname().machine,
    }


def _qualification_path(home: Path, cfg: dict, identity: dict,
                        *, create: bool = False) -> Path:
    parent = home / "Library/Application Support/llm-git-bridge"
    root = Path(cfg["allowed_root"])
    _operator_owned_directory(home, parent, root)
    vault = parent / "operator-qualifications"
    if create:
        vault.mkdir(mode=0o700, exist_ok=True)
    _operator_owned_directory(home, vault, root, private_leaf=True)
    return vault / (hashlib.sha256(_canonical_json(identity)).hexdigest() + ".json")


def _qualification_passed(report: dict, identity: dict, action: str) -> bool:
    if not isinstance(report, dict) or not (
            report.get("action") == action and
            report.get("source_commit") == identity["source_commit"] and
            report.get("python_version") == identity["python_version"].split()[0] and
            report.get("environment") ==
            "direct operator Mac, isolated canonical snapshot, no nested bypass"):
        return False
    if action == "bridge-static":
        return (report.get("installer_syntax") == "passed" and
                type(report.get("python_files_parsed")) is int and
                report["python_files_parsed"] > 0 and
                report.get("passed", True) is True)
    return (report.get("passed") is True and
            type(report.get("exit_code")) is int and report["exit_code"] == 0 and
            report.get("process_group_verified") is True and
            report.get("arbitrary_descendant_containment_proven") is False)


def read_qualification(path: Path, identity: dict) -> dict:
    raw = _private_evidence_bytes(path, 1 << 18)
    record = json.loads(raw, object_pairs_hook=_unique_object)
    need(isinstance(record, dict) and set(record) == {"schema", "identity", "reports"} and
         type(record["schema"]) is int and record["schema"] == 2 and
         record["identity"] == identity,
         "qualification evidence does not identify this exact release/runtime/OS")
    reports = record["reports"]
    need(isinstance(reports, list) and len(reports) == len(ACTIONS) and
         all(_qualification_passed(report, identity, action)
             for report, action in zip(reports, ACTIONS)),
         "qualification evidence is incomplete or failed")
    return record


def require_qualification(home: Path, cfg: dict, plan: dict) -> dict:
    identity = qualification_identity(home, cfg, plan)
    try:
        return read_qualification(_qualification_path(home, cfg, identity), identity)
    except FileNotFoundError as exc:
        raise v6.Hold("no direct Mac qualification for this exact release/runtime/OS") from exc


def qualify_reviewed(home: Path, cfg: dict, plan: dict) -> dict:
    """Run each fixed direct suite; publish evidence only after all have passed."""
    identity = qualification_identity(home, cfg, plan)
    path = _qualification_path(home, cfg, identity, create=True)
    if path.exists() or path.is_symlink():
        read_qualification(path, identity)
        return {"status": "qualified_verified", "identity": identity,
                "evidence_path": str(path), "already_qualified": True}
    reports = []
    for action in ACTIONS:
        report = qualify(home, cfg, plan["release_commit"], action)
        if not _qualification_passed(report, identity, action):
            # Failed test logs are generated in the isolated test environment.
            # Show bounded evidence locally, but never write a passing receipt.
            details = ""
            if isinstance(report, dict):
                details = "\nExit code: " + str(report.get("exit_code"))[:64]
                tail = report.get("tail")
                if isinstance(tail, str):
                    details += "\nTest output (bounded tail):\n" + tail[-8192:]
            raise v6.Hold("direct Mac qualification failed: " + action + details)
        need(qualification_identity(home, cfg, plan) == identity,
             "release/runtime/OS changed during qualification")
        reports.append(report)
    need(_qualification_path(home, cfg, identity) == path,
         "operator qualification vault changed during testing")
    raw = _canonical_json({"schema": 2, "identity": identity, "reports": reports})
    need(len(raw) < 1 << 18, "qualification evidence exceeds size limit")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    v6._fsync_dir(path.parent)
    read_qualification(path, identity)
    return {"status": "qualified_verified", "identity": identity,
            "evidence_path": str(path), "already_qualified": False}


def preparation_preview(home: Path, cfg: dict, plan: dict, live_config: Path) -> dict:
    """One read-only, exact-effect review for the routine preparation sequence."""
    root = Path(cfg["allowed_root"])
    identity = qualification_identity(home, cfg, plan)
    recovery = v6.recovery_permissions_preview(home, root)
    need(recovery["history_all_reconciled"] is True,
         "unresolved recovery history; inspect independently before preparing migration")
    entry = applications_entry_preview(home, root, plan)
    report = {
        "kind": "maintenance_preparation", "commit": plan["release_commit"],
        "identity": identity, "applications": entry, "recovery": recovery,
        "live_config": str(live_config),
        "already_installed": live_config == home / ".config/local-executor-bridge-releases" /
            plan["release_commit"] / "config.json",
        "effects": ["Run or reuse exact direct Mac qualification; preserve its receipt",
                    "Tighten only the reviewed recovery directory if needed",
                    "Create or update only the reviewed managed Applications link"],
        "service_changes": False,
    }
    report["fingerprint"] = hashlib.sha256(_canonical_json(report)).hexdigest()
    return report


def prepare_reviewed(home: Path, cfg: dict, plan: dict, live_config: Path,
                     fingerprint: str) -> dict:
    """Consume one reviewed preparation, without touching launchd or journals.

    Individual effects retain their existing exact-object guards. If anything
    changes, a fresh preview reconciles completed preparation; never retry a
    cutover on the strength of preparation alone.
    """
    preview = preparation_preview(home, cfg, plan, live_config)
    need(preview["fingerprint"] == fingerprint, "preparation review changed; no change made")
    qualified = qualify_reviewed(home, cfg, plan)
    need(qualified.get("status") == "qualified_verified" and
         qualified.get("identity") == preview["identity"],
         "qualification identity differs from reviewed preparation")
    after_path, after_cfg = read_current_config(home)
    need(after_path == live_config and after_cfg == cfg and
         canonical_sha() == plan["release_commit"], "live configuration or canonical source changed")
    need(preparation_preview(home, cfg, plan, live_config) == preview,
         "preparation effects changed during qualification; reconcile before retry")
    root = Path(cfg["allowed_root"])
    recovery = preview["recovery"]
    if recovery["current_mode"] != "0700":
        repaired = v6.repair_recovery_permissions(home, root, recovery["fingerprint"])
        need(repaired.get("status") == "recovery_permissions_verified",
             "recovery directory repair requires reconciliation")
    final_recovery = v6.recovery_permissions_preview(home, root)
    need(final_recovery["current_mode"] == "0700" and
         final_recovery["history_all_reconciled"] is True and
         final_recovery["history"] == recovery["history"],
         "recovery history or permissions changed during preparation")
    entry = preview["applications"]
    if not entry["already_current"]:
        installed = install_applications_entry(home, root, plan, entry["fingerprint"])
        need(installed.get("status") == "applications_entry_verified",
             "Applications entry requires reconciliation")
    final_entry = applications_entry_preview(home, root, plan)
    need(final_entry["already_current"] is True, "Applications entry is not current")
    need(require_qualification(home, cfg, plan)["identity"] == preview["identity"],
         "qualification changed during preparation")
    after_path, after_cfg = read_current_config(home)
    need(after_path == live_config and after_cfg == cfg and
         canonical_sha() == plan["release_commit"], "live configuration or canonical source changed")
    return {"status": "prepared_verified", "commit": plan["release_commit"],
            "identity": preview["identity"], "already_installed": preview["already_installed"],
            "applications_verified": True, "recovery_history_reconciled": True,
            "service_changes": False, "qualification": qualified}


def verify_local_model_release(home, cfg_path, cfg):
    # Only the currently installed, manifest-verified native app can
    # initiate this independent profile mutation. Never a mailbox operation.
    import ctypes
    import bridge
    root = Path(cfg["allowed_root"]).resolve()
    commit = cfg_path.parent.name
    plan = plan_for(home, cfg, commit)
    release = v6.verify_release(plan)
    verify_python(release, cfg)
    need(release["config_path"] == cfg_path and release["config"] == cfg,
         "current installed model capability differs from release")
    operation = bridge.registered_operation_from_config(cfg, "local-model", "status", root)
    _, profile, manifest = bridge.local_model_release_evidence(operation, cfg)
    if cfg.get('bridge_menu_schema') == 1:
        require_bridge_menu(home, cfg_path, cfg, v6.Host())
        return profile, commit
    expected = Path(plan["release_dir"]) / (
        "Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance")
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    getpath = lib.proc_pidpath
    getpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    getpath.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)
    parent = os.getppid()
    n = getpath(parent, buf, len(buf))
    need(0 < n < len(buf) and os.getppid() == parent and
         Path(os.fsdecode(buf.value)) == expected and expected.resolve(strict=True) == expected,
         "profile changes require the exact installed native maintenance app")
    _operator_owned_directory(home, expected.parent, root)
    fd = os.open(expected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        need(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and
             not st.st_mode & 0o022 and st.st_nlink == 1 and st.st_size < 64 << 20,
             "native profile reviewer executable is unsafe")
        raw = handle.read(64 << 20)
    need(len(raw) == st.st_size and hashlib.sha256(raw).hexdigest() ==
         manifest.get("maintenance_app_executable_sha256"), "native profile reviewer identity changed")
    return profile, commit


def _current_model_profile(home, cfg, profile):
    import local_model
    if not os.path.lexists(profile):
        return None, None
    raw = _private_evidence_bytes(profile, 65536)
    record = json.loads(raw)
    local_model.profile_policy(record, cfg)
    digest = hashlib.sha256(raw).hexdigest()
    history = profile.parent / "local-model-profile-history" / (digest + ".json")
    _operator_owned_directory(home, history.parent, Path(cfg["allowed_root"]).resolve(), private_leaf=True)
    need(_private_evidence_bytes(history, 65536) == raw, "local-model profile history differs")
    return record, digest


def model_profile_preview(home, cfg_path, cfg, action):
    profile, commit = verify_local_model_release(home, cfg_path, cfg)
    import local_model
    root = Path(cfg["allowed_root"]).resolve()
    _operator_owned_directory(home, profile.parent, root)
    previous, previous_digest = _current_model_profile(home, cfg, profile)
    need(action in ("enable", "disable"), "unknown model profile action")
    policy = None
    pin = None
    if action == "enable":
        import time
        import bridge
        service = bridge.local_model_service_identity(cfg)
        pin = service["pin"]
        deadline = time.monotonic() + 10
        cloud_source = local_model.require_local_service(local_model._ollama_json, deadline)
        models = local_model.local_inventory_for_review(
            local_model._ollama_json("tags", None, deadline))
        need(bridge.local_model_service_identity(cfg) == service,
             "local model service changed during enrolment review")
        policy = local_model.ModelPolicy.parse({
            "schema": 2, "models": models, "max_context": 16384,
            "max_output_tokens": 2048, "max_prompt_bytes": 65536, "max_seconds": 240,
            "allow_explicit_thinking": True, "preapproved": True, "allow_chat_messages": True,
        }).as_dict()
    record = {"schema": 1, "mailbox": local_model.mailbox_identity(cfg),
              "enabled": action == "enable",
              "service_policy": "owner-reviewed-local-only" if policy else "disabled",
              "policy": policy, "service_pin": pin, "previous_sha256": previous_digest}
    local_model.profile_policy(record, cfg)
    report = {"kind": "local_model_profile_review", "action": action,
              "release_commit": commit, "previous": previous, "new": record,
              "existing_jobs_continue": True, "model_installation_changes": False,
              "operator_attestation_required": action == "enable",
              "cloud_policy_source": cloud_source if action == "enable" else None}
    report["fingerprint"] = hashlib.sha256(_canonical_json(report)).hexdigest()
    return report


def model_profile_apply(home, cfg_path, cfg, action, fingerprint):
    profile, commit = verify_local_model_release(home, cfg_path, cfg)
    root = Path(cfg["allowed_root"]).resolve()
    _operator_owned_directory(home, profile.parent, root)
    fd = os.open(profile.parent / ".local-model-profile.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        need(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and
             not st.st_mode & 0o077 and st.st_nlink == 1, "unsafe model profile lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise v6.Hold("another model profile review is applying") from exc
        report = model_profile_preview(home, cfg_path, cfg, action)
        need(report["fingerprint"] == fingerprint, "model profile review changed; no change made")
        raw = _canonical_json(report["new"])
        digest = hashlib.sha256(raw).hexdigest()
        history = private_dir(profile.parent / "local-model-profile-history")
        _operator_owned_directory(home, history, root, private_leaf=True)
        evidence = history / (digest + ".json")
        if os.path.lexists(evidence):
            need(_private_evidence_bytes(evidence, 65536) == raw, "model profile history differs")
        else:
            out = os.open(evidence, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(out, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            v6._fsync_dir(history)
        # Keep the old authoritative profile in history; never delete it.
        previous, old_digest = _current_model_profile(home, cfg, profile)
        need(old_digest == report["new"]["previous_sha256"], "model profile changed after review")
        if previous is not None:
            old_evidence = history / (old_digest + ".json")
            need(_private_evidence_bytes(old_evidence, 65536) ==
                 _private_evidence_bytes(profile, 65536), "previous profile lacks exact history")
        temp_fd, temp_name = tempfile.mkstemp(prefix=".local-model-profile-", dir=profile.parent)
        try:
            with os.fdopen(temp_fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, profile)
            v6._fsync_dir(profile.parent)
        finally:
            if os.path.lexists(temp_name):
                os.unlink(temp_name)
        need(_private_evidence_bytes(profile, 65536) == raw, "profile publication did not verify")
        return {"status": "local_model_profile_verified", "action": action,
                "release_commit": commit, "profile_sha256": digest, "history_preserved": True}
    finally:
        os.close(fd)


def _model_reconciliation_report(home, cfg, directory, commit):
    import bridge
    import local_model
    import time
    record, raw = bridge.local_model_active(directory, cfg)
    need(record is not None, "no local model attempt needs reconciliation")
    rid = record["request_id"]
    folder = Path(cfg["state_dir"]) / "requests" / rid
    request = bridge._private_release_bytes(folder / "request.json", home, 2 << 20)
    need(hashlib.sha256(request).hexdigest() == record["request_sha256"],
         "local model attempt differs from original request")
    started = json.loads(bridge._private_release_bytes(folder / "started.json", home))
    need(started.get("request_sha256") == record["request_sha256"],
         "local model attempt lacks exact STARTED evidence")
    need(not os.path.lexists(folder / "active.json"),
         "local model worker activity remains unresolved")
    terminal = False
    result_hash = None
    if os.path.lexists(folder / "finished.json") and os.path.lexists(folder / "result.json"):
        finished = json.loads(bridge._private_release_bytes(folder / "finished.json", home))
        result_raw = bridge._private_release_bytes(folder / "result.json", home, 64 << 20)
        result = json.loads(result_raw)
        result_hash = hashlib.sha256(result_raw).hexdigest()
        status = result.get("status")
        preflight = status == "rejected" and result.get("exit_code") == 2
        terminal = (finished.get("status") == status
                    and finished.get("request_sha256") == record["request_sha256"]
                    and ((status == "completed" and result.get("exit_code") == 0) or preflight)
                    and result.get("id") == rid and result.get("request_sha256") == record["request_sha256"]
                    and result.get("local_model_receipt_verified") is True
                    and result.get("local_model_reconciliation_required") is False
                    and isinstance(result.get("local_model_result"), dict)
                    and result["local_model_result"].get("request_sha256") == record["model_request_sha256"])
        if terminal:
            try:
                plan = result["write_scope"]
                original = bridge.load_json_bytes(request)
                stream = bridge.model_stream_evidence(folder / "model-stream.ndjson", plan, original,
                                                      preflight=preflight)
                verifier = bridge.local_model_preflight_result if preflight else bridge.local_model_worker_result
                terminal = (plan["local_model_profile_sha256"] == record["profile_sha256"]
                            and plan["local_model_request_sha256"] == record["model_request_sha256"]
                            and plan["local_model_policy_sha256"] == record["model_policy_sha256"]
                            and all(result.get(key) == value for key, value in stream.items())
                            and verifier(result, plan, original) == result["local_model_result"])
            except (OSError, ValueError, KeyError, TypeError):
                terminal = False
    service = None
    if not terminal:
        old = record["service"]
        need(bridge._model_process_start(old["pid"]) != old["started"],
             "previous Ollama process still exists; no proof residual inference ended")
        service = bridge.local_model_service_identity(cfg)
        need((service["pid"], service["started"]) != (old["pid"], old["started"]),
             "Ollama service has not been independently restarted")
        need(service["pin"] == old["pin"], "replacement Ollama executable requires independent reconciliation")
        deadline = time.monotonic() + 10
        local_model.require_local_service(local_model._ollama_json, deadline)
        running = local_model._ollama_json("ps", None, deadline)
        need(type(running.get("models")) is list and not running["models"],
             "replacement Ollama reports active model runners")
        need(bridge.local_model_service_identity(cfg) == service,
             "replacement Ollama service changed during reconciliation")
    report = {"kind": "local_model_reconciliation_review", "release_commit": commit,
              "request_id": rid, "intent_sha256": hashlib.sha256(raw).hexdigest(),
              "terminal_result_verified": terminal, "result_sha256": result_hash,
              "replacement_service": service, "original_service": record["service"],
              "effect": "release only the model admission pointer; preserve all attempts and results; never replay"}
    report["fingerprint"] = hashlib.sha256(_canonical_json(report)).hexdigest()
    return report, raw


def model_reconcile(home, cfg_path, cfg, fingerprint=None):
    import bridge
    _, commit = verify_local_model_release(home, cfg_path, cfg)
    directory, gate = bridge.local_model_operation_gate(cfg)
    try:
        report, raw = _model_reconciliation_report(home, cfg, directory, commit)
        if fingerprint is None:
            return report
        need(report["fingerprint"] == fingerprint, "model reconciliation review changed")
        evidence = directory / ("reconciled-" + report["request_id"] + ".json")
        evidence_raw = _canonical_json(report)
        if os.path.lexists(evidence):
            need(bridge._private_release_bytes(evidence, home) == evidence_raw,
                 "existing model reconciliation evidence differs; hold")
        else:
            bridge.atomic_create(evidence, evidence_raw)
        need(bridge.local_model_active(directory, cfg)[1] == raw,
             "model attempt pointer changed after reconciliation review")
        (directory / "active.json").unlink()
        v6._fsync_dir(directory)
        return {"status": "local_model_reconciled", "request_id": report["request_id"],
                "history_preserved": True, "replayed": False}
    finally:
        gate.close()


def preview_update_proposal(home, cfg_path, cfg, expected=None):
    import bridge
    import time
    state, identity = bridge.update_proposal_context(cfg)
    root = state / "maintenance-proposals"
    raw = bridge._private_release_bytes(root / "latest.json", home)
    record = json.loads(raw)
    required = {"schema", "kind", "proposal_id", "request_sha256", "current_commit", "target_commit",
                "current_manifest_sha256", "bridge_instance_id", "drive_root_folder_id",
                "created_at", "expires_at"}
    need(type(record) is dict and set(record) == required and type(record["schema"]) is int
         and record["schema"] == 1 and record["kind"] == "bridge_update_proposal"
         and isinstance(record["proposal_id"], str) and bridge.ID_RE.fullmatch(record["proposal_id"])
         and type(record["created_at"]) is int and type(record["expires_at"]) is int
         and record["expires_at"] == record["created_at"] + 86400
         and record["created_at"] <= time.time() < record["expires_at"],
         "invalid or expired advisory update proposal")
    need(record["current_commit"] == identity["build_source_commit"] and
         record["current_manifest_sha256"] == identity["build_manifest_sha256"] and
         record["bridge_instance_id"] == cfg["bridge_instance_id"] and
         record["drive_root_folder_id"] == cfg["drive_root_folder_id"],
         "advisory update proposal belongs to another release or mailbox")
    rid = record["proposal_id"]
    need(bridge._private_release_bytes(root / ("proposal-" + rid + ".json"), home) == raw,
         "advisory proposal record differs from pointer")
    journal = state / "requests" / rid
    request_raw = bridge._private_release_bytes(journal / "request.json", home, 2 << 20)
    sha = hashlib.sha256(request_raw).hexdigest()
    req = bridge.load_json_bytes(request_raw)
    params = bridge.validate_maintenance_proposal(req.get("maintenance_proposal"))
    need(sha == record["request_sha256"] and req.get("id") == rid and
         params["current_commit"] == record["current_commit"] and
         params["target_commit"] == record["target_commit"],
         "advisory update proposal does not match the original request")
    started = json.loads(bridge._private_release_bytes(journal / "started.json", home))
    finished = json.loads(bridge._private_release_bytes(journal / "finished.json", home))
    result = json.loads(bridge._private_release_bytes(journal / "result.json", home))
    need(started.get("request_sha256") == sha and finished.get("request_sha256") == sha
         and result.get("request_sha256") == sha and finished.get("status") == "completed"
         and result.get("protocol") == 1 and result.get("kind") == "result"
         and result.get("status") == "completed" and result.get("id") == rid
         and result.get("proposal_sha256") == hashlib.sha256(raw).hexdigest()
         and result.get("exit_code") == 0 and result.get("service_changes") is False,
         "advisory update proposal has no verified terminal receipt")
    target = record["target_commit"]
    need(expected is None or expected == target, "proposed target changed since menu selection")
    need(canonical_sha() == target, "proposed release is not exact canonical main")
    require_deployment_ci(target)
    return {"kind": "verified_update_proposal", "proposal_id": rid,
            "current_commit": record["current_commit"], "target_commit": target,
            "proposal_sha256": hashlib.sha256(raw).hexdigest(),
            "service_changes": False, "operator_review_required": True}



# Changes to these documented operator settings are displayed in full. Any
# other changed configuration key requires a separate, explicit policy review.
ACTIVATION_CONFIG_KEYS = frozenset({
    "operator_approval_app", "operator_approval_public_key", "operator_approval_public_key_sha256",
    "operator_confirmation_mode", "operator_confirmation_timeout_seconds",
    "bridge_menu_schema",
    "conversation_permission_schema",
    "max_timeout_seconds", "rclone_timeout_seconds", "poll_seconds", "max_active_requests",
    "health_seconds", "max_request_bytes", "max_command_bytes", "max_stdin_bytes",
    "max_output_bytes", "wake_lease_enabled", "wake_grace_seconds", "trusted_operations",
    "local_model_profile_schema",
})


def activation_config_delta(old, new):
    need(all(old.get(k) == new.get(k) for k in (*IDENTITY, "shell")),
         "target changes production identity or shell")
    delta = {}
    for key in sorted(set(old) | set(new)):
        before = {"present": key in old, "value": old.get(key)}
        after = {"present": key in new, "value": new.get(key)}
        if _canonical_json(before) == _canonical_json(after):
            continue
        need(key in ACTIVATION_CONFIG_KEYS, "unknown changed operator setting: " + key)
        delta[key] = {"before": before, "after": after}
    return delta


def activation_review(home, cfg_path, cfg, plan, host, *, bridge_menu=False):
    import operator_quiescence as q
    commit = plan["release_commit"]
    need(canonical_sha() == commit, "reviewed target is not canonical main")
    require_deployment_ci(commit)
    v6.require_no_quiescence(home)
    v6.require_reconciled_runs(home)
    evidence = require_qualification(home, cfg, plan)
    target = v6.verify_release(plan)
    before = json.loads(v6._owned_regular(Path(cfg["state_dir"]) / "health.json", 1 << 20))
    source_commit = before.get("build_source_commit")
    need(isinstance(source_commit, str) and HASH.fullmatch(source_commit) and source_commit != commit,
         "upgrade requires a different exact versioned source release")
    old_plan = plan_for(home, cfg, source_commit)
    old = v6.verify_release(old_plan)
    need(old["config_path"] == cfg_path and old["config"] == cfg and
         before.get("build_manifest_sha256") == old["manifest_sha256"],
         "installed source differs from activation review")
    old_owner = v6.verify_single_owner(old_plan, home, host)
    old_ctl = q.Controller(home, old_plan, cfg, old, host)
    new_ctl = q.Controller(home, plan, target["config"], target, host)
    old_ctl.validate_paths()
    # The first installation of the drain-capable keeper must use the older
    # independently reviewed migration. Never silently fall back from a
    # malformed or changed drain-capable installed release.
    drain_supported = "operator_quiescence_sha256" in old["manifest"]
    if drain_supported:
        need("operator_quiescence_sha256" in target["manifest"],
             "target lacks inherited admission-hold support")
        need(old_ctl.owner(None, False) == (old_owner["keeper_pid"], "open"),
             "installed keeper is not open and exact")
    report = {"kind": "maintenance_activation", "commit": commit,
              "source_commit": source_commit, "keeper_pid": old_owner["keeper_pid"],
              "source_manifest_sha256": old["manifest_sha256"],
              "target_manifest_sha256": target["manifest_sha256"],
              "target_qualification": evidence["identity"],
              "config_delta": activation_config_delta(cfg, target["config"]),
              "source_config_sha256": v6.sha256(v6._owned_regular(cfg_path, 1 << 16)),
              "target_config_sha256": v6.sha256(v6._owned_regular(target["config_path"], 1 << 16)),
              "source_registration_sha256": v6.sha256(old["plist_raw"]),
              "target_registration_sha256": v6.sha256(target["plist_raw"]),
              "launchd_delta": {key: {"before": a.get(key), "after": b.get(key)}
                                for a, b in [(plistlib.loads(old["plist_raw"]),
                                              plistlib.loads(target["plist_raw"]))]
                                for key in sorted(set(a) | set(b)) if a.get(key) != b.get(key)},
              "drain_supported": drain_supported,
              "effects": ["Preserve all existing journals and previous verified release",
                          "Stop admission and allow accepted work to finish" if drain_supported else
                          "Initial legacy cutover requires separate fresh census review",
                          "Install only the exact qualified target",
                          "Verify sole target owner before opening admission",
                          "After opening, submit one exact read-only mailbox health canary; verify its local and remote receipt",
                          "Retain durable evidence and hold on an uncertain transition"],
              "automatic_rollback": False}
    if bridge_menu:
        need(target["config"].get("bridge_menu_schema") == 1 and
             target["config"].get("operator_confirmation_mode") == "reject",
             "target does not enforce bridge menu update authority and request scope")
        report["applications"] = applications_entry_preview(home, Path(cfg["allowed_root"]), plan,
                                                           bridge_menu=True)
        report["retire_maintenance_applications_entry"] = prior_maintenance_entry(
            home, Path(cfg["allowed_root"]), old_plan)
    report["fingerprint"] = v6.sha256(_canonical_json(report))
    return report, old_ctl, new_ctl


def activate_reviewed(home, cfg_path, cfg, plan, host, fingerprint, *,
                      bridge_menu=False, automatic=False, bootstrap=False):
    import operator_quiescence as q
    with v6.operator_mutation_guard(home):
        current_path, current = read_current_config(home, host)
        need(current_path == cfg_path and current == cfg, "live config changed before activation")
        report, old, target = activation_review(home, cfg_path, cfg, plan, host, bridge_menu=bridge_menu)
        if bridge_menu:
            require_bridge_menu(home, cfg_path, cfg, host,
                                staged_commit=plan["release_commit"] if bootstrap else None)
            if automatic:
                need(bridge_update_policy(home, cfg) == "automatic",
                     "automatic update consent changed")
                need(automatic_config_unchanged(cfg, target.cfg),
                     "target changes operator settings; exact manual review is required")
        else:
            q.native_parent(target)
        need(report["fingerprint"] == fingerprint, "exact activation review changed")
        need(report["drain_supported"], "initial legacy upgrade requires existing reviewed migration")
        if bridge_menu:
            install_applications_entry(home, Path(cfg["allowed_root"]), plan,
                                       report["applications"]["fingerprint"], bridge_menu=True)
            archive_prior_maintenance_entry(home, cfg, old.plan,
                                            report["retire_maintenance_applications_entry"])
        hold = q.UpgradeHold(old, target, report)
        hold.begin()
        hold.drain()
        # Reverify qualification and canonical release after drainage. The
        # activation consent cannot be reused for an updated target.
        require_deployment_ci(plan["release_commit"])
        evidence = require_qualification(home, cfg, plan)
        need(evidence["identity"] == report["target_qualification"],
             "qualification changed after drain")
        report_now = hold.pre_stop()
        return v6._migrate_locked(plan, report_now["fingerprint"], home, host,
                                  qualified_identity=evidence["identity"], held_upgrade=hold)


def require_bridge_menu(home, cfg_path, cfg, host, *, staged_commit=None):
    import operator_quiescence as q
    commit = staged_commit or cfg_path.parent.name
    plan = plan_for(home, cfg, commit)
    release = v6.verify_release(plan)
    verify_python(release, cfg)
    root = Path(cfg["allowed_root"])
    base = Path(plan["release_dir"])
    _operator_owned_directory(home, base, root)
    script = base / "operator_stage.py"
    need((staged_commit is not None or
          (release["config_path"] == cfg_path and release["config"] == cfg)) and
         release["config"].get("bridge_menu_schema") == 1 and
         Path(__file__).resolve() == script and
         v6.sha256(q.private_read(script, 1 << 20)) == release["manifest"].get("operator_stage_sha256"),
         "bridge update controller differs from its installed release")
    v6._require_independent_vault(home, release)
    q.native_parent(q.Controller(home, plan, release["config"], release, host), bridge_menu=True)
    return commit


def bridge_update_plan(home, cfg, commit):
    import operator_quiescence as q
    path = home / "Library/Application Support/llm-git-bridge/operator-plans" / (commit + ".json")
    digest = v6.sha256(q.private_read(path, 64000))
    return reviewed_migration_plan(home, cfg, commit, path, digest)


def automatic_config_unchanged(old, new):
    ignored = {"operator_approval_app", "trusted_operations"}
    if _canonical_json({k: v for k, v in old.items() if k not in ignored}) != \
            _canonical_json({k: v for k, v in new.items() if k not in ignored}):
        return False
    old_ops, new_ops = old.get("trusted_operations", {}), new.get("trusted_operations", {})
    if old_ops.keys() != new_ops.keys():
        return False
    old_base = Path(old["operator_approval_app"]).parent
    new_base = Path(new["operator_approval_app"]).parent
    for name, before in old_ops.items():
        after = new_ops[name]
        if _canonical_json(before) == _canonical_json(after):
            continue
        fields = {"executable", "executable_sha256"}
        if _canonical_json({k: v for k, v in before.items() if k not in fields}) != \
                _canonical_json({k: v for k, v in after.items() if k not in fields}):
            return False
        try:
            old_path = Path(before["executable"]).relative_to(old_base)
            new_path = Path(after["executable"]).relative_to(new_base)
        except (KeyError, ValueError, TypeError):
            return False
        if old_path != new_path or ".." in new_path.parts:
            return False
    return True


def bridge_update_vault(home, cfg):
    vault = private_dir(operator_parent(home) / "bridge-update-attempts")
    _operator_owned_directory(home, vault, Path(cfg["allowed_root"]), private_leaf=True)
    return vault


def bridge_update_policy(home, cfg, mode=None):
    import operator_quiescence as q
    root = bridge_update_vault(home, cfg)
    path = root / "policy.json"
    identity = {key: cfg[key] for key in IDENTITY}
    if mode is not None:
        need(mode in ("review", "automatic"), "unknown bridge update policy")
        if os.path.lexists(path):
            bridge_update_policy(home, cfg)
        with tempfile.NamedTemporaryFile(dir=root) as candidate:
            # Replacing an update preference is separate from preserving
            # approval, admission and migration records.
            q.create_private(Path(candidate.name + ".json"), _canonical_json({
                "schema": 1, "identity": identity, "mode": mode,
            }))
            os.replace(candidate.name + ".json", path)
            v6._fsync_dir(root)
        return mode
    try:
        record = json.loads(q.private_read(path, 16384), object_pairs_hook=_unique_object)
    except FileNotFoundError:
        return "review"
    need(type(record) is dict and set(record) == {"schema", "identity", "mode"}
         and type(record["schema"]) is int and record["schema"] == 1
         and record["identity"] == identity and record["mode"] in ("review", "automatic"),
         "invalid or mismatched bridge update policy")
    return record["mode"]


def worktree_policy(home, cfg, mode=None):
    """Cleanup defaults on. Explicit preferences remain bound to the mailbox."""
    import operator_quiescence as q
    directory = private_dir(operator_parent(home) / "worktree-maintenance")
    _operator_owned_directory(home, directory, Path(cfg["allowed_root"]), private_leaf=True)
    path = directory / "policy.json"
    identity = {k: cfg[k] for k in IDENTITY}
    if mode is not None:
        need(mode in ("off", "automatic"), "invalid worktree cleanup preference")
        if os.path.lexists(path):
            worktree_policy(home, cfg)
        with tempfile.NamedTemporaryFile(dir=directory) as tmp:
            pending = Path(tmp.name + ".json")
            q.create_private(pending, _canonical_json({
                "schema": 1, "identity": identity, "mode": mode,
            }))
            os.replace(pending, path)
            v6._fsync_dir(directory)
        return mode
    try:
        raw = q.private_read(path, 16384)
    except FileNotFoundError:
        need(not os.path.lexists(path), "invalid worktree cleanup preference")
        return "automatic"
    value = json.loads(raw, object_pairs_hook=_unique_object)
    need(isinstance(value, dict) and set(value) == {"schema", "identity", "mode"}
         and type(value["schema"]) is int and value["schema"] == 1
         and value["identity"] == identity and value["mode"] in ("off", "automatic"),
         "invalid or mismatched worktree cleanup preference")
    return value["mode"]


def bridge_worktree_maintenance(home, cfg_path, cfg, host, *, run_cleanup=False, mode=None):
    """Only the current verified menu can opt in or request one automatic pass."""
    import operator_quiescence as q
    need(not run_cleanup or mode is None, "cannot change consent during cleanup")
    with v6.operator_mutation_guard(home):
        need(read_current_config(home, host) == (cfg_path, cfg), "live configuration changed")
        commit = require_bridge_menu(home, cfg_path, cfg, host)
        current = worktree_policy(home, cfg, mode)
        if not run_cleanup or current != "automatic":
            return {"mode": current}
        import operator_retirement as retirement
        path = operator_parent(home) / "operator-plans" / (commit + ".json")
        ctl = q.installed_controller(home, commit, path, v6.sha256(q.private_read(path, 64000)), host)
        need(ctl.cfg == cfg, "installed maintenance configuration changed")
        os.environ.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
                          GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
                          GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath",
                          GIT_CONFIG_VALUE_0="/dev/null",
                          GIT_SSH_COMMAND="/usr/bin/ssh -oBatchMode=yes -oConnectTimeout=10")

        def authorize():
            q.native_parent(ctl, bridge_menu=True)
            need(worktree_policy(home, cfg) == "automatic", "worktree cleanup consent changed")
            ctl.validate_paths()

        return {"mode": current, **retirement.automatic_pass(ctl, authorize)}


def prepare_bridge_update(home, cfg_path, cfg, host, expected, *, automatic=False, bootstrap=False):
    """Prepare a qualified candidate without stopping admission or modifying the service."""
    import operator_quiescence as q
    if bootstrap:
        need(isinstance(expected, str) and HASH.fullmatch(expected) and
             cfg.get("bridge_menu_schema") != 1 and not automatic,
             "bootstrap requires an exact first integrated release")
    require_bridge_menu(home, cfg_path, cfg, host, staged_commit=expected if bootstrap else None)
    if automatic and bridge_update_policy(home, cfg) != "automatic":
        return {"kind": "bridge_update_disabled"}
    installed = cfg_path.parent.name
    commit = canonical_sha()
    need((commit == expected if bootstrap else expected is None or
          preview_update_proposal(home, cfg_path, cfg, expected)["target_commit"] == commit),
         "update proposal changed")
    if commit == installed:
        return {"kind": "bridge_update_current", "commit": commit}
    require_deployment_ci(commit)
    with v6.operator_mutation_guard(home):
        v6.require_no_quiescence(home)
        v6.require_reconciled_runs(home)
        source_plan = plan_for(home, cfg, installed)
        v6.verify_single_owner(source_plan, home, host)
        if automatic:
            need(bridge_update_policy(home, cfg) == "automatic", "automatic update consent changed")
            attempt = bridge_update_vault(home, cfg) / ("auto-" + commit + ".json")
            if os.path.lexists(attempt):
                return {"kind": "bridge_update_attempted", "commit": commit}
            q.create_private(attempt, _canonical_json({"source_commit": installed, "target_commit": commit}))
        plan = plan_for(home, cfg, commit)
        config_path = home / ".config/local-executor-bridge-releases" / commit
        if bootstrap or os.path.lexists(plan["release_dir"]) or os.path.lexists(config_path):
            existing_staged_receipt(home, cfg, commit)
        else:
            stage(home, cfg_path, cfg, commit)
        plan = bridge_update_plan(home, cfg, commit)
        qualify_reviewed(home, cfg, plan)
        need(read_current_config(home, host) == (cfg_path, cfg),
             "live configuration changed during bridge update preparation")
        report, _, target = activation_review(home, cfg_path, cfg, plan, host, bridge_menu=True)
        need(report["drain_supported"], "installed keeper does not support a verified admission drain")
        if automatic:
            need(automatic_config_unchanged(cfg, target.cfg),
                 "target changes operator settings; exact manual review is required")
        return report


def apply_bridge_update(home, cfg_path, cfg, host, commit, fingerprint, *, automatic=False, bootstrap=False):
    installed = cfg_path.parent.name
    need(isinstance(commit, str) and HASH.fullmatch(commit) and commit != installed and
         isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint),
         "exact bridge update review is required")
    if bootstrap:
        need(cfg.get("bridge_menu_schema") != 1 and not automatic,
             "bootstrap requires a previously installed legacy menu")
    require_bridge_menu(home, cfg_path, cfg, host, staged_commit=commit if bootstrap else None)
    plan = bridge_update_plan(home, cfg, commit)
    # The reviewed cutover deliberately terminates the old menu-bar process.
    # Preserve the outcome independently of its pipes and response handling.
    vault = bridge_update_vault(home, cfg)
    with tempfile.NamedTemporaryFile(prefix=commit + "-", suffix=".log", dir=vault,
                                     delete=False) as log:
        v6._fsync_dir(vault)
        print("Bridge update log: " + log.name, flush=True)
        saved = [os.dup(fd) for fd in (1, 2)]
        try:
            for fd in (1, 2):
                os.dup2(log.fileno(), fd)
            print(json.dumps({"source_commit": installed, "target_commit": commit,
                              "fingerprint": fingerprint}), flush=True)
            try:
                result = activate_reviewed(home, cfg_path, cfg, plan, host, fingerprint,
                                           bridge_menu=True, automatic=automatic, bootstrap=bootstrap)
            except (v6.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
                print("BRIDGE_UPDATE_HOLD: " + str(exc), flush=True)
                raise
            print(json.dumps(result, sort_keys=True), flush=True)
        finally:
            os.fsync(log.fileno())
            for fd, original in zip((1, 2), saved):
                os.dup2(original, fd)
                os.close(original)
    return result


def project_model_native_review(home, cfg_path, cfg, action, spec, project_id, fingerprint=None):
    import bridge
    from local_model import mailbox_identity
    from project_model_broker import release_context
    from project_model_profiles import (storage, review_spec, pointer_digest, publish_review,
                                        revoke_profile)
    from project_model_protocol import canonical, sha, identifier
    profile, commit = verify_local_model_release(home, cfg_path, cfg)
    _, agent_root, _, _ = release_context(bridge, cfg, require_model=False)
    with bridge._open_model_lock(profile.parent / ".local-model-profile.lock", shared=True):
        if action == "enable":
            need(spec is not None and project_id is None, "exact project spec required")
            _, _, model, model_sha = release_context(bridge, cfg)
            report, data = review_spec(spec, agent_root, model, model_sha, mailbox_identity(cfg))
            project_id = report["record"]["policy"]["project_id"]
            root = home / "Library/Application Support/llm-git-bridge/project-model-profiles"
        elif action == "disable":
            need(spec is None and project_id is not None, "exact project identifier required")
            identifier(project_id)
            root = storage(home, agent_root)
            report, data = {}, None
        else:
            raise v6.Hold("unknown project profile action")
        report.update({"kind": "project_model_native_review", "release_commit": commit,
                       "action": action, "project_id": project_id,
                       "previous_pointer_sha256": pointer_digest(root, project_id, home, agent_root)})
        if action == "enable":
            report["record"]["previous_pointer_sha256"] = report["previous_pointer_sha256"]
        if action == "disable":
            need(report["previous_pointer_sha256"] is not None, "project profile does not exist")
        digest = sha(canonical(report))
        if fingerprint is None:
            return {**report, "fingerprint": digest}
        need(fingerprint == digest, "project profile review changed; no change made")
        if action == "enable":
            record_sha = publish_review(root, report, data, digest, home, agent_root)
        else:
            record_sha = revoke_profile(root, project_id, report["previous_pointer_sha256"], home, agent_root)
        return {"status": "project_model_profile_verified", "action": action,
                "project_id": project_id, "profile_sha256": record_sha,
                "release_commit": commit, "history_preserved": True}


def application_module_native_review(home, cfg, action, fingerprint=None):
    """Operator-only fixed synthetic canary profile, not agent enrolment."""
    import bridge
    from application_module_native import preview, apply
    release = bridge.installed_build_identity()
    need(release.get("build_code_integrity") == "matches_manifest",
         "module profile review requires an intact running release")
    if fingerprint is None:
        return preview(bridge, cfg, home, action)
    with v6.operator_mutation_guard(home):
        return apply(bridge, cfg, home, action, fingerprint)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["preview", "stage", "qualify", "qualify-reviewed", "migrate-reviewed", "verify-reviewed",
                                            "recovery-permissions-preview", "recovery-permissions-repair",
                                            "applications-entry-preview", "applications-entry-install", "open-staged",
                                            "prepare-preview", "prepare-reviewed",
                                            "local-model-profile-preview", "local-model-profile-apply",
                                            "project-model-profile-preview", "project-model-profile-apply",
                                            "application-module-profile-preview", "application-module-profile-apply",
                                            "local-model-reconcile-preview", "local-model-reconcile-apply",
                                            "preview-update-proposal", "activation-preview", "activation-reviewed",
                                            "upgrade-reconcile-preview", "upgrade-reconcile-reviewed",
                                            "bridge-update-preview", "bridge-update-apply",
                                            "bridge-update-auto", "bridge-update-policy",
                                            "bridge-worktree-auto", "bridge-worktree-policy",
                                            "bridge-update-reconcile", "menu-permission"])
    parser.add_argument('--request-id')
    parser.add_argument('--decision', choices=('allow', 'cancel', 'forever', 'revoke'))
    parser.add_argument("--expected", help="exact SHA obtained from reviewed preview")
    parser.add_argument("--action", choices=ACTIONS)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--plan-sha256")
    parser.add_argument("--fingerprint")
    parser.add_argument("--profile-action", choices=("enable", "disable"))
    parser.add_argument("--project-spec", type=Path)
    parser.add_argument("--project-id")
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--cleanup-mode", choices=("off", "automatic"))
    parser.add_argument("--update-mode", choices=("review", "automatic"))
    args = parser.parse_args(argv)
    need(sys.platform == "darwin", "operator staging requires macOS")
    need(not any(os.environ.get(k) for k in (
        "CHATGPT_SHELL_BRIDGE_REQUEST_ID", "LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID",
        "_LOCAL_EXECUTOR_NESTED_VALIDATION")), "mailbox or nested validation context refused")
    v6.verify_operator_context(v6.Host())
    home = Path.home().resolve()
    if args.command == "bridge-update-reconcile":
        import operator_quiescence as q
        need(isinstance(args.expected, str) and HASH.fullmatch(args.expected),
             "exact staged target required for reconciliation")
        target = home / ".local/share/local-executor-bridge-releases" / args.expected
        need(Path(__file__).resolve() == target / "operator_stage.py",
             "reconciliation must use the reviewed target release")
        result = q.reconcile_upgrade(home, args.expected, v6.Host(), args.fingerprint, bridge_menu=True)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command in ("upgrade-reconcile-preview", "upgrade-reconcile-reviewed"):
        import operator_quiescence as q
        need(isinstance(args.expected, str) and HASH.fullmatch(args.expected), "exact target required")
        if args.command == "upgrade-reconcile-reviewed":
            need(bool(args.fingerprint), "exact native reconciliation review required")
        else:
            need(args.fingerprint is None, "unexpected preview fingerprint")
        print(json.dumps(q.reconcile_upgrade(home, args.expected, v6.Host(), args.fingerprint), sort_keys=True))
        return 0
    cfg_path, cfg = read_current_config(home)
    if args.command == 'menu-permission':
        import bridge
        require_bridge_menu(home, cfg_path, cfg, v6.Host())
        root = bridge.menu_permission_root(cfg)
        need(args.fingerprint and re.fullmatch('[a-f0-9]{64}', args.fingerprint), 'missing review')
        with bridge._open_model_lock(root / 'policy.lock', create=True):
            if args.decision == 'revoke':
                need(any(rule['payload_sha256'] == args.fingerprint for rule in bridge.permission_rules(root)),
                     'permission has already expired or been lifted')
                bridge.atomic_create(root / 'revoked' / (args.fingerprint + '.json'),
                                     _canonical_json({'revoked': args.fingerprint}))
            else:
                need(args.request_id and args.decision, 'missing decision')
                bridge.menu_decide(root, args.request_id, args.fingerprint, args.decision)
        return 0
    if args.command in ("bridge-worktree-auto", "bridge-worktree-policy"):
        need(not args.bootstrap and not args.expected and not args.fingerprint,
             "cleanup takes no release or job selection")
        result = bridge_worktree_maintenance(home, cfg_path, cfg, v6.Host(),
                                            run_cleanup=args.command == "bridge-worktree-auto",
                                            mode=args.cleanup_mode)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "bridge-update-policy":
        host = v6.Host()
        require_bridge_menu(home, cfg_path, cfg, host)
        with v6.operator_mutation_guard(home):
            need(read_current_config(home, host) == (cfg_path, cfg), "live configuration changed")
            mode = bridge_update_policy(home, cfg, args.update_mode)
        print(json.dumps({"kind": "bridge_update_policy", "mode": mode}))
        return 0
    if args.command == "bridge-update-auto":
        host = v6.Host()
        report = prepare_bridge_update(home, cfg_path, cfg, host, None, automatic=True)
        if report["kind"] == "maintenance_activation":
            apply_bridge_update(home, cfg_path, cfg, host, report["commit"], report["fingerprint"],
                                automatic=True)
        else:
            print(json.dumps(report, sort_keys=True))
        return 0
    if args.command == "bridge-update-preview":
        need(args.fingerprint is None, "unexpected update preview fingerprint")
        print(json.dumps(prepare_bridge_update(home, cfg_path, cfg, v6.Host(), args.expected,
                                               bootstrap=args.bootstrap), sort_keys=True))
        return 0
    if args.command == "bridge-update-apply":
        apply_bridge_update(home, cfg_path, cfg, v6.Host(), args.expected, args.fingerprint,
                            bootstrap=args.bootstrap)
        return 0
    if args.command == "preview-update-proposal":
        print(json.dumps(preview_update_proposal(home, cfg_path, cfg, args.expected), sort_keys=True))
        return 0
    if args.command in ("local-model-reconcile-preview", "local-model-reconcile-apply"):
        if args.command == "local-model-reconcile-apply":
            need(bool(args.fingerprint), "exact native model reconciliation review required")
        print(json.dumps(model_reconcile(home, cfg_path, cfg, args.fingerprint), sort_keys=True))
        return 0
    if args.command in ("project-model-profile-preview", "project-model-profile-apply"):
        need(args.profile_action is not None, "project profile action required")
        applying = args.command.endswith("-apply")
        need(bool(args.fingerprint) == applying, "exact native project profile review required")
        result = project_model_native_review(home, cfg_path, cfg, args.profile_action,
                                             args.project_spec, args.project_id, args.fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command in ("application-module-profile-preview", "application-module-profile-apply"):
        need(args.profile_action in ("enable", "disable"),
             "exact native module action required")
        applying = args.command.endswith("-apply")
        need(bool(args.fingerprint) == applying,
             "native application-module review fingerprint required")
        result = application_module_native_review(home, cfg, args.profile_action, args.fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command in ("local-model-profile-preview", "local-model-profile-apply"):
        need(args.profile_action is not None, "model profile action required")
        if args.command == "local-model-profile-preview":
            result = model_profile_preview(home, cfg_path, cfg, args.profile_action)
        else:
            need(bool(args.fingerprint), "exact native profile review required")
            result = model_profile_apply(home, cfg_path, cfg, args.profile_action, args.fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command in ("applications-entry-preview", "applications-entry-install"):
        need(bool(args.expected) and args.plan is not None and bool(args.plan_sha256),
             "exact verified maintenance release is required")
        plan = reviewed_migration_plan(home, cfg, args.expected, args.plan, args.plan_sha256)
        root = Path(cfg["allowed_root"])
        if args.command == "applications-entry-preview":
            result = applications_entry_preview(home, root, plan)
        else:
            need(bool(args.fingerprint), "exact Applications entry review required")
            result = install_applications_entry(home, root, plan, args.fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command in ("recovery-permissions-preview", "recovery-permissions-repair"):
        need(bool(args.expected) and args.plan is not None and bool(args.plan_sha256),
             "exact staged release plan required for local permission review")
        reviewed_migration_plan(home, cfg, args.expected, args.plan, args.plan_sha256)
        root = Path(cfg["allowed_root"])
        if args.command == "recovery-permissions-preview":
            result = v6.recovery_permissions_preview(home, root)
        else:
            need(bool(args.fingerprint), "exact recovery permission review required")
            result = v6.repair_recovery_permissions(home, root, args.fingerprint)
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "verify-reviewed":
        need(bool(args.expected) and args.plan is not None and bool(args.plan_sha256),
             "exact reviewed installed release is required")
        plan = reviewed_migration_plan(home, cfg, args.expected, args.plan, args.plan_sha256)
        result = v6.verify_single_owner(plan, home, v6.Host())
        print(json.dumps(result, sort_keys=True))
        return 0
    commit = canonical_sha()
    plan = plan_for(home, cfg, commit)
    if args.command == "preview":
        release_path = Path(plan["release_dir"])
        config_path = home / ".config/local-executor-bridge-releases" / commit
        already_staged = os.path.lexists(release_path) or os.path.lexists(config_path)
        if already_staged:
            existing_staged_receipt(home, cfg, commit)
        print(json.dumps({"action": "open_staged_release" if already_staged else "stage_inert_release",
                         "source_commit": commit, "release_dir": plan["release_dir"],
                         "already_staged": already_staged,
                         "effect": "open verified existing stage" if already_staged else
                                   "fetch reviewed canonical GitHub source and stage inert release",
                         "live_daemon_unchanged": True}, sort_keys=True))
        return 0
    need(args.expected == commit, "canonical source moved since operator review")
    if args.command == "stage":
        require_deployment_ci(commit)
        result = stage(home, cfg_path, cfg, commit)
    elif args.command == "open-staged":
        require_deployment_ci(commit)
        result = existing_staged_receipt(home, cfg, commit)
    elif args.command in ("prepare-preview", "prepare-reviewed"):
        need(args.plan is not None and bool(args.plan_sha256), "exact reviewed plan is required")
        require_deployment_ci(commit)
        plan = reviewed_migration_plan(home, cfg, commit, args.plan, args.plan_sha256)
        if args.command == "prepare-preview":
            result = preparation_preview(home, cfg, plan, cfg_path)
        else:
            need(bool(args.fingerprint), "exact preparation review required")
            result = prepare_reviewed(home, cfg, plan, cfg_path, args.fingerprint)
    elif args.command in ("activation-preview", "activation-reviewed"):
        need(args.plan is not None and bool(args.plan_sha256), "exact reviewed activation plan required")
        plan = reviewed_migration_plan(home, cfg, commit, args.plan, args.plan_sha256)
        if args.command == "activation-preview":
            result, _, _ = activation_review(home, cfg_path, cfg, plan, v6.Host())
        else:
            need(bool(args.fingerprint), "exact native activation review required")
            result = activate_reviewed(home, cfg_path, cfg, plan, v6.Host(), args.fingerprint)
    elif args.command in ("qualify-reviewed", "migrate-reviewed"):
        need(args.plan is not None and bool(args.plan_sha256),
             "exact reviewed plan is required")
        plan = reviewed_migration_plan(home, cfg, commit, args.plan, args.plan_sha256)
        if args.command == "qualify-reviewed":
            result = qualify_reviewed(home, cfg, plan)
        else:
            need(bool(args.fingerprint), "exact reviewed census is required")
            require_deployment_ci(commit)
            evidence = require_qualification(home, cfg, plan)
            result = v6.migrate(plan, args.fingerprint, home, v6.Host(),
                                qualified_identity=evidence["identity"])
    else:
        result = qualify(home, cfg, commit, args.action)
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("passed", True) else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (v6.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
        print("OPERATOR_STAGE_HOLD: " + str(exc), file=sys.stderr)
        raise SystemExit(3)
