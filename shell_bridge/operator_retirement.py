#!/usr/bin/env python3
"""Independent operator-local console for one exact, preserved workspace.

This is not a trusted mailbox operation and does not unload, restart,
disable or install any service. The existing exact-job GC gate remains
the only deletion mechanism. Never accept selection or consent in argv.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
from pathlib import Path
import pwd
import re
import sys
import time

import operator_stage as stage
import v6_consolidate as v6
import workspace as w
import workspace_retirement as ret

LAUNCHER = "Retire One Workspace.command"
MAX_RECORDS = 5000
MAX_CANDIDATES = 100


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise v6.Hold(reason)


def installed_context(home: Path, release: Path) -> tuple[dict, Path]:
    """Bind this console to the exact installed, directly qualified keeper."""
    commit = release.name
    require(stage.HASH.fullmatch(commit) is not None and
            release == home / ".local/share/local-executor-bridge-releases" / commit and
            release.resolve() == release, "console is not in an immutable versioned release")
    canonical = home / ".local/share/local-executor-bridge"
    require(canonical.is_symlink() and canonical.resolve() == release,
            "canonical installation does not identify this release")
    cfg_path = home / ".config/local-executor-bridge-releases" / commit / "config.json"
    require(stage._config_path_is_private(home, cfg_path), "release config is not private")
    cfg = json.loads(stage._private_evidence_bytes(cfg_path, 65536))
    require(isinstance(cfg, dict) and
            all(isinstance(cfg.get(k), str) and cfg[k] for k in (*stage.IDENTITY, "shell")),
            "incomplete installed release identity")
    root = Path(cfg["allowed_root"])
    state = Path(cfg["state_dir"])
    require(root.is_absolute() and root.is_dir() and root.resolve() == root and
            state == home / ".local/state/chatgpt-shell-bridge",
            "unexpected retirement repository or state root")
    stage._operator_owned_directory(home, release, root)
    stage._operator_owned_directory(home, state, root, private_leaf=True)
    plan = stage.plan_for(home, cfg, commit)
    verified = v6.verify_release(plan)
    require(verified["config_path"] == cfg_path and verified["config"] == cfg,
            "release config changed")
    stage.verify_python(verified, cfg)
    manifest = verified["manifest"]
    for name, key in (("operator_retirement.py", "operator_retirement_sha256"),
                      (LAUNCHER, "retirement_launcher_sha256")):
        candidate = release / name
        raw = stage._private_evidence_bytes(candidate, 1 << 20)
        require(v6.sha256(raw) == manifest.get(key),
                "retirement console or launcher differs from release manifest")
    registration = home / "Library/LaunchAgents" / (stage.KEEPER + ".plist")
    require(stage._private_evidence_bytes(registration, 65536) == verified["plist_raw"],
            "registered keeper does not identify this exact release")
    # A staged-but-not-installed release, stale app or unqualified source
    # must never authorise deletion, even with an unloaded service.
    # A stopped keeper's last heartbeat is historical installation evidence,
    # never evidence that the daemon is currently running.
    health = json.loads(v6._owned_regular(state / "health.json", 1 << 20))
    require(isinstance(health, dict) and health.get("build_source_commit") == commit
            and health.get("build_manifest_sha256") == verified["manifest_sha256"]
            and health.get("build_code_integrity") == "matches_manifest"
            and all(health.get(k) == cfg[k] for k in stage.IDENTITY)
            and type(health.get("publisher_pid")) is int and health["publisher_pid"] > 0,
            "historical keeper health does not identify this installed release")
    stage.require_qualification(home, cfg, plan)
    return cfg, state


def candidates(home: Path, root: Path, state: Path, *, now: float | None = None) -> dict:
    """Read bounded private job metadata; age candidates are not deletion grants."""
    directory = state / "workspaces/jobs"
    stage._operator_owned_directory(home, directory, root)
    cutoff = (time.time() if now is None else now) - ret.DEFAULT_RETENTION_DAYS * 86400
    result = []
    invalid = count = 0
    with os.scandir(directory) as entries:
        for item in entries:
            if not item.name.endswith(".json"):
                continue
            count += 1
            require(count <= MAX_RECORDS, "metadata inventory exceeds safe bound")
            try:
                raw = stage._private_evidence_bytes(Path(item.path), 65536)
                job = json.loads(raw)
                jid = job["job_id"]
                repo = Path(job["repo"])
                require(isinstance(jid, str) and ret.JOB_ID.fullmatch(jid) is not None
                        and item.name == jid + ".json" and repo.is_absolute()
                        and repo != root and repo.is_relative_to(root)
                        and ".." not in repo.parts, "invalid job identity")
                if (job.get("state") != "integrated" or job.get("worktree_released_at")
                        or job.get("retirement_intent")):
                    continue
                epoch = calendar.timegm(time.strptime(job["integrated_at"], "%Y-%m-%dT%H:%M:%SZ"))
                if epoch > cutoff:
                    continue
                require(repo.is_dir() and repo.resolve() == repo, "repository missing or redirected")
                receipt = w._receipt_file(state, jid)
                # No legacy override or interrupted-deletion recovery in
                # this new workflow. Those remain separate operator procedures.
                if not receipt.is_file() or receipt.is_symlink():
                    continue
                result.append({"job_id": jid, "repo": str(repo),
                               "integrated_at": job["integrated_at"],
                               "job_sha256": v6.sha256(raw)})
            except (OSError, ValueError, TypeError, KeyError, v6.Hold):
                invalid += 1
    result.sort(key=lambda x: (x["integrated_at"], x["job_id"]))
    return {"candidates": result[:MAX_CANDIDATES],
            "total": len(result), "invalid": invalid,
            "truncated": len(result) > MAX_CANDIDATES}


def choose(report: dict, output, input_) -> dict | None:
    output.write("Exact-job age candidates (NOT permission to delete):\n")
    for number, row in enumerate(report["candidates"], 1):
        # Render paths as escaped data, never terminal-control sequences.
        safe_repo = json.dumps(row["repo"], ensure_ascii=True)
        output.write(f"{number}: {row['job_id']} | {safe_repo} | {row['integrated_at']}\n")
    if report["truncated"]:
        output.write("Only the first 100 age candidates are shown.\n")
    if report["invalid"]:
        output.write(f"Excluded {report['invalid']} invalid metadata records.\n")
    if not report["candidates"]:
        return None
    output.write("Select one number, or press Return to cancel: ")
    output.flush()
    raw = input_.readline(32).strip()
    if not raw:
        return None
    require(re.fullmatch(r"[1-9][0-9]{0,2}", raw) is not None and
            1 <= int(raw) <= len(report["candidates"]), "invalid candidate selection")
    return report["candidates"][int(raw) - 1]


def retire_selected(cfg: dict, state: Path, selected: dict) -> list[dict]:
    jid = selected["job_id"]
    require(ret.JOB_ID.fullmatch(jid) is not None, "invalid selected job")
    root = Path(cfg["allowed_root"])
    repo = Path(selected["repo"])
    require(repo != root and repo.is_relative_to(root) and repo.resolve() == repo and repo.is_dir(),
            "selected repository changed")
    raw = stage._private_evidence_bytes(w.job_path(state, jid), 65536)
    require(v6.sha256(raw) == selected["job_sha256"], "selected metadata changed; review again")
    job = json.loads(raw)
    # The native path never opens an agent-selected transport or shell remote.
    # Local bare remotes remain a disposable-test/recovery CLI concern only.
    remote = job.get("remote_url")
    require(isinstance(remote, str) and re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", remote) is not None,
        "native retirement requires a pinned canonical GitHub remote")
    # Do not set confirm_job: the real controlling terminal must receive the
    # exact typed job ID *after* the existing full preservation inspection.
    args = argparse.Namespace(state_dir=str(state), repo=str(repo), job=jid,
        retention_days=ret.DEFAULT_RETENTION_DAYS, allow_legacy=False,
        delete_remote_branch=False, confirm_job=None, interactive_confirm=True,
        enable_maintenance_gc=True, allowed_root=str(root),
        expected_job_sha256=selected["job_sha256"],
        expected_release_commit=Path(__file__).resolve().parent.name)
    return w.gc_jobs(args)


def main() -> int:
    require(len(sys.argv) == 1, "no caller-supplied arguments or authorisation accepted")
    ret._require_operator(w)
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    release = Path(__file__).resolve().parent
    cfg, state = installed_context(home, release)
    ret._check_quiescent_state(w, state)
    report = candidates(home, Path(cfg["allowed_root"]), state)
    with open("/dev/tty", "w", encoding="utf-8", buffering=1) as output:
        with open("/dev/tty", "r", encoding="utf-8") as input_:
            selected = choose(report, output, input_)
    if selected is None:
        print("No retirement authorised.")
        return 0
    # Recheck release and registration immediately before entering the exact
    # GC gate. GC itself serialises against migration and repeats checks.
    current_cfg, current_state = installed_context(home, release)
    require(current_cfg == cfg and current_state == state, "installed release changed")
    print(json.dumps(retire_selected(cfg, state, selected), sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (v6.Hold, w.WorkspaceError, OSError, ValueError, KeyError) as exc:
        print("RETIREMENT_HOLD: " + str(exc), file=sys.stderr)
        raise SystemExit(3)
