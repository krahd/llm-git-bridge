#!/usr/bin/env python3
"""Operator-installed, action-pinned conversation workflows.

Remote messages may choose a single listed action, never an executable,
command, path, network destination, or test selector. Installed v6 verifies
this file's SHA-256 and obtains a native local approval before execution.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import select
import signal
import struct
import stat
import subprocess
import sys
import tempfile
import time

ACTIONS = ("bridge-health", "bridge-disk", "bridge-worktrees",
           "bridge-core-tests", "bridge-mac-smoke", "bridge-static",
           "bridge-runtime-status", "bridge-config-status")
CANONICAL_URL = "https://github.com/krahd/llm-git-bridge.git"
MAC_SMOKE_MODULES = (
    "test_verify_upgrade_stage_source", "test_operator_stage",
    "test_conversation_workflows", "test_v6_client_check", "test_v6_consolidate",
)
SAFE_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_TIMEOUT = 245
MAX_LOG = 8 * 1024 * 1024
REPORT_BYTES = 8192


class Refused(RuntimeError):
    pass


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Refused(reason)


def fixed_root(text: str) -> Path:
    value = Path(text)
    require(value.is_absolute() and not value.is_symlink()
            and value.is_dir() and value.resolve() == value,
            "operator-installed allowed root is missing or redirected")
    return value


def canonical_source(parent: Path) -> tuple[Path, str]:
    """Fetch only public canonical main, never a mutable operator checkout."""
    source = parent / "source"
    git_home = parent / "git-home"
    git_home.mkdir(mode=0o700)
    env = {"PATH": SAFE_PATH, "HOME": str(git_home),
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/usr/bin/false",
           "GIT_LFS_SKIP_SMUDGE": "1", "GIT_OPTIONAL_LOCKS": "0"}
    def git(*args: str) -> str:
        cp = subprocess.run(["/usr/bin/git", "-c", "credential.helper=",
                             "-c", "http.followRedirects=false",
                             "-c", "core.hooksPath=/dev/null", *args],
                            cwd=parent, env=env, capture_output=True,
                            text=True, timeout=40)
        require(cp.returncode == 0, "canonical source snapshot failed")
        return cp.stdout.strip()
    git("clone", "--no-checkout", "--depth", "1", "--single-branch",
        "--branch", "main", "--no-tags", CANONICAL_URL, str(source))
    head = git("-C", str(source), "rev-parse", "HEAD")
    require(re.fullmatch(r"[0-9a-f]{40}", head) is not None, "invalid canonical Git HEAD")
    git("-C", str(source), "checkout", "--detach", head)
    require(git("-C", str(source), "rev-parse", "HEAD") == head,
            "canonical snapshot HEAD changed")
    return source, head


def bridge_owned_group() -> bool:
    return bool(os.environ.get("CHATGPT_SHELL_BRIDGE_REQUEST_ID"))


def terminate_bridge_group() -> None:
    # v6 owns this exact request group. Never signal another session.
    require(os.getpgrp() == os.getpid(), "bridge request process group is not isolated")
    print("CONVERSATION_WORKFLOW_HOLD: bounded child timed out", file=sys.stderr, flush=True)
    _drain_bridge_group()


def profile(repo: Path, scratch: Path, home: Path, *, state: Path | None = None) -> str:
    quote = lambda p: json.dumps(str(p))
    # These are sandboxed conversation checks, not direct native acceptance.
    # Neither loopback nor external network is granted to candidate tests.
    rules = [
        "(version 1)", "(allow default)", "(deny network*)",
        "(deny file-write*)",
        f'(allow file-write* (literal "/dev/null") (subpath {quote(scratch)}))',
        f'(deny file-read* (subpath {quote(home)}))',
        f'(allow file-read-metadata (literal {quote(home)}) (literal {quote(home.parent)}))',
        f'(allow file-read* (subpath {quote(repo)}) (subpath {quote(scratch)}))',
    ]
    if state is not None:
        rules.append(f'(allow file-read* (subpath {quote(state)}))')
        rules.append(f'(allow file-read* (subpath {quote(Path(__file__).resolve().parent)}))')
    return "\n".join(rules)


def sandbox_env(scratch: Path) -> dict[str, str]:
    return {
        "PATH": SAFE_PATH, "HOME": str(scratch), "TMPDIR": str(scratch),
        "TMP": str(scratch), "TEMP": str(scratch), "XDG_CONFIG_HOME": str(scratch),
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
        "GIT_LFS_SKIP_SMUDGE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": "src", "LANG": "en_US.UTF-8", "LC_ALL": "C",
        "_LOCAL_EXECUTOR_NESTED_VALIDATION": "1",
    }


def _limit_log() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_LOG, MAX_LOG))


# A fixed internal supervisor retains its process-group identity until the
# parent has checked the exit receipt and residual processes. Its receipt fd
# and release pipe are not inherited by the actual test command.
_SUPERVISOR = """import os, struct, subprocess, sys
fd = int(sys.argv[1])
child = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, close_fds=True)
code = child.wait()
os.write(fd, struct.pack('!i', code))
os.close(fd)
raise SystemExit(0 if sys.stdin.buffer.read(1) == b'R' else 3)
"""


def process_snapshot() -> dict[int, tuple[int, int, str, str]]:
    cp = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,pgid=,stat=,lstart="],
                        cwd="/", env={"PATH": SAFE_PATH, "LC_ALL": "C"},
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
    require(cp.returncode == 0 and len(cp.stdout) <= 2 * 1024 * 1024,
            "cannot verify bounded process census")
    rows = {}
    for line in cp.stdout.splitlines():
        fields = line.split(None, 4)
        require(len(fields) == 5 and all(x.isdecimal() for x in fields[:3]),
                "unparseable process census")
        pid, parent, group = map(int, fields[:3])
        rows[pid] = (parent, group, fields[3], fields[4])
    return rows


def current_group_members(rows: dict, group: int, exclude: set[int]) -> list[int]:
    members = []
    for pid, (_, pgid, status, _) in rows.items():
        if pid in exclude or pgid != group or status.startswith("Z"):
            continue
        try:
            if os.getpgid(pid) == group:
                members.append(pid)
        except ProcessLookupError:
            pass
    return sorted(members)


def remember_descendants(root: int, rows: dict, seen: dict[int, str]) -> None:
    if root in rows:
        require(root not in seen or seen[root] == rows[root][3],
                "supervisor process identity changed")
        seen[root] = rows[root][3]
    parents = {pid for pid, birth in seen.items() if pid in rows and rows[pid][3] == birth}
    while True:
        new = {pid for pid, row in rows.items() if row[0] in parents and pid not in parents}
        if not new:
            break
        for pid in new:
            seen[pid] = rows[pid][3]
        parents.update(new)


def observed_escapes(rows: dict, seen: dict[int, str], group: int) -> list[int]:
    out = []
    for pid, birth in seen.items():
        row = rows.get(pid)
        if row is None or row[3] != birth or row[2].startswith("Z") or row[1] == group:
            continue
        try:
            if os.getpgid(pid) != group:
                out.append(pid)
        except ProcessLookupError:
            pass
    return sorted(out)


def _signal_group_members(group: int, exclude: set[int], sig: int) -> None:
    for pid in current_group_members(process_snapshot(), group, exclude):
        try:
            if os.getpgid(pid) == group:
                os.kill(pid, sig)
        except ProcessLookupError:
            pass


def _drain_bridge_group() -> None:
    group = os.getpgrp()
    require(group == os.getpid(), "bridge request process group is not isolated")
    try:
        _signal_group_members(group, {group}, signal.SIGTERM)
        time.sleep(0.5)
        _signal_group_members(group, {group}, signal.SIGKILL)
        deadline = time.monotonic() + 2
        while current_group_members(process_snapshot(), group, {group}):
            require(time.monotonic() < deadline, "request group still has live processes")
            time.sleep(0.1)
    except (OSError, ValueError, subprocess.SubprocessError, Refused):
        # This exact request-owned group includes ourselves. If enumeration
        # fails, fail closed rather than report a verified result.
        os.killpg(group, signal.SIGKILL)
        raise


def _stop_supervisor(proc: subprocess.Popen, group: int, own_group: bool) -> None:
    try:
        if own_group:
            # The group leader is our unreaped child: its PID cannot be reused.
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(group, sig)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Darwin can return EPERM after TERM has already emptied
                    # the group. Do not equate EPERM with successful cleanup:
                    # enumerate and recheck any surviving exact-group member.
                    _signal_group_members(group, set(), sig)
                if sig == signal.SIGTERM:
                    time.sleep(0.5)
            deadline = time.monotonic() + 2
            while current_group_members(process_snapshot(), group, set()):
                require(time.monotonic() < deadline, "supervised group still has live processes")
                time.sleep(0.1)
        else:
            _drain_bridge_group()
    finally:
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            # The direct child is still ours. Do not signal another group.
            proc.kill()
            proc.wait(timeout=3)
            raise Refused("supervisor did not exit after group cleanup")


def run_bounded(argv: list[str], cwd: Path, env: dict[str, str],
                timeout: int, log: Path, *, own_group: bool = True) -> dict:
    if not own_group:
        require(os.getpgrp() == os.getpid(), "bridge request process group is not isolated")
    started = time.monotonic()
    read_fd, write_fd = os.pipe()
    try:
        with log.open("xb") as output:
            proc = subprocess.Popen([sys.executable, "-I", "-c", _SUPERVISOR,
                                     str(write_fd), *argv], cwd=cwd, env=env,
                                    stdin=subprocess.PIPE, stdout=output,
                                    stderr=subprocess.STDOUT, pass_fds=(write_fd,),
                                    start_new_session=own_group, preexec_fn=_limit_log)
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    group = proc.pid if own_group else os.getpid()
    seen = {}
    released = False
    try:
        deadline = started + timeout
        while True:
            rows = process_snapshot()
            remember_descendants(proc.pid, rows, seen)
            remaining = deadline - time.monotonic()
            require(remaining > 0, "bounded qualification timed out; no success claimed")
            ready, _, _ = select.select([read_fd], [], [], min(0.5, remaining))
            if ready:
                raw = os.read(read_fd, 4)
                require(len(raw) == 4, "supervisor exited without a complete result")
                code = struct.unpack("!i", raw)[0]
                break
        rows = process_snapshot()
        remember_descendants(proc.pid, rows, seen)
        escapes = observed_escapes(rows, seen, group)
        require(not escapes, "observed test descendants escaped the process group: " + str(escapes))
        require(not current_group_members(rows, group, {os.getpid(), proc.pid}),
                "test left live process-group members after exit")
        proc.stdin.write(b"R")
        proc.stdin.flush()
        proc.stdin.close()
        released = True
        require(proc.wait(timeout=3) == 0, "supervisor did not acknowledge verified release")
    except BaseException as exc:
        # Never signal a released/reaped leader's potentially reused group.
        if not released:
            _stop_supervisor(proc, group, own_group)
            # Observed escaped processes are a hold, not permission to signal
            # a different session. A census cannot prove arbitrary containment.
            escapes = observed_escapes(process_snapshot(), seen, group)
            if escapes:
                raise Refused("observed test descendants escaped the process group; "
                              "operator inspection required: " + str(escapes)) from exc
        else:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                # The supervisor is still our unreaped direct child.
                proc.kill()
                proc.wait(timeout=3)
        raise
    finally:
        os.close(read_fd)
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
    size = log.stat().st_size
    with log.open("rb") as source:
        source.seek(max(0, size - REPORT_BYTES))
        tail = source.read(REPORT_BYTES).decode("utf-8", errors="replace")
    return {"exit_code": code, "duration_seconds": round(time.monotonic()-started, 2),
            "log_bytes": size, "tail": tail, "passed": code == 0,
            "process_group_verified": True,
            "arbitrary_descendant_containment_proven": False}


def run_tests(action: str, repo: Path, head: str) -> dict:
    require(sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
            "local Mac Seatbelt required; refusing unsandboxed tests")
    require(sys.version_info >= (3, 11), "Python 3.11 or newer required")
    require(action in ("bridge-core-tests", "bridge-mac-smoke"), "unknown fixed test action")
    with tempfile.TemporaryDirectory(prefix="conversation-qualify-") as temporary:
        scratch = Path(temporary).resolve()
        env = sandbox_env(scratch)
        if action == "bridge-core-tests":
            args = ["discover", "-s", "tests", "-q"]
        else:
            env["PYTHONPATH"] = "src:shell_bridge:shell_bridge/tests"
            args = ["-q", *MAC_SMOKE_MODULES]
        command = ["/usr/bin/sandbox-exec", "-p",
                   profile(repo, scratch, Path.home().resolve()),
                   sys.executable, "-m", "unittest", *args]
        result = run_bounded(command, repo, env, TEST_TIMEOUT, scratch / "result.log",
                             own_group=not bridge_owned_group())
    result.update({"action": action, "source_commit": head,
                   "native_release_qualification": False,
                   "suite": "core" if action == "bridge-core-tests" else list(MAC_SMOKE_MODULES),
                   "environment": "nested Mac Seatbelt smoke, scratch-only write, no network"})
    return result


def static_check(repo: Path, head: str) -> dict:
    import ast
    count = 0
    for folder in ("src", "tests", "shell_bridge"):
        for py in (repo / folder).rglob("*.py"):
            require(py.is_file() and not py.is_symlink(), "unexpected Python source path")
            require(py.stat().st_size <= 4 * 1024 * 1024, "Python source exceeds parse limit")
            ast.parse(py.read_text("utf-8"), filename=str(py))
            count += 1
            require(count <= 3000, "source scan exceeds limit")
    cp = subprocess.run(["/bin/bash", "-n", str(repo / "shell_bridge/install.sh")],
                        capture_output=True, text=True, timeout=15, cwd=repo,
                        env={"PATH": SAFE_PATH, "HOME": str(repo), "BASH_ENV": "/dev/null"})
    require(cp.returncode == 0, "install.sh has invalid shell syntax")
    return {"action": "bridge-static", "source_commit": head,
            "python_files_parsed": count, "installer_syntax": "passed"}


def private_json_bytes(path: Path, limit: int, *, secret: bool = False) -> tuple[dict, bytes]:
    home = Path.home().resolve()
    require(path.is_absolute() and home in path.parents and path.resolve() == path,
            "private metadata path redirected")
    for ancestor in path.parents:
        if ancestor == home:
            break
        info = ancestor.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o022, "unsafe metadata directory")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & (0o077 if secret else 0o022)
                and info.st_nlink == 1 and info.st_size <= limit,
                "unsafe or oversized metadata file")
        raw = source.read(limit + 1)
    require(len(raw) <= limit, "metadata exceeds read limit")
    value = json.loads(raw)
    require(isinstance(value, dict), "invalid metadata structure")
    return value, raw


def private_json(path: Path, limit: int) -> dict:
    return private_json_bytes(path, limit)[0]


def state_path() -> Path:
    return Path.home().resolve() / ".local/state/chatgpt-shell-bridge"


def _owner_census(health: dict) -> dict:
    """Fixed, bounded aggregate observation; never service control or a cutover gate."""
    home = Path.home().resolve()
    commit = health.get("build_source_commit")
    require(sys.platform == "darwin" and isinstance(commit, str)
            and re.fullmatch(r"[0-9a-f]{40}", commit) is not None,
            "managed Mac health identity unavailable")
    release = home / ".local/share/local-executor-bridge-releases" / commit
    require(Path(__file__).resolve() == release / "conversation_workflows.py"
            and health.get("build_code_integrity") == "matches_manifest",
            "health is not from this managed release")
    manifest, raw = private_json_bytes(release / "install-manifest.json", 65536, secret=True)
    require(manifest.get("source_commit") == commit
            and hashlib.sha256(raw).hexdigest() == health.get("build_manifest_sha256"),
            "manifest identity unavailable")
    pid = health.get("publisher_pid")
    require(type(pid) is int and pid > 0, "invalid health publisher")
    def fresh(value):
        try:
            updated = calendar.timegm(time.strptime(value["updated_at"], "%Y-%m-%dT%H:%M:%SZ"))
            return -5 <= time.time() - updated <= 120
        except (KeyError, ValueError, TypeError, OverflowError):
            return False
    require(fresh(health), "stale publisher health")

    def query(argv):
        cp = subprocess.run(argv, cwd="/", env={"PATH": SAFE_PATH, "LC_ALL": "C"},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        require(cp.returncode == 0 and not cp.stderr and 0 < len(cp.stdout) <= 2*1024*1024,
                "owner census command failed or exceeded bounds")
        return cp.stdout.splitlines()

    daemon_rows, approval_rows = [], []
    script = str(release / "bridge.py")
    config = str(home / ".config/local-executor-bridge-releases" / commit / "config.json")
    exact_daemon = script + " daemon --config " + config
    exact_approval = str(release / "Local Executor Approval.app/Contents/MacOS/local-executor-approval")
    seen = set()
    for line in query(["/bin/ps", "-axww", "-o", "pid=,command="]):
        parts = line.split(None, 1)
        require(len(parts) == 2 and parts[0].isdecimal(), "unparseable owner process census")
        p = int(parts[0])
        require(p not in seen, "duplicate process census PID")
        seen.add(p)
        cmd = parts[1]
        if re.search(r"(?:^|/)bridge\.py\s+daemon(?:\s|$)", cmd):
            daemon_rows.append((p, cmd == exact_daemon or cmd.endswith(" " + exact_daemon)))
        if re.search(r"/[^/]+\.app/Contents/MacOS/local-executor-approval$", cmd):
            approval_rows.append((p, cmd == exact_approval))
    labels = {}
    label_re = re.compile(r"(?:com\.tom\.chatgpt-shell-bridge(?:[-.][A-Za-z0-9._-]+)?"
                          r"|io\.llm-git-bridge\.[A-Za-z0-9._-]+"
                          r"|net\.laurenzo\.local-executor-bridge(?:[-.][A-Za-z0-9._-]+)?)\Z")
    lines = query(["/bin/launchctl", "list"])
    require(lines[0].split() == ["PID", "Status", "Label"], "unparseable launchd census header")
    for line in lines[1:]:
        parts = line.split(None, 2)
        require(len(parts) == 3 and (parts[0].isdecimal() or parts[0] == "-"),
                "unparseable launchd census")
        if label_re.fullmatch(parts[2]):
            require(parts[2] not in labels, "duplicate bridge label")
            labels[parts[2]] = int(parts[0]) if parts[0].isdecimal() else None
    after = private_json(state_path() / "health.json", 1 << 20)
    require(fresh(after) and all(after.get(k) == health.get(k) for k in
            ("publisher_pid", "build_source_commit", "build_manifest_sha256", "build_code_integrity")),
            "publisher changed during census")
    return {"status": "observed", "daemon_count": len(daemon_rows),
            "approval_app_count": len(approval_rows),
            "expected_approval_app_count": sum(match for _, match in approval_rows),
            "bridge_label_count": len(labels),
            "single_expected_owner_observed": daemon_rows == [(pid, True)] and
                labels == {"net.laurenzo.local-executor-bridge": pid},
            "note": "Aggregate process/launchd observation only; not lock or native cutover acceptance."}


def read_health() -> dict:
    health = private_json(state_path() / "health.json", 1 << 20)
    result = {key: health.get(key) for key in
              ("bridge_version", "build_source_commit", "build_code_integrity",
               "active_requests", "state", "updated_at")}
    try:
        result["owner_census"] = _owner_census(health)
    except (Refused, OSError, ValueError, subprocess.SubprocessError):
        # Do not return raw process details, private paths or exception text.
        result["owner_census"] = {"status": "unavailable",
                                  "single_expected_owner_observed": False}
    return result


def disk_status(root: Path) -> dict:
    s = os.statvfs(root)
    return {"volume_available_bytes": s.f_bavail * s.f_frsize,
            "volume_capacity_bytes": s.f_blocks * s.f_frsize,
            "note": "Filesystem capacity, not proven reclaimable worktree bytes"}


def lifecycle_inventory(root: Path) -> dict:
    """Bounded operator-state metadata triage only: no Git or checkout execution."""
    state = state_path()
    directory = state / "workspaces/jobs"
    require(directory.is_dir() and directory.resolve() == directory,
            "workspace metadata directory unavailable or redirected")
    candidates = []
    count = invalid = 0
    cutoff = time.time() - 14 * 86400
    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            count += 1
            require(count <= 5000, "workspace metadata exceeds inventory limit")
            try:
                job = private_json(Path(entry.path), 65536)
                jid = job.get("job_id")
                require(isinstance(jid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", jid)
                        and entry.name == jid + ".json", "invalid workspace job identity")
                repo = Path(job["repo"])
                require(repo.is_absolute() and repo.is_relative_to(root)
                        and ".." not in repo.parts, "workspace outside allowed root")
                if job.get("state") != "integrated" or job.get("worktree_released_at"):
                    continue
                date = job["integrated_at"]
                epoch = calendar.timegm(time.strptime(date, "%Y-%m-%dT%H:%M:%SZ"))
                if epoch > cutoff:
                    continue
                candidates.append({"job_id": jid, "repo_relative": str(repo.relative_to(root)),
                    "integrated_at": date, "retirement_intent_present": bool(job.get("retirement_intent")),
                    "preservation_verified": False, "retirement_authorized": False})
            except (OSError, ValueError, KeyError, TypeError, Refused):
                invalid += 1
    candidates.sort(key=lambda item: (item["integrated_at"], item["job_id"]))
    return {"records": count, "invalid_records": invalid, "inventory_complete": invalid == 0,
            "candidate_total": len(candidates), "candidates_truncated": len(candidates) > 100,
            "candidates": candidates[:100], "retirement_authorized": False,
            "note": "Metadata-only age triage; no remote, checkout, LFS or preservation verification"}


def trusted_binary(candidate: Path, root: Path) -> Path | None:
    """Only fixed installed paths, never PATH-selected or request-selected tools."""
    try:
        resolved = candidate.resolve(strict=True)
        if resolved.is_relative_to(root) or candidate.is_relative_to(root):
            return None
        for p in (resolved, *resolved.parents):
            info = p.lstat()
            if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                return None
            if p == resolved:
                if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
                    return None
            elif not stat.S_ISDIR(info.st_mode):
                return None
        return resolved
    except (OSError, RuntimeError):
        return None


def runtime_status(root: Path) -> dict:
    """Read package prerequisites without running a package manager or writing config."""
    require(sys.platform == "darwin", "runtime status is a Mac recipe")
    candidates = {
        "git": (Path("/usr/bin/git"),),
        "rclone": (Path("/usr/local/bin/rclone"), Path("/opt/homebrew/bin/rclone")),
        "swiftc": (Path("/usr/bin/swiftc"),),
        "sandbox_exec": (Path("/usr/bin/sandbox-exec"),),
        "launchctl": (Path("/bin/launchctl"),),
    }
    found = {name: any(trusted_binary(p, root) is not None for p in options)
             for name, options in candidates.items()}
    return {"action": "bridge-runtime-status", "python_version": ".".join(map(str, sys.version_info[:3])),
            "python_qualified": sys.version_info >= (3, 11),
            "python_outside_agent_root": not Path(sys.executable).resolve().is_relative_to(root),
            "fixed_tool_prerequisites": found, "macos_version": os.uname().release,
            "package_manager_executed": False, "mutations_performed": False,
            "note": "Presence/ownership checks only; not package-manager inventory or executable qualification"}


def config_status(root: Path) -> dict:
    """Only fixed active release identities and bounded, non-secret policy flags."""
    home = Path.home().resolve()
    health = private_json(state_path() / "health.json", 1 << 20)
    commit = health.get("build_source_commit")
    require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) is not None,
            "active release identity unavailable")
    install = home / ".local/share/local-executor-bridge-releases" / commit
    require(Path(__file__).resolve() == install / "conversation_workflows.py"
            and not install.is_relative_to(root) and not root.is_relative_to(install),
            "helper is not the exact active versioned release")
    manifest, raw_manifest = private_json_bytes(install / "install-manifest.json", 65536, secret=True)
    require(manifest.get("source_commit") == commit and
            hashlib.sha256(raw_manifest).hexdigest() == health.get("build_manifest_sha256") and
            health.get("build_code_integrity") == "matches_manifest",
            "active manifest identity mismatch")
    cfg_path = home / ".config/local-executor-bridge-releases" / commit / "config.json"
    require(not cfg_path.is_relative_to(root) and not root.is_relative_to(cfg_path.parent),
            "configuration overlaps agent root")
    cfg, raw_cfg = private_json_bytes(cfg_path, 65536, secret=True)
    require(hashlib.sha256(raw_cfg).hexdigest() == manifest.get("config_sha256") and
            cfg.get("allowed_root") == str(root) and cfg.get("state_dir") == str(state_path()),
            "active configuration identity mismatch")
    ops = cfg.get("trusted_operations")
    require(isinstance(ops, dict), "trusted operation registry invalid")
    workflow = ops.get("conversation-workflows")
    require(isinstance(workflow, dict) and workflow.get("executable") == str(install / "conversation_workflows.py") and
            workflow.get("permitted_roots") == [str(root)] and
            workflow.get("permitted_actions") == list(ACTIONS) and
            workflow.get("executable_sha256") == manifest.get("conversation_workflows_sha256"),
            "fixed workflow registration differs from release")
    return {"action": "bridge-config-status", "source_commit": commit,
            "configuration_matches_manifest": True, "fixed_registration_matches_release": True,
            "recipe_count": len(ACTIONS), "preapproved_health_disk": cfg.get("preapproved_conversation_inspection") is True,
            "wake_lease_enabled": cfg.get("wake_lease_enabled") is True,
            "mutations_performed": False}


def main(argv: list[str]) -> int:
    require(len(argv) == 3, "expected exactly one action and one operator-pinned root")
    action, root_raw = argv[1:]
    require(action in ACTIONS, "unregistered workflow action")
    root = fixed_root(root_raw)
    if action == "bridge-health":
        result = read_health()
    elif action == "bridge-disk":
        result = disk_status(root)
    elif action == "bridge-worktrees":
        result = lifecycle_inventory(root)
    elif action == "bridge-runtime-status":
        result = runtime_status(root)
    elif action == "bridge-config-status":
        result = config_status(root)
    else:
        if bridge_owned_group():
            require(os.getpgrp() == os.getpid(), "bridge request process group is not isolated")
        with tempfile.TemporaryDirectory(prefix="conversation-source-") as temp:
            checkout, commit = canonical_source(Path(temp).resolve())
            result = (static_check(checkout, commit) if action == "bridge-static"
                      else run_tests(action, checkout, commit))
    if bridge_owned_group():
        group = os.getpgrp()
        require(group == os.getpid(), "bridge request process group is not isolated")
        if current_group_members(process_snapshot(), group, {group}):
            _drain_bridge_group()
            raise Refused("workflow left live request-group processes")
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("passed", True) else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except subprocess.TimeoutExpired as exc:
        if bridge_owned_group():
            terminate_bridge_group()
        print("CONVERSATION_WORKFLOW_HOLD:", str(exc), file=sys.stderr)
        raise SystemExit(3)
    except (OSError, ValueError, subprocess.SubprocessError, Refused) as exc:
        if bridge_owned_group():
            _drain_bridge_group()
        print("CONVERSATION_WORKFLOW_HOLD:", str(exc), file=sys.stderr)
        raise SystemExit(3)
