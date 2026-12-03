#!/usr/bin/env python3
"""Operator-installed, action-pinned conversation workflows.

Remote messages may choose a single listed action, never an executable,
command, path, network destination, or test selector. Installed v6 verifies
this file's SHA-256 and obtains a native local approval before execution.
"""
from __future__ import annotations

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
           "bridge-core-tests", "bridge-mac-tests", "bridge-static")
BRIDGE_ORIGINS = {
    "https://github.com/krahd/llm-git-bridge",
    "https://github.com/krahd/llm-git-bridge.git",
    "git@github.com:krahd/llm-git-bridge.git",
}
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


def fixed_repo(root: Path) -> Path:
    repo = root / "projects" / "llm-git-bridge"
    require(repo.is_dir() and not repo.is_symlink() and repo.resolve() == repo,
            "expected bridge checkout missing or redirected")
    return repo


def _git(repo: Path, *args: str) -> str:
    env = {"PATH": SAFE_PATH, "GIT_OPTIONAL_LOCKS": "0",
           "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(Path.home())}
    cp = subprocess.run(["/usr/bin/git", "-C", str(repo), *args],
                        env=env, capture_output=True, text=True, timeout=15)
    require(cp.returncode == 0, "Git preflight failed: " + args[0])
    return cp.stdout.strip()


def verified_checkout(repo: Path) -> str:
    require(_git(repo, "remote", "get-url", "origin") in BRIDGE_ORIGINS,
            "checkout origin is not canonical")
    require(_git(repo, "branch", "--show-current") == "main",
            "source qualification requires main")
    require(_git(repo, "status", "--porcelain=v1", "--untracked-files=no") == "",
            "tracked source changes; qualify a clean checkout")
    head = _git(repo, "rev-parse", "HEAD")
    require(re.fullmatch(r"[0-9a-f]{40}", head) is not None, "invalid Git HEAD")
    return head


def profile(repo: Path, scratch: Path, home: Path, *, state: Path | None = None) -> str:
    quote = lambda p: json.dumps(str(p))
    # An inner macOS Seatbelt test needs a fixed local loopback socket.
    # External network remains denied; no arbitrary ports are allowed.
    rules = [
        "(version 1)", "(allow default)", "(deny network*)",
        '(allow network-outbound (remote ip "localhost:41731"))',
        '(allow network-bind (local ip "localhost:41731"))',
        '(allow network-inbound (local ip "localhost:41731"))',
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
        "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
    }


def _limit_log() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_LOG, MAX_LOG))


