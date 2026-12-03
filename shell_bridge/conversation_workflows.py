#!/usr/bin/env python3
"""Operator-installed, action-pinned conversation workflows.

Remote messages may choose a single listed action, never an executable,
command, path, network destination, or test selector. Installed v6 verifies
this file's SHA-256 and obtains a native local approval before execution.
"""
from __future__ import annotations

import calendar
import json
import os
from pathlib import Path
import re
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import time

ACTIONS = ("bridge-health", "bridge-disk", "bridge-worktrees",
           "bridge-core-tests", "bridge-mac-smoke", "bridge-static")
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
    # v6 starts every trusted request in its own process group. Do not create
    # an escaping child session; on timeout terminate that exact group.
    require(os.getpgrp() == os.getpid(), "bridge request process group is not isolated")
    print("CONVERSATION_WORKFLOW_HOLD: bounded child timed out", file=sys.stderr, flush=True)
    os.killpg(os.getpgrp(), signal.SIGTERM)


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


def run_bounded(argv: list[str], cwd: Path, env: dict[str, str],
                timeout: int, log: Path, *, own_group: bool = True) -> dict:
    if not own_group:
        require(os.getpgrp() == os.getpid(), "bridge request process group is not isolated")
    started = time.monotonic()
    with log.open("xb") as output:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT,
                                start_new_session=own_group, preexec_fn=_limit_log)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if not own_group:
                terminate_bridge_group()
                raise Refused("bridge-owned child timed out")
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise Refused("bounded qualification timed out; no success claimed")
    size = log.stat().st_size
    with log.open("rb") as source:
        source.seek(max(0, size - REPORT_BYTES))
        tail = source.read(REPORT_BYTES).decode("utf-8", errors="replace")
    return {"exit_code": code, "duration_seconds": round(time.monotonic()-started, 2),
            "log_bytes": size, "tail": tail, "passed": code == 0}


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


def private_json(path: Path, limit: int) -> dict:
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
                and not info.st_mode & 0o022 and info.st_size <= limit,
                "unsafe or oversized metadata file")
        raw = source.read(limit + 1)
    require(len(raw) <= limit, "metadata exceeds read limit")
    value = json.loads(raw)
    require(isinstance(value, dict), "invalid metadata structure")
    return value


def state_path() -> Path:
    return Path.home().resolve() / ".local/state/chatgpt-shell-bridge"


def read_health() -> dict:
    health = private_json(state_path() / "health.json", 1 << 20)
    return {key: health.get(key) for key in
            ("bridge_version", "build_source_commit", "build_code_integrity",
             "active_requests", "state", "updated_at")}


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
    else:
        if bridge_owned_group():
            require(os.getpgrp() == os.getpid(), "bridge request process group is not isolated")
        with tempfile.TemporaryDirectory(prefix="conversation-source-") as temp:
            checkout, commit = canonical_source(Path(temp).resolve())
            result = (static_check(checkout, commit) if action == "bridge-static"
                      else run_tests(action, checkout, commit))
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
        print("CONVERSATION_WORKFLOW_HOLD:", str(exc), file=sys.stderr)
        raise SystemExit(3)
