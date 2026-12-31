"""Fail-closed local lifecycle inventory and exact-job retirement for bridge v6.

NEVER callable by a remote bridge request. Deletion requires local authority,
exact job identity, an unloaded production LaunchAgent, and fresh checks.
Receipts, local branches, remote checkpoint branches, and LFS objects survive.
"""
from __future__ import annotations

import calendar
import ctypes
import functools
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

HASH = re.compile(r"[0-9a-f]{40}\Z")
JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
LFS_POINTER = re.compile(
    rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n?\Z"
)
MAX_DS_STORE_BYTES = 16 * 1024 * 1024
DEFAULT_RETENTION_DAYS = 14
HISTORICAL_IDLE_DAYS = 30


def _need(w, ok: bool, reason: str) -> None:
    if not ok:
        raise w.WorkspaceError(reason)


def _state_directory(w, state: Path, directory: Path) -> None:
    _need(w, state.is_absolute() and directory.is_relative_to(state) and
          directory.resolve() == directory, "retirement state directory is redirected")
    for node in (directory, *directory.parents):
        info = node.lstat()
        _need(w, stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
              and not info.st_mode & 0o022, "retirement state directory is not securely owned")
        if node == state:
            return
    raise w.WorkspaceError("retirement state directory escaped its root")


def _state_bytes(w, state: Path, path: Path) -> bytes:
    _state_directory(w, state, path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        _need(w, stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
              and info.st_nlink == 1 and not info.st_mode & 0o022 and
              info.st_size < 1 << 18, "unsafe retirement metadata file")
        raw = source.read(1 << 18)
    _need(w, len(raw) < 1 << 18 and len(raw) == info.st_size,
          "retirement metadata changed or exceeded size bound")
    return raw


def _state_json(w, state: Path, path: Path) -> dict:
    raw = _state_bytes(w, state, path)
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _need(w, key not in result, "duplicate retirement metadata key")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=unique)
    _need(w, isinstance(value, dict), "retirement metadata is not an object")
    return value


def _load_exact_job(w, state: Path, jid: str) -> dict:
    _need(w, isinstance(jid, str) and JOB_ID.fullmatch(jid) is not None, "unsafe exact job ID")
    value = _state_json(w, state, w.job_path(state, jid))
    _need(w, value.get("job_id") == jid, "retirement job metadata identity mismatch")
    return value


