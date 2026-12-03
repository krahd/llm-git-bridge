#!/usr/bin/env python3
"""Local, operator-initiated, fail-closed source staging for bridge v6.

Never callable through the bridge mailbox. The app shows a preview and
requires a separate native click before --stage. The live daemon is not
stopped, changed, restarted or given a second consumer by this command.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

import v6_consolidate as v6

EXPECTED_ORIGINS = {
    "https://github.com/krahd/llm-git-bridge",
    "https://github.com/krahd/llm-git-bridge.git",
    "git@github.com:krahd/llm-git-bridge.git",
}
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
KEEPER = "net.laurenzo.local-executor-bridge"


def need(value: bool, reason: str) -> None:
    if not value:
        raise v6.Hold(reason)


def run(argv: list[str], *, timeout: int = 30, env: dict | None = None) -> str:
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                        env=env or {"PATH": PATH, "HOME": str(Path.home()),
                                    "GIT_LFS_SKIP_SMUDGE": "1",
                                    "GIT_OPTIONAL_LOCKS": "0",
                                    "GIT_CONFIG_GLOBAL": "/dev/null",
                                    "GIT_CONFIG_NOSYSTEM": "1"})
    if cp.returncode != 0:
        raise v6.Hold("operator staging precondition or subprocess failed: " + argv[0])
    need(len(cp.stdout) < 128000, "stage subprocess output exceeds limit")
    return cp.stdout.strip()


def read_current_config(home: Path) -> tuple[Path, dict]:
    path = home / ".config/local-executor-bridge/config.json"
    raw = v6._owned_regular(path, 1 << 16)
    value = json.loads(raw)
    need(isinstance(value, dict), "production config is not a JSON object")
    need(value.get("state_dir") == str(home / ".local/state/chatgpt-shell-bridge"),
         "unexpected production journal directory")
    need(value.get("allowed_root") and value.get("drive_root_folder_id") and
         value.get("requests_folder_id") and value.get("results_folder_id") and
         value.get("remote") and value.get("base_path"),
         "missing pinned production identity")
    root = Path(value["allowed_root"])
    need(root.is_absolute() and not root.is_symlink() and root.resolve() == root,
         "allowed root is redirected")
    return path, value


def source_snapshot(cfg: dict) -> tuple[Path, str]:
    source = Path(cfg["allowed_root"]) / "projects" / "llm-git-bridge"
    need(source.is_dir() and not source.is_symlink() and source.resolve() == source,
         "source bridge checkout missing or redirected")
    git = lambda *args: run(["/usr/bin/git", "-C", str(source),
                             "-c", "core.hooksPath=/dev/null", *args])
    need(git("remote", "get-url", "origin") in EXPECTED_ORIGINS,
         "bridge source has wrong origin")
    need(git("branch", "--show-current") == "main", "source must be main")
    need(git("status", "--porcelain", "--untracked-files=no") == "",
         "tracked source changes; no implicit discard")
    head = git("rev-parse", "HEAD")
    need(re.fullmatch(r"[0-9a-f]{40}", head) is not None, "invalid source SHA")
    need(git("rev-parse", "refs/remotes/origin/main") == head,
         "local checkout and fetched canonical main differ")
    remote = run(["/usr/bin/git", "ls-remote",
                  "https://github.com/krahd/llm-git-bridge.git", "refs/heads/main"],
                 timeout=30)
    need(remote.split("\t", 1)[0] == head,
         "live canonical GitHub main is different; qualification must be repeated")
    return source, head


def source_sync_preview(cfg: dict) -> dict:
    source = Path(cfg["allowed_root"]) / "projects" / "llm-git-bridge"
    need(source.is_dir() and not source.is_symlink() and source.resolve() == source,
         "source checkout missing or redirected")
    git = lambda *args: run(["/usr/bin/git", "-C", str(source),
                             "-c", "core.hooksPath=/dev/null", *args])
    need(git("remote", "get-url", "origin") in EXPECTED_ORIGINS, "unexpected source origin")
    need(git("branch", "--show-current") == "main", "source must be on main")
    need(git("status", "--porcelain", "--untracked-files=no") == "",
         "tracked source is dirty")
    local = git("rev-parse", "HEAD")
    remote = run(["/usr/bin/git", "ls-remote",
                  "https://github.com/krahd/llm-git-bridge.git", "refs/heads/main"],
                 timeout=30).split("\t", 1)[0]
    need(re.fullmatch(r"[0-9a-f]{40}", local) is not None and
         re.fullmatch(r"[0-9a-f]{40}", remote) is not None,
         "invalid Git revision")
    return {"local_commit": local, "canonical_commit": remote,
            "update_required": local != remote,
            "action": "fast_forward_only", "never_reset_clean_or_force": True}


def source_sync(cfg: dict, expected_local: str, expected_remote: str) -> dict:
    summary = source_sync_preview(cfg)
    need(summary["local_commit"] == expected_local and
         summary["canonical_commit"] == expected_remote,
         "source changed since operator review")
    if not summary["update_required"]:
        return {"status": "already_current", "commit": expected_remote}
    source = Path(cfg["allowed_root"]) / "projects" / "llm-git-bridge"
    env = {"PATH": PATH, "HOME": str(Path.home()),
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    git = lambda *args: run(["/usr/bin/git", "-C", str(source),
                             "-c", "core.hooksPath=/dev/null", *args], env=env)
    # Fetch only the canonical source URL and exact ref. No arbitrary remotes.
    git("fetch", "--no-tags", "https://github.com/krahd/llm-git-bridge.git",
        "refs/heads/main:refs/remotes/origin/main")
    need(git("rev-parse", "refs/remotes/origin/main") == expected_remote,
         "fetched remote no longer matches reviewed revision")
    need(git("branch", "--show-current") == "main" and
         git("rev-parse", "HEAD") == expected_local and
         git("status", "--porcelain", "--untracked-files=no") == "",
         "local source moved or became dirty after operator review")
    cp = subprocess.run(["/usr/bin/git", "-C", str(source),
                         "merge-base", "--is-ancestor", expected_local, expected_remote],
                        env=env, capture_output=True, timeout=15)
    need(cp.returncode == 0, "canonical main cannot fast-forward; preserve local changes")
    git("merge", "--ff-only", expected_remote)
    need(git("rev-parse", "HEAD") == expected_remote,
         "fast-forward result differs from approved commit")
    return {"status": "fast_forwarded", "commit": expected_remote,
            "untracked_worktrees_preserved": True}


def plan_for(home: Path, cfg: dict, commit: str) -> dict:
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


def stage(home: Path, cfg_path: Path, cfg: dict, source: Path,
          commit: str) -> dict:
    plan = plan_for(home, cfg, commit)
    release = Path(plan["release_dir"])
    config_dir = home / ".config/local-executor-bridge-releases" / commit
    need(not release.exists() and not release.is_symlink() and
         not config_dir.exists() and not config_dir.is_symlink(),
         "release already staged or has partial artifacts; inspect before retry")
    # Clone into a private operator-owned location. Never execute the source
    # installer from the concurrently agent-writable canonical checkout.
    parent = home / "Library/Application Support/llm-git-bridge"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pstat = parent.lstat()
    need(not parent.is_symlink() and parent.resolve() == parent and
         pstat.st_uid == os.getuid() and stat.S_ISDIR(pstat.st_mode),
         "operator staging parent must be owned and not redirected")
    if pstat.st_mode & 0o077:
        parent.chmod(0o700)  # Approved local stage tightens an existing owner directory.
    need(not (parent.stat().st_mode & 0o077), "operator staging parent remains accessible to others")
    with tempfile.TemporaryDirectory(prefix="operator-stage-", dir=parent) as temp:
        immutable = Path(temp) / "source"
        env = {"PATH": PATH, "HOME": str(home), "GIT_LFS_SKIP_SMUDGE": "1",
               "GIT_OPTIONAL_LOCKS": "0",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        run(["/usr/bin/git", "clone", "--local", "--no-hardlinks", "--no-checkout",
             str(source), str(immutable)], timeout=90, env=env)
        run(["/usr/bin/git", "-C", str(immutable), "checkout", "--detach", commit],
            timeout=45, env=env)
        need(run(["/usr/bin/git", "-C", str(immutable), "rev-parse", "HEAD"],
                 env=env) == commit, "operator snapshot HEAD changed")
        stage_env = dict(env)
        stage_env.update({
            "INSTALL_DIR": str(release),
            "CONFIG_DIR": str(config_dir),
            "PLIST": str(release / "launchagent.plist"),
            "STATE_DIR": cfg["state_dir"],
            "SOURCE_CONFIG_FILE": str(cfg_path),
            "RCLONE_REMOTE": cfg["remote"],
            "BASE_PATH": cfg["base_path"],
            "ALLOWED_ROOT": cfg["allowed_root"],
            "REGISTER_CONVERSATION_WORKFLOWS": "1",
        })
        run(["/bin/bash", str(immutable / "shell_bridge/install.sh"),
             "--upgrade-stage-only"], timeout=240, env=stage_env)
    # Independent verification after the operator-owned clone is removed.
    v6.verify_release(plan)
    vault = parent / "operator-plans"
    vault.mkdir(parents=True, exist_ok=True, mode=0o700)
    vstat = vault.lstat()
    need(not vault.is_symlink() and vault.resolve() == vault and
         vstat.st_uid == os.getuid() and stat.S_ISDIR(vstat.st_mode),
         "operator plan directory is not owned or is redirected")
    if vstat.st_mode & 0o077:
        vault.chmod(0o700)
    need(not (vault.stat().st_mode & 0o077),
         "operator plan directory remains accessible to others")
    path = vault / (commit + ".json")
    payload = (json.dumps(plan, sort_keys=True, indent=2) + "\n").encode()
    if path.exists():
        need(not path.is_symlink() and path.read_bytes() == payload,
             "existing plan differs; manual reconciliation required")
    else:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return {"status": "staged_verified", "commit": commit,
            "plan_path": str(path), "live_daemon_unchanged": True,
            "native_approval_still_required": True}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["preview", "stage", "sync-preview", "sync"])
    parser.add_argument("--expected", help="exact SHA obtained from reviewed preview")
    parser.add_argument("--expected-local", help="exact local SHA from reviewed sync preview")
    args = parser.parse_args(argv)
    need(sys.platform == "darwin", "operator staging requires macOS")
    v6.verify_operator_context(v6.Host())
    home = Path.home().resolve()
    cfg_path, cfg = read_current_config(home)
    if args.command == "sync-preview":
        print(json.dumps(source_sync_preview(cfg), sort_keys=True))
        return 0
    if args.command == "sync":
        need(args.expected and args.expected_local, "sync requires two approved revisions")
        print(json.dumps(source_sync(cfg, args.expected_local, args.expected), sort_keys=True))
        return 0
    source, commit = source_snapshot(cfg)
    plan = plan_for(home, cfg, commit)
    if args.command == "preview":
        return print(json.dumps({
            "action": "stage_inert_release",
            "source_commit": commit,
            "release_dir": plan["release_dir"],
            "effect": "creates inert private release/config; installs fixed native-approved recipes",
            "live_daemon_unchanged": True}, sort_keys=True)) or 0
    need(args.expected == commit, "source commit changed since local approval")
    print(json.dumps(stage(home, cfg_path, cfg, source, commit), sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (v6.Hold, OSError, ValueError, subprocess.SubprocessError) as exc:
        print("OPERATOR_STAGE_HOLD: " + str(exc), file=sys.stderr)
        raise SystemExit(3)
