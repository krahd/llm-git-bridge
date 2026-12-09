#!/usr/bin/env python3
"""Independent operator-local console for one exact, preserved workspace.

This is not a trusted mailbox operation and does not unload, restart,
disable or install any service. The existing exact-job GC gate remains
the only deletion mechanism. The independent native application can pass
a locally selected exact review, only as its direct verified child.
The emergency interactive console takes no caller-supplied arguments.
"""
from __future__ import annotations

import argparse
import calendar
import ctypes
from contextlib import contextmanager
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


@contextmanager
def retirement_quiescence(home: Path, state: Path):
    """Called only inside the shared operator mutation guard.

    Retirement requires a positively stopped, exact installed keeper under a
    completed independent pause, not simply an empty launchctl listing.
    Hold the complete kernel lock union throughout preservation and removal.
    """
    import operator_quiescence as q
    release_dir = Path(__file__).resolve().parent
    cfg, actual_state = installed_context(home, release_dir)
    require(actual_state == state, "retirement journal identity changed")
    v6.require_reconciled_runs(home)
    require(not os.path.lexists(q.upgrade_vault(home) / "active"),
            "interrupted upgrade must be reconciled before retirement")
    plan = stage.plan_for(home, cfg, release_dir.name)
    release = v6.verify_release(plan)
    ctl = q.Controller(home, plan, cfg, release, v6.Host())
    ctl.validate_paths()
    intent, events, present = ctl.read_operation()
    require(intent is not None and present and set(events) == {"stop-intent", "stopped"} and
            events["stop-intent"]["pid"] == events["stopped"]["pid"] == intent["initial_pid"],
            "retirement requires a completed exact independent maintenance pause")
    proof = {"nonce": intent["nonce"], "marker_sha256": intent["marker_sha256"],
             "source_commit": plan["release_commit"], "manifest_sha256": release["manifest_sha256"],
             "stop_evidence_sha256": v6.sha256(q.canonical(events))}
    with ctl.unowned_locks():
        def recheck():
            ctl.validate_paths()
            require(ctl.read_operation() == (intent, events, True),
                    "stopped maintenance hold changed")
            report, service = ctl.strict_census()
            require(not service["loaded"] and service["pid"] is None and
                    not report["daemon_processes"],
                    "production owner is still running")
            # The native approval UI is independent of the daemon and may
            # remain open after pause. clean_work rejects actionable or
            # unverifiable approvals; exact checkout handle checks still apply.
            work = ctl.clean_work(report)
            require(not work["queued"], "pending mailbox jobs must be reconciled before retirement")
            require(not os.path.lexists(q.upgrade_vault(home) / "active"),
                    "upgrade intent appeared during retirement")
            return dict(proof)
        recheck()
        yield recheck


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


def _native_parent_path() -> Path:
    require(sys.platform == "darwin", "native retirement requires macOS")
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    call = lib.proc_pidpath
    call.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    call.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)
    parent = os.getppid()
    size = call(parent, buf, len(buf))
    require(0 < size < len(buf) and os.getppid() == parent,
            "cannot identify direct native operator parent")
    return Path(os.fsdecode(buf.value))


def require_native_parent() -> None:
    """Only the verified immutable native controller may use the non-TTY path."""
    require(not any(os.environ.get(k) for k in (
        "CHATGPT_SHELL_BRIDGE_REQUEST_ID", "LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID",
        "LOCAL_EXECUTOR_CALLER_STATE_DIR", "LOCAL_EXECUTOR_CALLER_DRIVE_ROOT_FOLDER_ID",
        "_LOCAL_EXECUTOR_NESTED_VALIDATION")), "mailbox or nested context refused")
    v6.verify_operator_context(v6.Host())
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    release = Path(__file__).resolve().parent
    cfg, _ = installed_context(home, release)
    root = Path(cfg["allowed_root"])
    expected = release / "Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance"
    parent = _native_parent_path()
    require(parent == expected and parent.resolve(strict=True) == expected,
            "direct parent is not the exact native maintenance app")
    stage._operator_owned_directory(home, expected.parent, root)
    manifest = v6.verify_release(stage.plan_for(home, cfg, release.name))["manifest"]
    require(v6.sha256(stage._private_evidence_bytes(expected, 64 << 20)) ==
            manifest.get("maintenance_app_executable_sha256"), "native parent executable changed")


def native_selection(cfg: dict, state: Path, job_id: str, digest: str) -> dict:
    require(ret.JOB_ID.fullmatch(job_id) is not None and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
            "invalid native candidate binding")
    report = candidates(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(), Path(cfg["allowed_root"]), state)
    matches = [r for r in report["candidates"] if r["job_id"] == job_id and r["job_sha256"] == digest]
    require(len(matches) == 1, "selected exact age candidate changed; inspect again")
    return matches[0]


def native_main(argv: list[str]) -> int:
    require_native_parent()
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    release = Path(__file__).resolve().parent
    cfg, state = installed_context(home, release)
    if argv == ["native-list"]:
        report = candidates(home, Path(cfg["allowed_root"]), state)
        try:
            with ret._operator_mutation(w, state, True) as recheck:
                report["quiescence_proof"] = recheck()
            report["quiescent"] = True
        except w.WorkspaceError as exc:
            report["quiescent"] = False
            report["hold"] = str(exc)
        print(json.dumps(report, sort_keys=True))
        return 0
    require(len(argv) in (3, 4) and
            ((argv[0] == "native-preview" and len(argv) == 3) or
             (argv[0] == "native-execute" and len(argv) == 4)),
            "only fixed native retirement actions allowed")
    selected = native_selection(cfg, state, argv[1], argv[2])
    args = selection_args(cfg, state, selected)
    if argv[0] == "native-preview":
        result = ret.native_review(w, args, state)
    else:
        require(re.fullmatch(r"[0-9a-f]{64}", argv[3]) is not None,
                "invalid reviewed preservation fingerprint")
        args.native_review_sha256 = argv[3]
        result = w.gc_jobs(args)
    print(json.dumps(result, sort_keys=True))
    return 0


def selection_args(cfg: dict, state: Path, selected: dict) -> argparse.Namespace:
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
    return args


def retire_selected(cfg: dict, state: Path, selected: dict) -> list[dict]:
    return w.gc_jobs(selection_args(cfg, state, selected))


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("native-list", "native-preview", "native-execute"):
        return native_main(sys.argv[1:])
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
