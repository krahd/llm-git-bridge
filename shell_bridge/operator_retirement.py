#!/usr/bin/env python3
"""Operator-local worktree retirement for the console and verified bridge menu.

The persistent menu may pause and restore the owner under a local standing
policy. The independent native maintenance application can pass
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
import subprocess
import time

import operator_stage as stage
import v6_consolidate as v6
import workspace as w
import workspace_retirement as ret

LAUNCHER = "Retire One Workspace.command"
MAX_RECORDS = 5000
MAX_CANDIDATES = 100
GITHUB_ORIGIN = re.compile(r"(?:https://github\.com/|git@github\.com:)[\w.-]+/[\w.-]+", re.ASCII)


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


def candidates(home: Path, root: Path, state: Path, *, now: float | None = None,
               limit: int = MAX_CANDIDATES, historical=None) -> dict:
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
                if job.get("worktree_released_at") or job.get("retirement_intent"):
                    continue
                digest = v6.sha256(raw)
                selected = (historical or {}).get(jid)
                if job.get("state") != "integrated" or (selected and selected.get("checkout_only")):
                    if selected and digest == selected["job_sha256"] and isinstance(job.get("updated_at"), str):
                        result.append({"job_id": jid, "repo": str(repo),
                                       "updated_at": job["updated_at"], **selected})
                    continue
                epoch = calendar.timegm(time.strptime(job["integrated_at"], "%Y-%m-%dT%H:%M:%SZ"))
                if epoch > cutoff:
                    continue
                require(repo.is_dir() and repo.resolve() == repo, "repository missing or redirected")
                receipt = w._receipt_file(state, jid)
                if not receipt.is_file() or receipt.is_symlink():
                    continue
                result.append({"job_id": jid, "repo": str(repo),
                               "integrated_at": job["integrated_at"], "job_sha256": digest})
            except (OSError, ValueError, TypeError, KeyError, v6.Hold):
                invalid += 1
    result.sort(key=lambda x: (x.get("integrated_at", x.get("updated_at")), x["job_id"]))
    return {"candidates": result[:limit],
            "total": len(result), "invalid": invalid,
            "truncated": len(result) > limit}


def historical_selection_bytes(cfg, jobs, *, allow_idle_duplicates=False):
    """Encode an exact local review list. Does not write, opt in or retire anything."""
    require(type(allow_idle_duplicates) is bool and type(jobs) is dict
            and 0 < len(jobs) <= MAX_CANDIDATES, "invalid historical review list")
    state = Path(cfg["state_dir"])
    for jid, digest in jobs.items():
        require(isinstance(jid, str) and ret.JOB_ID.fullmatch(jid)
                and v6.sha256(ret._state_bytes(w, state, w.job_path(state, jid))) == digest,
                "historical job changed since review")
    return stage._canonical_json({
        "schema": 1, "identity": {k: cfg[k] for k in stage.IDENTITY}, "created": int(time.time()),
        "jobs": jobs, "allow_idle_duplicates": allow_idle_duplicates,
    })


def checkout_selection_bytes(cfg, jobs):
    """Explicit consent for checkout release even without task delivery."""
    doc = json.loads(historical_selection_bytes(cfg, jobs))
    del doc["allow_idle_duplicates"]
    doc["purpose"] = "release_branch_backed_checkout"
    return stage._canonical_json(doc)


def _historical_selection(ctl, *, checkout_only=False):
    """Read a private, time-limited selection. Unlisted unfinished jobs are untouched."""
    import operator_quiescence as q
    filename = "checkout-selection.json" if checkout_only else "historical-selection.json"
    path = stage.operator_parent(ctl.home) / "worktree-maintenance" / filename
    try:
        raw = q.private_read(path, 32768)
    except FileNotFoundError:
        require(not os.path.lexists(path), "invalid historical selection")
        return {}
    doc = json.loads(raw, object_pairs_hook=stage._unique_object)
    flag = "purpose" if checkout_only else "allow_idle_duplicates"
    require(type(doc) is dict and set(doc) == {
        "schema", "identity", "created", "jobs", flag
    } and type(doc["schema"]) is int and doc["schema"] == 1
        and doc["identity"] == {k: ctl.cfg[k] for k in stage.IDENTITY}
        and type(doc["created"]) is int
        and (doc[flag] == "release_branch_backed_checkout" if checkout_only else type(doc[flag]) is bool)
        and type(doc["jobs"]) is dict and 0 < len(doc["jobs"]) <= MAX_CANDIDATES
        and all(ret.JOB_ID.fullmatch(jid) and isinstance(digest, str)
                and re.fullmatch("[a-f0-9]{64}", digest) for jid, digest in doc["jobs"].items()),
        "invalid or mismatched historical selection")
    if not 0 <= time.time() - doc["created"] < 30 * 86400:
        return {}
    return {jid: {"job_sha256": digest, "selection_sha256": v6.sha256(raw),
                  **({"checkout_only": True} if checkout_only else {flag: doc[flag]})}
            for jid, digest in doc["jobs"].items()}


def _historical_proof(job, repo, row, url, *, state=None):
    """Verify direct delivery, never infer it from a side parent of a merge."""
    cp, base = job["last_checkpoint"], job["base_commit"]
    if row.get("checkout_only"):
        reason = "legacy_integration" if job["state"] == "integrated" else "branch_preserved"
    elif cp == base:
        require(row["allow_idle_duplicates"], "idle duplicate release not selected")
        reason = "idle_duplicate"
    else:
        reason = "direct_main_checkpoint"
    require(not os.path.lexists(repo / ".git/info/grafts") and
            w.git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "false",
            "incomplete or altered Git history")
    tip = w._remote_ref(repo, url, "main")
    require(ret.HASH.fullmatch(tip), "unknown GitHub main revision")
    if reason != "branch_preserved" and w.git(
            repo, "cat-file", "-e", tip + "^{commit}", check=False).returncode:
        w.git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
              "--no-auto-maintenance", url, "refs/heads/main")
    w._verify_remote_branch(repo, url, job["branch"], cp)
    if row.get("checkout_only"):
        require(w.git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", base, cp,
                      check=False).returncode == 0, "checkpoint does not preserve recorded base")
    if reason == "legacy_integration":
        ret._integration_evidence(w, state, job, repo, tip, True)
    elif reason != "branch_preserved":
        require(w.git(repo, "merge-base", "--is-ancestor", cp, tip, check=False).returncode == 0,
                "checkpoint absent from GitHub main")
    if reason == "direct_main_checkpoint":
        require(w.git(repo, "merge-base", "--is-ancestor", base, cp, check=False).returncode == 0
                and cp in w.git(repo, "rev-list", "--first-parent", "--max-count=50000", tip).stdout.splitlines()
                and w.git(repo, "rev-parse", base + "^{tree}").stdout.strip() !=
                    w.git(repo, "rev-parse", cp + "^{tree}").stdout.strip(),
                "checkpoint lacks direct delivery on main")
    require(w._remote_ref(repo, url, "main") == tip, "canonical main moved")
    return {"reason": reason, "integration": job["integration_commit"], "previous_state": job["state"],
            "previous_update": job["updated_at"],
            "main": tip, "checkpoint": cp, "selection_sha256": row["selection_sha256"],
            "job_sha256": row["job_sha256"]}


def _historical_admin(job, admin, repo=None):
    """Keep unique reflog entries and recent checkout activity out of automatic cleanup."""
    cutoff = time.time() - ret.HISTORICAL_IDLE_DAYS * 86400
    log = admin / "logs/HEAD"
    for path in (admin / "index", admin / "HEAD", admin / "locked", log):
        require(path.stat().st_mtime <= cutoff, "recent worktree activity")
    require(log.stat().st_size < 1 << 20, "large checkout reflog")
    known = {"0" * 40, job["base_commit"], job["last_checkpoint"]}
    extra = set()
    for entry in log.read_bytes().splitlines():
        pair = entry.split(b" ", 2)
        require(len(pair) == 3, "malformed local reflog")
        extra.update(oid.decode("ascii") for oid in pair[:2])
    if repo is not None and (admin / "ORIG_HEAD").exists():
        extra.add((admin / "ORIG_HEAD").read_text().strip())
    extra -= known
    if extra:
        require(repo is not None and len(extra) <= 64 and all(
            ret.HASH.fullmatch(oid) and w.git(repo, "--no-replace-objects", "merge-base",
                "--is-ancestor", oid, job["last_checkpoint"], check=False).returncode == 0
            for oid in extra), "additional local reflog history")
    # FETCH_HEAD is per-worktree. Preserve its exact text in private audit evidence.
    fetch = admin / "FETCH_HEAD"
    if os.path.lexists(fetch):
        raw = stage._private_evidence_bytes(fetch, 16384)
        require(fetch.stat().st_mtime <= cutoff and all(
            re.fullmatch(rb"[0-9a-f]{40}\t(not-for-merge)?\t[^\n]+", line)
            for line in raw.splitlines()), "recent or unknown fetch metadata")
        return raw.decode("utf-8")
    return None


def _selected_snapshot(state, row):
    if "selection_sha256" in row:
        return ret._historical_snapshot(w, state, row["job_id"], row["repo"],
                                        checkout_only=row.get("checkout_only", False))
    return ret._snapshot(w, state, row["job_id"], row["repo"], ret.DEFAULT_RETENTION_DAYS, False)


def _verified_admin(repo, wt, jid, historical):
    admin = Path(os.fsdecode(ret._git_bytes(wt, "rev-parse", "--absolute-git-dir").strip()))
    require(admin.resolve() == admin and admin.parent == repo / ".git/worktrees"
            and (admin / "commondir").resolve() == admin / "commondir"
            and (admin / "commondir").read_text().strip() == "../.."
            and (wt / ".git").is_file() and not (wt / ".git").is_symlink()
            and (admin / "gitdir").read_text().strip() == str(wt / ".git")
            and (admin / "locked").read_text().strip() == "ChatGPT workspace " + jid,
            "unexpected checkout registration or lock owner")
    allowed = {
        "commondir", "gitdir", "HEAD", "ORIG_HEAD", "COMMIT_EDITMSG",
        "locked", "index", "logs", "refs",
    }
    if historical:
        allowed.add("FETCH_HEAD")
    require(all(not entry.is_symlink() and entry.name in allowed for entry in admin.iterdir())
            and not any(p.is_file() or p.is_symlink() for p in (admin / "refs").rglob("*"))
            and all(p.name == "HEAD" and not p.is_symlink() and p.is_file()
                    for p in (admin / "logs").glob("*")),
            "private worktree data or operation in progress")
    return admin


def _automatic_review(state, root, row, *, stopped):
    """Check one immutable selection. Online preflight never changes repository refs."""
    jid = row["job_id"]
    require(v6.sha256(ret._state_bytes(w, state, w.job_path(state, jid))) == row["job_sha256"],
            "worktree selection changed")
    historical = "selection_sha256" in row
    job, repo, wt = _selected_snapshot(state, row)
    require(not job.get("retirement_intent") and repo.is_relative_to(root)
            and repo != root and (repo / ".git").is_dir() and not (repo / ".git").is_symlink()
            and wt.is_relative_to(root) and wt.resolve() == wt, "ineligible worktree location")
    require(job.get("remote") == "origin" and job.get("target_branch") == "main"
            and GITHUB_ORIGIN.fullmatch(job.get("remote_url", "")), "requires GitHub origin/main")
    if not historical:
        receipt = ret._state_json(w, state, w._receipt_file(state, jid))
        require(receipt.get("legacy_unverified") is False and
                ret.HASH.fullmatch(receipt.get("policy_revision") or "") and
                re.fullmatch("[a-f0-9]{64}", receipt.get("policy_sha256") or ""),
                "verified modern integration receipt required")
    ret._review_git_configuration(w, repo, root)
    ret._review_git_configuration(w, wt, root)
    admin = _verified_admin(repo, wt, jid, historical)
    url = w._fetch_target(job)
    if historical:
        proof = _historical_proof(job, repo, row, url, state=state)
        tip = proof["main"]
        proof["fetch_head"] = _historical_admin(job, admin, repo if row.get("checkout_only") else None)
    else:
        if not stopped:
            stats = ret._check_checkout(w, repo, wt, allowed_root=root, automatic=True)
        if stopped:
            tip = ret._check_remote(w, state, job, repo, False, allowed_root=root)
        else:
            w._verify_remote_branch(repo, url, job["branch"], job["last_remote_checkpoint"])
            tip = w._remote_ref(repo, url, "main")
        commit = job["integration_commit"]
        message = w.git(repo, "show", "-s", "--format=%B", commit).stdout.splitlines()
        require("Bridge-Policy-Revision: " + receipt["policy_revision"] in message
                and "Bridge-Policy-SHA256: " + receipt["policy_sha256"] in message
                and w.git(repo, "rev-parse", commit + "^{tree}").stdout.strip() ==
                receipt.get("candidate_tree"), "integration policy or tree mismatch")
    if stopped or historical:
        cache = {} if row.get("checkout_only") else None
        stats = ret._check_checkout(w, repo, wt, allowed_root=root, automatic=True,
                                    historical=historical, cache=cache)
        if cache:
            proof["cache_sha256"] = v6.sha256(stage._canonical_json(cache))
    if stopped and historical:
        w._verify_remote_branch(repo, url, job["branch"], proof["checkpoint"])
        w._verify_remote_branch(repo, url, "main", tip)
    ret._check_handles(w, wt)
    ret._check_handles(w, admin)
    identity = ret._review_identity(w, state, job, repo, wt, stats, tip, root)
    if historical:
        identity["historical_release"] = proof
    return job, repo, wt, stats, identity


def _resume_own_pause(ctl, nonce):
    """Retry read-only health probes, never replay a service mutation."""
    def ready():
        try:
            intent, _, _ = ctl.read_operation()
            if not intent or intent["nonce"] != nonce:
                return False
            ctl.inspect("resume")
            return True
        except (OSError, ValueError, v6.Hold):
            return False
    v6.wait_until(ctl.host, ready, v6.HEALTH_WAIT_SECONDS, "cleanup resume review")
    review = ctl.inspect("resume")
    require(review["intent"]["nonce"] == nonce, "maintenance hold changed")
    ctl.execute("resume", review["fingerprint"])


def _with_idle_pause(ctl, action):
    """The operator guard is held by the verified menu controller throughout."""
    require(not ctl.clean_work(ctl.strict_census()[0])["queued"], "work queued")
    review = ctl.inspect("pause")
    require(review["step"] == "hold", "maintenance already underway")
    hold = ctl.execute("pause", review["fingerprint"])
    try:
        def drained():
            try:
                return ctl.owner(hold_intent, True)[1] == "drained"
            except v6.Hold:
                return False
        hold_intent, _, present = ctl.read_operation()
        require(present and hold_intent and hold_intent["nonce"] == hold["nonce"],
                "cleanup hold changed")
        v6.wait_until(ctl.host, drained, v6.HEALTH_WAIT_SECONDS, "cleanup drain")
        stop = ctl.inspect("pause")
        require(stop["step"] == "stop" and stop["intent"] == hold_intent
                and not stop["work"]["queued"], "work arrived or maintenance changed")
        ctl.execute("pause", stop["fingerprint"])
        with retirement_quiescence(ctl.home, ctl.state) as recheck:
            return action(recheck)
    finally:
        _resume_own_pause(ctl, hold["nonce"])


def _archive_inventory(repo, wt, job):
    """Fingerprint a small unregistered remainder. Never run Git inside it."""
    import stat
    import hashlib

    cp = job["last_checkpoint"]
    admin = repo / ".git/worktrees" / job["job_id"]
    require(not os.path.lexists(admin), "worktree administration still present")
    tree = {}
    for entry in ret._git_bytes(repo, "ls-tree", "-rz", cp).split(b"\0"):
        if entry:
            header, name = entry.split(b"\t", 1)
            mode, kind, oid = header.split()
            if kind == b"blob" and mode in (b"100644", b"100755"):
                tree[os.fsdecode(name)] = (mode, oid)
    entries = {}
    total = 0
    device = wt.lstat().st_dev

    def visit(path):
        nonlocal total
        info = path.lstat()
        name = str(path.relative_to(wt))
        require(len(entries) < 512 and info.st_dev == device and info.st_uid == os.getuid()
                and not info.st_mode & 0o022, "unsafe or excessive recovery data")
        stamp = [info.st_ino, info.st_mode, info.st_mtime_ns]
        entries[name] = stamp
        if stat.S_ISDIR(info.st_mode):
            require(path.name.lower() != ".git" and len(path.relative_to(wt).parts) < 32,
                    "nested repository or excessive depth")
            for child in path.iterdir():
                visit(child)
            return
        total += info.st_size
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and total <= 8 << 20,
                "unexpected recovery file")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(info.st_size + 1)
            require(os.path.samestat(info, os.fstat(fd)) and len(data) == info.st_size,
                    "recovery file changed")
        stamp.append(v6.sha256(data))
        if name == ".git":
            require(data == os.fsencode(f"gitdir: {admin}\n"), "unexpected Git pointer")
        elif path.name == ".DS_Store":
            require(data.startswith(b"\x00\x00\x00\x01Bud1"), "unknown Finder data")
            # Rename preserves Finder metadata and macOS provenance in place.
            # Keep the stricter existing deletion path unchanged.
            if sys.platform == "darwin":
                attrs = ret._bytes(["/usr/bin/xattr", str(path)]).splitlines()
                require(set(attrs) <= {b"com.apple.FinderInfo", b"com.apple.provenance"},
                        "unknown Finder attributes")
                stamp.append(sorted(os.fsdecode(a) for a in attrs))
            else:
                ret._safe_finder_xattrs(w, path)
        else:
            blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest().encode()
            mode = b"100755" if info.st_mode & 0o100 else b"100644"
            require(tree.get(name) == (mode, blob), "unique recovery content")
    visit(wt)
    require(".git" in entries, "missing Git pointer")
    return v6.sha256(stage._canonical_json(entries))


def _archive_review(ctl, jid, *, online):
    """Only a reviewed historical intent whose Git registration is already gone."""
    job = ret._load_exact_job(w, ctl.state, jid)
    intent = job["retirement_intent"]
    identity = intent["review_identity"]
    proof = identity["historical_release"]
    checkout_only = proof["reason"] == "branch_preserved"
    row = _historical_selection(ctl, checkout_only=checkout_only).get(jid)
    require(row is not None, "historical selection expired or revoked")
    states = ("active", "ready")
    if checkout_only:
        states += ("interrupted", "conflicted", "failed")
    original = dict(job, updated_at=proof["previous_update"])
    del original["retirement_intent"]
    saved = (json.dumps(original, indent=2, sort_keys=True) + "\n").encode()
    cp = job["last_checkpoint"]
    require(proof["selection_sha256"] == row["selection_sha256"]
            and proof["job_sha256"] == row["job_sha256"] == v6.sha256(saved)
            and job["state"] == proof["previous_state"] and job["state"] in states
            and not job.get("worktree_released_at") and job["integration_commit"] is None
            and not os.path.lexists(w._receipt_file(ctl.state, jid))
            and intent["job_id"] == jid and intent["integration_commit"] is None
            and ret.HASH.fullmatch(cp) and cp == intent["checkpoint"] == proof["checkpoint"]
            and job["branch"] == w.JOB_BRANCH_PREFIX + jid and job["target_branch"] == "main"
            and job["remote"] == "origin" and GITHUB_ORIGIN.fullmatch(job["remote_url"]),
            "interrupted job identity changed")
    repo, wt = Path(job["repo"]), Path(job["worktree"])
    require(repo.is_relative_to(ctl.root) and repo != ctl.root and repo.resolve(strict=True) == repo
            and (repo / ".git").is_dir() and not (repo / ".git").is_symlink()
            and repo.samefile(w.repo_root(repo)) and w.repo_id(repo) == job["repo_id"]
            and wt == repo.parent / ".worktrees" / job["repo_id"] / jid
            and wt.resolve(strict=True) == wt and wt.is_dir()
            and wt.stat().st_ino == identity["worktree_inode"]
            and wt.stat().st_dev == identity["worktree_device"], "recovery directory changed")
    ret._review_git_configuration(w, repo, ctl.root)
    require(w.git(repo, "rev-parse", "refs/heads/" + job["branch"]).stdout.strip() == cp,
            "recovery branch changed")
    records = ret._git_bytes(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
    require(os.fsencode("worktree " + str(wt)) not in records
            and os.fsencode("branch refs/heads/" + job["branch"]) not in records,
            "worktree still registered")
    if online:
        fresh = _historical_proof(original, repo, row, w._fetch_target(job))
        require(fresh["reason"] == proof["reason"], "delivery evidence changed")
    digest = _archive_inventory(repo, wt, job)
    ret._check_handles(w, wt)
    return {"job_id": jid, "inventory": digest, "job_sha256": v6.sha256(
        ret._state_bytes(w, ctl.state, w.job_path(ctl.state, jid)))}


def archive_selection_bytes(ctl, jid):
    """Encode a separate one-day local archive approval. Never authorizes deletion."""
    return stage._canonical_json(dict(_archive_review(ctl, jid, online=True),
                                     created=int(time.time()), schema=1))


def _archive_selection(ctl):
    import operator_quiescence as q
    path = stage.operator_parent(ctl.home) / "worktree-maintenance/archive-selection.json"
    try:
        raw = q.private_read(path, 4096)
    except FileNotFoundError:
        require(not os.path.lexists(path), "invalid archive review")
        return None
    data = json.loads(raw, object_pairs_hook=stage._unique_object)
    require(type(data) is dict and set(data) == {"created", "schema", "job_id", "inventory", "job_sha256"}
            and type(data["created"]) is int and data["schema"] == 1
            and ret.JOB_ID.fullmatch(data["job_id"]), "invalid archive selection")
    jid = data["job_id"]
    if not 0 <= time.time() - data["created"] < 86400 or (
            jid not in _historical_selection(ctl)
            and jid not in _historical_selection(ctl, checkout_only=True)):
        return None
    job = ret._load_exact_job(w, ctl.state, jid)
    if job.get("worktree_released_at") or not job.get("retirement_intent"):
        return None
    return data


def _archive_pass(ctl, authorize, approval):
    """Move the entire folder once into private custody. Never retry Git removal."""
    import operator_quiescence as q
    jid = approval["job_id"]
    def check(online):
        review = _archive_review(ctl, jid, online=online)
        require(all(approval[k] == v for k, v in review.items()), "archive review changed")
        authorize()
        require(_archive_selection(ctl) == approval, "archive approval revoked")
    with ret._retirement_job_lock(w, ctl.state, jid):
        check(True)
        def archive(recheck):
            check(True)
            hold = recheck()
            job = ret._load_exact_job(w, ctl.state, jid)
            wt = Path(job["worktree"])
            root = stage.operator_parent(ctl.home) / "worktree-maintenance"
            stage._operator_owned_directory(ctl.home, root, ctl.root, private_leaf=True)
            dest = root / ("archive-" + approval["job_sha256"])
            require(root.stat().st_dev == wt.stat().st_dev and not os.path.lexists(dest),
                    "archive path unavailable or already attempted")
            ret._check_quiescent_state(w, ctl.state)
            check(False)
            dest.mkdir(mode=0o700)
            q.create_private(dest / "review.json", stage._canonical_json(
                {"job": job, "approval": approval, "hold": hold}))
            v6._fsync_dir(root)
            target = dest / "checkout"
            wt.rename(target)
            v6._fsync_dir(wt.parent)
            v6._fsync_dir(dest)
            require(not os.path.lexists(wt) and _archive_inventory(
                Path(job["repo"]), target, job) == approval["inventory"],
                "archive needs operator inspection")
            intent = job.pop("retirement_intent")
            job.update(state="retired", worktree_released_at=w.now_iso(), gc_remote_deleted=False,
                       retirement_audit={"historical_release": intent["review_identity"]["historical_release"],
                                         "recovery_directory": str(dest), "inventory": approval["inventory"],
                                         "volume_measurement": {"status": "unavailable"}})
            w.save_job(ctl.state, job)
        _with_idle_pause(ctl, archive)
    return {"summary": "Archived interrupted checkout " + jid}


def _save_cache(ctl, cache, proof):
    """Keep an exact, private, content-addressed copy before releasing the checkout."""
    import operator_quiescence as q
    raw = stage._canonical_json(cache)
    digest = v6.sha256(raw)
    require(digest == proof.get("cache_sha256"), "bytecode archive evidence changed")
    root = stage.operator_parent(ctl.home) / "worktree-maintenance"
    stage._operator_owned_directory(ctl.home, root, ctl.root, private_leaf=True)
    dest = root / ("bytecode-" + digest + ".json")
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass  # A prior interrupted archive must match exactly. Never overwrite it.
    else:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        v6._fsync_dir(root)
    require(q.private_read(dest, 5 * 1024 * 1024) == raw, "bytecode archive mismatch")



# Separate exact grants for preserving local work. Ordinary retirement can
# never select these paths or infer permission from a GitHub branch alone.
def _custody_root(ctl):
    folder = stage.operator_parent(ctl.home) / "worktree-maintenance"
    stage._operator_owned_directory(ctl.home, folder, ctl.root, private_leaf=True)
    return folder


def _snapshot_id(value):
    return v6.sha256(stage._canonical_json(value))


def _custody_admin(repo, wt, job, *, moved=False):
    """Identify the exact live linked checkout and preserve per-worktree Git data."""
    import stat
    pointer = wt / ".git"
    require(pointer.is_file() and not pointer.is_symlink() and pointer.stat().st_size < 4096,
            "not a linked checkout")
    if moved:
        original = Path(job["repo"]) / ".git/worktrees" / job["job_id"]
        admin = repo / ".git/worktrees" / job["job_id"]
        require(not os.path.lexists(job["repo"]) and not os.path.lexists(admin / "config.worktree"),
                "old repository reappeared or checkout-specific configuration")
    else:
        admin = original = Path(os.fsdecode(ret._git_bytes(wt, "rev-parse", "--absolute-git-dir").strip()))
    require(admin.resolve(strict=True) == admin and admin.parent.samefile(repo / ".git/worktrees")
            and pointer.read_bytes() == os.fsencode(f"gitdir: {original}\n"),
            "mismatched linked checkout pointer")
    allowed = {"HEAD", "index", "gitdir", "commondir", "ORIG_HEAD", "logs/HEAD",
               "FETCH_HEAD", "COMMIT_EDITMSG", "locked"}
    saved = {}
    for item in admin.rglob("*"):
        info = item.lstat()
        name = str(item.relative_to(admin))
        if stat.S_ISDIR(info.st_mode):
            require(name in ("logs", "refs", "refs/worktree"), "private Git operation or refs")
            continue
        require(name in allowed and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and info.st_uid == os.getuid() and not info.st_mode & 0o022 and info.st_size < 16 << 20,
                "unsafe Git metadata or operation in progress")
        require(info.st_mtime <= time.time() - ret.HISTORICAL_IDLE_DAYS * 86400,
                "recent Git activity")
        saved[name] = item.read_bytes()
    require(saved.get("gitdir") == os.fsencode(str(pointer) + "\n")
            and saved.get("commondir") == b"../..\n" and "index" in saved
            and "logs/HEAD" in saved and "HEAD" in saved, "incomplete linked Git metadata")
    if job:
        require(saved.get("locked", b"").strip() == os.fsencode("ChatGPT workspace " + job["job_id"]),
                "worktree lock ownership changed")
    else:
        require("locked" not in saved, "unattributed or foreign lock")
    return admin, saved


def _custody_registration(repo, wt, head, branch):
    listing = ret._git_bytes(repo, "worktree", "list", "--porcelain", "-z")
    rows = [block.split(b"\0") for block in listing.split(b"\0\0") if block]
    path = os.fsencode("worktree " + str(wt))
    matches = [r for r in rows[1:] if r[0] == path]
    wanted = os.fsencode("branch " + branch) if branch else b"detached"
    require(len(matches) == 1 and os.fsencode("HEAD " + head) in matches[0]
            and wanted in matches[0] and rows[0][0] != path,
            "worktree registration mismatch")
    # A second linked checkout inside this path must never move with it.
    require(not any(Path(os.fsdecode(r[0][9:])).is_relative_to(wt) for r in rows
                    if r[0] != path), "nested registered checkout")
    return listing


def _custody_job(ctl, repo, wt, jid, head, branch, *, moved=False):
    if not jid:
        require(not branch.startswith("refs/heads/" + w.JOB_BRANCH_PREFIX)
                and not os.path.lexists(w.job_path(ctl.state, wt.name))
                and (any(part in (".worktrees", ".tmp-worktrees", ".chatgpt-worktrees",
                                  ".bridge-worktrees", ".qr-worktrees", ".workspace-tmp", ".local")
                         for part in wt.relative_to(ctl.root).parts[:-1])
                     or wt.name.startswith(".chatgpt-")),
                "no attributable scratch checkout")
        return None, None
    require(ret.JOB_ID.fullmatch(jid), "invalid checkout job")
    raw = ret._state_bytes(w, ctl.state, w.job_path(ctl.state, jid))
    job = ret._load_exact_job(w, ctl.state, jid)
    recorded = Path(job["repo"])
    if moved:
        require(recorded == ctl.root / repo.name and repo == ctl.root / "projects" / repo.name
                and not os.path.lexists(recorded) and job["state"] == "integrated"
                and wt == recorded.parent / ".worktrees" / job["repo_id"] / jid
                and job["last_checkpoint"] == job["last_remote_checkpoint"] == head
                and v6.sha256(os.fsencode(recorded) + b"\0" + job["remote_url"].encode())[:16]
                == job["repo_id"], "unverified repository relocation")
    else:
        require(recorded.samefile(repo) and recorded.resolve() == recorded
                and w.repo_id(recorded) == job["repo_id"], "inconsistent saved job, branch or repository")
    require(job["schema"] == 1 and job.get("state") in (
        "active", "interrupted", "ready", "conflicted", "failed", "integrated")
        and job["job_id"] == jid and job["worktree"] == str(wt)
        and (wt == Path(job["repo"]).parent / ".worktrees" / job["repo_id"] / jid
             or wt == ctl.root / ".worktrees" / jid
             or wt.parent == repo / ".chatgpt-worktrees")
        and job["remote"] == "origin" and job["target_branch"] == "main"
        and job["branch"] == w.JOB_BRANCH_PREFIX + jid and branch == "refs/heads/" + job["branch"]
        and not any(k in job for k in ("retirement_intent", "retirement_audit", "worktree_released_at")),
        "inconsistent saved job, branch or repository")
    cutoff = time.time() - ret.HISTORICAL_IDLE_DAYS * 86400
    created, updated = (calendar.timegm(time.strptime(job[k], "%Y-%m-%dT%H:%M:%SZ"))
                        for k in ("created_at", "updated_at"))
    require(created <= updated <= cutoff, "job still inside retention")
    for key in ("base_commit", "last_checkpoint", "last_remote_checkpoint"):
        oid = job.get(key)
        if key == "last_remote_checkpoint" and oid is None:
            continue
        require(ret.HASH.fullmatch(oid or "") and w.git(repo, "merge-base", "--is-ancestor",
                oid, head, check=False).returncode == 0, "checkout does not preserve recorded history")
    return job, v6.sha256(raw)


def _custody_remote(repo, url, head, branch, proof=None):
    require(GITHUB_ORIGIN.fullmatch(url) and w.remote_url(repo, "origin") == url,
            "unverified GitHub origin")
    remote = w.git(repo, "ls-remote", "--heads", url).stdout.splitlines()
    heads = {ref: oid for oid, ref in (line.split("\t") for line in remote)}
    require("refs/heads/main" in heads and all(ret.HASH.fullmatch(x) for x in heads.values()),
            "incomplete GitHub heads")
    if proof:
        require(heads.get(branch) == proof["checkpoint"] and heads.get(proof["ref"]) == head,
                "reviewed GitHub branch or recovery tip moved")
        return proof["ref"]
    if branch and branch in heads:
        require(heads[branch] == head, "published branch moved")
        return branch
    if head in heads.values():
        return min(k for k, v in heads.items() if v == head)
    # Detached temporary checkouts often predate the current main tip. Match
    # an actual live descendant by object identity, never a stale remote alias.
    descendants = set(w.git(repo, "for-each-ref", "--contains", head,
                            "--format=%(objectname)", "refs/heads", "refs/remotes").stdout.splitlines())
    for name, tip in sorted(heads.items()):
        if tip in descendants and w.git(repo, "merge-base", "--is-ancestor", head, tip,
                                        check=False).returncode == 0:
            return name
    raise v6.Hold("no live GitHub copy of checkout commit")


def _archive_ref(name, branch):
    return type(name) is str and re.fullmatch("refs/heads/archive/recovery-[0-9]{8}/" +
                                               re.escape(branch), name)


def custody_review(ctl, repo, wt, jid, *, online=True, exception=None, archive_ref=None):
    """Read-only exact-path review. Neither registration nor job record grants consent."""
    require(all(p.is_absolute() and p != ctl.root and p.is_relative_to(ctl.root)
                and p.resolve(strict=True) == p and p.is_dir() and p.stat().st_uid == os.getuid()
                for p in (repo, wt)) and not repo.is_relative_to(wt)
            and (repo / ".git").is_dir() and (repo / ".git").resolve() == repo / ".git"
            and not wt.is_relative_to(repo / ".git") and wt.stat().st_dev == _custody_root(ctl).stat().st_dev,
            "outside managed root, redirected path or different volume")
    require(exception in (None, "relocated", "archived") and (not exception or jid),
            "invalid preservation review")
    moved = exception == "relocated"
    config = [ret._review_git_configuration(w, p, ctl.root) for p in ((repo,) if moved else (repo, wt))]
    require(not os.path.lexists(repo / ".git/info/grafts")
            and (repo / ".git/objects").resolve() == repo / ".git/objects"
            and not os.path.lexists(repo / ".git/objects/info/alternates")
            and w.git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "false"
            and repo.samefile(w.repo_root(repo)), "incomplete or redirected repository")
    directory, args = wt, []
    if moved:
        require(ret.JOB_ID.fullmatch(jid) and wt.name == jid, "invalid moved job")
        actual = repo / ".git/worktrees" / jid
        require(actual.resolve(strict=True) == actual and (actual / "commondir").read_bytes() == b"../..\n"
                and not os.path.lexists(actual / "config.worktree")
                and (actual / "gitdir").read_bytes() == os.fsencode(str(wt / ".git") + "\n"),
                "invalid moved registration")
        directory, args = repo, ["--git-dir=" + str(actual), "--work-tree=" + str(wt)]
    head = w.git(directory, *args, "rev-parse", "HEAD^{commit}").stdout.strip()
    ref = w.git(directory, *args, "symbolic-ref", "-q", "HEAD", check=False)
    branch = ref.stdout.strip()
    require(ret.HASH.fullmatch(head) and ((ref.returncode == 1 and not branch) or (
        ref.returncode == 0 and branch.startswith("refs/heads/") and
        branch not in ("refs/heads/main", "refs/heads/master") and
        w.git(repo, "rev-parse", branch).stdout.strip() == head)), "ambiguous checkout branch")
    job, job_sha = _custody_job(ctl, repo, wt, jid, head, branch, moved=moved)
    admin, saved = _custody_admin(repo, wt, job, moved=moved)
    _custody_registration(repo, wt, head, branch)
    url = w._fetch_target(dict(job, repo=str(repo)) if moved else job) if job else w.remote_url(repo, "origin")
    proof = None
    if exception:
        cp = job["last_checkpoint"]
        require(cp == job["last_remote_checkpoint"] and ret.HASH.fullmatch(cp)
                and saved["HEAD"] == os.fsencode("ref: " + branch + "\n"),
                "checkpoint or symbolic HEAD changed")
        if not moved:
            parents = w.git(repo, "rev-list", "--parents", "-1", head).stdout.split()
            require(_archive_ref(archive_ref, job["branch"]) and job["state"] == "interrupted"
                    and parents == [head, cp], "not a single archived child")
        proof = {"kind": exception, "checkpoint": cp, "repo_id": w.repo_id(repo),
                 "ref": branch if moved else archive_ref}
    require(GITHUB_ORIGIN.fullmatch(url), "not a GitHub repository")
    if online:
        _custody_remote(repo, url, head, branch, proof)
    # A private ref protects detached HEAD and otherwise unreachable reflog tips.
    pins = {head}
    for entry in saved["logs/HEAD"].splitlines():
        fields = entry.split(b" ", 2)
        require(len(fields) == 3, "invalid checkout reflog")
        pins.update(x.decode("ascii") for x in fields[:2])
    if "ORIG_HEAD" in saved:
        pins.add(saved["ORIG_HEAD"].decode("ascii").strip())
    for entry in saved.get("FETCH_HEAD", b"").splitlines():
        pins.add(entry.split(b"\t", 1)[0].decode("ascii"))
    pins.discard("0" * 40)
    require(len(pins) <= 256 and all(ret.HASH.fullmatch(x) for x in pins),
            "invalid or oversized checkout history")
    types = ret._git_bytes(repo, "cat-file", "--batch-check=%(objecttype)",
                          input_data="".join(x + "\n" for x in sorted(pins)).encode())
    require(types.splitlines() == [b"commit"] * len(pins), "unavailable checkout history")
    tree = {}
    for line in ret._git_bytes(repo, "ls-tree", "-rz", head).split(b"\0"):
        if line:
            header, path = line.split(b"\t", 1)
            tree[path] = header.split()[2]
    staged = set()
    if exception:
        committed = {line.split(b"\t", 1)[1]: line.split(b"\t", 1)[0].split()[::2]
                     for line in ret._git_bytes(repo, "ls-tree", "-rz", head).split(b"\0") if line}
        indexed = ret._git_bytes(directory, *args, "ls-files", "--stage", "-z")
        require(all(entry.startswith(b"H ") for entry in
                    ret._git_bytes(directory, *args, "ls-files", "-v", "-z").split(b"\0") if entry)
                and [line.split(b"\t", 1)[1] for line in indexed.split(b"\0") if line] == list(committed)
                and all(line.split(b"\t", 1)[0].split() == committed[line.split(b"\t", 1)[1]] + [b"0"]
                        for line in indexed.split(b"\0") if line), "reviewed index differs from commit")
    for line in ret._git_bytes(directory, *args, "ls-files", "--stage", "-z").split(b"\0"):
        if not line:
            continue
        header, path = line.split(b"\t", 1)
        mode, oid, stage_no = header.split()
        if mode == b"160000" and stage_no == b"0" and tree.get(path) == oid:
            sub = wt / os.fsdecode(path)
            require(sub.resolve() == sub and sub.is_dir() and not any(sub.iterdir()),
                    "populated submodule")
            continue
        require(stage_no == b"0" and mode in (b"100644", b"100755", b"120000"),
                "unmerged index or submodule")
        if tree.get(path) != oid:
            staged.add(oid.decode("ascii"))
    require(len(staged) <= 1024, "large staged data set")
    objects = {}
    total = 0
    for oid, raw in ret._object_bytes(w, repo, staged, 32 << 20):
        total += len(raw)
        require(total <= 128 << 20, "large staged payload")
        objects[oid] = raw
    require(objects.keys() == staged, "oversized staged object")
    inventory = ret.preservation_inventory(w, repo, wt, head)
    require(inventory["newest_ns"] <= (time.time() - ret.HISTORICAL_IDLE_DAYS * 86400) * 1e9,
            "recent checkout content")
    require(any(row[0] in ("git", "lfs") for row in inventory["paths"].values()),
            "no verified duplicate files to release")
    key = {"repo": str(repo), "worktree": str(wt), "job_id": jid, "head": head, "branch": branch,
           "url": url, "config": config, "job_sha256": job_sha, "pins": sorted(pins),
           "admin": str(admin), "metadata": {k: v6.sha256(v) for k, v in saved.items()},
           "objects": {k: v6.sha256(v) for k, v in objects.items()},
           "inventory": _snapshot_id(inventory),
           "nodes": [[p.stat().st_dev, p.stat().st_ino] for p in (repo, wt, admin)]}
    if proof:
        require(not inventory["missing"] and not staged and not any(
                item[0] == "link" for item in inventory["paths"].values()),
                "special preservation requires complete tracked content")
        key["delivery"] = proof
    return key, inventory, job, saved, objects



def custody_selection_bytes(cfg, rows):
    """Encode reviewed local snapshots only. The ordinary grant cannot enable this."""
    doc = {"schema": 1, "purpose": "preserve_local_checkout", "created": int(time.time()),
           "identity": {k: cfg[k] for k in stage.IDENTITY}, "rows": rows}
    raw = stage._canonical_json(doc)
    require(len(raw) < 65536, "preservation list too large")
    _validate_custody(doc, cfg)
    return raw


def _validate_custody(doc, cfg):
    require(type(doc) is dict and set(doc) == {"schema", "purpose", "created", "identity", "rows"}
            and type(doc["schema"]) is int and doc["schema"] == 1
            and doc["purpose"] == "preserve_local_checkout" and type(doc["created"]) is int
            and doc["identity"] == {k: cfg[k] for k in stage.IDENTITY}
            and type(doc["rows"]) is list and 0 < len(doc["rows"]) <= MAX_CANDIDATES,
            "invalid preservation grant")
    seen = set()
    for row in doc["rows"]:
        require(type(row) is dict and set(row) - {"handover", "retained_inventory"} == {"repo", "worktree", "job_id", "snapshot"}
                and ("retained_inventory" not in row or ("handover" in row and
                     re.fullmatch("[0-9a-f]{64}", row["retained_inventory"])))
                and ("handover" not in row or (row["job_id"] and
                     re.fullmatch("[0-9a-f]{64}", row["handover"])))
                and all(type(row[k]) is str and Path(row[k]).is_absolute()
                        and ".." not in Path(row[k]).parts for k in ("worktree", "repo"))
                and (row["job_id"] is None or ret.JOB_ID.fullmatch(row["job_id"]))
                and re.fullmatch("[0-9a-f]{64}", row["snapshot"])
                and row["worktree"] not in seen, "invalid exact checkout selection")
        seen.add(row["worktree"])


def _custody_selection(ctl):
    import operator_quiescence as q
    path = stage.operator_parent(ctl.home) / "worktree-maintenance/preservation-selection.json"
    if not os.path.lexists(path):
        return []
    _custody_root(ctl)
    raw = q.private_read(path, 65536)
    doc = json.loads(raw, object_pairs_hook=stage._unique_object)
    _validate_custody(doc, ctl.cfg)
    if not 0 <= time.time() - doc["created"] < 30 * 86400:
        return []
    return [dict(row, approval=v6.sha256(raw)) for row in doc["rows"]]


def _custody_write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    v6._fsync_dir(path.parent)
    require(path.read_bytes() == data, "private recovery copy mismatch")


def _custody_save(folder, review, hold, row):
    key, inventory, job, saved, objects = review
    folder.mkdir(mode=0o700)
    v6._fsync_dir(folder.parent)
    _custody_write(folder / "intent.json", stage._canonical_json(
        {"evidence": key, "job": job, "grant": row, "hold": hold}))
    _custody_write(folder / "inventory.json", stage._canonical_json(inventory))
    for group, files in (("metadata", saved), ("objects", objects)):
        dest = folder / group
        dest.mkdir(mode=0o700)
        for name, data in files.items():
            # Metadata names are allowlisted. Staged object names are Git IDs.
            _custody_write(dest / name.replace("/", "-"), data)
        v6._fsync_dir(dest)
    v6._fsync_dir(folder)


def _custody_release(ctl, folder, review, row, hold, confirm):
    import operator_quiescence as q
    key, inventory, job, saved, _ = review
    repo, wt, admin = (Path(key[k]) for k in ("repo", "worktree", "admin"))
    head, branch = key["head"], key["branch"]
    before = ret._volume_available(wt.parent)
    _custody_save(folder, review, hold, row)
    # Create only new private local references. No existing or remote ref is updated.
    prefix = "refs/bridge-recovery/" + row["snapshot"] + "/"
    independent = w.git(repo, "merge-base", "--independent", *key["pins"]).stdout.splitlines()
    keep = sorted({head, *independent})
    require(keep and set(keep) <= set(key["pins"]), "invalid recovery history")
    batch = "".join(f"create {prefix}{oid} {oid}\n" for oid in keep)
    ret._git_bytes(repo, "update-ref", "--stdin", input_data=batch.encode("ascii"))
    proof = key.get("delivery")
    _custody_remote(repo, key["url"], head, branch, proof)
    moved = bool(proof and proof["kind"] == "relocated")
    require(_custody_admin(repo, wt, job, moved=moved) == (admin, saved),
            "Git state changed before preservation")
    _custody_registration(repo, wt, head, branch)
    ret._check_handles(w, wt)
    ret._check_handles(w, admin)
    ret._check_quiescent_state(w, ctl.state)
    confirm()
    if job:
        require(v6.sha256(ret._state_bytes(w, ctl.state, w.job_path(ctl.state, job["job_id"])))
                == key["job_sha256"], "job changed before preservation")
        job["retirement_intent"] = {"job_id": job["job_id"], "preservation": row["snapshot"],
                                    "directory": str(folder), "created_at": w.now_iso()}
        w.save_job(ctl.state, job)
    # Move every byte before unregistering. Preserve all additions, deletions,
    # modes, symlinks and staged versions. Never force a dirty Git removal.
    checkout = folder / "files"
    require(not os.path.lexists(checkout) and wt.resolve() == wt
            and [wt.stat().st_dev, wt.stat().st_ino] == key["nodes"][1], "checkout replaced")
    wt.rename(checkout)
    v6._fsync_dir(wt.parent)
    v6._fsync_dir(folder)
    _finish_handover(ctl, folder, review, row, hold, confirm, before)


def _same_admin_parent(repo, admin):
    """The exact Git paths may differ in case on a case-insensitive volume."""
    expected = repo / ".git/worktrees"
    actual = admin.parent
    return (str(actual).casefold() == str(expected).casefold()
            and expected.resolve(strict=True) == expected
            and actual.resolve(strict=True) == actual
            and actual.is_dir() and actual.samefile(expected))


def _handover_review(ctl, folder, row):
    """Review a separately selected, still-locked handover before any Git removal."""
    import operator_quiescence as q
    stage._operator_owned_directory(ctl.home, folder, ctl.root, private_leaf=True)
    require(not any(os.path.lexists(folder / f) for f in (
        "complete.json", "git-pointer", "reconciliation.json")), "prior registration decision")
    raw = q.private_read(folder / "intent.json", 2 << 20)
    jid = row["job_id"]
    live = ret._state_bytes(w, ctl.state, w.job_path(ctl.state, jid))
    require(_snapshot_id([v6.sha256(raw), v6.sha256(live)]) == row["handover"],
            "handover record or pending job changed")
    record = json.loads(raw, object_pairs_hook=stage._unique_object)
    key, original = record["evidence"], record["job"]
    require(_snapshot_id(key) == row["snapshot"] and all(
        record["grant"][k] == row[k] for k in ("snapshot", "repo", "worktree", "job_id"))
        and all(key[k] == row[k] for k in ("repo", "worktree", "job_id"))
        and original["job_id"] == jid and original["worktree"] == row["worktree"]
        and v6.sha256((json.dumps(original, indent=2, sort_keys=True) + "\n").encode())
        == key["job_sha256"], "original handover does not match selection")
    job = json.loads(live, object_pairs_hook=stage._unique_object)
    pending = job["retirement_intent"]
    require(pending == dict(job_id=jid, preservation=row["snapshot"], directory=str(folder),
                            created_at=pending["created_at"])
            and job == dict(original, updated_at=job["updated_at"], retirement_intent=pending),
            "unexpected pending job")
    repo, wt, admin = (Path(key[k]) for k in ("repo", "worktree", "admin"))
    checkout = folder / "files"
    head, branch = key["head"], key["branch"]
    require(not os.path.lexists(wt) and wt.parent.resolve(strict=True) == wt.parent
            and wt.is_relative_to(ctl.root) and repo.is_relative_to(ctl.root)
            and repo.samefile(original["repo"]) and branch == "refs/heads/" + w.JOB_BRANCH_PREFIX + jid
            and all(p.resolve(strict=True) == p and p.is_dir() and p.stat().st_uid == os.getuid()
                    for p in (repo, checkout, admin)) and _same_admin_parent(repo, admin)
            and [[p.stat().st_dev, p.stat().st_ino] for p in (repo, checkout, admin)] == key["nodes"],
            "unverified handover paths")
    require([ret._review_git_configuration(w, p, ctl.root) for p in (repo, checkout)] == key["config"]
            and not os.path.lexists(repo / ".git/info/grafts")
            and (repo / ".git/objects").resolve() == repo / ".git/objects"
            and not os.path.lexists(repo / ".git/objects/info/alternates")
            and w.git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "false"
            and repo.samefile(w.repo_root(repo)), "repository changed after handover")
    saved = {}
    for group in ("metadata", "objects"):
        dest = folder / group
        require(dest.resolve(strict=True) == dest and dest.is_dir(), "redirected recovery data")
        for name, sha in key[group].items():
            data = q.private_read(dest / name.replace("/", "-"), 129 << 20,
                                  allow_empty=(group == "metadata" and name == "logs/HEAD"
                                               and sha == v6.sha256(b"")))
            require(v6.sha256(data) == sha, "saved Git data changed")
            if group == "metadata":
                saved[name] = data
    require(saved["locked"].strip() == os.fsencode("ChatGPT workspace " + jid)
            and saved["gitdir"] == os.fsencode(str(wt / ".git") + "\n")
            and saved["HEAD"] == os.fsencode("ref: " + branch + "\n")
            and (checkout / ".git").is_file() and not (checkout / ".git").is_symlink()
            and (checkout / ".git").read_bytes() == os.fsencode(f"gitdir: {admin}\n")
            and w.git(repo, "rev-parse", branch).stdout.strip() == head, "lock or branch changed")
    _custody_registration(repo, wt, head, branch)
    prefix = "refs/bridge-recovery/" + row["snapshot"] + "/"
    independent = w.git(repo, "merge-base", "--independent", *key["pins"]).stdout.splitlines()
    for oid in {head, *independent}:
        require(w.git(repo, "rev-parse", prefix + oid).stdout.strip() == oid,
                "missing recovery history")
    _custody_remote(repo, key["url"], head, branch)
    inventory = q.private_read(folder / "inventory.json", 256 << 20)
    require(v6.sha256(inventory) == key["inventory"], "saved inventory changed")
    ret._check_handles(w, admin)
    ret._check_handles(w, checkout)
    return key, json.loads(inventory), job, saved, {}


def _wait_for_readers(checkout, confirm):
    """Wait for transient macOS indexing without exempting any process."""
    waited = False
    deadline = time.monotonic() + 180
    for delay in (2, 4, 8, 16, 30, 30, 30, 30, 30, 0):
        try:
            ret._check_handles(w, checkout)
            return waited
        except w.WorkspaceError:
            waited = True
            if not delay or time.monotonic() + delay >= deadline:
                raise
            confirm()
            time.sleep(delay)
            confirm()


def _retained_inventory_changes(original, current, row):
    """An exact fresh review may record only ctime changes on files we keep."""
    if current == original:
        require("retained_inventory" not in row, "retained file review changed")
        return {}
    require("handover" in row and row.get("retained_inventory") == _snapshot_id(current)
            and current["paths"].keys() == original["paths"].keys()
            and current["missing"] == original["missing"]
            and current["newest_ns"] == original["newest_ns"],
            "checkout changed during handover, retained complete recovery directory")
    changes = {}
    for rel, previous in original["paths"].items():
        actual = current["paths"][rel]
        if actual == previous:
            continue
        require(previous[0] == "keep" and previous[:2] == actual[:2]
                and previous[2][:8] == actual[2][:8] and previous[2][9:] == actual[2][9:],
                "only reviewed status timestamps on retained files may differ")
        changes[rel] = actual[2][8]
    require(0 < len(changes) <= 128, "unexpected retained file changes")
    return changes


def _finish_handover(ctl, folder, review, row, hold, confirm, before):
    import operator_quiescence as q
    key, inventory, job, saved, _ = review
    repo, wt, admin = (Path(key[k]) for k in ("repo", "worktree", "admin"))
    head, branch = key["head"], key["branch"]
    checkout = folder / "files"
    prefix = "refs/bridge-recovery/" + row["snapshot"] + "/"
    require(checkout.resolve(strict=True) == checkout and
            [checkout.stat().st_dev, checkout.stat().st_ino] == key["nodes"][1],
            "moved checkout replaced")
    _wait_for_readers(checkout, confirm)
    current = ret.preservation_inventory(w, repo, checkout, head)
    changes = _retained_inventory_changes(inventory, current, row)
    if _wait_for_readers(checkout, confirm):
        require(ret.preservation_inventory(w, repo, checkout, head) == current,
                "checkout changed while waiting for readers")
        ret._check_handles(w, checkout)
    ret._check_handles(w, admin)
    if job:
        require(ret._load_exact_job(w, ctl.state, job["job_id"]) == job, "pending job changed")
    confirm()
    require(admin.resolve(strict=True) == admin and
            [admin.stat().st_dev, admin.stat().st_ino] == key["nodes"][2]
            and not any(p.is_symlink() for p in admin.rglob("*"))
            and {str(p.relative_to(admin)): p.read_bytes() for p in admin.rglob("*")
                 if not p.is_dir()} == saved, "Git metadata changed during handover")
    _custody_registration(repo, wt, head, branch)
    require(not os.path.lexists(wt), "checkout path reused during handover")
    require(checkout.resolve(strict=True) == checkout and
            [checkout.stat().st_dev, checkout.stat().st_ino] == key["nodes"][1],
            "checkout changed during reader checks")
    if key.get("delivery"):
        require(w.git(repo, "rev-parse", prefix + head).stdout.strip() == head,
                "local recovery reference changed")
        _custody_remote(repo, key["url"], head, branch, key["delivery"])
        require(not os.path.lexists(wt) and w.git(repo, "rev-parse", branch).stdout.strip() == head,
                "reviewed branch or checkout changed")
        confirm()
    if "handover" in row:
        q.create_private(folder / "reconciliation.json", stage._canonical_json(
            {"grant": row, "hold": hold, "retained_ctime_ns": changes}))
    if job:
        w.git(repo, "worktree", "unlock", str(wt))
    require(not os.path.lexists(wt), "checkout path reappeared")
    w.git(repo, "worktree", "remove", str(wt))
    listing = ret._git_bytes(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
    require(not os.path.lexists(admin) and not os.path.lexists(wt)
            and os.fsencode("worktree " + str(wt)) not in listing
            and (not branch or w.git(repo, "rev-parse", branch).stdout.strip() == head)
            and w.git(repo, "rev-parse", prefix + head).stdout.strip() == head,
            "registration or recovery references require review")
    (checkout / ".git").rename(folder / "git-pointer")
    v6._fsync_dir(checkout)
    v6._fsync_dir(folder)
    confirm()
    removed, size = ret._discard_verified_copies(w, checkout, inventory)
    report = {"snapshot": row["snapshot"], "approval": row["approval"], "head": head,
              "branch": branch, "recovery_directory": str(folder), "ref_prefix": prefix,
              "removed_copies": removed, "removed_bytes": size, "completed_at": w.now_iso(),
              "volume_measurement": ret._volume_measurement(before, ret._volume_available(folder))}
    if job:
        require(ret._load_exact_job(w, ctl.state, job["job_id"]) == job,
                "job changed during preservation")
        job.pop("retirement_intent")
        job["worktree_released_at"] = report["completed_at"]
        job["retirement_audit"] = report
        job["gc_remote_deleted"] = False
        if job["state"] != "integrated":
            job["state"] = "retired"
        w.save_job(ctl.state, job)
    q.create_private(folder / "complete.json", stage._canonical_json(report))


def _custody_pass(ctl, authorize, row, more):
    import contextlib
    repo, wt, jid = Path(row["repo"]), Path(row["worktree"]), row["job_id"]
    folder = _custody_root(ctl) / ("preserved-" + row["snapshot"])
    def confirm():
        authorize()
        require(row in _custody_selection(ctl), "checkout preservation consent revoked")
    def review():
        confirm()
        result = custody_review(ctl, repo, wt, jid)
        require(_snapshot_id(result[0]) == row["snapshot"], "checkout evidence changed")
        return result
    try:
        with ret._retirement_job_lock(w, ctl.state, jid) if jid else contextlib.nullcontext():
            if "handover" in row:
                def reconcile(recheck):
                    hold = recheck()
                    confirm()
                    current = _handover_review(ctl, folder, row)
                    ret._check_quiescent_state(w, ctl.state)
                    _finish_handover(ctl, folder, current, row, hold, confirm,
                                     ret._volume_available(folder))
                confirm()
                _handover_review(ctl, folder, row)
                _with_idle_pause(ctl, reconcile)
            else:
                require(not os.path.lexists(folder), "prior preservation attempt")
                evidence = review()[0]
                ret._check_handles(w, wt)
                ret._check_handles(w, Path(evidence["admin"]))
                def preserve(recheck):
                    hold = recheck()
                    current = review()
                    _custody_release(ctl, folder, current, row, hold, confirm)
                _with_idle_pause(ctl, preserve)
        return {"summary": "Preserved local changes and released " + wt.name,
                "continue_cleanup": more}
    except (w.WorkspaceError, OSError, ValueError, KeyError, TypeError, RuntimeError,
            subprocess.SubprocessError, v6.Hold) as exc:
        intent, _, present = ctl.read_operation()
        if intent or present or os.path.lexists(folder):
            if folder.is_dir() and folder.resolve() == folder:
                import operator_quiescence as q
                name = "recovery-hold.json" if "handover" in row else "preservation-hold.json"
                frames = []
                tb = exc.__traceback__
                while tb:
                    frames.append([tb.tb_frame.f_code.co_name, tb.tb_lineno])
                    tb = tb.tb_next
                if not os.path.lexists(folder / name):
                    q.create_private(folder / name, stage._canonical_json({
                        "error": type(exc).__name__, "errno": getattr(exc, "errno", None),
                        "frames": frames, "snapshot": row["snapshot"]}))
            raise v6.Hold("Inspect preservation evidence for " + row["snapshot"]) from exc
        return {"summary": "Kept " + wt.name + " after preservation review"}


# Exact operator reviews live outside both the mailbox and the checkout.
# A scheduled review has no way to grant cleanup, even after it becomes due.
_REVIEW_PLAN = "reviewed-maintenance.json"
_REVIEW_LIMIT = 2 << 20
_IDLE = ret.HISTORICAL_IDLE_DAYS * 86400


def _linked_identity(ctl, repo, wt, head, *, builds=False):
    require(ret.HASH.fullmatch(head) and repo != wt and not repo.is_relative_to(wt)
            and not wt.is_relative_to(repo / ".git")
            and all(p != ctl.root and p.is_relative_to(ctl.root)
                    and p.resolve(strict=True) == p and p.is_dir()
                    and p.stat().st_uid == os.getuid() for p in (repo, wt, repo / ".git"))
            and wt.stat().st_dev == _custody_root(ctl).stat().st_dev, "unsafe review paths")
    config = [ret._review_git_configuration(w, p, ctl.root, build_only=builds)
              for p in (repo, wt)]
    dot = wt / ".git"
    require(dot.is_file() and not dot.is_symlink() and dot.stat().st_size < 4096,
            "not a linked checkout")
    admin = Path(os.fsdecode(ret._git_bytes(wt, "rev-parse", "--absolute-git-dir").strip()))
    require(admin.resolve(strict=True) == admin and _same_admin_parent(repo, admin)
            and dot.read_bytes() == os.fsencode(f"gitdir: {admin}\n")
            and (admin / "gitdir").read_bytes() == os.fsencode(str(dot) + "\n")
            and (admin / "commondir").read_bytes() == b"../..\n"
            and w.git(wt, "rev-parse", "HEAD").stdout.strip() == head,
            "linked checkout identity changed")
    branch = w.git(wt, "symbolic-ref", "-q", "HEAD").stdout.strip()
    require(branch.startswith("refs/heads/") and branch not in ("refs/heads/main", "refs/heads/master"),
            "not a reviewable linked branch")
    _custody_registration(repo, wt, head, branch)
    return {"admin": str(admin), "branch": branch, "config": config,
            "nodes": [[p.stat().st_dev, p.stat().st_ino] for p in (repo, wt, admin)]}


def _relative_path(raw):
    path = Path(raw)
    require(raw == str(path) and path.parts and not path.is_absolute()
            and ".." not in path.parts and all(p.casefold() != ".git" for p in path.parts),
            "invalid relative build path")
    return path


def _build_stamp(wt, path, size, sha):
    import stat
    f = wt / path
    require(f.resolve(strict=True) == f
            and re.fullmatch("[a-f0-9]{64}", sha), "invalid build file")
    s = f.lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_dev == wt.stat().st_dev and s.st_size == size
            and 0 < size <= 512 << 20 and s.st_mtime <= time.time() - _IDLE,
            "build file changed or recent")
    stamp = ret._file_stamp(s)
    fd = os.open(f.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        require(ret._file_digest(w, fd, f.name, stamp) == (sha, True), "build bytes or metadata changed")
    finally:
        os.close(fd)
    return stamp


def _build_kind(wt, path, other, size, sha):
    """Read declarative evidence only. Never invoke a clean script or build tool."""
    if path.is_relative_to("build/plugin-debug"):
        require(not other and ((path.suffix in (".o", ".d") and "CMakeFiles" in path.parts
                               and any(part.endswith(".dir") for part in path.parts))
                              or (path.suffix == ".a" and path.name.startswith("lib"))),
                "not an intermediate build product")
        return "cmake"
    if path.is_relative_to(".uv-cache/archive-v0"):
        folder = ".uv-cache"
        counterpart = _relative_path(other)
        require(counterpart.is_relative_to(".venv") and counterpart.name == path.name,
                "invalid retained environment file")
        match = _build_stamp(wt, counterpart, size, sha)
    else:
        folder = path.parts[0]
        require(not other and folder in ("target", ".cargo-target")
                and path.parts[1:3] == ("debug", "incremental") and path.suffix in (".bin", ".o"),
                "not an incremental cache")
        match = "cargo"
    tag = wt / folder / "CACHEDIR.TAG"
    require(tag.resolve(strict=True) == tag and tag.is_file() and tag.stat().st_size < 8192
            and tag.read_bytes().startswith(b"Signature: 8a477f597d28d172789f06886806bc55"),
            "missing cache marker")
    return match


def _cmake_outputs(wt):
    outputs = set()
    for manifest in (wt / "build/plugin-debug").rglob("cmake_clean.cmake"):
        require(manifest.resolve(strict=True) == manifest and manifest.is_file()
                and manifest.parent.parent.name == "CMakeFiles"
                and manifest.stat().st_size <= 2 << 20, "unexpected clean manifest")
        raw = manifest.read_text().split(")\n", 1)[0]
        if not raw.startswith("file(REMOVE_RECURSE"):
            continue
        for rel in re.findall('^  "([^"]+)"', raw, re.M):
            if not Path(rel).is_absolute() and ".." not in Path(rel).parts:
                outputs.add(manifest.parents[2] / rel)
    return outputs


def build_review(ctl, repo, wt, head, files):
    identity = _linked_identity(ctl, repo, wt, head, builds=True)
    admin = Path(identity["admin"])
    require(ret.JOB_ID.fullmatch(wt.name) and identity["branch"] == "refs/heads/" + w.JOB_BRANCH_PREFIX + wt.name,
            "unexpected workspace branch")
    jp = w.job_path(ctl.state, wt.name)
    if os.path.lexists(jp):
        job = ret._load_exact_job(w, ctl.state, wt.name)
        require(job["state"] in ("integrated", "interrupted", "conflicted", "failed"),
                "active or ready job")
        _, identity["job"] = _custody_job(ctl, repo, wt, wt.name, head, identity["branch"])
    else:
        require(wt.parent == repo / ".workspace-tmp", "unrecognized unrecorded workspace")
    locked = admin / "locked"
    if os.path.lexists(locked):
        require(locked.is_file() and not locked.is_symlink()
                and locked.read_bytes().strip() == os.fsencode("ChatGPT workspace " + wt.name),
                "foreign workspace lock")
        identity["lock"] = v6.sha256(locked.read_bytes())
    else:
        require("job" not in identity, "job lock lost")
    require(not any(os.path.lexists(admin / f) for f in (
        "index.lock", "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")),
        "Git operation in progress")
    require(type(files) is list and 0 < len(files) <= 1024
            and sum(item[1] for item in files) <= 3 << 30, "invalid build selection")
    names = [_relative_path(item[0]) for item in files]
    require(len({str(n).casefold() for n in names}) == len(names), "duplicate path")
    index = admin / "index"
    require(index.resolve(strict=True) == index and index.is_file() and index.stat().st_size < 64 << 20
            and all(p.lstat().st_mtime <= time.time() - _IDLE for p in admin.rglob("*") if p.is_file()),
            "recent or incomplete Git metadata")
    identity["index"] = v6.sha256(index.read_bytes())
    roots = sorted({n.parts[0] for n in names})
    allowed = {"build", "target", ".cargo-target", ".uv-cache"}
    require(set(roots) <= allowed, "unknown build root")
    def paths(*args):
        return set(os.fsdecode(t) for t in ret._git_bytes(wt, *args, "--", *roots).split(b"\0") if t)
    ignored = paths("ls-files", "-z", "--others", "--ignored", "--exclude-standard")
    tracked = paths("ls-files", "-z") | paths("ls-tree", "-rz", "--name-only", head)
    outputs = _cmake_outputs(wt) if "build" in roots else set()
    stamps = []
    eligible = ignored - tracked
    for name, size, sha, other in files:
        path = _relative_path(name)
        require(name in eligible, "file no longer ignored or now tracked")
        for parent in path.parents:
            if parent.parts:
                require(not os.path.lexists(wt / parent / ".git"), "nested checkout")
        kind = _build_kind(wt, path, other, size, sha)
        require(kind != "cmake" or wt / path in outputs, "not a declared CMake output")
        stamps.append([_build_stamp(wt, path, size, sha), kind])
    identity.update(stamps=stamps, files=_snapshot_id(files), head=head)
    return identity


def _verify_build_copy(path, size, sha):
    import gzip
    import hashlib
    count = 0
    digest = hashlib.sha256()
    with gzip.open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            count += len(block)
            require(count <= size, "oversized build recovery file")
            digest.update(block)
    require(count == size and digest.hexdigest() == sha, "recovery round trip failed")


def _archive_builds(ctl, row, folder, evidence, confirm, hold):
    """Save and round-trip every payload before detaching the first file."""
    import gzip
    repo, wt = Path(row["repo"]), Path(row["worktree"])
    files, stamps = row["files"], evidence["stamps"]
    folder.mkdir(mode=0o700)
    v6._fsync_dir(folder.parent)
    _custody_write(folder / "intent.json", stage._canonical_json(
        dict(grant=row, evidence=evidence, hold=hold)))
    packed = 0
    for i, (rel, size, sha, _) in enumerate(files):
        src = wt / rel
        require(src.resolve(strict=True) == src and ret._file_stamp(src.lstat()) == stamps[i][0],
                "source changed before compression")
        with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            require(ret._file_stamp(os.fstat(stream.fileno())) == stamps[i][0], "source replaced")
            raw = stream.read(size + 1)
        require(len(raw) == size and v6.sha256(raw) == sha, "payload changed")
        compressed = gzip.compress(raw, compresslevel=6, mtime=0)
        target = folder / (str(i) + ".gz")
        _custody_write(target, compressed)
        _verify_build_copy(target, size, sha)
        packed += len(compressed)
        del raw, compressed
    require(build_review(ctl, repo, wt, row["head"], files) == evidence, "review changed")
    ret._check_handles(w, wt)
    ret._check_handles(w, Path(evidence["admin"]))
    ret._check_quiescent_state(w, ctl.state)
    confirm()
    for i, (rel, size, sha, other) in enumerate(files):
        if i and i % 64 == 0:
            confirm()
        src = wt / rel
        stamp, kind = stamps[i]
        require(src.resolve(strict=True) == src and ret._file_stamp(src.lstat()) == stamp,
                "build identity changed")
        if other:
            require(_build_stamp(wt, _relative_path(other), size, sha) == kind,
                    "retained copy changed")
        temp = folder / (str(i) + ".original")
        require(not os.path.lexists(temp), "recovery target occupied")
        src.rename(temp)
        v6._fsync_dir(src.parent)
        v6._fsync_dir(folder)
    _wait_for_readers(folder, confirm)
    require(w.git(wt, "rev-parse", "HEAD").stdout.strip() == row["head"]
            and v6.sha256((Path(evidence["admin"]) / "index").read_bytes()) == evidence["index"],
            "Git state changed during cache handoff")
    confirm()
    for i, (_, size, sha, _) in enumerate(files):
        temp = folder / (str(i) + ".original")
        saved = stamps[i][0]
        actual = ret._file_stamp(temp.lstat())
        require(actual[:8] == saved[:8] and actual[9:] == saved[9:]
                and temp.is_file() and not temp.is_symlink(),
                "retained full file after changed handoff")
        _verify_build_copy(folder / (str(i) + ".gz"), size, sha)
        ret._hash_file(w, temp, sha, size)
        require(ret._file_stamp(temp.lstat()) == actual, "changed recovery file")
        temp.unlink()
    _custody_write(folder / "complete.json", stage._canonical_json(dict(
        completed_at=w.now_iso(), files=len(files), original_bytes=sum(x[1] for x in files),
        compressed_bytes=packed, approval=row["approval"], snapshot=row["snapshot"])))


def _validate_review_plan(doc, cfg):
    fields = {"build": {"snapshot", "files"}, "archived": {"snapshot", "archive_ref"},
              "relocated": {"snapshot"}, "recheck": {"due"}}
    require(type(doc) is dict and set(doc) == {"schema", "purpose", "created", "identity", "rows"}
            and type(doc["schema"]) is int and doc["schema"] == 1
            and doc["purpose"] == "reviewed_maintenance" and type(doc["created"]) is int
            and doc["identity"] == {k: cfg[k] for k in stage.IDENTITY}
            and type(doc["rows"]) is list and 0 < len(doc["rows"]) <= MAX_CANDIDATES,
            "invalid local review plan")
    seen = set()
    for row in doc["rows"]:
        require(type(row) is dict and row.get("kind") in fields and set(row) ==
                {"repo", "worktree", "job_id", "kind", "head"} | fields[row["kind"]]
                and all(type(row[k]) is str and Path(row[k]).is_absolute()
                        and str(Path(row[k])) == row[k] and ".." not in Path(row[k]).parts
                        and Path(row[k]).is_relative_to(cfg["allowed_root"]) for k in ("repo", "worktree"))
                and ret.HASH.fullmatch(row["head"]) and row["worktree"].casefold() not in seen
                and row["job_id"] == Path(row["worktree"]).name and ret.JOB_ID.fullmatch(row["job_id"]),
                "invalid exact review")
        seen.add(row["worktree"].casefold())
        if row["kind"] == "recheck":
            require(type(row["due"]) is int and row["due"] > 0, "invalid review time")
            continue
        require(re.fullmatch("[a-f0-9]{64}", row["snapshot"]), "invalid review digest")
        if row["kind"] == "archived":
            require(_archive_ref(row["archive_ref"], w.JOB_BRANCH_PREFIX + row["job_id"]),
                    "unrecognized archive branch")
        if row["kind"] == "build":
            files = row["files"]
            require(type(files) is list and 0 < len(files) <= 1024 and all(
                type(x) is list and len(x) == 4 and type(x[1]) is int and 0 < x[1] <= 512 << 20
                and all(type(x[i]) is str for i in (0, 2, 3)) and re.fullmatch("[a-f0-9]{64}", x[2])
                and _relative_path(x[0]) and (not x[3] or _relative_path(x[3])) for x in files),
                "invalid file selection")


def review_plan_bytes(cfg, rows):
    doc = dict(schema=1, purpose="reviewed_maintenance", created=int(time.time()),
               identity={k: cfg[k] for k in stage.IDENTITY}, rows=rows)
    _validate_review_plan(doc, cfg)
    raw = stage._canonical_json(doc)
    require(len(raw) < _REVIEW_LIMIT, "review plan too large")
    return raw


def _reviewed_rows(ctl):
    import operator_quiescence as q
    path = stage.operator_parent(ctl.home) / "worktree-maintenance" / _REVIEW_PLAN
    if not os.path.lexists(path):
        return []
    _custody_root(ctl)
    raw = q.private_read(path, _REVIEW_LIMIT)
    doc = json.loads(raw, object_pairs_hook=stage._unique_object)
    _validate_review_plan(doc, ctl.cfg)
    age = time.time() - doc["created"]
    approval = v6.sha256(raw)
    return [dict(row, approval=approval) for row in doc["rows"]
            if age >= 0 and (row["kind"] == "recheck" or age < _IDLE)]


def _due_receipt(root, row):
    """Read a chain of deferrals. Never overwrite a completed review."""
    import operator_quiescence as q
    due = row["due"]
    prefix = "recheck-" + _snapshot_id(row) + "-"
    for _ in range(366):
        if due > time.time():
            return None
        path = root / (prefix + str(due) + ".json")
        if not os.path.lexists(path):
            return path
        previous = json.loads(q.private_read(path, 8192), object_pairs_hook=stage._unique_object)
        if "next_due" not in previous:
            return None
        require(type(previous["next_due"]) is int and previous["next_due"] > due,
                "invalid idle review deferral")
        due = previous["next_due"]
    raise v6.Hold("inspect recurring idle review")


def _idle_review(ctl, row):
    repo, wt, jid = Path(row["repo"]), Path(row["worktree"]), row["job_id"]
    identity = _linked_identity(ctl, repo, wt, row["head"])
    admin = Path(identity["admin"])
    job = ret._load_exact_job(w, ctl.state, jid)
    require(job["worktree"] == str(wt) and Path(job["repo"]).samefile(repo),
            "scheduled job changed")
    newest = max(calendar.timegm(time.strptime(job[k], "%Y-%m-%dT%H:%M:%SZ"))
                 for k in ("created_at", "updated_at"))

    def fail(error):
        raise error
    newest = max(newest, wt.stat().st_mtime)
    for base in (wt, admin):
        for _, dirs, files, fd in os.fwalk(base, onerror=fail):
            for name in files + dirs:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not (base == admin and name in dirs):
                    newest = max(newest, st.st_mtime)
    if newest + _IDLE > time.time():
        return dict(status="deferred", next_due=int(newest + _IDLE) + 1)
    ret._check_handles(w, wt)
    ret._check_handles(w, admin)
    key = custody_review(ctl, repo, wt, jid)[0]
    require(key["head"] == row["head"], "scheduled checkout changed")
    return dict(status="eligible_for_review", snapshot=_snapshot_id(key))


_REVIEW_ERRORS = (w.WorkspaceError, OSError, ValueError, KeyError, TypeError, RuntimeError,
                  subprocess.SubprocessError, v6.Hold)


def _held_review(exc):
    reason = str(exc) if isinstance(exc, (v6.Hold, w.WorkspaceError)) else ""
    return dict(status="held", error=type(exc).__name__,
                reason=reason if re.fullmatch(r"[A-Za-z0-9 .,;_-]{1,140}", reason) else "")


def _reviewed_pass(ctl, authorize):
    """One private selection per idle tick. Rechecks never enter the mutation path."""
    import operator_quiescence as q
    for row in _reviewed_rows(ctl):
        root = _custody_root(ctl)
        repo, wt, jid = Path(row["repo"]), Path(row["worktree"]), row["job_id"]

        def confirm():
            authorize()
            require(row in _reviewed_rows(ctl), "exact review revoked or expired")

        if row["kind"] == "recheck":
            path = _due_receipt(root, row)
            if path is None:
                continue
            confirm()
            try:
                result = _idle_review(ctl, row)
            except _REVIEW_ERRORS as exc:
                result = _held_review(exc)
            confirm()
            q.create_private(path, stage._canonical_json(dict(result, checked_at=w.now_iso(), row=row)))
            return {"summary": "Read-only review of " + jid + " " + result["status"],
                    "continue_cleanup": True}

        build = row["kind"] == "build"
        folder = root / (("build-" if build else "preserved-") + row["snapshot"])
        failure = root / ("held-" + _snapshot_id(row) + ".json")
        if os.path.lexists(folder) or os.path.lexists(failure):
            continue

        def review():
            confirm()
            if build:
                current = (build_review(ctl, repo, wt, row["head"], row["files"]),)
            else:
                current = custody_review(ctl, repo, wt, jid, exception=row["kind"],
                                         archive_ref=row.get("archive_ref"))
            require(current[0]["head"] == row["head"] and _snapshot_id(current[0]) == row["snapshot"],
                    "exact review changed")
            return current

        def perform(recheck):
            hold = recheck()
            current = review()

            def stopped():
                confirm()
                require(recheck() == hold, "maintenance owner changed")
            stopped()
            if build:
                _archive_builds(ctl, row, folder, current[0], stopped, hold)
            else:
                _custody_release(ctl, folder, current, row, hold, stopped)

        try:
            with ret._retirement_job_lock(w, ctl.state, jid):
                evidence = review()[0]
                ret._check_handles(w, wt)
                ret._check_handles(w, Path(evidence["admin"]))
                _with_idle_pause(ctl, perform)
            summary = ("Archived selected build files in " if build else "Preserved and released ") + jid
        except _REVIEW_ERRORS as exc:
            intent, _, present = ctl.read_operation()
            if intent or present:
                raise v6.Hold("Inspect maintenance hold for " + jid) from exc
            q.create_private(failure, stage._canonical_json(dict(
                _held_review(exc), checked_at=w.now_iso(), snapshot=row["snapshot"], job_id=jid)))
            summary = "Review held for " + jid
        return {"summary": summary, "continue_cleanup": True}
    return None


def automatic_pass(ctl, authorize):
    """Check one candidate per menu tick. A held job cannot starve the rest."""
    import operator_quiescence as q
    authorize()
    intent, _, present = ctl.read_operation()
    require(not intent and not present, "Existing maintenance hold needs local review")
    pending = _reviewed_pass(ctl, authorize)
    if pending is not None:
        return pending
    selected = _historical_selection(ctl)
    selected.update(_historical_selection(ctl, checkout_only=True))
    report = candidates(ctl.home, ctl.root, ctl.state, limit=MAX_RECORDS, historical=selected)
    rows = report["candidates"]
    for entry in _custody_selection(ctl):
        dest = _custody_root(ctl) / ("preserved-" + entry["snapshot"])
        if ("handover" in entry and dest.is_dir() and not dest.is_symlink()
                and not any(os.path.lexists(dest / name) for name in (
                    "complete.json", "git-pointer", "reconciliation.json", "recovery-hold.json"))
                or "handover" not in entry and not os.path.lexists(dest)):
            rows.append({"job_id": "preserve-" + entry["snapshot"], "custody": entry})
    approval = _archive_selection(ctl)
    if approval:
        rows.append({"job_id": approval["job_id"], "archive": approval})
    if not rows:
        return {"summary": "No eligible worktrees", "excluded": report["invalid"]}
    cursor = stage.operator_parent(ctl.home) / "worktree-maintenance" / "cursor.json"
    try:
        last = json.loads(q.private_read(cursor, 4096))
    except FileNotFoundError:
        last = ""
    require(isinstance(last, str), "invalid worktree cleanup cursor")
    rows.sort(key=lambda row: row["job_id"])
    row = next((row for row in rows if row["job_id"] > last), rows[0])
    # Reconcile an individually reviewed, pending handover first.
    row = next((r for r in rows if "handover" in r.get("custody", {})), row)
    jid = row["job_id"]
    w.atomic_json(cursor, jid)
    more = any((r.get("checkout_only") or "custody" in r) and r is not row for r in rows)
    if "custody" in row:
        return _custody_pass(ctl, authorize, row["custody"], more)
    if "archive" in row:
        result = _archive_pass(ctl, authorize, row["archive"])
        return {**result, "continue_cleanup": more}

    def confirm_selection():
        authorize()
        if "selection_sha256" in row:
            current = _historical_selection(ctl, checkout_only=row.get("checkout_only", False))
            require(current.get(jid, {}).get("selection_sha256") ==
                    row["selection_sha256"], "historical selection revoked")
        require(v6.sha256(ret._state_bytes(w, ctl.state, w.job_path(ctl.state, jid))) ==
                row["job_sha256"], "worktree selection changed")

    try:
        with ret._retirement_job_lock(w, ctl.state, jid):
            first = _automatic_review(ctl.state, ctl.root, row, stopped=False)
            confirm_selection()

            def retire(recheck):
                job, repo, wt, stats, identity = _automatic_review(
                    ctl.state, ctl.root, row, stopped=True)
                require((job, repo, wt, stats, identity) == first,
                        "worktree evidence changed while draining")
                hold = recheck()
                # The queue census may block on Drive. Check local files and
                # the exact registration again after that round trip.
                historical = identity.pop("historical_release", None)
                cache = {} if row.get("checkout_only") else None
                require(_selected_snapshot(ctl.state, row) == (job, repo, wt)
                        and ret._check_checkout(w, repo, wt, allowed_root=ctl.root, automatic=True,
                                                historical=historical is not None, cache=cache) == stats
                        and ret._review_identity(w, ctl.state, job, repo, wt, stats,
                                                 identity["canonical_tip"], ctl.root) == identity,
                        "local evidence changed during final queue check")
                if cache:
                    _save_cache(ctl, cache, historical)
                admin = _verified_admin(repo, wt, jid, historical is not None)
                if historical is not None:
                    require(_historical_admin(job, admin, repo if row.get("checkout_only") else None)
                            == historical["fetch_head"],
                            "worktree metadata changed")
                ret._check_handles(w, admin)
                ret._check_handles(w, wt)
                ret._check_quiescent_state(w, ctl.state)
                identity["maintenance_hold"] = hold
                confirm_selection()
                return ret._remove_verified(w, ctl.state, job, repo, wt, stats, identity,
                                            False, historical=historical)

            _with_idle_pause(ctl, retire)
        return {"summary": "Retired worktree " + jid, "continue_cleanup": more}
    except (w.WorkspaceError, OSError, ValueError, KeyError, TypeError,
            RuntimeError, subprocess.SubprocessError, v6.Hold) as exc:
        # Never report an ambiguous service or removal state as an ordinary skip.
        intent, _, present = ctl.read_operation()
        if intent or present or ret._load_exact_job(w, ctl.state, jid).get("retirement_intent"):
            raise v6.Hold("Review interrupted worktree maintenance for " + jid) from exc
        # Avoid displaying remote command output or credentials in the menu.
        reason = "Git verification unavailable" if "command failed" in str(exc) else (
            str(exc) or type(exc).__name__).splitlines()[0][:140]
        return {"summary": "Kept " + jid + " · " + reason}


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
