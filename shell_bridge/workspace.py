#!/usr/bin/env python3
from __future__ import annotations

import argparse
import calendar
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")

JOB_BRANCH_PREFIX = "ai/workspace/"
RESOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")


class WorkspaceError(RuntimeError):
    pass


def run(argv, *, cwd=None, check=True, capture=True, env=None, timeout=120):
    cp = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        env=env,
        timeout=timeout,
    )
    if check and cp.returncode != 0:
        err = (cp.stderr or cp.stdout or "").strip()
        raise WorkspaceError(f"command failed rc={cp.returncode}: {' '.join(map(shlex.quote, argv))}: {err}")
    return cp


def git(repo: Path, *args, check=True, timeout=120):
    return run(["git", "-C", str(repo), *args], check=check, timeout=timeout)


def _sync_directory(path: Path) -> None:
    """Persist a directory entry; fsync of a JSON file alone is insufficient."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_parent_directory(path: Path) -> None:
    """Persist the parent directories newly created for a durable state file."""
    missing = []
    cursor = path.parent
    while not cursor.exists():
        if cursor == cursor.parent:
            raise WorkspaceError("cannot establish workspace state ancestry")
        missing.append(cursor)
        cursor = cursor.parent
    path.parent.mkdir(parents=True, exist_ok=True)
    for created in reversed(missing):
        _sync_directory(created.parent)


def atomic_json(path: Path, obj: dict) -> None:
    """Durably record a workspace state transition, including its rename.

    A retirement intent MUST survive a crash after worktree removal. Without
    syncing the containing directory, a completed os.replace may roll back
    following power loss, losing the only record needed for safe reconciliation.
    """
    _ensure_parent_directory(path)
    try:
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            _sync_directory(path.parent)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as exc:
        raise WorkspaceError(
            "workspace state durability is unverified; reconcile before retrying"
        ) from exc


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def repo_root(path: Path) -> Path:
    cp = git(path, "rev-parse", "--show-toplevel")
    return Path(cp.stdout.strip()).resolve()


def remote_url(repo: Path, remote: str) -> str:
    return git(repo, "remote", "get-url", remote).stdout.strip()


def remote_push_url(repo: Path, remote: str) -> str:
    return git(repo, "remote", "get-url", "--push", remote).stdout.strip()


def _assert_remote_identity(job: dict) -> None:
    """Never let a sandboxed job redirect trusted, credentialed Git transport.

    In particular, git-remote changes are shared across worktrees; using a
    mutable remote alias at the moment of a trusted push is unsafe. All
    network actions below use the recorded effective URL instead.
    """
    repo = Path(job["repo"])
    expected_fetch = job.get("remote_url")
    expected_push = job.get("remote_push_url", expected_fetch)
    if not expected_fetch or not expected_push:
        raise WorkspaceError("job has no pinned Git remote URL")
    if remote_url(repo, job["remote"]) != expected_fetch or remote_push_url(repo, job["remote"]) != expected_push:
        raise WorkspaceError("configured Git remote changed since workspace admission; preserve job and reconcile")


def _fetch_target(job: dict) -> str:
    _assert_remote_identity(job)
    return job["remote_url"]


def _push_target(job: dict) -> str:
    _assert_remote_identity(job)
    return job.get("remote_push_url", job["remote_url"])


def repo_id(repo: Path, remote: str = "origin") -> str:
    raw = f"{repo.resolve()}\0{remote_url(repo, remote)}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def state_root(cli: str | None = None) -> Path:
    if cli:
        return Path(cli).expanduser().resolve()
    configured = (
        os.environ.get("LOCAL_EXECUTOR_BRIDGE_STATE_DIR")
        or os.environ.get("CHATGPT_SHELL_BRIDGE_STATE_DIR")
    )
    return Path(
        configured or str(Path.home() / ".local/state/local-executor-bridge")
    ).expanduser().resolve()


def job_path(state: Path, job_id: str) -> Path:
    return state / "workspaces" / "jobs" / f"{job_id}.json"


def load_job(state: Path, job_id: str) -> dict:
    p = job_path(state, job_id)
    if not p.is_file():
        raise WorkspaceError(f"unknown workspace job: {job_id}")
    v = json.loads(p.read_text("utf-8"))
    if not isinstance(v, dict):
        raise WorkspaceError("invalid job metadata")
    return v


def save_job(state: Path, job: dict) -> None:
    job["updated_at"] = now_iso()
    atomic_json(job_path(state, job["job_id"]), job)


def _safe_resource(value: str) -> str:
    if not RESOURCE_RE.fullmatch(value):
        raise WorkspaceError("resource must be 1..200 characters using letters/digits/._:/-")
    return value


def _new_job_id(resource: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", resource.lower()).strip("-")[-36:] or "job"
    return f"ws-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{slug}-{secrets.token_hex(3)}"


def _lock(path: Path, nonblocking=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = path.open("a+")
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
    try:
        fcntl.flock(f.fileno(), flags)
    except BlockingIOError:
        f.close(); raise WorkspaceError(f"resource is busy: {path.name}")
    return f


def _remote_ref(repo: Path, remote: str, branch: str) -> str:
    cp = git(repo, "ls-remote", remote, f"refs/heads/{branch}")
    lines = [x for x in cp.stdout.splitlines() if x.strip()]
    if len(lines) != 1:
        raise WorkspaceError(f"remote branch not found or ambiguous: {remote}/{branch}")
    return lines[0].split()[0]


def _verify_remote_branch(repo: Path, remote: str, branch: str, expected: str) -> None:
    actual = _remote_ref(repo, remote, branch)
    if actual != expected:
        raise WorkspaceError(f"remote verification failed for {remote}/{branch}: expected {expected}, got {actual}")


def create_job(args) -> dict:
    state = state_root(args.state_dir)
    repo = repo_root(Path(args.repo))
    resource = _safe_resource(args.resource)
    remote = args.remote
    target = args.target
    initial_fetch_url = remote_url(repo, remote)
    initial_push_url = remote_push_url(repo, remote)
    git(repo, "fetch", "--prune", initial_fetch_url, f"refs/heads/{target}:refs/remotes/{remote}/{target}")
    base = git(repo, "rev-parse", f"refs/remotes/{remote}/{target}^{{commit}}").stdout.strip()
    jid = args.job_id or _new_job_id(resource)
    if job_path(state, jid).exists():
        raise WorkspaceError(f"job already exists: {jid}")
    branch = f"{JOB_BRANCH_PREFIX}{jid}"
    exists = git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if exists.returncode == 0:
        raise WorkspaceError(f"job branch already exists: {branch}")
    rid = repo_id(repo, remote)
    worktree_root = Path(args.worktree_root).expanduser().resolve() if args.worktree_root else repo.parent / ".worktrees" / rid
    worktree = worktree_root / jid
    if worktree.exists():
        raise WorkspaceError(f"worktree path already exists: {worktree}")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    # Avoid hydrating every historical LFS media payload in each new task
    # checkout. Individual tasks can explicitly opt into full hydration.
    hydrate_lfs = bool(getattr(args, "hydrate_lfs", False))
    checkout_env = dict(os.environ)
    if hydrate_lfs:
        checkout_env.pop("GIT_LFS_SKIP_SMUDGE", None)
    else:
        checkout_env["GIT_LFS_SKIP_SMUDGE"] = "1"
    run(["git", "-C", str(repo), "worktree", "add", "--lock", "--reason",
         f"ChatGPT workspace {jid}", "-b", branch, str(worktree), base],
        env=checkout_env)
    created = now_iso()
    job = {
        "schema": 1,
        "job_id": jid,
        "repo": str(repo),
        "repo_id": rid,
        "remote": remote,
        "remote_url": initial_fetch_url,
        "remote_push_url": initial_push_url,
        "target_branch": target,
        "base_commit": base,
        "branch": branch,
        "worktree": str(worktree),
        "resource": resource,
        "state": "active",
        "created_at": created,
        "updated_at": created,
        "last_checkpoint": base,
        "last_remote_checkpoint": None,
        "lfs_deferred": not hydrate_lfs,
        "reconciled_target": base,
        "integration_commit": None,
    }
    save_job(state, job)
    if args.push_initial:
        git(worktree, "push", initial_push_url, f"HEAD:refs/heads/{branch}")
        head = git(worktree, "rev-parse", "HEAD").stdout.strip()
        _verify_remote_branch(repo, initial_fetch_url, branch, head)
        job["last_remote_checkpoint"] = head
        save_job(state, job)
    return job


def _require_live_checkout(job):
    if job.get("retirement_intent") or job.get("worktree_released_at") or job.get("state") == "retired":
        raise WorkspaceError("workspace retired or retirement interrupted; preserve recovery references")


def ensure_job(args) -> dict:
    state = state_root(args.state_dir)
    if not args.job_id:
        return create_job(args)
    path = job_path(state, args.job_id)
    if not path.exists():
        return create_job(args)
    job = load_job(state, args.job_id)
    _require_live_checkout(job)
    repo = repo_root(Path(args.repo))
    resource = _safe_resource(args.resource)
    expected = {
        "repo": str(repo),
        "resource": resource,
        "remote": args.remote,
        "target_branch": args.target,
    }
    mismatches = [
        f"{key}: existing={job.get(key)!r} requested={value!r}"
        for key, value in expected.items() if job.get(key) != value
    ]
    if mismatches:
        raise WorkspaceError(
            f"existing job {args.job_id} does not match requested identity: " + "; ".join(mismatches)
        )
    if getattr(args, "hydrate_lfs", False) and job.get("lfs_deferred", False):
        raise WorkspaceError("existing job has deferred LFS payloads; explicitly hydrate only necessary assets")
    worktree = Path(job["worktree"])
    if not worktree.is_dir():
        raise WorkspaceError(f"existing job {args.job_id} worktree is missing: {worktree}")
    actual_branch = git(worktree, "branch", "--show-current").stdout.strip()
    if actual_branch != job["branch"]:
        raise WorkspaceError(
            f"existing job {args.job_id} worktree branch does not match metadata: "
            f"{actual_branch!r} != {job['branch']!r}"
        )
    if args.push_initial and not job.get("last_remote_checkpoint"):
        head = git(worktree, "rev-parse", "HEAD").stdout.strip()
        git(worktree, "push", _push_target(job), f"HEAD:refs/heads/{job['branch']}")
        _verify_remote_branch(repo, _fetch_target(job), job["branch"], head)
        job["last_remote_checkpoint"] = head
        save_job(state, job)
    return job


def _dirty(worktree: Path) -> bool:
    return bool(git(worktree, "status", "--porcelain").stdout)


def _checkpoint(state: Path, job: dict, message: str | None = None) -> str:
    wt = Path(job["worktree"])
    _assert_remote_identity(job)
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        head = git(wt, "rev-parse", "HEAD").stdout.strip()
    else:
        msg = message or f"checkpoint: {job['job_id']}"
        git(wt, "commit", "--no-verify", "-m", msg)
        head = git(wt, "rev-parse", "HEAD").stdout.strip()
    git(wt, "push", _push_target(job), f"HEAD:refs/heads/{job['branch']}")
    _verify_remote_branch(Path(job["repo"]), _fetch_target(job), job["branch"], head)
    job["last_checkpoint"] = head
    job["last_remote_checkpoint"] = head
    job["state"] = "active"
    save_job(state, job)
    return head


def _descendant_pids(root_pid: int) -> list[int]:
    cp = subprocess.run(["ps", "-axo", "pid=,ppid="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
    children: dict[int, list[int]] = {}
    for line in cp.stdout.splitlines():
        try:
            pid_s, ppid_s = line.split()[:2]; pid=int(pid_s); ppid=int(ppid_s)
        except Exception:
            continue
        children.setdefault(ppid, []).append(pid)
    out=[]; stack=list(children.get(root_pid, []))
    while stack:
        pid=stack.pop(); out.append(pid); stack.extend(children.get(pid, []))
    return out


def _terminate_tree(proc: subprocess.Popen) -> None:
    pids=list(reversed(_descendant_pids(proc.pid))) + [proc.pid]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try: os.kill(pid, sig)
            except ProcessLookupError: pass
            except PermissionError: pass
        try:
            proc.wait(timeout=0.5)
            return
        except subprocess.TimeoutExpired:
            continue


def _workspace_git_roots(cwd: Path) -> list[Path]:
    cp = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    roots = [cwd.resolve()]
    if cp.returncode == 0:
        for raw in cp.stdout.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            p = Path(raw)
            if not p.is_absolute():
                p = (cwd / p).resolve()
            else:
                p = p.resolve()
            if p not in roots:
                roots.append(p)
    return roots


def _sbpl_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _workspace_sandbox_profile(cwd: Path, temp_dir: Path) -> str:
    roots = _workspace_git_roots(cwd)
    write_roots = [*roots, temp_dir.resolve()]
    clauses = " ".join(f'(subpath "{_sbpl_string(str(p))}")' for p in write_roots)
    read_clauses = " ".join(f'(subpath "{_sbpl_string(str(p))}")' for p in roots)
    home = Path.home().resolve()
    # Node and other runtimes resolve their entrypoint one ancestor at a time.
    # Allow stat/lstat only on the literal ancestors inside the denied home;
    # their contents and directory listings remain unreadable. Roots already
    # outside home need no exception to the surrounding allow-default policy.
    ancestors = {parent for root in roots for parent in root.parents
                 if parent.is_relative_to(home)
                 and not any(parent.is_relative_to(allowed) for allowed in roots)}
    metadata_clauses = " ".join(
        f'(literal "{_sbpl_string(str(parent))}")'
        for parent in sorted(ancestors, key=str))
    metadata_grant = (f'(allow file-read-metadata {metadata_clauses})'
                      if metadata_clauses else "")
    return (
        '(version 1)(allow default)(deny file-write*)(deny network*)'
        f'(deny file-read* (subpath "{_sbpl_string(str(home))}"))'
        f'{metadata_grant}'
        f'(allow file-read* {read_clauses})'
        f'(allow file-write* (literal "/dev/null") {clauses})'
    )


def _run_job_shell(shell: str, command: str, cwd: Path, timeout: int):
    # Remote workspace commands are untrusted payloads. The coordinator remains
    # privileged for its own Git fetch/checkpoint/push operations, but the payload
    # is confined to its worktree/Git metadata with no network or other home reads.
    env = os.environ.copy()
    temp_dir = Path(tempfile.mkdtemp(prefix="local-executor-workspace-"))
    # A login shell can read ~/.bash_profile before executing trusted validation,
    # even when the sandbox forbids home reads. Run non-login in every mode.
    argv = [shell, "-c", command]
    if sys.platform == "darwin" and os.environ.get("_LOCAL_EXECUTOR_NESTED_VALIDATION") != "1":
        if not SANDBOX_EXEC.is_file() or not os.access(SANDBOX_EXEC, os.X_OK):
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise WorkspaceError("macOS sandbox-exec is unavailable; refusing workspace command")
        argv = [str(SANDBOX_EXEC), "-p", _workspace_sandbox_profile(cwd, temp_dir), *argv]
        # Git otherwise attempts to open ~/.gitconfig and ~/.config/git/config,
        # which this isolated policy intentionally prohibits. The job is already
        # confined to its checkout and must not depend on operator home settings.
        # Keep a private, writable HOME under the one authorized scratch root.
        env.update({
            "TMPDIR": str(temp_dir), "TMP": str(temp_dir), "TEMP": str(temp_dir),
            "HOME": str(temp_dir), "XDG_CONFIG_HOME": str(temp_dir),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
        })
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_tree(proc)
        stdout, stderr = proc.communicate()
        raise WorkspaceError(f"command timed out after {timeout}s")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return proc.returncode, stdout, stderr


def exec_job(args) -> dict:
    state = state_root(args.state_dir)
    # Acquire before loading metadata: a concurrent finish/retire may change
    # the job between an unlocked preflight and the first shell command.
    lock = _lock(state / "workspaces" / "locks" / f"job-{args.job}.lock")
    try:
        job = load_job(state, args.job)
        _require_live_checkout(job)
        if job.get("state") == "integrated":
            raise WorkspaceError("job is already integrated or retired")
        wt = Path(job["worktree"])
        if not wt.is_dir():
            raise WorkspaceError("job worktree is missing; run recover")
        try:
            started = time.time()
            rc, stdout, stderr = _run_job_shell(args.shell, args.command, wt, args.timeout)
            out = {
                "job_id": job["job_id"], "exit_code": rc,
                "stdout": stdout, "stderr": stderr,
                "duration_seconds": round(time.time()-started, 6),
                "checkpoint": None,
            }
            if rc == 0 and not args.no_checkpoint and _dirty(wt):
                out["checkpoint"] = _checkpoint(state, job, args.checkpoint_message)
            elif rc != 0:
                job["state"] = "interrupted"
                job["last_error"] = f"command exited {rc}"
                save_job(state, job)
            return out
        except WorkspaceError as exc:
            job["state"] = "interrupted"
            job["last_error"] = str(exc)
            save_job(state, job)
            raise
    finally:
        lock.close()

def list_jobs(args) -> list[dict]:
    state = state_root(args.state_dir)
    d = state / "workspaces" / "jobs"
    out=[]
    if d.is_dir():
        for p in sorted(d.glob("*.json")):
            try:
                j=json.loads(p.read_text("utf-8"))
            except Exception:
                continue
            if args.repo and Path(j.get("repo", "")).resolve() != repo_root(Path(args.repo)):
                continue
            out.append(j)
    return out


def show_job(args) -> dict:
    return load_job(state_root(args.state_dir), args.job)


def _ready_job_locked(args, state: Path, job: dict) -> dict:
    _require_live_checkout(job)
    if job.get("state") == "integrated":
        raise WorkspaceError("already integrated; do not reset historical completion")
    wt=Path(job["worktree"])
    if _dirty(wt):
        if args.checkpoint:
            _checkpoint(state, job, args.message)
        else:
            raise WorkspaceError("job worktree is dirty; checkpoint before marking ready")
    head=git(wt,"rev-parse","HEAD").stdout.strip()
    _verify_remote_branch(Path(job["repo"]),_fetch_target(job),job["branch"],head)
    job["last_checkpoint"]=head; job["last_remote_checkpoint"]=head; job["state"]="ready"
    save_job(state,job); return job


def ready_job(args) -> dict:
    state=state_root(args.state_dir)
    lock=_lock(state/"workspaces"/"locks"/f"job-{args.job}.lock")
    try:
        return _ready_job_locked(args,state,load_job(state,args.job))
    finally:
        lock.close()


def mark_reconciled(args) -> dict:
    state = state_root(args.state_dir)
    lock = _lock(state / "workspaces" / "locks" / f"job-{args.job}.lock")
    try:
        job = load_job(state, args.job)
        _require_live_checkout(job)
        if job.get("state") == "integrated":
            raise WorkspaceError("integrated or retired workspace cannot be reconciled")
        repo = Path(job["repo"])
        git(repo, "fetch", "--prune", _fetch_target(job),
            f"refs/heads/{job['target_branch']}:refs/remotes/{job['remote']}/{job['target_branch']}")
        target = git(repo, "rev-parse",
            f"refs/remotes/{job['remote']}/{job['target_branch']}^{{commit}}").stdout.strip()
        if args.target and args.target != target:
            raise WorkspaceError(f"target moved: expected {args.target}, actual {target}")
        wt = Path(job["worktree"])
        if _dirty(wt):
            raise WorkspaceError("job worktree is dirty; checkpoint before reconciliation")
        checkpoint = git(wt, "rev-parse", "HEAD").stdout.strip()
        if git(repo, "merge-base", "--is-ancestor", target, checkpoint, check=False).returncode != 0:
            raise WorkspaceError("reconciliation not proven: canonical target is not an ancestor of the job checkpoint")
        job["reconciled_target"] = target
        save_job(state, job)
        return job
    finally:
        lock.close()

def _changed_paths(repo: Path, a: str, b: str) -> set[str]:
    cp=git(repo,"diff","--name-only",f"{a}..{b}")
    return {x for x in cp.stdout.splitlines() if x}


def _resource_seen_since(repo: Path, base: str, current: str, resource: str) -> bool:
    if base == current: return False
    cp=git(repo,"log","--format=%B%x00",f"{base}..{current}")
    needle=f"Bridge-Resource: {resource}"
    return any(needle in msg for msg in cp.stdout.split("\x00"))


VALIDATION_POLICY_PATH = ".bridge/validation.json"


def _trusted_validation(repo: Path, current: str, job: dict) -> tuple[str, str]:
    """Load a policy from verified canonical history, never the candidate."""
    policy = git(repo, "show", f"{current}:{VALIDATION_POLICY_PATH}", check=False)
    if policy.returncode != 0:
        raise WorkspaceError("missing trusted canonical validation policy; publication blocked")
    try:
        raw = policy.stdout.encode("utf-8")
        value = json.loads(policy.stdout)
        command = value["command"]
        if value.get("schema") != 1 or not isinstance(command,str) or not command.strip() or len(command)>4096:
            raise ValueError("invalid validation policy")
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise WorkspaceError("invalid trusted canonical validation policy; publication blocked") from exc
    return command, hashlib.sha256(raw).hexdigest()


def _receipt_file(state: Path, job_id: str) -> Path:
    return state / "workspaces" / "receipts" / f"{job_id}.json"


def _write_terminal_receipt(state: Path, job: dict, *, policy_rev: str | None,
                            policy_sha: str | None, candidate_tree: str | None,
                            legacy_recovered: bool = False) -> dict:
    receipt = {
        "schema": 1, "kind": "workspace_integration_receipt", "job_id": job["job_id"],
        "repo": job["repo"], "remote": job["remote"], "target": job["target_branch"],
        "checkpoint": job["last_checkpoint"], "integration_commit": job["integration_commit"],
        "policy_revision": policy_rev, "policy_sha256": policy_sha,
        "candidate_tree": candidate_tree, "legacy_unverified": bool(legacy_recovered),
        "verified_at": now_iso(),
    }
    path = _receipt_file(state, job["job_id"])
    _ensure_parent_directory(path)
    if path.exists():
        existing=json.loads(path.read_text("utf-8"))
        if any(existing.get(k)!=receipt[k] for k in ("checkpoint","integration_commit","job_id")):
            raise WorkspaceError("terminal receipt conflicts with integrated effect; preserve evidence")
        return existing
    # Never replace a historical receipt after later main changes/reversions.
    try:
        fd=os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd,"w",encoding="utf-8") as out:
            json.dump(receipt,out,sort_keys=True,indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        _sync_directory(path.parent)
    except OSError as exc:
        raise WorkspaceError(
            "integration receipt durability is unverified; reconcile remote effect before retrying"
        ) from exc
    return receipt


def _find_existing_integration(state: Path, job: dict) -> dict | None:
    """Reconcile a successful remote push lost before local metadata write."""
    repo=Path(job["repo"])
    remote=job["remote"];target=job["target_branch"]
    git(repo,"fetch","--prune",_fetch_target(job),f"refs/heads/{target}:refs/remotes/{remote}/{target}")
    tip=git(repo,"rev-parse",f"refs/remotes/{remote}/{target}^{{commit}}").stdout.strip()
    out=git(repo,"log","--max-count=2000","--format=%H", "--fixed-strings",
            f"--grep=Bridge-Job-ID: {job['job_id']}", tip).stdout.splitlines()
    matched=[]
    checkpoint=job.get("last_remote_checkpoint") or job.get("last_checkpoint")
    for sha in out:
        msg=git(repo,"show","-s","--format=%B",sha).stdout
        if (f"Bridge-Job-ID: {job['job_id']}" in msg and
                f"Bridge-Checkpoint: {checkpoint}" in msg):
            matched.append((sha,msg))
    if len(matched)>1:
        raise WorkspaceError("multiple canonical integrations match job checkpoint; manual reconciliation required")
    if not matched:
        return None
    sha,msg=matched[0]
    job["state"]="integrated";job["integration_commit"]=sha
    job["last_checkpoint"]=checkpoint;job["last_remote_checkpoint"]=checkpoint
    job["integrated_at"]=job.get("integrated_at") or now_iso()
    policy_sha=next((line.split(': ',1)[1] for line in msg.splitlines() if line.startswith("Bridge-Policy-SHA256: ")),None)
    policy_rev=next((line.split(': ',1)[1] for line in msg.splitlines() if line.startswith("Bridge-Policy-Revision: ")),None)
    tree=git(repo,"rev-parse",sha+"^{tree}").stdout.strip()
    _write_terminal_receipt(state,job,policy_rev=policy_rev,policy_sha=policy_sha,
                            candidate_tree=tree,legacy_recovered=(policy_sha is None))
    save_job(state,job)
    return job


def integrate_job(args) -> dict:
    state=state_root(args.state_dir)
    lock=_lock(state/"workspaces"/"locks"/f"job-{args.job}.lock")
    try:
        return _integrate_job_locked(args)
    finally:
        lock.close()


def _integrate_job_locked(args) -> dict:
    state=state_root(args.state_dir); job=load_job(state,args.job); repo=Path(job["repo"]); wt=Path(job["worktree"])
    if job.get("state") == "integrated":
        # The historical receipt is durable even if later commits change content.
        return job
    _require_live_checkout(job)
    existing = _find_existing_integration(state,job)
    if existing is not None:
        return existing
    if job.get("state") != "ready":
        raise WorkspaceError("job must be ready before canonical integration")
    if _dirty(wt): raise WorkspaceError("job worktree is dirty; checkpoint first")
    checkpoint=git(wt,"rev-parse","HEAD").stdout.strip()
    _verify_remote_branch(repo,_fetch_target(job),job["branch"],checkpoint)
    lock_name=hashlib.sha256(f"{job['repo_id']}\0{job['target_branch']}".encode()).hexdigest()[:24]
    lock=_lock(state/"workspaces"/"locks"/f"integrate-{lock_name}.lock")
    tmp=None
    try:
        git(repo,"fetch","--prune",_fetch_target(job),f"refs/heads/{job['target_branch']}:refs/remotes/{job['remote']}/{job['target_branch']}")
        current=git(repo,"rev-parse",f"refs/remotes/{job['remote']}/{job['target_branch']}^{{commit}}").stdout.strip()
        anc=git(repo,"merge-base","--is-ancestor",job["base_commit"],current,check=False)
        if anc.returncode != 0:
            raise WorkspaceError("job base is no longer an ancestor of canonical target; manual recovery required")
        changed_job=_changed_paths(repo,job["base_commit"],checkpoint)
        if VALIDATION_POLICY_PATH in changed_job:
            raise WorkspaceError("candidate changed the trusted validation policy; use a separately reviewed policy update")
        validator, policy_sha = _trusted_validation(repo,current,job)
        changed_main=_changed_paths(repo,job["base_commit"],current)
        overlap=sorted(changed_job & changed_main)
        resource_seen=_resource_seen_since(repo,job["base_commit"],current,job["resource"])
        reconciled=job.get("reconciled_target") == current
        if reconciled and git(repo, "merge-base", "--is-ancestor", current, checkpoint, check=False).returncode != 0:
            reconciled = False
        if (overlap or resource_seen) and not reconciled:
            job["state"]="conflicted"; job["conflict_target"]=current; job["overlap_paths"]=overlap; job["resource_overlap"]=resource_seen; save_job(state,job)
            raise WorkspaceError("reconcile_required: canonical target changed in the same logical resource or paths")
        integ_root=repo.parent/".worktrees"/job["repo_id"]/".integration"
        integ_root.mkdir(parents=True,exist_ok=True)
        tmp=integ_root/f"{job['job_id']}-{secrets.token_hex(3)}"
        # Integration scratch worktrees must respect the job's hydration
        # policy too. Otherwise even deferred-smudge jobs rehydrate multi-GB
        # repositories just to run a short validation and squash merge.
        integration_env = dict(os.environ)
        if job.get("lfs_deferred", False):
            integration_env["GIT_LFS_SKIP_SMUDGE"] = "1"
        else:
            integration_env.pop("GIT_LFS_SKIP_SMUDGE", None)
        run(["git", "-C", str(repo), "worktree", "add", "--detach",
             str(tmp), current], env=integration_env)
        merge=run(["git", "-C", str(tmp), "merge", "--squash", checkpoint],
                  check=False, timeout=args.timeout, env=integration_env)
        if merge.returncode != 0:
            job["state"]="conflicted"; job["last_error"]=(merge.stderr or merge.stdout).strip(); save_job(state,job)
            raise WorkspaceError("squash merge conflicted; job requires reconciliation")
        rc, stdout, stderr = _run_job_shell(args.shell, validator, tmp, args.timeout)
        if rc != 0:
            raise WorkspaceError(f"trusted integration validation failed rc={rc}: {(stderr or stdout)[-3000:]}")
        if args.validate and args.validate != validator:
            rc, stdout, stderr = _run_job_shell(args.shell, args.validate, tmp, args.timeout)
            if rc != 0:
                raise WorkspaceError(f"additional integration validation failed rc={rc}: {(stderr or stdout)[-3000:]}")
        if git(tmp,"diff","--cached","--quiet",check=False).returncode == 0:
            raise WorkspaceError("job has no canonical changes to integrate")
        msg=args.message or f"Integrate workspace {job['job_id']}"
        body=(f"{msg}\n\nBridge-Job-ID: {job['job_id']}\nBridge-Resource: {job['resource']}\n"
              f"Bridge-Base: {job['base_commit']}\nBridge-Checkpoint: {checkpoint}\n"
              f"Bridge-Policy-Revision: {current}\nBridge-Policy-SHA256: {policy_sha}\n")
        git(tmp,"commit","-m",body,timeout=args.timeout)
        candidate=git(tmp,"rev-parse","HEAD").stdout.strip()
        git(repo,"fetch","--prune",_fetch_target(job),f"refs/heads/{job['target_branch']}:refs/remotes/{job['remote']}/{job['target_branch']}")
        latest=git(repo,"rev-parse",f"refs/remotes/{job['remote']}/{job['target_branch']}^{{commit}}").stdout.strip()
        if latest != current:
            raise WorkspaceError(f"canonical target moved during integration: {current} -> {latest}")
        push=git(tmp,"push",_push_target(job),f"HEAD:refs/heads/{job['target_branch']}",check=False,timeout=args.timeout)
        if push.returncode != 0:
            raise WorkspaceError(f"canonical push rejected: {(push.stderr or push.stdout).strip()}")
        _verify_remote_branch(repo,_fetch_target(job),job["target_branch"],candidate)
        job["state"]="integrated"; job["integration_commit"]=candidate; job["integrated_at"]=now_iso(); job["last_checkpoint"]=checkpoint; job["last_remote_checkpoint"]=checkpoint
        tree=git(repo,"rev-parse",candidate+"^{tree}").stdout.strip()
        _write_terminal_receipt(state,job,policy_rev=current,policy_sha=policy_sha,candidate_tree=tree)
        save_job(state,job)
        return job
    finally:
        if tmp is not None and tmp.exists():
            git(repo,"worktree","remove","--force",str(tmp),check=False)
        lock.close()


def finish_job(args) -> dict:
    """Bounded idempotent completion; never invokes garbage collection."""
    state=state_root(args.state_dir)
    lock=_lock(state/"workspaces"/"locks"/f"job-{args.job}.lock")
    try:
        job=load_job(state,args.job)
        if job.get("state") == "integrated":
            _find_existing_integration(state,job)
            receipt=_receipt_file(state,args.job)
            if not receipt.exists():
                raise WorkspaceError("integrated metadata lacks terminal receipt; recover before finish")
            return {"job":job,"receipt":json.loads(receipt.read_text("utf-8"))}
        _require_live_checkout(job)
        existing=_find_existing_integration(state,job)
        if existing is not None:
            receipt=_receipt_file(state,args.job)
            return {"job":existing,"receipt":json.loads(receipt.read_text("utf-8"))}
        wt=Path(job["worktree"])
        if _dirty(wt):
            _checkpoint(state,job,args.message)
        _ready_job_locked(argparse.Namespace(checkpoint=False,message=args.message),state,job)
        job=_integrate_job_locked(args)
        receipt=_receipt_file(state,args.job)
        if not receipt.is_file():
            raise WorkspaceError("integration missing immutable completion receipt")
        return {"job":job,"receipt":json.loads(receipt.read_text("utf-8"))}
    finally:
        lock.close()


def recover_jobs(args) -> list[dict]:
    state=state_root(args.state_dir); repo=repo_root(Path(args.repo)); remote=args.remote; target=args.target
    rid=repo_id(repo,remote)
    cp=git(repo,"worktree","list","--porcelain")
    blocks=cp.stdout.strip().split("\n\n") if cp.stdout.strip() else []
    recovered=[]
    for block in blocks:
        data={}
        for line in block.splitlines():
            if " " in line:
                k,v=line.split(" ",1); data[k]=v
        branch=data.get("branch","")
        prefix="refs/heads/"+JOB_BRANCH_PREFIX
        if not branch.startswith(prefix): continue
        jid=branch[len(prefix):]
        p=job_path(state,jid)
        if p.exists():
            recovered.append(load_job(state,jid)); continue
        wt=Path(data["worktree"]); head=data.get("HEAD") or git(wt,"rev-parse","HEAD").stdout.strip()
        git(repo,"fetch","--prune",remote_url(repo,remote),f"refs/heads/{target}:refs/remotes/{remote}/{target}")
        current=git(repo,"rev-parse",f"refs/remotes/{remote}/{target}^{{commit}}").stdout.strip()
        mb=git(repo,"merge-base",head,current).stdout.strip()
        job={"schema":1,"job_id":jid,"repo":str(repo),"repo_id":rid,"remote":remote,"remote_url":remote_url(repo,remote),"remote_push_url":remote_push_url(repo,remote),"target_branch":target,"base_commit":mb,"branch":JOB_BRANCH_PREFIX+jid,"worktree":str(wt),"resource":f"repo:{rid}","state":"interrupted","created_at":now_iso(),"updated_at":now_iso(),"last_checkpoint":head,"last_remote_checkpoint":None,"reconciled_target":mb,"integration_commit":None,"recovery_note":"metadata reconstructed conservatively from Git worktree"}
        save_job(state,job); recovered.append(job)
    return recovered


def gc_jobs(args):
    # Destructive lifecycle maintenance is local-only and one exact job at a time.
    # The bridge's trusted coordinator subcommand allowlist excludes `gc`.
    import workspace_retirement
    return workspace_retirement.gc_jobs(args, sys.modules[__name__])


def lifecycle_status(args):
    import workspace_retirement
    return workspace_retirement.lifecycle_status(args, sys.modules[__name__])


def emit(value):
    print(json.dumps(value,indent=2,sort_keys=True))


def main():
    ap=argparse.ArgumentParser(description="Durable concurrent Git workspaces for ChatGPT Shell Bridge")
    ap.add_argument("--state-dir")
    sub=ap.add_subparsers(dest="cmd",required=True)
    p=sub.add_parser("create"); p.add_argument("--repo",required=True); p.add_argument("--resource",required=True); p.add_argument("--remote",default="origin"); p.add_argument("--target",default="main"); p.add_argument("--job-id"); p.add_argument("--worktree-root"); p.add_argument("--push-initial",action="store_true"); p.add_argument("--hydrate-lfs",action="store_true",help="opt in to full Git LFS checkout (large disk usage)"); p.set_defaults(fn=create_job)
    p=sub.add_parser("ensure"); p.add_argument("--repo",required=True); p.add_argument("--resource",required=True); p.add_argument("--remote",default="origin"); p.add_argument("--target",default="main"); p.add_argument("--job-id",required=True); p.add_argument("--worktree-root"); p.add_argument("--push-initial",action="store_true"); p.add_argument("--hydrate-lfs",action="store_true"); p.set_defaults(fn=ensure_job)
    p=sub.add_parser("exec"); p.add_argument("--job",required=True); p.add_argument("--command",required=True); p.add_argument("--timeout",type=int,default=120); p.add_argument("--shell",default="/bin/zsh" if Path('/bin/zsh').exists() else "/bin/bash"); p.add_argument("--no-checkpoint",action="store_true"); p.add_argument("--checkpoint-message"); p.set_defaults(fn=exec_job)
    p=sub.add_parser("list"); p.add_argument("--repo"); p.set_defaults(fn=list_jobs)
    p=sub.add_parser("show"); p.add_argument("--job",required=True); p.set_defaults(fn=show_job)
    p=sub.add_parser("ready"); p.add_argument("--job",required=True); p.add_argument("--checkpoint",action="store_true"); p.add_argument("--message"); p.set_defaults(fn=ready_job)
    p=sub.add_parser("mark-reconciled"); p.add_argument("--job",required=True); p.add_argument("--target"); p.set_defaults(fn=mark_reconciled)
    p=sub.add_parser("integrate"); p.add_argument("--job",required=True); p.add_argument("--message"); p.add_argument("--validate"); p.add_argument("--timeout",type=int,default=240); p.add_argument("--shell",default="/bin/zsh" if Path('/bin/zsh').exists() else "/bin/bash"); p.set_defaults(fn=integrate_job)
    p=sub.add_parser("finish"); p.add_argument("--job",required=True); p.add_argument("--message"); p.add_argument("--validate"); p.add_argument("--timeout",type=int,default=240); p.add_argument("--shell",default="/bin/zsh" if Path('/bin/zsh').exists() else "/bin/bash"); p.set_defaults(fn=finish_job)
    p=sub.add_parser("recover"); p.add_argument("--repo",required=True); p.add_argument("--remote",default="origin"); p.add_argument("--target",default="main"); p.set_defaults(fn=recover_jobs)
    p=sub.add_parser("lifecycle",help="read-only workspace lifecycle inventory")
    p.add_argument("--repo")
    p.add_argument("--candidates",action="store_true",help="list age candidates, never permission to retire")
    p.add_argument("--candidate-limit",type=int,default=50,help="maximum candidates to report (1..100)")
    p.set_defaults(fn=lifecycle_status)
    p=sub.add_parser("gc", help="operator-only, single-job retirement; no bulk or remote branch deletion")
    p.add_argument("--repo",required=True); p.add_argument("--job",required=True)
    p.add_argument("--retention-days",type=int,default=14)
    p.add_argument("--confirm-job", help="repeat the exact job ID before retirement")
    p.add_argument("--interactive-confirm",action="store_true",help="inspect first and require exact typed confirmation from the real local terminal")
    p.add_argument("--allow-legacy",action="store_true",help="explicitly allow pre-receipt integration only")
    p.add_argument("--delete-remote-branch",action="store_true",help="unsupported; remote branches are always kept")
    p.add_argument("--enable-maintenance-gc",action="store_true",help="local operator only; never through remote bridge")
    p.set_defaults(fn=gc_jobs)
    args=ap.parse_args()
    try:
        emit(args.fn(args)); return 0
    except WorkspaceError as exc:
        print(json.dumps({"ok":False,"error":str(exc)},sort_keys=True),file=sys.stderr); return 2


if __name__=="__main__":
    raise SystemExit(main())
