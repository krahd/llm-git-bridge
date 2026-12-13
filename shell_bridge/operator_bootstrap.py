"""Build the exact-main, operator-local inert staging download."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

URL = "https://github.com/krahd/llm-git-bridge.git"
KEEPER = "net.laurenzo.local-executor-bridge"
SHA = re.compile(r"[0-9a-f]{40}\Z")
PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class Hold(RuntimeError):
    pass


def require(ok: bool, message: str) -> None:
    if not ok:
        raise Hold(message)


def separate(a: Path, b: Path) -> bool:
    return not a.is_relative_to(b) and not b.is_relative_to(a)


def private_file(path: Path, home: Path, limit: int = 65536) -> bytes:
    require(path.is_absolute() and home in path.parents and path.resolve() == path,
            "operator path redirected or outside home")
    for p in path.parents:
        if p == home:
            break
        st = p.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
                and not st.st_mode & 0o022, "operator directory is not securely owned")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and not st.st_mode & 0o022 and st.st_nlink == 1 and st.st_size < limit,
                "unsafe operator file")
        result = f.read(limit)
    require(len(result) < limit, "operator file exceeds limit")
    return result


def preflight(home: Path) -> tuple[Path, Path]:
    registration = home / "Library/LaunchAgents" / (KEEPER + ".plist")
    plist = plistlib.loads(private_file(registration, home))
    args = plist.get("ProgramArguments")
    require(plist.get("Label") == KEEPER and isinstance(args, list)
            and all(isinstance(a, str) for a in args) and "--config" in args,
            "expected existing fixed keeper registration")
    pos = args.index("--config")
    require(pos + 1 < len(args), "missing keeper config")
    cfg_path = Path(args[pos + 1])
    config_home = home / ".config"
    require(cfg_path.name == "config.json" and
            (cfg_path.parent == config_home / "local-executor-bridge" or
             (cfg_path.parent.parent == config_home / "local-executor-bridge-releases"
              and SHA.fullmatch(cfg_path.parent.name))), "unknown keeper config path")
    cfg = json.loads(private_file(cfg_path, home))
    require(not cfg_path.stat().st_mode & 0o077, "keeper config is not private")
    root = Path(cfg["allowed_root"])
    require(root.is_absolute() and root.is_dir() and root.resolve() == root,
            "allowed root is invalid")
    runtime = Path(args[0]).resolve(strict=True)
    release = home / ".local/share/local-executor-bridge-releases" / cfg_path.parent.name
    require(args[1:4] == [str(release / "bridge.py"), "daemon", "--config"] and
            SHA.fullmatch(release.name), "expected a versioned production release")
    manifest = json.loads(private_file(release / "install-manifest.json", home))
    require(manifest["source_commit"] == release.name and
            manifest["maintenance_python_path"] == str(runtime) and
            runtime.is_file() and not runtime.is_relative_to(home) and
            runtime.stat().st_size <= 128 * 1024 * 1024 and
            hashlib.sha256(runtime.read_bytes()).hexdigest() == manifest["maintenance_python_sha256"],
            "exact keeper interpreter could not be verified")
    for path in (runtime,
                 home / "Library/Application Support/llm-git-bridge",
                 home / ".local/share/local-executor-bridge-releases",
                 home / ".config/local-executor-bridge-releases",
                 home / ".local/state/chatgpt-shell-bridge"):
        require(separate(root, path), "operator resources overlap agent-writable root")
    return root, runtime


def execute(expected: str) -> None:
    require(sys.platform == "darwin" and sys.version_info >= (3, 11),
            "requires local macOS and Python 3.11+")
    require(SHA.fullmatch(expected) is not None, "invalid reviewed source identity")
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    root, runtime = preflight(home)
    # No approval is accepted from argv, stdin, mailbox, or environment.
    with open("/dev/tty", "w", encoding="utf-8", buffering=1) as output:
        output.write("\nSource: " + URL + "\nExact CI-qualified main: " + expected +
                     "\nEffect: stage the inert release and open its bridge update review."
                     "\nNo daemon stop/start, migration, or deletion. Type STAGE: ")
        output.flush()
    with open("/dev/tty", "r", encoding="utf-8") as tty:
        require(tty.readline(64).strip() == "STAGE", "operator cancelled")
    with tempfile.TemporaryDirectory(prefix="bridge-operator-bootstrap-") as tmp:
        scratch = Path(tmp).resolve()
        require(separate(scratch, root), "bootstrap scratch overlaps agent root")
        git_home = scratch / "git-home"
        git_home.mkdir(mode=0o700)
        source = scratch / "source"
        env = {"HOME": str(git_home), "PATH": PATH, "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
               "GIT_ASKPASS": "/usr/bin/false", "GIT_LFS_SKIP_SMUDGE": "1"}
        git = ["/usr/bin/git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
               "-c", "core.hooksPath=/dev/null"]
        def run_git(*args: str) -> str:
            cp = subprocess.run([*git, *args], env=env, cwd=scratch, timeout=120,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            require(cp.returncode == 0 and len(cp.stdout) < 65536, "canonical Git operation failed")
            return cp.stdout.strip()
        run_git("clone", "--no-checkout", "--depth", "1", "--single-branch",
                "--branch", "main", "--no-tags", URL, str(source))
        require(run_git("-C", str(source), "rev-parse", "HEAD") == expected,
                "canonical main moved; download newly qualified bootstrap")
        run_git("-C", str(source), "checkout", "--detach", expected)
        require(run_git("-C", str(source), "rev-parse", "HEAD") == expected and
                run_git("-C", str(source), "status", "--porcelain=v1", "--untracked-files=no") == "",
                "canonical checkout did not verify")
        launcher = ("import runpy,sys; from pathlib import Path; "
                    "sys.path.insert(0,str(Path(sys.argv[1]).parent)); "
                    "sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')")
        # The reviewed source's stage command rechecks live keeper and ancestry.
        release = home / ".local/share/local-executor-bridge-releases" / expected
        config = home / ".config/local-executor-bridge-releases" / expected
        command = "open-staged" if os.path.lexists(release) or os.path.lexists(config) else "stage"
        cp = subprocess.run([str(runtime), "-I", "-S", "-B", "-c", launcher,
                             str(source / "shell_bridge/operator_stage.py"),
                             command, "--expected", expected],
                            env={"HOME": str(home), "PATH": PATH}, cwd=source,
                            stdout=subprocess.PIPE, text=True, timeout=1200)
        require(cp.returncode == 0 and len(cp.stdout) < 65536,
                "staging incomplete; inspect partial release, do not retry blindly")
        value = json.loads(cp.stdout)
        plan = home / "Library/Application Support/llm-git-bridge/operator-plans" / (expected + ".json")
        app = release / "Local Executor Approval.app"
        require(value.get("status") == "staged_verified" and value.get("commit") == expected
                and value.get("live_daemon_unchanged") is True and value.get("native_identity_verified") is True
                and value.get("plan_path") == str(plan)
                and app.is_dir() and app.resolve() == app and separate(app, root),
                "staged receipt identity mismatch")
        print("Inert release staged. No service migrated.")
        subprocess.run(["/usr/bin/open", "-n", "-a", str(app), "--args", "--bootstrap-update"], check=True, timeout=30,
                       env={"HOME": str(home), "PATH": PATH})


# PACKAGING ENTRYPOINT
def render_command(commit: str, source: str) -> bytes:
    require(SHA.fullmatch(commit) is not None, "invalid artifact commit")
    require("\nBRIDGE_BOOTSTRAP_PY\n" not in source.split("\n# PACKAGING ENTRYPOINT\n", 1)[0],
            "unexpected heredoc delimiter")
    header = """#!/bin/bash -p