def run_bounded(argv: list[str], cwd: Path, env: dict[str, str],
                timeout: int, log: Path) -> dict:
    started = time.monotonic()
    with log.open("xb") as output:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=_limit_log)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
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
    suite = "tests" if action == "bridge-core-tests" else "shell_bridge/tests"
    with tempfile.TemporaryDirectory(prefix="conversation-qualify-") as temporary:
        private = Path(temporary).resolve()
        isolated = private / "source"
        scratch = private / "scratch"
        scratch.mkdir(mode=0o700)
        # Test immutable Git object content, not a concurrently agent-writable
        # working tree. Do not smudge LFS or execute hooks from that checkout.
        clone_env = {"PATH": SAFE_PATH, "HOME": str(scratch),
                     "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                     "GIT_LFS_SKIP_SMUDGE": "1", "GIT_OPTIONAL_LOCKS": "0"}
        clone = subprocess.run([
            "/usr/bin/git", "-c", "core.hooksPath=/dev/null",
            "clone", "--local", "--no-hardlinks", "--no-checkout",
            str(repo), str(isolated)],
            env=clone_env, capture_output=True, timeout=45)
        require(clone.returncode == 0, "operator-private source snapshot failed")
        checkout = subprocess.run([
            "/usr/bin/git", "-C", str(isolated), "-c", "core.hooksPath=/dev/null",
            "checkout", "--detach", head],
            env=clone_env, capture_output=True, timeout=45)
        require(checkout.returncode == 0, "source snapshot checkout failed")
        actual = subprocess.run(["/usr/bin/git", "-C", str(isolated),
                                 "rev-parse", "HEAD"],
                                env=clone_env, capture_output=True, text=True, timeout=15)
        require(actual.returncode == 0 and actual.stdout.strip() == head,
                "source snapshot hash mismatch")
        env = sandbox_env(scratch)
        command = ["/usr/bin/sandbox-exec", "-p",
                   profile(isolated, scratch, Path.home().resolve()),
                   sys.executable, "-m", "unittest", "discover", "-s", suite, "-q"]
        result = run_bounded(command, isolated, env, TEST_TIMEOUT, scratch / "result.log")
    result.update({"action": action, "source_commit": head,
                   "environment": "macOS Seatbelt, fixed source read, scratch-only write, no external network"})
    return result


def static_check(repo: Path, head: str) -> dict:
    import ast
    count = 0
    for folder in ("src", "tests", "shell_bridge"):
        for py in (repo / folder).rglob("*.py"):
            require(py.is_file() and not py.is_symlink(), "unexpected Python source path")
            ast.parse(py.read_text("utf-8"), filename=str(py))
            count += 1
            require(count <= 3000, "source scan exceeds limit")
    cp = subprocess.run(["/bin/bash", "-n", str(repo / "shell_bridge/install.sh")],
                        capture_output=True, text=True, timeout=15)
    require(cp.returncode == 0, "install.sh has invalid shell syntax")
    return {"action": "bridge-static", "source_commit": head,
            "python_files_parsed": count, "installer_syntax": "passed"}


def read_health() -> dict:
    path = Path.home() / ".local/state/chatgpt-shell-bridge/health.json"
    require(path.is_file() and not path.is_symlink(), "local health snapshot unavailable")
    stat_result = path.stat()
    require(stat_result.st_size <= 32768 and not stat_result.st_mode & (stat.S_IWGRP | stat.S_IWOTH),
            "untrusted local health file")
    health = json.loads(path.read_text("utf-8"))
    require(isinstance(health, dict), "invalid health structure")
    return {key: health.get(key) for key in
            ("bridge_version", "build_source_commit", "build_code_integrity",
             "active_requests", "state", "updated_at")}


def disk_status(root: Path) -> dict:
    s = os.statvfs(root)
    return {"volume_available_bytes": s.f_bavail * s.f_frsize,
            "volume_capacity_bytes": s.f_blocks * s.f_frsize,
            "note": "Filesystem capacity, not proven reclaimable worktree bytes"}


def lifecycle_inventory(root: Path) -> dict:
    installed = Path(__file__).resolve().parent / "workspace.py"
    state = Path.home() / ".local/state/chatgpt-shell-bridge"
    require(installed.is_file() and not installed.is_symlink(), "installed coordinator unavailable")
    result = {}
    for name in ("professional-opportunities", "research"):
        repo = root / name
        if not repo.is_dir() or repo.is_symlink() or repo.resolve() != repo:
            result[name] = {"available": False}
            continue
        argv = [sys.executable, str(installed), "--state-dir", str(state),
                "lifecycle", "--repo", str(repo), "--candidates", "--candidate-limit", "100"]
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                            env={"PATH": SAFE_PATH, "HOME": str(Path.home()),
                                 "PYTHONDONTWRITEBYTECODE": "1", "GIT_OPTIONAL_LOCKS": "0"})
        require(cp.returncode == 0 and len(cp.stdout) < 65536,
                "read-only lifecycle inventory failed")
        result[name] = json.loads(cp.stdout)
    return {"worktrees": result, "retirement_authorized": False,
            "note": "Candidate IDs only; exact-job operator preservation checks still mandatory"}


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
        checkout = fixed_repo(root)
        commit = verified_checkout(checkout)
        result = (static_check(checkout, commit) if action == "bridge-static"
                  else run_tests(action, checkout, commit))
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("passed", True) else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except (OSError, ValueError, subprocess.SubprocessError, Refused) as exc:
        print("CONVERSATION_WORKFLOW_HOLD:", str(exc), file=sys.stderr)
        raise SystemExit(3)