def _retirement_job_lock(w, state: Path, jid: str):
    _need(w, isinstance(jid, str) and JOB_ID.fullmatch(jid) is not None, "unsafe exact job ID")
    directory = state / "workspaces/locks"
    _state_directory(w, state, directory)
    fd = os.open(directory / f"job-{jid}.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        _need(w, stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
              and info.st_nlink == 1 and not info.st_mode & 0o022,
              "unsafe retirement job lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise w.WorkspaceError("exact retirement job is busy") from exc
        return os.fdopen(fd, "r+b")
    except BaseException:
        os.close(fd)
        raise


def _bytes(argv: list[str], *, input_data: bytes | None = None, timeout: int = 180) -> bytes:
    try:
        cp = subprocess.run(argv, input=input_data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"inspection unavailable: {argv[0]}") from exc
    if cp.returncode != 0 or cp.stderr:
        raise RuntimeError(f"inspection failed: {argv[0]} rc={cp.returncode}")
    return cp.stdout


def _git_bytes(repo: Path, *args: str, input_data: bytes | None = None) -> bytes:
    return _bytes(["git", "-C", str(repo), *args], input_data=input_data)


# Repository configuration can execute programs during status/fetch/removal.
# This is an intentionally narrow maintenance policy, not a general Git sandbox.
# Operator-owned global credential configuration remains outside the agent root.
_LOCAL_GIT_KEYS = {
    "core.repositoryformatversion", "core.filemode", "core.bare",
    "core.logallrefupdates", "core.ignorecase", "core.precomposeunicode",
    "core.autocrlf", "core.eol", "core.safecrlf", "core.symlinks",
    "core.sharedrepository", "core.protecthfs", "core.protectntfs",
    "core.quotepath", "extensions.objectformat", "extensions.worktreeconfig",
    "extensions.refstorage", "user.name", "user.email",
    "lfs.repositoryformatversion", "pull.rebase", "pull.ff", "push.default",
    "fetch.prune", "fetch.prunetags", "gc.auto", "maintenance.auto",
}
_LFS_COMMANDS = {
    "filter.lfs.clean": {"git-lfs clean -- %f"},
    "filter.lfs.smudge": {"git-lfs smudge -- %f", "git-lfs smudge --skip -- %f"},
    "filter.lfs.process": {"git-lfs filter-process", "git-lfs filter-process --skip"},
    "filter.lfs.required": {"true"},
}


def _apple_git_default(origin: str, key: str, setting: str) -> bool:
    # Apple Git 2.54 reports its bundled defaults as "unknown" scope.
    # Never trust unknown scope in general or a redirected Xcode install.
    if platform.system() != "Darwin" or (key, setting) not in {
        ("credential.helper", "osxkeychain"), ("init.defaultbranch", "main")
    }:
        return False
    path = Path("/Applications/Xcode.app/Contents/Developer/usr/share/git-core/gitconfig")
    if origin != "file:" + str(path) or path.resolve() != path:
        return False
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022


def _review_git_configuration(w, directory: Path, allowed_root: Path, *, build_only=False) -> str:
    """Inspect effective config without running repository-defined helpers."""
    raw = _git_bytes(directory, "config", "--null", "--show-origin", "--show-scope", "--list")
    _need(w, len(raw) < 1 << 20 and raw.endswith(b"\0"),
          "Git configuration inspection exceeded bound or was incomplete")
    entries = raw[:-1].split(b"\0")
    _need(w, len(entries) % 3 == 0, "invalid effective Git configuration")
    for i in range(0, len(entries), 3):
        scope, origin, value = (os.fsdecode(x) for x in entries[i:i+3])
        key, _, setting = value.partition("\n")
        key = key.lower()
        if (scope, origin, key, setting) == ("command", "command line:", "core.hookspath", "/dev/null"):
            continue  # The isolated menu controller forces hooks off for every Git command.
        if scope == "unknown" and _apple_git_default(origin, key, setting):
            scope = "system"
        _need(w, scope in ("local", "worktree", "global", "system")
              and origin.startswith("file:"), "unsupported Git configuration scope")
        if scope in ("global", "system"):
            path = Path(origin[5:])
            path = (path if path.is_absolute() else directory / path).resolve()
            _need(w, not path.is_relative_to(allowed_root),
                  "operator Git configuration includes agent-writable data")
        if key.startswith("filter."):
            _need(w, setting in _LFS_COMMANDS.get(key, set()),
                  "unreviewed Git filter command; preserve checkout")
            continue
        if key == "core.fsmonitor":
            _need(w, setting.lower() in ("false", "no", "off", "0"),
                  "unreviewed Git fsmonitor; preserve checkout")
            continue
        if key == "core.hookspath":
            _need(w, setting == "/dev/null", "unreviewed Git hook path; preserve checkout")
            continue
        if scope in ("local", "worktree"):
            # Only the file-level cache path can accept passive submodule
            # declarations. It never invokes a submodule operation.
            passive = (build_only and (
                (re.fullmatch(r"submodule\.[a-z0-9_./-]+\.active", key) and setting == "true")
                or (re.fullmatch(r"submodule\.[a-z0-9_./-]+\.url", key) and
                    re.fullmatch(r"https://github\.com/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", setting))))
            safe = (key in _LOCAL_GIT_KEYS or passive or
                    (setting == "basic" and re.fullmatch(
                        r"lfs\.https://github\.com/[a-z0-9_.-]+/[a-z0-9_.-]+/info/lfs\.access", key)) or
                    re.fullmatch(r"remote\.[a-z0-9_.-]+\.(url|pushurl|fetch|push|tagopt|prune|prunetags|gh-resolved)", key) or
                    re.fullmatch(r"branch\.[^.\n]+(?:\.[^.\n]+)*\.(remote|merge|rebase|pushremote|vscode-merge-base|github-pr-base-branch|github-pr-owner-number)", key))
            _need(w, bool(safe), "unreviewed repository Git configuration; preserve checkout")
    hook_raw = _git_bytes(directory, "rev-parse", "--git-path", "hooks").strip()
    hook_path = Path(os.fsdecode(hook_raw))
    hook_path = hook_path if hook_path.is_absolute() else directory / hook_path
    if hook_path != Path("/dev/null") and os.path.lexists(hook_path):
        _need(w, not hook_path.is_symlink() and hook_path.is_dir(),
              "Git hooks directory is redirected")
        for item in hook_path.iterdir():
            info = item.lstat()
            _need(w, stat.S_ISREG(info.st_mode) and not (
                  info.st_mode & 0o111 and not item.name.endswith(".sample")),
                  "active or redirected repository Git hook; preserve checkout")
    return hashlib.sha256(raw).hexdigest()


def _hash_file(w, path: Path, expected_sha: str, expected_bytes: int) -> None:
    try:
        st = path.lstat()
        _need(w, stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size == expected_bytes,
              "LFS payload missing, linked or wrong size")
        sha = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                sha.update(chunk)
    except OSError as exc:
        raise w.WorkspaceError("LFS payload missing or unreadable") from exc
    _need(w, sha.hexdigest() == expected_sha, "LFS payload content hash mismatch")


def _safe_finder_xattrs(w, path: Path) -> None:
    if platform.system() == "Darwin":
        _need(w, Path("/usr/bin/xattr").is_file(), "system xattr unavailable")
        attrs = _bytes(["/usr/bin/xattr", str(path)], timeout=20)
        _need(w, attrs in (b"", b"com.apple.FinderInfo\n"), "unexpected Finder metadata attributes")
    elif hasattr(os, "listxattr"):
        _need(w, not os.listxattr(path), "unexpected Finder metadata attributes")
    else:
        raise w.WorkspaceError("extended-attribute inspection unsupported")


def _check_checkout(w, repo: Path, wt: Path, *, allowed_root: Path | None = None,
                    automatic: bool = False, historical: bool = False, cache=None) -> dict:
    """Review all ignored files and tracked content, including hydrated LFS.

    Plain Git `status` cannot see ignored payloads, hidden skip-worktree flags,
    or missing LFS objects. This routine is deliberately costly on large repos.
    """
    _review_git_configuration(w, wt, allowed_root or repo.parent)
    _need(w, not _git_bytes(wt, "status", "--porcelain=v1", "-z", "--untracked-files=all"),
          "dirty tracked or untracked worktree")
    flags = _git_bytes(wt, "ls-files", "-v", "-z").split(b"\0")
    _need(w, all(f.startswith(b"H ") for f in flags if f),
          "skip-worktree, assume-unchanged or unknown Git index flags")
    staged = [x for x in _git_bytes(wt, "ls-files", "--stage", "-z").split(b"\0") if x]
    entries = []
    for record in staged:
        try:
            header, path = record.split(b"\t", 1)
            mode, oid, stage = header.split(b" ")
        except ValueError as exc:
            raise w.WorkspaceError("invalid Git index record") from exc
        valid_mode = mode in (b"100644", b"100755", b"120000")
        if automatic and mode == b"160000":
            submodule = wt / os.fsdecode(path)
            valid_mode = (submodule.resolve() == submodule and submodule.is_dir()
                          and not any(submodule.iterdir()))
        _need(w, valid_mode and stage == b"0" and
              HASH.fullmatch(oid.decode("ascii")) is not None,
              "unsupported Git index mode (submodules/sparse stage included)")
        entries.append((mode, oid.decode("ascii"), path))
    names = [x for x in _git_bytes(wt, "ls-files", "--others", "--ignored",
                                 "--exclude-standard", "--no-empty-directory", "-z").split(b"\0") if x]
    ignored_digest = hashlib.sha256()
    cache_size = 0
    for rel in sorted(names):
        path = wt / os.fsdecode(rel)
        st = path.lstat()
        bytecode = (automatic and historical and cache is not None
                    and path.parent.name == "__pycache__"
                    and re.fullmatch(r"[\w.-]+\.cpython-3[0-9]{1,2}(?:\.opt-[12])?\.pyc",
                                     path.name) is not None)
        _need(w, (path.name == ".DS_Store" or bytecode) and stat.S_ISREG(st.st_mode) and
              st.st_nlink == 1 and 8 <= st.st_size <= MAX_DS_STORE_BYTES,
              "unexpected ignored content (including non-Finder files)")
        if bytecode:
            cache_size += st.st_size
            _need(w, len(cache) < 256 and cache_size <= 2 * 1024 * 1024
                  and path.resolve() == path and st.st_uid == os.getuid()
                  and not st.st_mode & 0o111, "unsafe or oversized bytecode cache")
            if platform.system() == "Darwin":
                attrs = _bytes(["/usr/bin/xattr", str(path)], timeout=20)
                _need(w, attrs in (b"", b"com.apple.provenance\n"), "bytecode has extended attributes")
            else:
                _need(w, hasattr(os, "listxattr") and not os.listxattr(path), "unexpected attributes")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            current = os.fstat(source.fileno())
            _need(w, current.st_dev == st.st_dev and current.st_ino == st.st_ino
                  and stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                  and current.st_size == st.st_size, "ignored file identity changed")
            data = source.read(MAX_DS_STORE_BYTES + 1)
            _need(w, len(data) == current.st_size == st.st_size, "ignored content changed")
            if bytecode:
                _need(w, len(data) >= 16 and data[2:4] == b"\r\n", "invalid bytecode header")
                # Opaque bytes only. Never import, deserialize or run repository code.
                cache[rel.decode("utf-8")] = data.hex()
            else:
                _need(w, data[:8] == b"\x00\x00\x00\x01Bud1", "invalid or changed Finder file")
                _safe_finder_xattrs(w, path)
        ignored_digest.update(len(rel).to_bytes(8, "big") + rel)
        ignored_digest.update(hashlib.sha256(data).digest())
    paths = [v[2] for v in entries]
    attrs = _git_bytes(wt, "check-attr", "--stdin", "-z", "filter",
                       input_data=b"\0".join(paths) + (b"\0" if paths else b""))
    tuples = attrs.split(b"\0")
    if tuples and tuples[-1] == b"":
        tuples.pop()
    _need(w, len(tuples) == len(paths) * 3, "Git attribute inspection incomplete")
    filters = []
    for i, path in enumerate(paths):
        _need(w, tuples[i * 3] == path and tuples[i * 3 + 1] == b"filter",
              "Git attribute output does not match exact paths")
        filt = tuples[i * 3 + 2]
        _need(w, filt in (b"unspecified", b"unset", b"lfs"),
              "unknown external filter; preserve checkout")
        filters.append(filt)
    common_raw = w.git(wt, "rev-parse", "--git-common-dir").stdout.strip()
    common = Path(common_raw) if os.path.isabs(common_raw) else wt / common_raw
    common = common.resolve()
    _need(w, common != wt.resolve() and common.is_dir(), "missing shared Git object directory")
    store = common / "lfs" / "objects"
    _need(w, not store.is_symlink() and store.resolve().is_relative_to(common),
          "Git LFS store redirected outside shared repository")
    lfs_count = 0
    lfs_bytes = 0
    deferred_lfs = 0
    for (mode, blob, rel), filt in zip(entries, filters):
        if automatic and mode == b"160000":
            _need(w, filt != b"lfs", "unexpected filter on gitlink")
            continue
        if automatic and filt != b"lfs":
            path = wt / os.fsdecode(rel)
            st = path.lstat()
            if mode == b"120000":
                _need(w, stat.S_ISLNK(st.st_mode), "symlink changed")
                raw = os.fsencode(os.readlink(path))
                digest = hashlib.sha1(b"blob %d\0" % len(raw) + raw)
            else:
                _need(w, stat.S_ISREG(st.st_mode) and st.st_nlink == 1
                      and bool(st.st_mode & 0o100) == (mode == b"100755"),
                      "file type or executable mode changed")
                digest = hashlib.sha1(b"blob %d\0" % st.st_size)
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1 << 20), b""):
                        digest.update(chunk)
            _need(w, digest.hexdigest() == blob, "tracked bytes differ from Git blob")
        if filt != b"lfs":
            continue
        _need(w, mode in (b"100644", b"100755"), "symlink with Git LFS filter")
        pointer = _git_bytes(repo, "cat-file", "blob", blob)
        match = LFS_POINTER.fullmatch(pointer)
        _need(w, match is not None, "invalid Git LFS pointer")
        expected_sha = match.group(1).decode("ascii")
        expected_size = int(match.group(2))
        _need(w, expected_size > 0, "invalid LFS object size")
        data = wt / os.fsdecode(rel)
        object_file = store / expected_sha[:2] / expected_sha[2:4] / expected_sha
        _need(w, not object_file.is_symlink() and object_file.resolve().is_relative_to(store.resolve()),
              "LFS object is outside shared repository store")
        try:
            st = data.lstat()
            _need(w, stat.S_ISREG(st.st_mode) and st.st_nlink == 1,
                  "LFS checkout is missing or not a regular file")
            pointer_only = st.st_size == len(pointer) and data.read_bytes() == pointer
        except OSError as exc:
            raise w.WorkspaceError("LFS checkout unreadable") from exc
        if pointer_only:
            # Deferred-smudge checkouts only contain a pointer already stored in
            # Git itself. There is no hydrated payload here to be lost.
            deferred_lfs += 1
        else:
            _hash_file(w, data, expected_sha, expected_size)
            _hash_file(w, object_file, expected_sha, expected_size)
            lfs_bytes += expected_size
        lfs_count += 1
    # Git may omit embedded repositories or hidden untracked paths. Require
    # the actual files to match the complete index plus verified Finder data.
    if automatic:
        def normalized(name):
            return unicodedata.normalize("NFC", os.fsdecode(name))
        expected = {normalized(path) for mode, _, path in entries if mode != b"160000"}
        expected.update(normalized(name) for name in names)
        expected.add(".git")
    idle_cutoff = time.time() - HISTORICAL_IDLE_DAYS * 86400
    root_dev = wt.stat().st_dev
    def walk_error(exc: OSError) -> None:
        raise w.WorkspaceError("cannot inspect complete worktree") from exc
    for current, directories, files in os.walk(wt, followlinks=False, onerror=walk_error):
        if automatic:
            for name in files:
                path = Path(current) / name
                rel = normalized(path.relative_to(wt))
                st = path.lstat()
                _need(w, not historical or st.st_mtime <= idle_cutoff, "recent file activity")
                _need(w, rel in expected and st.st_dev == root_dev,
                      "unaccounted file or mounted content")
                expected.remove(rel)
        for name in directories:
            _need(w, not automatic or name.lower() != ".git", "nested repository")
            p = Path(current) / name
            st = p.lstat()
            _need(w, not historical or st.st_mtime <= idle_cutoff, "recent directory activity")
            _need(w, stat.S_ISDIR(st.st_mode) and st.st_dev == root_dev,
                  "nested mount or directory symlink")
    _need(w, not automatic or not expected, "missing checkout files")
    return {"tracked": len(entries), "ignored": len(names), "lfs_objects": lfs_count,
            "lfs_pointer_only": deferred_lfs, "verified_lfs_bytes": lfs_bytes,
            "ignored_content_sha256": ignored_digest.hexdigest()}