set -e
umask 077
if [[ ! -t 0 || ! -t 1 || -n "$CHATGPT_SHELL_BRIDGE_REQUEST_ID" || -n "$LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID" || -n "$_LOCAL_EXECUTOR_NESTED_VALIDATION" ]]; then
  echo "HOLD: double-click locally in Terminal; mailbox/nested execution refused." >&2
  exit 3
fi
if [[ "$(/usr/bin/uname -s)" != Darwin ]]; then exit 3; fi
for python in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [[ -x "$python" ]] && /usr/bin/env -i PATH=/usr/bin:/bin "$python" -I -S -B -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
    exec /usr/bin/env -i PATH=/usr/bin:/bin "$python" -I -S -B - """ + commit + """ <<'BRIDGE_BOOTSTRAP_PY'
"""
    runtime = source.split("\n# PACKAGING ENTRYPOINT\n", 1)
    require(len(runtime) == 2, "bootstrap source boundary missing")
    return (header + runtime[0] + """
try:
    execute(sys.argv[1])
except (Hold, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
    print("BOOTSTRAP_HOLD: " + str(exc), file=sys.stderr)
    raise SystemExit(3)
BRIDGE_BOOTSTRAP_PY
  fi
done
echo "HOLD: trusted Python 3.11+ unavailable." >&2
exit 3
""").encode()


def package(commit: str, dest: Path) -> None:
    require(SHA.fullmatch(commit) is not None, "invalid artifact source")
    checkout = Path(__file__).resolve().parent.parent
    head = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                   text=True, timeout=15).strip()
    require(head == commit, "artifact checkout does not match CI source")
    command = render_command(commit, Path(__file__).read_text("utf-8"))
    with zipfile.ZipFile(dest, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        item = zipfile.ZipInfo("Stage Bridge Update.command")
        item.create_system = 3
        item.external_attr = (stat.S_IFREG | 0o700) << 16
        archive.writestr(item, command)
        archive.writestr("README.txt", "Exact source: " + commit + "\n"
                         "Expand this inner ZIP and double-click Stage Bridge Update.command.\n"
                         "Review the fixed effect and type STAGE locally. The daemon is unchanged.\n"
                         "If macOS refuses to open the file, stop; do not disable Gatekeeper.\n"
                         "No credentials are requested. The app verifies its staged release.\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit")
    parser.add_argument("archive", type=Path)
    opts = parser.parse_args()
    package(opts.commit, opts.archive)