def _registered_checkout(w, repo, job):
    job_id, cp, branch = job["job_id"], job["last_checkpoint"], job["branch"]
    _need(w, w.repo_id(repo, job.get("remote", "origin")) == job.get("repo_id"),
          "repository identity hash mismatch")
    wt = Path(job.get("worktree", ""))
    _need(w, wt.is_absolute() and wt.name == job_id and not wt.is_symlink() and wt.is_dir(),
          "worktree missing or symlinked")
    # Existing production coordinator created worktrees in this exact parent.
    approved_parent = repo.parent / ".worktrees" / job["repo_id"]
    _need(w, not (repo.parent / ".worktrees").is_symlink() and
          not approved_parent.is_symlink() and wt.parent.resolve() == approved_parent.resolve(),
          "worktree outside coordinator-managed root or symlinked parent")
    registered = w.git(repo, "worktree", "list", "--porcelain").stdout
    blocks = [block.splitlines() for block in registered.strip().split("\n\n")]
    record = next((lines for lines in blocks if f"worktree {wt}" in lines), None)
    _need(w, record is not None and f"branch refs/heads/{branch}" in record and
          f"HEAD {cp}" in record and sum(1 for l in record if l.startswith("locked")) == 1,
          "worktree registration, lock or HEAD mismatch")
    _need(w, w.git(wt, "rev-parse", "HEAD").stdout.strip() == cp and
          w.git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == cp,
          "local checkpoint mismatch")
    return wt


def _historical_snapshot(w, state, job_id, repo_arg, *, checkout_only=False):
    """Only for operator-selected historical jobs. No inferred integration receipt."""
    job = _load_exact_job(w, state, job_id)
    repo = Path(repo_arg)
    # Git may report the on-disk capitalization on case-insensitive APFS.
    # Keep the recorded spelling for the repository ID and verify its inode.
    _need(w, job.get("schema") == 1 and job.get("repo") == str(repo)
          and repo.resolve(strict=True) == repo and repo.samefile(w.repo_root(repo)),
          "historical repository changed")
    if checkout_only and job.get("state") == "integrated":
        _need(w, not os.path.lexists(w._receipt_file(state, job_id))
              and not any(k in job for k in ("recovery_note", "retirement_intent", "retirement_audit")),
              "legacy integration needs independent review")
        _snapshot(w, state, job_id, repo_arg, HISTORICAL_IDLE_DAYS, True)
    else:
        _unfinished_record(w, state, job_id, job, checkout_only)
    cp = job.get("last_checkpoint")
    _need(w, HASH.fullmatch(cp or "") and HASH.fullmatch(job.get("base_commit") or "")
          and job.get("last_remote_checkpoint") == cp and job["branch"] == w.JOB_BRANCH_PREFIX + job_id,
          "historical checkpoint or branch changed")
    cutoff = time.time() - HISTORICAL_IDLE_DAYS * 86400
    created, updated = (calendar.timegm(time.strptime(job[key], "%Y-%m-%dT%H:%M:%SZ"))
                        for key in ("created_at", "updated_at"))
    _need(w, created <= updated <= cutoff, "historical job still in retention")
    wt = _registered_checkout(w, repo, job)
    _need(w, wt.resolve() == wt and wt.stat().st_mtime <= cutoff,
          "recent or redirected historical worktree")
    return job, repo, wt


def _unfinished_record(w, state, job_id, job, checkout_only):
    states = ("active", "ready", "interrupted")
    if checkout_only:
        states += ("conflicted", "failed")
    _need(w, job.get("state") in states
          and job.get("integration_commit", False) is None
          and (checkout_only or not any(k in job for k in (
              "conflict_target", "overlap_paths", "resource_overlap")))
          and not any(k in job for k in ("recovery_note",
              "retirement_intent", "worktree_released_at", "retirement_audit", "integrated_at"))
          and not os.path.lexists(w._receipt_file(state, job_id)),
          "conflicted, recovered or inconsistent historical job")
    _need(w, checkout_only or (job["state"] != "interrupted" and not job.get("last_error")),
          "interrupted or failed historical job")


def _snapshot(w, state: Path, job_id: str, repo_arg: str, retention_days: int,
              allow_legacy: bool) -> tuple[dict, Path, Path]:
    _need(w, retention_days >= DEFAULT_RETENTION_DAYS,
          "retention below 14 days is prohibited")
    _need(w, isinstance(job_id, str) and JOB_ID.fullmatch(job_id) is not None,
          "exact job ID required")
    job = _load_exact_job(w, state, job_id)
    repo = w.repo_root(Path(repo_arg))
    _need(w, Path(job.get("repo", "")).resolve() == repo, "repository identity mismatch")
    _need(w, job.get("job_id") == job_id and job.get("state") == "integrated",
          "not an integrated job")
    _need(w, not job.get("worktree_released_at"), "worktree already released")
    recorded = job.get("integrated_at", "")
    try:
        epoch = calendar.timegm(time.strptime(recorded, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError) as exc:
        raise w.WorkspaceError("invalid integration timestamp") from exc
    _need(w, epoch <= time.time() - retention_days * 86400, "still within retention period")
    cp = job.get("last_remote_checkpoint")
    branch = job.get("branch")
    commit = job.get("integration_commit")
    _need(w, all(isinstance(x, str) and HASH.fullmatch(x) is not None for x in (cp, commit))
          and cp == job.get("last_checkpoint") and branch == w.JOB_BRANCH_PREFIX + job_id,
          "checkpoint or branch identity mismatch")
    wt = _registered_checkout(w, repo, job)
    receipt = w._receipt_file(state, job_id)
    _need(w, not receipt.is_symlink(), "symlinked integration receipt")
    if receipt.is_file():
        try:
            value = _state_json(w, state, receipt)
        except (OSError, ValueError, TypeError) as exc:
            raise w.WorkspaceError("invalid immutable integration receipt") from exc
        _need(w, value.get("schema") == 1 and value.get("kind") == "workspace_integration_receipt" and
              all(value.get(k) == v for k, v in {"job_id": job_id, "repo": str(repo),
               "checkpoint": cp, "integration_commit": commit, "remote": job["remote"],
               "target": job["target_branch"]}.items()),
              "unexpected immutable integration receipt")
        _need(w, not value.get("legacy_unverified", False) or allow_legacy,
              "legacy receipt requires explicit operator allowance")
    else:
        _need(w, allow_legacy, "missing historical receipt; explicit legacy allowance required")
    return job, repo, wt


def _check_remote(w, state: Path, job: dict, repo: Path, allow_legacy: bool, *,
                  allowed_root: Path | None = None) -> str:
    _review_git_configuration(w, repo, allowed_root or repo.parent)
    _ = w._fetch_target(job)  # verify pinned remote aliases
    target_url = job["remote_url"]
    target = job["target_branch"]
    remote_branch = job["branch"]
    cp = job["last_remote_checkpoint"]
    _need(w, w._remote_ref(repo, target_url, remote_branch) == cp,
          "remote checkpoint changed")
    w.git(repo, "fetch", "--no-tags", target_url,
          f"refs/heads/{target}:refs/remotes/{job['remote']}/{target}")
    tip = w.git(repo, "rev-parse", f"refs/remotes/{job['remote']}/{target}^{{commit}}").stdout.strip()
    _need(w, w._remote_ref(repo, target_url, target) == tip,
          "canonical target moved during verification")
    return _integration_evidence(w, state, job, repo, tip, allow_legacy)


def _integration_evidence(w, state, job, repo, tip, allow_legacy):
    integ, cp = job["integration_commit"], job["last_remote_checkpoint"]
    _need(w, w.git(repo, "merge-base", "--is-ancestor", integ, tip, check=False).returncode == 0,
          "integration not in canonical GitHub history")
    message = w.git(repo, "show", "-s", "--format=%B", integ).stdout.splitlines()
    for tag, expected in (("Bridge-Job-ID", job["job_id"]),
                          ("Bridge-Resource", job["resource"]),
                          ("Bridge-Base", job["base_commit"]),
                          ("Bridge-Checkpoint", cp)):
        _need(w, f"{tag}: {expected}" in message,
              "integration commit identity mismatch")
    rev = [s.split(": ", 1)[1] for s in message if s.startswith("Bridge-Policy-Revision: ")]
    sha = [s.split(": ", 1)[1] for s in message if s.startswith("Bridge-Policy-SHA256: ")]
    receipt_file = w._receipt_file(state, job["job_id"])
    modern = bool(rev or sha)
    if modern:
        _need(w, len(rev) == len(sha) == 1 and HASH.fullmatch(rev[0]) and
              re.fullmatch(r"[0-9a-f]{64}", sha[0]) and receipt_file.is_file(),
              "modern integration unexpectedly missing or invalid receipt")
        receipt = _state_json(w, state, receipt_file)
        _need(w, receipt.get("policy_revision") == rev[0] and
              receipt.get("policy_sha256") == sha[0] and
              receipt.get("candidate_tree") == w.git(repo, "rev-parse", integ + "^{tree}").stdout.strip() and
              receipt.get("legacy_unverified") is False,
              "modern immutable receipt policy/tree mismatch")
    else:
        _need(w, allow_legacy or receipt_file.is_file(),
              "legacy integration requires explicit operator allowance")
    return tip


def _require_operator(w, native: bool = False) -> None:
    if not native:
        _need(w, sys.stdin.isatty() and sys.stdout.isatty(),
              "local interactive operator terminal required; not a mailbox command")
    _need(w, platform.system() == "Darwin", "retirement is macOS operator-only")
    _need(w, not any(os.environ.get(key) for key in (
          "_LOCAL_EXECUTOR_NESTED_VALIDATION", "CHATGPT_SHELL_BRIDGE_REQUEST_ID",
          "LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID", "LOCAL_EXECUTOR_CALLER_STATE_DIR",
          "LOCAL_EXECUTOR_CALLER_DRIVE_ROOT_FOLDER_ID")),
          "bridge process cannot retire worktrees")
    import v6_consolidate as v6
    host = v6.Host()
    try:
        v6.verify_operator_context(host)
        if native:
            import operator_retirement as console
            console.require_native_parent()
        loaded = host.launchctl_list()
        # A failed launchctl query is never evidence of absence. The canonical
        # host adapter checks the exit status and filters known bridge labels.
        _need(w, not loaded, "production or legacy bridge LaunchAgent is loaded; stop via operator procedure")
        processes = host.processes()
        _need(w, not any(v6.DAEMON_RE.search(command)
                         for _, _, command in processes.values()),
              "bridge daemon process still running")
    except (v6.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise w.WorkspaceError("cannot establish independent operator quiescence: " + str(exc)) from exc
    _need(w, Path("/usr/sbin/lsof").is_file(), "lsof unavailable for open-handle check")


def _check_quiescent_state(w, state: Path) -> None:
    import v6_consolidate as v6
    _state_directory(w, state, state)
    _need(w, not state.stat().st_mode & 0o077, "production journal is not private")
    try:
        journal = v6.journal_activity(state)
        approvals = v6.approval_activity(state, time.time())
    except (v6.Hold, OSError, ValueError) as exc:
        raise w.WorkspaceError("cannot inspect live retirement state: " + str(exc)) from exc
    _need(w, not journal["active_markers"] and not journal["started_unfinished"],
          "production journal has active or unfinished STARTED requests")
    _need(w, not approvals["unexpired"] and not approvals["unverifiable"],
          "production journal has actionable or unverifiable approvals")


@contextmanager
def _operator_mutation(w, state: Path, native: bool = False):
    """Serialize retirement with the canonical independent migration controller."""
    import v6_consolidate as v6
    home = Path.home().resolve()
    _need(w, state == home / ".local/state/chatgpt-shell-bridge",
          "retirement requires the canonical production journal")
    try:
        with v6.operator_mutation_guard(home):
            _require_operator(w, native)
            _check_quiescent_state(w, state)
            v6.require_reconciled_runs(home)
            if native:
                import operator_retirement as console
                with console.retirement_quiescence(home, state) as recheck:
                    yield recheck
            else:
                # Existing emergency CLI is not a way around an active
                # independent upgrade intent.
                import operator_quiescence as q
                _need(w, not os.path.lexists(q.upgrade_vault(home) / "active"),
                      "interrupted upgrade must be reconciled before retirement")
                yield None
    except (v6.Hold, OSError, ValueError) as exc:
        raise w.WorkspaceError("independent operator mutation held: " + str(exc)) from exc


def _review_identity(w, state: Path, job: dict, repo: Path, wt: Path, stats: dict,
                     tip: str, allowed_root: Path) -> dict:
    """Bind local confirmation to the exact checkout, receipt and remote evidence."""
    info = wt.lstat()
    _need(w, stat.S_ISDIR(info.st_mode), "worktree identity changed")
    receipt = w._receipt_file(state, job["job_id"])
    digest = (hashlib.sha256(_state_bytes(w, state, receipt)).hexdigest()
              if receipt.is_file() else None)
    _need(w, not receipt.is_symlink(), "symlinked integration receipt")
    return {"worktree_device": info.st_dev, "worktree_inode": info.st_ino,
            "receipt_sha256": digest, "canonical_tip": tip, "inspection": stats,
            "repo_git_config_sha256": _review_git_configuration(w, repo, allowed_root),
            "worktree_git_config_sha256": _review_git_configuration(w, wt, allowed_root)}


def _interactive_confirmation(w, job: dict, repo: Path, wt: Path, stats: dict,
                              receipt_present: bool, identity: dict) -> None:
    # The human authorisation is read from the actual controlling terminal,
    # never from a mailbox, redirected stdin, argument or generated token.
    review = {"job_id": job["job_id"], "repository": str(repo), "worktree": str(wt),
              "checkpoint": job["last_remote_checkpoint"],
              "integration_commit": job["integration_commit"],
              "receipt_present": receipt_present, "inspection": stats,
              "review_identity": identity,
              "effect": "remove this one checkout; preserve local/remote refs, receipts and LFS store"}
    expected = "RETIRE " + job["job_id"]
    with open("/dev/tty", "w", encoding="utf-8", buffering=1) as tty:
        tty.write(json.dumps(review, sort_keys=True, indent=2) + "\n")
        tty.write("Type " + expected + " to approve this exact inspected job, or anything else to cancel: ")
        tty.flush()
    with open("/dev/tty", "r", encoding="utf-8") as tty:
        answer = tty.readline(160)
    _need(w, answer.rstrip("\r\n") == expected, "operator cancelled exact-job retirement")


def _volume_available(path: Path) -> int | None:
    try:
        info = os.statvfs(path)
        return info.f_bavail * info.f_frsize
    except OSError:
        return None


def _volume_measurement(before: int | None, after: int | None) -> dict:
    if before is None or after is None:
        return {"status": "unavailable", "attribution": "not_measured"}
    return {"status": "observed", "available_before_bytes": before,
            "available_after_bytes": after, "available_delta_bytes": after - before,
            "attribution": "volume_observation_only_not_exclusive_to_retirement"}


def _check_handles(w, wt: Path) -> None:
    cp = subprocess.run(["/usr/sbin/lsof", "+D", str(wt)], stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, check=False, timeout=120)
    _need(w, cp.returncode == 1 and not cp.stdout and not cp.stderr,
          "worktree in use or lsof inspection inconclusive")


def _reconcile_removal_intent(w, args, state: Path) -> dict | None:
    """After a crash *after* removal, reconcile recorded intent only.

    This cannot begin a deletion; a missing directory with no durable intent
    remains an unresolved preservation incident rather than a success.
    """
    job = _load_exact_job(w, state, args.job)
    intent = job.get("retirement_intent")
    if not intent or job.get("worktree_released_at"):
        return None
    if (job.get("state") != "integrated" or job.get("repo") != str(w.repo_root(Path(args.repo))) or
            intent.get("job_id") != args.job or
            intent.get("checkpoint") != job.get("last_remote_checkpoint") or
            intent.get("integration_commit") != job.get("integration_commit")):
        raise w.WorkspaceError("retirement intent changed; manual recovery required")
    wt = Path(job["worktree"])
    if os.path.lexists(wt):
        return None  # Removal never completed: re-run full live checks.
    repo = w.repo_root(Path(args.repo))
    approved_parent = repo.parent / ".worktrees" / job["repo_id"]
    _need(w, wt.is_absolute() and wt.name == args.job and
          wt.parent.resolve() == approved_parent.resolve() and not approved_parent.is_symlink(),
          "missing worktree path cannot be proven to belong to coordinator")
    record = w.git(repo, "worktree", "list", "--porcelain").stdout
    _need(w, f"worktree {wt}" not in record and
          f"branch refs/heads/{job['branch']}" not in record,
          "missing worktree is still registered; manual recovery required")
    _need(w, w.git(repo, "rev-parse", f"refs/heads/{job['branch']}").stdout.strip() ==
          intent["checkpoint"], "local recovery branch changed")
    receipt = w._receipt_file(state, args.job)
    _need(w, not receipt.is_symlink() and (receipt.is_file() or args.allow_legacy),
          "historical receipt missing")
    _check_remote(w, state, job, repo, args.allow_legacy)
    job["worktree_released_at"] = w.now_iso()
    job["retirement_reconciled_at"] = w.now_iso()
    job["gc_remote_deleted"] = False
    job["retirement_audit"] = intent.get("inspection", {})
    job["retirement_audit"]["volume_measurement"] = {
        "status": "unavailable", "attribution": "interrupted_operation_not_measured"}
    job.pop("retirement_intent", None)
    w.save_job(state, job)
    return {"job": args.job, "retired": True, "reconciled_after_interruption": True,
            "local_branch_kept": True, "remote_branch_kept": True,
            "receipt_kept": receipt.is_file(), "lfs_store_kept": True,
            "metadata": job["retirement_audit"]}


def _restore_interrupted_lock(w, args, state: Path) -> None:
    """Re-lock an exact worktree left unlocked by process termination."""
    job = _load_exact_job(w, state, args.job)
    intent = job.get("retirement_intent")
    if not intent or job.get("worktree_released_at"):
        return
    wt = Path(job.get("worktree", ""))
    if not wt.is_dir() or wt.is_symlink():
        return
    repo = w.repo_root(Path(args.repo))
    approved_parent = repo.parent / ".worktrees" / job.get("repo_id", "")
    _need(w, job.get("repo") == str(repo) and wt.name == args.job and
          wt.parent.resolve() == approved_parent.resolve() and not approved_parent.is_symlink() and
          intent.get("job_id") == args.job and
          intent.get("checkpoint") == job.get("last_remote_checkpoint") and
          intent.get("integration_commit") == job.get("integration_commit"),
          "interrupted lock recovery identity mismatch")
    registered = w.git(repo, "worktree", "list", "--porcelain").stdout
    record = next((block.splitlines() for block in registered.split("\n\n")
                   if f"worktree {wt}" in block.splitlines()), None)
    _need(w, record is not None and f"branch refs/heads/{job['branch']}" in record and
          f"HEAD {intent['checkpoint']}" in record,
          "worktree registration changed after interrupted retirement")
    if not any(line.startswith("locked") for line in record):
        _check_handles(w, wt)
        _require_operator(w)
        w.git(repo, "worktree", "lock", "--reason", f"ChatGPT workspace {args.job}", str(wt))


def _verify_native_selection(w, args, state: Path) -> None:
    """Recheck the locally selected exact metadata and release under both locks."""
    digest = getattr(args, "expected_job_sha256", None)
    commit = getattr(args, "expected_release_commit", None)
    if digest is None and commit is None:
        return  # existing independently reviewed legacy CLI
    _need(w, isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
          and isinstance(commit, str) and HASH.fullmatch(commit) is not None
          and getattr(args, "interactive_confirm", False)
          and not args.allow_legacy, "invalid native retirement selection")
    raw = _state_bytes(w, state, w.job_path(state, args.job))
    _need(w, hashlib.sha256(raw).hexdigest() == digest,
          "selected metadata changed under exact job lock; review again")
    import operator_retirement as console
    import v6_consolidate as v6
    home = Path.home().resolve()
    release = home / ".local/share/local-executor-bridge-releases" / commit
    try:
        cfg, actual_state = console.installed_context(home, release)
    except (v6.Hold, OSError, ValueError) as exc:
        raise w.WorkspaceError("installed retirement release changed: " + str(exc)) from exc
    _need(w, actual_state == state and cfg.get("allowed_root") == args.allowed_root,
          "native retirement state or allowed root changed")



def _native_review_digest(job: dict, repo: Path, wt: Path, identity: dict,
                          job_digest: str, release_commit: str) -> dict:
    report = {
        "kind": "native_retirement_review", "job_id": job["job_id"],
        "repo": str(repo), "worktree": str(wt),
        "checkpoint": job["last_remote_checkpoint"], "integration_commit": job["integration_commit"],
        "job_sha256": job_digest, "release_commit": release_commit,
        "preservation": identity,
        "effect": "Remove only this verified checkout; keep branches, integration receipt and LFS store",
        "service_changes": False,
    }
    report["fingerprint"] = hashlib.sha256(
        (json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    ).hexdigest()
    return report


def native_review(w, args, state: Path) -> dict:
    """Independent app review; both locks, same preservation checks, no removal."""
    _need(w, isinstance(args.job, str) and JOB_ID.fullmatch(args.job) is not None,
          "invalid selected job")
    _require_operator(w, True)
    with _operator_mutation(w, state, True) as recheck:
        _need(w, callable(recheck), "missing stopped-owner proof")
        lock = _retirement_job_lock(w, state, args.job)
        try:
            _verify_native_selection(w, args, state)
            job, repo, wt = _snapshot(w, state, args.job, args.repo,
                                      args.retention_days, False)
            _need(w, not job.get("retirement_intent"), "interrupted retirement needs reconciliation")
            root = Path(args.allowed_root)
            tip = _check_remote(w, state, job, repo, False, allowed_root=root)
            stats = _check_checkout(w, repo, wt, allowed_root=root)
            _check_handles(w, wt)
            identity = _review_identity(w, state, job, repo, wt, stats, tip, root)
            _require_operator(w, True)
            _check_quiescent_state(w, state)
            _verify_native_selection(w, args, state)
            identity["maintenance_hold"] = recheck()
            return _native_review_digest(job, repo, wt, identity, args.expected_job_sha256,
                                         args.expected_release_commit)
        finally:
            lock.close()


def _retire_locked(w, args, state: Path) -> dict:
    native_digest = getattr(args, "native_review_sha256", None)
    native = native_digest is not None
    job, repo, wt = _snapshot(w, state, args.job, args.repo,
                              args.retention_days, args.allow_legacy)
    allowed_root = Path(getattr(args, "allowed_root", None) or repo.parent)
    tip = _check_remote(w, state, job, repo, args.allow_legacy, allowed_root=allowed_root)
    stats = _check_checkout(w, repo, wt, allowed_root=allowed_root)
    _check_handles(w, wt)
    _require_operator(w, native)
    identity = _review_identity(w, state, job, repo, wt, stats, tip, allowed_root)
    if native:
        recheck = getattr(args, "_native_quiescence_check", None)
        _need(w, callable(recheck), "missing stopped-owner proof")
        identity["maintenance_hold"] = recheck()
        _need(w, _native_review_digest(job, repo, wt, identity, args.expected_job_sha256,
                                      args.expected_release_commit)["fingerprint"] == native_digest,
              "native preservation review changed; no retirement authorised")
    elif getattr(args, "interactive_confirm", False):
        _interactive_confirmation(w, job, repo, wt, stats,
                                  identity["receipt_sha256"] is not None, identity)
    # The entire exact identity and all preservation checks must still hold
    # after the operator's review. No stale approval may authorise a new job.
    current, current_repo, current_wt = _snapshot(
        w, state, args.job, args.repo, args.retention_days, args.allow_legacy)
    _need(w, current == job and current_repo == repo and current_wt == wt,
          "exact job metadata or checkout identity changed after inspection")
    stats = _check_checkout(w, repo, wt, allowed_root=allowed_root)
    _check_handles(w, wt)
    tip = _check_remote(w, state, job, repo, args.allow_legacy, allowed_root=allowed_root)
    _require_operator(w, native)
    _check_quiescent_state(w, state)
    latest_identity = _review_identity(w, state, current, repo, wt, stats, tip, allowed_root)
    if native:
        latest_identity["maintenance_hold"] = recheck()
    _need(w, latest_identity == identity,
          "retirement preservation evidence changed after inspection")
    _verify_native_selection(w, args, state)
    if native:
        _need(w, recheck() == identity["maintenance_hold"], "stopped-owner proof changed before removal")
    return _remove_verified(w, state, job, repo, wt, stats, identity, args.allow_legacy)


def _remove_verified(w, state, job, repo, wt, stats, identity, allow_legacy, *, historical=None):
    """Shared commit point after exact interactive or standing local authorization."""
    jid = job["job_id"]
    if historical is not None:
        legacy = (job["state"] == "integrated" and historical["reason"] == "legacy_integration"
                  and historical["integration"] == job["integration_commit"])
        _need(w, not allow_legacy and (legacy or job["integration_commit"] is None) and
              historical["checkpoint"] == job["last_checkpoint"] and
              historical["main"] == identity["canonical_tip"] and
              historical["previous_state"] == job["state"],
              "invalid historical release proof")
        identity["historical_release"] = historical
    before = _volume_available(wt.parent)
    # A durable exact-job intent is written only *after* all validation.
    # If interrupted between Git removal and final metadata commit, the
    # operator can reconcile absence without resubmitting the deletion.
    job["retirement_intent"] = {"job_id": jid,
        "checkpoint": job["last_remote_checkpoint"],
        "integration_commit": job["integration_commit"],
        "inspection": stats, "review_identity": identity,
        "volume_available_before_bytes": before,
        "created_at": w.now_iso()}
    w.save_job(state, job)
    w.git(repo, "worktree", "unlock", str(wt))
    try:
        cp = w.git(repo, "worktree", "remove", str(wt), check=False)
        _need(w, cp.returncode == 0 and not wt.exists(),
              "worktree removal failed or has ambiguous postcondition")
    except BaseException:
        if wt.exists():
            w.git(repo, "worktree", "lock", "--reason",
                  f"ChatGPT workspace {jid}", str(wt), check=False)
        raise
    # A historical pre-receipt job can be valid only after _check_remote has
    # independently established its exact legacy integration evidence. Do not
    # report failure *after* removing such a verified checkout merely because
    # its immutable receipt did not exist in the older coordinator protocol.
    receipt = w._receipt_file(state, job["job_id"])
    _need(w, w.git(repo, "rev-parse", f"refs/heads/{job['branch']}").stdout.strip() ==
          job["last_checkpoint"] and (receipt.is_file() or allow_legacy or historical is not None),
          "worktree removed but recovery references changed: investigate before retrying")
    job["worktree_released_at"] = w.now_iso()
    job.pop("retirement_intent", None)
    job["gc_remote_deleted"] = False
    job["retirement_audit"] = {"tracked": stats["tracked"], "lfs_objects": stats["lfs_objects"],
                               "verified_lfs_bytes": stats["verified_lfs_bytes"],
                               "lfs_pointer_only": stats["lfs_pointer_only"],
                               "volume_measurement": _volume_measurement(
                                   before, _volume_available(wt.parent))}
    if historical is not None:
        job["retirement_audit"]["historical_release"] = historical
        if not legacy:
            job["state"] = "retired"
    w.save_job(state, job)
    return {"job": jid, "retired": True, "metadata": job["retirement_audit"],
            "local_branch_kept": True, "remote_branch_kept": True,
            "receipt_kept": receipt.is_file(), "lfs_store_kept": True}


def gc_jobs(args, w):
    """Maintenance entry point. No broad delete; one exact audited job only."""
    if not getattr(args, "enable_maintenance_gc", False):
        raise w.WorkspaceError("destructive workspace GC is frozen; local operator must opt in")
    _need(w, isinstance(getattr(args, "job", None), str) and
          JOB_ID.fullmatch(args.job) is not None and bool(getattr(args, "repo", None)),
          "exact --repo and --job required; exact safe job ID required; repository-wide GC is prohibited")
    _need(w, not getattr(args, "delete_remote_branch", False),
          "remote branch deletion prohibited during retirement")
    interactive = getattr(args, "interactive_confirm", False)
    if interactive:
        _need(w, getattr(args, "confirm_job", None) is None,
              "interactive review cannot be combined with prefilled --confirm-job")
    else:
        _need(w, getattr(args, "confirm_job", None) == args.job,
              "explicit --confirm-job matching exact job ID is required")
    native_digest = getattr(args, "native_review_sha256", None)
    native = native_digest is not None
    if native:
        _need(w, interactive and isinstance(native_digest, str)
              and re.fullmatch(r"[0-9a-f]{64}", native_digest) is not None
              and isinstance(getattr(args, "expected_job_sha256", None), str)
              and isinstance(getattr(args, "expected_release_commit", None), str)
              and not args.allow_legacy, "invalid native review binding")
    _require_operator(w, native)
    state = w.state_root(args.state_dir)
    with _operator_mutation(w, state, native) as recheck:
        args._native_quiescence_check = recheck if native else None
        try:
            lock = _retirement_job_lock(w, state, args.job)
        except (OSError, ValueError) as exc:
            raise w.WorkspaceError("cannot acquire exact retirement job lock safely") from exc
        try:
            _verify_native_selection(w, args, state)
            if interactive:
                # Interrupted deletion has a different recovery workflow.
                # Do not reinterpret a new UI confirmation as recovery approval.
                _need(w, not _load_exact_job(w, state, args.job).get("retirement_intent"),
                      "interrupted retirement requires independent operator reconciliation")
            recovered = _reconcile_removal_intent(w, args, state)
            if recovered is not None:
                return [recovered]
            _restore_interrupted_lock(w, args, state)
            return [_retire_locked(w, args, state)]
        except w.WorkspaceError:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            raise w.WorkspaceError("retirement inspection failed; no success claimed: " + str(exc)) from exc
        finally:
            lock.close()


def lifecycle_status(args, w) -> dict:
    """Read-only inventory: no network, no unbounded traversal or state writes."""
    state = w.state_root(args.state_dir)
    records = w.list_jobs(args)
    out = {"total": 0, "by_state": {}, "integrated_retained": 0,
           "released": 0, "needs_attention": 0, "retirement_intents": 0,
           "retirement_eligible_by_age": 0, "missing_worktree": 0,
           "registered_workspace_worktrees": None, "registered_orphans": None,
           "registered_locked": None, "lfs_deferred_jobs": 0,
           "note": "Age-eligible is not preservation-verified; inspect exact job before local retirement."}
    cutoff = time.time() - DEFAULT_RETENTION_DAYS * 86400
    for job in records:
        out["total"] += 1
        if job.get("retirement_intent"):
            out["retirement_intents"] += 1
        if job.get("lfs_deferred"):
            out["lfs_deferred_jobs"] += 1
        if job.get("worktree") and not Path(job["worktree"]).is_dir() and not job.get("worktree_released_at"):
            out["missing_worktree"] += 1
        kind = job.get("state", "unknown")
        out["by_state"][kind] = out["by_state"].get(kind, 0) + 1
        if kind in ("integrated", "retired") and job.get("worktree_released_at"):
            out["released"] += 1
        elif kind == "integrated":
            out["integrated_retained"] += 1
            try:
                epoch = calendar.timegm(time.strptime(job["integrated_at"], "%Y-%m-%dT%H:%M:%SZ"))
                if epoch <= cutoff:
                    out["retirement_eligible_by_age"] += 1
            except (KeyError, ValueError, TypeError):
                out["needs_attention"] += 1
        elif kind in ("interrupted", "conflicted", "unknown"):
            out["needs_attention"] += 1
    if getattr(args, "candidates", False):
        _need(w, bool(getattr(args, "repo", None)),
              "--repo is required for bounded candidate reporting")
        limit = getattr(args, "candidate_limit", 50)
        _need(w, isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 100,
              "candidate limit must be 1..100")
        # This is a *triage index*, not deletion preflight. It deliberately
        # performs no remote fetch, LFS hydration, worktree mutation or
        # recursive file inspection. Every candidate needs the full operator
        # gc checks again, under the exact-job lock with the daemon unloaded.
        candidates = []
        for job in records:
            if job.get("state") != "integrated" or job.get("worktree_released_at"):
                continue
            if Path(job.get("repo", "")).resolve() != Path(args.repo).resolve():
                continue
            raw_date = job.get("integrated_at")
            try:
                epoch = calendar.timegm(time.strptime(raw_date, "%Y-%m-%dT%H:%M:%SZ"))
            except (ValueError, TypeError):
                continue
            if epoch > cutoff:
                continue
            jid = job.get("job_id")
            if not isinstance(jid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", jid):
                continue
            receipt = w._receipt_file(state, jid)
            # Presence is not evidence that a receipt or a checkpoint is valid.
            candidates.append({
                "job_id": jid,
                "integrated_at": raw_date,
                "worktree_present": Path(job.get("worktree", "")).is_dir(),
                "receipt_present": receipt.is_file() and not receipt.is_symlink(),
                "retirement_intent_present": bool(job.get("retirement_intent")),
                "preservation_verified": False,
                "retirement_authorized": False,
            })
        candidates.sort(key=lambda item: (item["integrated_at"], item["job_id"]))
        out["candidate_total"] = len(candidates)
        out["candidates_truncated"] = len(candidates) > limit
        out["candidates"] = candidates[:limit]
        out["candidate_note"] = (
            "Read-only age candidates only: all remote, Git, ignored-file, "
            "LFS, lock, handle and receipt checks remain operator-local."
        )
    if args.repo:
        repo = w.repo_root(Path(args.repo))
        blocks = w.git(repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")
        registered = []
        for block in blocks:
            lines = block.splitlines()
            branch = next((line.split(" ", 1)[1] for line in lines
                           if line.startswith("branch ")), "")
            if branch.startswith("refs/heads/" + w.JOB_BRANCH_PREFIX):
                registered.append((branch[len("refs/heads/" + w.JOB_BRANCH_PREFIX):],
                                   any(line.startswith("locked") for line in lines)))
        observed_ids = {job["job_id"] for job in records if job.get("job_id")}
        out["registered_workspace_worktrees"] = len(registered)
        out["registered_orphans"] = sum(jid not in observed_ids for jid, _ in registered)
        out["registered_locked"] = sum(locked for _, locked in registered)
    return out

# Explicit, operator-reviewed preservation of idle linked checkouts. No filters,
# checkout hooks, project interpreters or repository-provided commands are run.
def _object_bytes(w, repo, objects, limit):
    """Read bounded Git blobs, verifying batch framing and object identity."""
    from itertools import islice
    pending = iter(sorted(objects))
    while group := list(islice(pending, 512)):
        ids = b"".join(oid.encode("ascii") + b"\n" for oid in group)
        lines = _git_bytes(repo, "cat-file", "--batch-check", input_data=ids).splitlines()
        _need(w, len(lines) == len(group), "incomplete Git object inventory")
        batch = []
        total = 0
        for oid, line in zip(group, lines):
            parts = line.split()
            _need(w, len(parts) == 3 and parts[:2] == [oid.encode(), b"blob"],
                  "missing Git blob")
            size = int(parts[2])
            if size > limit:
                continue  # Source is retained. Oversized staged blobs block release.
            batch.append((oid, line, size))
            total += size
            if total >= 8 << 20:
                yield from _read_blobs(w, repo, batch)
                batch, total = [], 0
        if batch:
            yield from _read_blobs(w, repo, batch)


def _read_blobs(w, repo, batch):
    data = _git_bytes(repo, "cat-file", "--batch", input_data=b"".join(
        oid.encode() + b"\n" for oid, _, _ in batch))
    offset = 0
    for oid, line, size in batch:
        _need(w, data.startswith(line + b"\n", offset), "Git blob header mismatch")
        offset += len(line) + 1
        raw = data[offset:offset + size]
        offset += size
        _need(w, data[offset:offset + 1] == b"\n" and
              hashlib.sha1(b"blob %d\0" % size + raw).hexdigest() == oid,
              "Git blob identity mismatch")
        offset += 1
        yield oid, raw
    _need(w, offset == len(data), "unexpected Git object data")


def _file_stamp(st):
    return [st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid, st.st_nlink,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns, getattr(st, "st_flags", 0)]


@functools.lru_cache(maxsize=1)
def _metadata_library():
    return ctypes.CDLL(None, use_errno=True)


def _plain_metadata(fd):
    """Keep tagged files, resource forks and unexpected filesystem metadata."""
    if sys.platform != "darwin":
        return hasattr(os, "listxattr") and not os.listxattr(fd)
    libc = _metadata_library()
    buf = ctypes.create_string_buffer(1024)
    count = libc.flistxattr(fd, buf, len(buf), 0)
    if count < 0 or buf.raw[:count] not in (b"", b"com.apple.provenance\0"):
        return False
    # An extended ACL can matter even when all data bytes are duplicated.
    get_acl = libc.acl_get_fd_np
    get_acl.restype = ctypes.c_void_p
    acl = get_acl(fd, 0x100)  # ACL_TYPE_EXTENDED
    if acl:
        libc.acl_free(ctypes.c_void_p(acl))
        return False
    import errno
    return ctypes.get_errno() == errno.ENOENT


def _file_digest(w, parent, name, stamp):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as f:
        _need(w, _file_stamp(os.fstat(fd)) == stamp and stat.S_ISREG(stamp[2]),
              "file replaced during preservation")
        digest = hashlib.sha256()
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
        plain = stamp[5] == 1 and stamp[3] == os.getuid() and not stamp[-1] and _plain_metadata(fd)
        _need(w, _file_stamp(os.fstat(fd)) == stamp, "file changed during preservation")
        return digest.hexdigest(), plain


def _preservation_tree(w, repo, head):
    tree = {}
    for entry in _git_bytes(repo, "ls-tree", "-rz", head).split(b"\0"):
        if not entry:
            continue
        header, path = entry.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        _need(w, kind in ("blob", "commit") and HASH.fullmatch(oid), "unexpected tree object")
        name = unicodedata.normalize("NFC", os.fsdecode(path))
        _need(w, name not in tree, "ambiguous normalized tree path")
        tree[name] = (mode, oid)
    blobs = {}
    for oid, raw in _object_bytes(w, repo, {oid for mode, oid in tree.values()
                                          if mode in ("100644", "100755")}, 104 << 20):
        match = LFS_POINTER.fullmatch(raw)
        blobs[oid] = (hashlib.sha256(raw).hexdigest(),
                      (match[1].decode(), int(match[2])) if match else None)
    return tree, blobs


def preservation_inventory(w, repo, wt, head):
    """Compare actual bytes to the commit, never to a possibly dirty index."""
    tree, blobs = _preservation_tree(w, repo, head)
    records, seen, verified = {}, set(), set()
    device = wt.stat().st_dev
    newest = wt.stat().st_mtime_ns
    def failed(exc):
        raise w.WorkspaceError("incomplete checkout inventory") from exc
    for directory, dirs, files, parent in os.fwalk(wt, onerror=failed, follow_symlinks=False):
        for name in dirs + files:
            rel = str(Path(directory, name).relative_to(wt))
            key = unicodedata.normalize("NFC", rel)
            st = os.stat(name, dir_fd=parent, follow_symlinks=False)
            stamp = _file_stamp(st)
            newest = max(newest, st.st_mtime_ns)
            _need(w, st.st_dev == device and key not in seen and len(records) < 250000
                  and not stamp[-1] & 0x40000000, "mount, placeholder or ambiguous paths")
            seen.add(key)
            _need(w, name.lower() != ".git" or rel == ".git", "nested Git repository")
            digest, action = "", "keep"
            if stat.S_ISDIR(st.st_mode):
                action = "directory"
            elif stat.S_ISLNK(st.st_mode):
                digest = hashlib.sha256(os.fsencode(os.readlink(name, dir_fd=parent))).hexdigest()
                action = "link"
            else:
                _need(w, stat.S_ISREG(st.st_mode), "special file in checkout")
                digest, plain = _file_digest(w, parent, name, stamp)
                mode, oid = tree.get(key, ("", ""))
                if rel == ".git":
                    action = "pointer"
                elif plain and oid in blobs and stat.S_IMODE(st.st_mode) in {
                        "100644": (0o600, 0o644), "100755": (0o700, 0o755)}.get(mode, ()):
                    expected, lfs = blobs[oid]
                    if digest == expected:
                        action = "git"
                    elif lfs == (digest, st.st_size):
                        obj = repo / ".git/lfs/objects" / digest[:2] / digest[2:4] / digest
                        if digest not in verified and obj.resolve() == obj and obj.is_file():
                            _hash_file(w, obj, digest, st.st_size)
                            verified.add(digest)
                        if digest in verified:
                            action = "lfs"
            records[rel] = [action, digest, stamp]
    return {"paths": records, "missing": sorted(set(tree) - seen), "newest_ns": newest}


def _discard_verified_copies(w, archived, inventory):
    """Only inside private custody, after unregistering. Keep every discrepancy."""
    count = size = 0
    for directory, dirs, files, parent in os.fwalk(archived, topdown=False, follow_symlinks=False):
        for name in files:
            rel = str(Path(directory, name).relative_to(archived))
            action, digest, stamp = inventory["paths"].get(rel, ("keep", None, None))
            if action not in ("git", "lfs"):
                continue
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if _file_stamp(current) != stamp or not stat.S_ISREG(current.st_mode):
                continue
            if _file_digest(w, parent, name, stamp) != (digest, True):
                continue
            if _file_stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != stamp:
                continue
            os.unlink(name, dir_fd=parent)
            count += 1
            size += current.st_size
    return count, size
