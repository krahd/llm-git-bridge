#!/usr/bin/env python3
"""Independent, reviewed maintenance pause/resume for the exact v6 keeper.

No mailbox action, service self-management, journal edits, retirement, or
arbitrary launchctl target. A durable admission hold remains across bootout
and bootstrap. An uncertain launchctl action is never repeated automatically.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import ctypes
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import sys

import operator_stage as stage
import v6_consolidate as v6


KEEPER = stage.KEEPER
HEX = re.compile(r"[0-9a-f]{64}\Z")
EVENTS = ("stop-intent", "stopped", "resume-intent", "release-intent", "released")
MAX_EVIDENCE = 65536


def need(ok, message):
    if not ok:
        raise v6.Hold(message)


def canonical(value):
    return stage._canonical_json(value)


def private_read(path: Path, limit: int = MAX_EVIDENCE, *, allow_empty=False) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        need(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
             and not before.st_mode & 0o077 and before.st_nlink == 1
             and (before.st_size > 0 or allow_empty) and before.st_size < limit,
             "unsafe private quiescence evidence")
        raw = stream.read(limit)
        after = os.fstat(stream.fileno())
        current = path.lstat()
        def identity(m):
            return (m.st_dev, m.st_ino, m.st_size, m.st_mtime_ns,
                    m.st_ctime_ns, m.st_mode, m.st_uid, m.st_nlink)
        need(len(raw) == before.st_size and
             identity(before) == identity(after) == identity(current),
             "quiescence evidence changed during read")
    return raw


def create_private(path: Path, raw: bytes) -> None:
    need(0 < len(raw) < MAX_EVIDENCE, "invalid quiescence evidence size")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                 os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    v6._fsync_dir(path.parent)


def marker_bytes(cfg: dict, nonce: str) -> bytes:
    need(HEX.fullmatch(nonce) is not None, "invalid hold nonce")
    return canonical({"schema": 1, "kind": "operator_maintenance_hold",
                      "drive_root_folder_id": cfg["drive_root_folder_id"],
                      "bridge_instance_id": cfg["bridge_instance_id"],
                      "nonce": nonce})


def lock_names(cfg: dict) -> set[str]:
    identities = (f"drive-mailbox:{cfg['drive_root_folder_id']}",
                  f"instance:{cfg['bridge_instance_id']}",
                  f"mailbox:{cfg['remote']}|{cfg['base_path']}")
    return {v6.sha256(i.encode("utf-8"))[:32] + ".lock" for i in identities}


def root_for(home: Path) -> Path:
    return home / ".local/state/local-executor-bridge-locks"


def vault_for(home: Path) -> Path:
    return home / "Library/Application Support/llm-git-bridge/operator-quiescence"


def marker_for(home: Path, cfg: dict) -> Path:
    identity = "drive-mailbox:" + cfg["drive_root_folder_id"]
    return root_for(home) / ("maintenance-" + v6.sha256(identity.encode())[:32] + ".json")


class Controller:
    def __init__(self, home: Path, plan: dict, cfg: dict, release: dict, host: v6.Host):
        self.home, self.plan, self.cfg, self.release, self.host = home, plan, cfg, release, host
        self.root = Path(cfg["allowed_root"])
        self.state = Path(cfg["state_dir"])
        self.vault = vault_for(home)
        self.active = self.vault / "active"
        self.marker = marker_for(home, cfg)
        self.registration = home / "Library/LaunchAgents" / (KEEPER + ".plist")

    def validate_paths(self):
        stage._operator_owned_directory(self.home, self.marker.parent, self.root, private_leaf=True)
        stage._operator_owned_directory(self.home, self.state, self.root, private_leaf=True)
        stage._operator_owned_directory(self.home, self.vault.parent, self.root)
        if os.path.lexists(self.vault):
            stage._operator_owned_directory(self.home, self.vault, self.root, private_leaf=True)
        need(private_read(self.registration) == self.release["plist_raw"],
             "canonical registration changed")
        canonical_link = Path(self.plan["canonical_install_link"])
        need(canonical_link.is_symlink() and canonical_link.resolve(strict=True) ==
             Path(self.plan["release_dir"]), "canonical installation changed")

    def read_operation(self):
        if not os.path.lexists(self.active):
            need(not os.path.lexists(self.marker), "unowned hold; independent reconciliation required")
            return None, {}, False
        stage._operator_owned_directory(self.home, self.active, self.root, private_leaf=True)
        names = set()
        for path in self.active.iterdir():
            need(len(names) < 1 + len(EVENTS), "quiescence evidence inventory exceeds bound")
            names.add(path.name)
        need("intent.json" in names and names <= {"intent.json", *(x + ".json" for x in EVENTS)},
             "unknown or incomplete quiescence operation evidence")
        intent = v6._decode_recovery(private_read(self.active / "intent.json"))
        need(set(intent) == {"schema", "kind", "nonce", "source_commit", "manifest_sha256",
                             "marker_sha256", "initial_pid"} and
             type(intent["schema"]) is int and intent["schema"] == 1 and
             intent["kind"] == "operator_quiescence" and
             isinstance(intent["nonce"], str) and HEX.fullmatch(intent["nonce"]) and
             intent["source_commit"] == self.plan["release_commit"] and
             intent["manifest_sha256"] == self.release["manifest_sha256"] and
             intent["marker_sha256"] == v6.sha256(marker_bytes(self.cfg, intent["nonce"])) and
             type(intent["initial_pid"]) is int and intent["initial_pid"] > 0,
             "active hold does not bind this installed release")
        events = {}
        for name in EVENTS:
            if name + ".json" not in names:
                continue
            event = v6._decode_recovery(private_read(self.active / (name + ".json")))
            need(set(event) == {"schema", "event", "nonce", "fingerprint", "pid"} and
                 type(event["schema"]) is int and event["schema"] == 1 and
                 event["event"] == name and event["nonce"] == intent["nonce"] and
                 isinstance(event["fingerprint"], str) and HEX.fullmatch(event["fingerprint"]) and
                 (event["pid"] is None or type(event["pid"]) is int and event["pid"] > 0),
                 "invalid quiescence transition evidence")
            events[name] = event
        need(("stopped" not in events or "stop-intent" in events) and
             ("release-intent" not in events or "resume-intent" in events) and
             ("released" not in events or "release-intent" in events),
             "quiescence transition evidence is incomplete")
        present = os.path.lexists(self.marker)
        if present:
            need(private_read(self.marker, 4096) == marker_bytes(self.cfg, intent["nonce"]),
                 "admission marker changed")
            need("released" not in events, "released operation still has a marker")
        else:
            need("stop-intent" not in events or "release-intent" in events,
                 "hold unexpectedly absent after service mutation intent")
        return intent, events, present

    def write_event(self, event, intent, fingerprint, pid=None):
        need(event in EVENTS and HEX.fullmatch(fingerprint), "invalid event")
        create_private(self.active / (event + ".json"), canonical({
            "schema": 1, "event": event, "nonce": intent["nonce"],
            "fingerprint": fingerprint, "pid": pid}))

    def health(self, pid):
        data = v6._decode_recovery(v6._owned_regular(self.state / "health.json", 1 << 20))
        updated = dt.datetime.fromisoformat(data["updated_at"].replace("Z", "+00:00"))
        need(updated.tzinfo is not None, "health has no timezone")
        interval = float(self.cfg.get("health_seconds", 60))
        transport = float(self.cfg.get("rclone_timeout_seconds", 30))
        need(-5 <= self.host.now() - updated.timestamp() <= max(2*interval, interval+transport+10),
             "keeper health is stale")
        need(data.get("kind") == "shell_bridge_health" and
             data.get("publisher_pid") == pid and
             data.get("build_source_commit") == self.plan["release_commit"] and
             data.get("build_manifest_sha256") == self.release["manifest_sha256"] and
             data.get("build_code_integrity") == "matches_manifest" and
             all(data.get(k) == self.cfg[k] for k in stage.IDENTITY),
             "keeper health is not exact and release-bound")
        admission = data.get("maintenance_admission")
        need(isinstance(admission, dict) and admission.get("state") in
             ("open", "draining", "drained"), "installed keeper lacks valid admission evidence")
        return admission

    def owner(self, intent, present):
        result = v6.verify_single_owner(self.plan, self.home, self.host)
        pid = result["keeper_pid"]
        paths = {Path(x).resolve() for x in self.host.open_lock_files(pid)}
        need({self.marker.parent / name for name in lock_names(self.cfg)} <= paths,
             "keeper lacks exact durable lock union")
        admission = self.health(pid)
        if present:
            need(intent is not None and
                 admission.get("nonce") == intent["nonce"] and
                 admission.get("hold_sha256") == intent["marker_sha256"] and
                 admission["state"] in ("draining", "drained"),
                 "keeper has not acknowledged the exact hold; wait without stopping")
        else:
            need(admission == {"state": "open"}, "keeper has not acknowledged open admission")
        need(self.host.launchctl_list().get(KEEPER) == pid, "keeper changed during review")
        return pid, admission["state"]

    def clean_work(self, report):
        state = report["states"].get(str(self.state))
        need(isinstance(state, dict), "production journal missing from census")
        journal, approvals = state["journal"], state["approvals"]
        need(not journal["active_markers"] and not journal["started_unfinished"] and
             not approvals["unexpired"] and not approvals["unverifiable"],
             "active work, unresolved STARTED or approval evidence")
        need(not any(s["children"] for s in report["services"].values()),
             "work processes remain")
        need(len(report["mailboxes"]) == 1, "mailbox census is not unique")
        box = next(iter(report["mailboxes"].values()))
        need(box.get("root") == self.cfg["drive_root_folder_id"] and
             box.get("requests_folder_id") == self.cfg["requests_folder_id"] and
             box.get("remote") == self.cfg["remote"] and
             box.get("labels") == [KEEPER] and
             isinstance(box.get("pending"), list) and "pending_error" not in box,
             "pinned queue inspection is inconclusive")
        # Leave queued work intact for resume. Retirement must independently
        # assess queued jobs before deleting any checkout.
        return {"journal": journal, "approvals": approvals, "queued": box["pending"]}

    def strict_census(self):
        report = v6.census(self.home, self.host, queues=True)
        registrations = report["registrations"]
        need(len(registrations) == 1 and registrations[0].get("label") == KEEPER and
             registrations[0].get("file") == str(self.registration) and
             registrations[0].get("plist_sha256") == v6.sha256(self.release["plist_raw"]) and
             not report["unregistered_daemons"], "unexpected registration or daemon")
        service = report["services"].get(KEEPER)
        need(isinstance(service, dict) and not service["disabled"] and
             all(not s["loaded"] for k, s in report["services"].items() if k != KEEPER),
             "canonical registration disabled or competing loaded service")
        return report, service

    def lock_roots(self):
        directory = f"chatgpt-shell-bridge-{self.host.uid}"
        return {self.marker.parent, (Path("/tmp") / directory).resolve(),
                (self.host.user_temp_dir() / directory).resolve()}

    @contextmanager
    def unowned_locks(self):
        # Positive kernel lock acquisition, not an empty lsof result. Do not
        # create, unlink or repair lock files. Missing evidence is a hold.
        roots = self.lock_roots()
        descriptors = []
        try:
            for root in sorted(roots, key=str):
                meta = root.lstat()
                need(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
                     and not meta.st_mode & 0o077 and root.resolve() == root,
                     "unsafe or missing mailbox lock directory")
                for name in sorted(lock_names(self.cfg)):
                    path = root / name
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    descriptors.append(fd)
                    meta = os.fstat(fd)
                    current = path.lstat()
                    need(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and
                         not meta.st_mode & 0o077 and meta.st_nlink == 1 and
                         (meta.st_dev, meta.st_ino) == (current.st_dev, current.st_ino),
                         "unsafe mailbox lock file")
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as exc:
                        raise v6.Hold("mailbox lock remains owned") from exc
            yield
        finally:
            for fd in reversed(descriptors):
                os.close(fd)

    def stopped(self):
        with self.unowned_locks():
            report, service = self.strict_census()
            need(not service["loaded"] and service["pid"] is None and
                 not report["daemon_processes"], "keeper is not positively stopped")
            return self.clean_work(report)

    def inspect(self, action):
        self.validate_paths()
        intent, events, present = self.read_operation()
        loaded = self.host.launchctl_list()
        pid = loaded.get(KEEPER)
        if KEEPER in loaded:
            need(type(pid) is int and pid > 0, "keeper is loaded without a running PID")
        facts = {"kind": "operator_quiescence_review", "action": action,
                 "source_commit": self.plan["release_commit"],
                 "manifest_sha256": self.release["manifest_sha256"],
                 "registration_sha256": v6.sha256(self.release["plist_raw"]),
                 "keeper_pid": pid, "intent": intent, "events": events,
                 "marker_present": present}
        if action == "pause" and intent is None:
            v6.require_no_quiescence(self.home)
            pid, admission = self.owner(None, False)
            facts.update(step="hold", keeper_pid=pid, admission=admission,
                         effect="Stop admitting new requests; let all admitted computations finish.")
        elif action == "pause":
            need("stop-intent" not in events and "resume-intent" not in events and present,
                 "stop already attempted or hold incomplete; use independent resume review")
            pid, admission = self.owner(intent, True)
            need(admission == "drained", "admitted work is still draining; do not stop")
            report, service = self.strict_census()
            need(service["loaded"] and service["pid"] == pid and
                 set(report["daemon_processes"]) == {pid}, "keeper changed during stop census")
            facts.update(step="stop", keeper_pid=pid, admission=admission,
                         work=self.clean_work(report),
                         effect="Unload only the canonical keeper; keep its admission hold and queued requests.")
        elif action == "resume" and intent is not None:
            if pid is None:
                need(present and "stop-intent" in events and "resume-intent" not in events,
                     "unexpected stopped owner or previous ambiguous bootstrap; reconcile independently")
                facts.update(step="bootstrap", work=self.stopped(),
                             effect="Restore the exact registered keeper; verify it while held, then release admission.")
            else:
                pid, admission = self.owner(intent, present)
                if "stop-intent" in events:
                    need("stopped" in events or pid != events["stop-intent"]["pid"],
                         "ambiguous stop still has its original PID; preserve the hold for independent recovery")
                facts.update(step="release", keeper_pid=pid, admission=admission,
                             effect="Keep the verified running keeper; release only this operation's hold.")
        else:
            raise v6.Hold("no active hold to resume")
        facts["fingerprint"] = v6.sha256(canonical(facts))
        return facts

    def begin(self, review):
        if not os.path.lexists(self.vault):
            self.vault.mkdir(mode=0o700)
            v6._fsync_dir(self.vault.parent)
        stage._operator_owned_directory(self.home, self.vault, self.root, private_leaf=True)
        nonce = secrets.token_hex(32)
        raw = marker_bytes(self.cfg, nonce)
        intent = {"schema": 1, "kind": "operator_quiescence", "nonce": nonce,
                  "source_commit": self.plan["release_commit"],
                  "manifest_sha256": self.release["manifest_sha256"],
                  "marker_sha256": v6.sha256(raw), "initial_pid": review["keeper_pid"]}
        prepared = self.vault / ("prepared-" + nonce)
        prepared.mkdir(mode=0o700)
        create_private(prepared / "intent.json", canonical(intent))
        need(not os.path.lexists(self.active), "another operation appeared")
        prepared.rename(self.active)
        v6._fsync_dir(self.vault)
        create_private(self.marker, raw)
        return {"status": "hold_created", "nonce": nonce,
                "effect": "no service mutation; wait for exact drained acknowledgement"}

    def remove_marker(self, intent):
        need(private_read(self.marker, 4096) == marker_bytes(self.cfg, intent["nonce"]),
             "hold changed before reviewed removal")
        self.marker.unlink()
        v6._fsync_dir(self.marker.parent)

    def finish_resume(self, intent, fingerprint, pid, present):
        _, events, current = self.read_operation()
        need(current == present, "marker presence changed")
        if "release-intent" not in events:
            self.write_event("release-intent", intent, fingerprint, pid)
        if present:
            need(self.owner(intent, True)[0] == pid, "keeper changed before hold release")
            self.remove_marker(intent)
        def open_health():
            try:
                return self.owner(intent, False) == (pid, "open")
            except (OSError, ValueError, KeyError, v6.Hold):
                return False
        v6.wait_until(self.host, open_health, v6.HEALTH_WAIT_SECONDS,
                      "exact owner with open admission")
        _, events, present = self.read_operation()
        need(not present, "hold reappeared")
        if "released" not in events:
            self.write_event("released", intent, fingerprint, pid)
        archived = self.vault / ("completed-" + intent["nonce"])
        need(not os.path.lexists(archived), "completion archive already exists")
        self.active.rename(archived)
        v6._fsync_dir(self.vault)
        return {"status": "resumed", "keeper_pid": pid, "nonce": intent["nonce"]}

    def execute(self, action, fingerprint):
        need(isinstance(fingerprint, str) and HEX.fullmatch(fingerprint),
             "exact local review fingerprint required")
        review = self.inspect(action)
        need(review["fingerprint"] == fingerprint, "review changed; inspect again")
        step = review["step"]
        if step == "hold":
            return self.begin(review)
        intent = review["intent"]
        pid = review["keeper_pid"]
        if step == "stop":
            self.validate_paths()
            need(self.owner(intent, True) == (pid, "drained") and
                 private_read(self.marker, 4096) == marker_bytes(self.cfg, intent["nonce"]),
                 "exact drained hold changed before stop")
            self.write_event("stop-intent", intent, fingerprint, pid)
            # Admission remains held even if this call throws or the controller
            # dies. Never retry a recorded stop-intent.
            self.host.launchctl("bootout", f"gui/{self.host.uid}/{KEEPER}")
            v6.wait_until(self.host, lambda: KEEPER not in self.host.launchctl_list(),
                          v6.STOP_WAIT_SECONDS, "keeper unload")
            v6.wait_until(self.host, lambda: pid not in self.host.processes(),
                          v6.STOP_WAIT_SECONDS, "old keeper exit")
            self.stopped()
            self.write_event("stopped", intent, fingerprint, pid)
            return {"status": "stopped", "nonce": intent["nonce"], "hold_retained": True}
        if "resume-intent" not in review["events"]:
            self.write_event("resume-intent", intent, fingerprint, pid)
        if step == "bootstrap":
            # Exact same existing registration; do not enable a disabled
            # service, change a plist, or install a different release.
            self.host.launchctl("bootstrap", f"gui/{self.host.uid}", str(self.registration))
            pid, admission = self.owner(intent, True)
            need(admission == "drained", "restored owner has not drained")
        else:
            pid, _ = self.owner(intent, review["marker_present"])
        return self.finish_resume(intent, fingerprint, pid, review["marker_present"])



def upgrade_vault(home: Path) -> Path:
    return home / "Library/Application Support/llm-git-bridge/operator-upgrade"


class UpgradeHold:
    """Native-only, exact-release handoff; never a general hold bypass.

    The operator mutation guard is held throughout begin, drain, cutover and
    verification. Failures retain the exact intent and admission marker; a
    second activation cannot adopt or replay a partially executed handoff.
    """
    def __init__(self, old: Controller, target: Controller, review: dict):
        self.old, self.target, self.review = old, target, review
        self.home = old.home
        self.vault = upgrade_vault(self.home)
        self.active = self.vault / "active"
        self.intent = None
        self.raw = None
        self._recovery_locks_held = False

    @contextmanager
    def recovery_locks(self):
        need(not self._recovery_locks_held, "nested inverse lock acquisition")
        self.validate_marker()
        with self.old.unowned_locks():
            self._recovery_locks_held = True
            try:
                yield
            finally:
                self._recovery_locks_held = False

    def begin(self):
        v6.require_no_quiescence(self.home)
        self.old.validate_paths()
        pid, admission = self.old.owner(None, False)
        need(pid == self.review["keeper_pid"] and admission == "open",
             "installed owner changed before approved drain")
        need(marker_for(self.home, self.old.cfg) == marker_for(self.home, self.target.cfg),
             "target does not inherit the exact admission marker")
        for key in stage.IDENTITY:
            need(self.old.cfg[key] == self.target.cfg[key], "upgrade changes production identity")
        if not self.vault.exists():
            self.vault.mkdir(mode=0o700)
            v6._fsync_dir(self.vault.parent)
        stage._operator_owned_directory(self.home, self.vault, self.old.root, private_leaf=True)
        nonce = secrets.token_hex(32)
        marker = marker_bytes(self.old.cfg, nonce)
        self.intent = {"schema": 1, "kind": "operator_upgrade", "nonce": nonce,
                       "marker_sha256": v6.sha256(marker), "initial_pid": pid,
                       "review": self.review}
        self.raw = canonical(self.intent)
        prepared = self.vault / ("prepared-" + nonce)
        prepared.mkdir(mode=0o700)
        create_private(prepared / "intent.json", self.raw)
        need(not os.path.lexists(self.active), "another upgrade intent exists")
        prepared.rename(self.active)
        v6._fsync_dir(self.vault)
        create_private(self.old.marker, marker)

    def validate_intent(self, *, verify_target=True):
        need(self.intent is not None and self.raw is not None, "upgrade has no approved intent")
        stage._operator_owned_directory(self.home, self.active, self.old.root, private_leaf=True)
        need(private_read(self.active / "intent.json") == self.raw,
             "approved upgrade intent changed")
        need(not os.path.lexists(self.old.active), "unrelated quiescence operation exists")
        # The ordinary migration/rollback guard still rejects all markers;
        # this private path may recognize only its own exact marker.
        entries = list(self.old.marker.parent.iterdir())
        need(len(entries) <= 4096 and
             all(p == self.old.marker for p in entries
                 if p.name.startswith("maintenance-") and p.name.endswith(".json")),
             "other admission hold exists")
        if verify_target:
            release = v6.verify_release(self.target.plan)
            need(release["manifest_sha256"] == self.target.release["manifest_sha256"] and
                 release["config"] == self.target.cfg, "qualified target changed during upgrade")

    def validate_marker(self, *, verify_target=True):
        self.validate_intent(verify_target=verify_target)
        marker = private_read(self.old.marker, 4096)
        need(marker == marker_bytes(self.old.cfg, self.intent["nonce"]) and
             v6.sha256(marker) == self.intent["marker_sha256"],
             "approved upgrade admission marker changed")

    def drain(self, seconds=900):
        def drained():
            self.validate_marker(verify_target=False)
            pid = self.intent["initial_pid"]
            need(self.old.host.launchctl_list().get(KEEPER) == pid,
                 "original owner changed during drain")
            admission = self.old.health(pid)
            return (admission.get("state") == "drained" and
                    admission.get("nonce") == self.intent["nonce"] and
                    admission.get("hold_sha256") == self.intent["marker_sha256"])
        v6.wait_until(self.old.host, drained, seconds, "exact approved upgrade drain")
        self.pre_stop()

    def pre_stop(self, report=None):
        self.validate_marker()
        self.old.validate_paths()
        need(self.old.owner(self.intent, True) == (self.intent["initial_pid"], "drained"),
             "original owner no longer acknowledges exact drained upgrade")
        if report is None:
            report, service = self.old.strict_census()
        else:
            service = report["services"].get(KEEPER, {})
        need(service.get("loaded") is True and service.get("pid") == self.intent["initial_pid"] and
             set(report["daemon_processes"]) == {self.intent["initial_pid"]} and
             len(report["registrations"]) == 1 and
             report["registrations"][0].get("file") == str(self.old.registration) and
             report["registrations"][0].get("plist_sha256") == v6.sha256(self.old.release["plist_raw"]),
             "original owner or registration differs from approved handoff")
        self.old.clean_work(report)
        return report

    def bind_run(self, run_dir):
        self.validate_marker()
        create_private(self.active / "migration.json",
                       canonical({"run_dir": str(run_dir), "intent_sha256": v6.sha256(self.raw)}))

    def post_stop(self):
        self.validate_marker()
        # Positive kernel lock acquisition supplements the existing stopped census.
        with self.old.unowned_locks():
            need(KEEPER not in self.old.host.launchctl_list() and
                 self.intent["initial_pid"] not in self.old.host.processes(),
                 "old owner still exists after stop")

    def finish(self, result):
        self.validate_marker()
        pid = result["keeper_pid"]
        need(result["release_commit"] == self.target.plan["release_commit"] and
             result["manifest_sha256"] == self.target.release["manifest_sha256"] and
             pid != self.intent["initial_pid"], "new owner differs from approved target")
        def target_drained():
            self.validate_marker(verify_target=False)
            if self.target.host.launchctl_list().get(KEEPER) != pid:
                raise v6.Hold("target owner changed before opening admission")
            admission = self.target.health(pid)
            return (admission.get("state") == "drained" and
                    admission.get("nonce") == self.intent["nonce"] and
                    admission.get("hold_sha256") == self.intent["marker_sha256"])
        v6.wait_until(self.target.host, target_drained, v6.HEALTH_WAIT_SECONDS,
                      "target acknowledgement of inherited hold")
        self.target.validate_paths()
        need(self.target.owner(self.intent, True) == (pid, "drained"),
             "target lacks positive held-owner evidence")
        report, _ = self.target.strict_census()
        self.target.clean_work(report)
        create_private(self.active / "release-intent.json",
                       canonical({"keeper_pid": pid, "target": self.target.plan["release_commit"],
                                  "manifest_sha256": self.target.release["manifest_sha256"],
                                  "intent_sha256": v6.sha256(self.raw)}))
        self.validate_marker()
        self.target.remove_marker(self.intent)
        def opened():
            try:
                return self.target.owner(self.intent, False) == (pid, "open")
            except (OSError, ValueError, KeyError, v6.Hold):
                return False
        v6.wait_until(self.target.host, opened, v6.HEALTH_WAIT_SECONDS, "exact target with open admission")
        need(not os.path.lexists(self.target.marker), "upgrade marker reappeared")
        create_private(self.active / "released.json",
                       canonical({"keeper_pid": pid, "intent_sha256": v6.sha256(self.raw)}))
        return {"upgrade_nonce": self.intent["nonce"], "admission_reopened": True}

    def archive(self):
        self.validate_intent()
        need(not os.path.lexists(self.old.marker) and os.path.lexists(self.active / "released.json"),
             "cannot archive before verified admission release")
        receipt = v6._decode_recovery(private_read(self.active / "released.json"))
        need(set(receipt) == {"keeper_pid", "intent_sha256"} and
             receipt["intent_sha256"] == v6.sha256(self.raw) and
             type(receipt["keeper_pid"]) is int and receipt["keeper_pid"] > 0,
             "invalid admission release receipt")
        archived = self.vault / ("completed-" + self.intent["nonce"])
        need(not os.path.lexists(archived), "upgrade archive already exists")
        self.active.rename(archived)
        v6._fsync_dir(self.vault)




def canary_request(hold):
    ctl = hold.target
    manifest = ctl.release["manifest"]
    descriptor = ctl.cfg.get("trusted_operations", {}).get("conversation-workflows")
    helper = Path(ctl.plan["release_dir"]) / "conversation_workflows.py"
    need(ctl.cfg.get("preapproved_conversation_inspection") is True and
         isinstance(descriptor, dict) and descriptor.get("executable") == str(helper) and
         descriptor.get("executable_sha256") == manifest.get("conversation_workflows_sha256") and
         isinstance(descriptor.get("permitted_actions"), list) and
         "bridge-health" in descriptor["permitted_actions"] and
         descriptor.get("permitted_roots") == [ctl.cfg["allowed_root"]] and
         isinstance(manifest.get("conversation_workflows_sha256"), str) and
         HEX.fullmatch(manifest["conversation_workflows_sha256"]),
         "target lacks an exact preapproved health canary")
    rid = "upgrade-canary-" + hold.intent["nonce"]
    return {"protocol": 1, "id": rid, "operation_id": rid,
            "cwd": ctl.cfg["allowed_root"], "timeout_seconds": 30, "write_scope": "auto",
            "trusted_operation": {"name": "conversation-workflows", "action": "bridge-health"},
            "explanation": "Verify the exact new bridge release through its pinned mailbox after the reviewed upgrade."}


def verify_canary_receipt(hold, request, raw_request, raw_result):
    ctl = hold.target
    rid = request["id"]
    folder = ctl.state / "requests" / rid
    stage._operator_owned_directory(hold.home, folder, ctl.root)
    request_sha = v6.sha256(raw_request)
    need(private_read(folder / "request.json") == raw_request,
         "canary journal request differs from approved bytes")
    started = v6._decode_recovery(private_read(folder / "started.json"))
    finished = v6._decode_recovery(private_read(folder / "finished.json"))
    result = v6._decode_recovery(raw_result)
    need(started.get("request_sha256") == request_sha and
         finished == {"status": "completed", "request_sha256": request_sha} and
         not os.path.lexists(folder / "active.json") and
         type(result.get("protocol")) is int and result["protocol"] == 1 and
         result.get("kind") == "result" and result.get("id") == rid and
         result.get("request_sha256") == request_sha and result.get("status") == "completed" and
         type(result.get("exit_code")) is int and result["exit_code"] == 0 and
         all(result.get(k) is False for k in
             ("timed_out", "aborted_by_daemon_shutdown", "streams_incomplete", "output_limited")),
         "canary terminal receipt is not exact and complete")
    plan = result.get("write_scope")
    need(isinstance(plan, dict) and plan.get("effective") == "trusted_operation" and
         plan.get("trusted_operation_name") == "conversation-workflows" and
         plan.get("trusted_operation_action") == "bridge-health" and
         plan.get("trusted_operation_release_bound") is True and
         plan.get("trusted_operation_sha256") ==
             ctl.release["manifest"]["conversation_workflows_sha256"],
         "canary did not execute the exact release-bound health operation")
    try:
        stdout = base64.b64decode(result["stdout_b64"], validate=True)
    except (KeyError, ValueError, TypeError) as exc:
        raise v6.Hold("invalid canary stdout encoding") from exc
    need(len(stdout) == result.get("stdout_bytes") and v6.sha256(stdout) == result.get("stdout_sha256"),
         "canary stdout identity mismatch")
    health = v6._decode_recovery(stdout)
    owner = health.get("owner_census")
    need(health.get("bridge_version") == ctl.release["manifest"].get("bridge_version", "6") and
         health.get("build_source_commit") == ctl.plan["release_commit"] and
         health.get("build_code_integrity") == "matches_manifest" and
         isinstance(owner, dict) and owner.get("status") == "observed" and
         owner.get("single_expected_owner_observed") is True,
         "canary did not observe the exact new keeper")
    return {"schema": 1, "kind": "verified_upgrade_canary", "request_id": rid,
            "request_sha256": request_sha, "result_sha256": v6.sha256(raw_result),
            "intent_sha256": v6.sha256(hold.raw),
            "commit": ctl.plan["release_commit"], "manifest_sha256": ctl.release["manifest_sha256"]}


def verify_upgrade_canary(hold, pid):
    """Submit at most once; recover only from the exact observed receipt.

    Called after verified admission opening, as part of the approved upgrade.
    A failed or uncertain canary does not stop the now-running keeper, but
    leaves the durable upgrade intent active and blocks further maintenance.
    """
    hold.validate_intent()
    ctl = hold.target
    need(not os.path.lexists(ctl.marker) and ctl.owner(hold.intent, False) == (pid, "open"),
         "canary requires the exact open target owner")
    request = canary_request(hold)
    raw = canonical(request)
    name = request["id"] + ".json"
    remote = ctl.cfg["remote"]
    requests = ctl.cfg["requests_folder_id"]
    results = ctl.cfg["results_folder_id"]
    host = ctl.host
    source = hold.active / "canary-request.json"
    folder = ctl.state / "requests" / request["id"]
    if not os.path.lexists(source):
        need(not os.path.lexists(folder) and
             host.canary_matches(remote, requests, name) == 0 and
             host.canary_matches(remote, results, name) == 0,
             "canary request identity already exists")
        create_private(source, raw)
        # Any exception here is ambiguous; a later reviewed reconciliation
        # may only observe the receipt, never resubmit the request.
        host.canary_submit(remote, requests, name, source)
    else:
        need(private_read(source) == raw, "canary request identity changed")
    def finished():
        need(host.launchctl_list().get(KEEPER) == pid,
             "keeper changed during canary")
        return (os.path.lexists(folder / "finished.json") and
                os.path.lexists(folder / "result.json") and not os.path.lexists(folder / "active.json"))
    v6.wait_until(host, finished, 120, "exact canary terminal journal")
    result_raw = private_read(folder / "result.json", (1 << 20) + 1)
    receipt = verify_canary_receipt(hold, request, raw, result_raw)
    # Local FINISHED precedes remote publication. Check only this exact name,
    # with a bounded polling interval and no request replay.
    deadline = host.now() + 90
    while True:
        need(host.launchctl_list().get(KEEPER) == pid, "keeper changed during canary publication")
        if (host.canary_matches(remote, results, name) == 1 and
                host.canary_matches(remote, requests, name) == 0):
            break
        need(host.now() < deadline, "canary result not yet published; preserve exact request")
        host.sleep(5)
    need(host.canary_read(remote, results, name) == result_raw and
         host.canary_matches(remote, results, name) == 1 and
         host.canary_matches(remote, requests, name) == 0,
         "canary remote and local result bytes differ")
    hold.validate_intent()
    need(ctl.owner(hold.intent, False) == (pid, "open"), "keeper changed after canary")
    receipt["keeper_pid"] = pid
    path = hold.active / "canary-verified.json"
    if os.path.lexists(path):
        need(private_read(path) == canonical(receipt), "canary verification receipt changed")
    else:
        create_private(path, canonical(receipt))
    return {"mailbox_canary_verified": True, "canary_request_id": request["id"],
            "canary_result_sha256": receipt["result_sha256"]}


def load_upgrade_hold(home, expected, host):
    """Reconstruct only the exact durable native intent; never adopt a marker."""
    active = upgrade_vault(home) / "active"
    v6._private_recovery_dir(home, active)
    raw = private_read(active / "intent.json")
    intent = v6._decode_recovery(raw)
    need(set(intent) == {"schema", "kind", "nonce", "marker_sha256", "initial_pid", "review"} and
         type(intent["schema"]) is int and intent["schema"] == 1 and
         intent["kind"] == "operator_upgrade" and isinstance(intent["nonce"], str) and
         HEX.fullmatch(intent["nonce"]) and type(intent["initial_pid"]) is int and intent["initial_pid"] > 0 and
         isinstance(intent["review"], dict), "invalid active upgrade intent")
    review = intent["review"]
    fingerprint = review.get("fingerprint")
    need(review.get("kind") == "maintenance_activation" and review.get("commit") == expected and
         review.get("keeper_pid") == intent["initial_pid"] and review.get("drain_supported") is True and
         isinstance(fingerprint, str) and HEX.fullmatch(fingerprint) and
         v6.sha256(canonical({k: val for k, val in review.items() if k != "fingerprint"})) == fingerprint,
         "active upgrade review identity mismatch")
    commits = (review.get("source_commit"), review.get("commit"))
    need(all(isinstance(c, str) and stage.HASH.fullmatch(c) for c in commits) and
         commits[0] != commits[1], "invalid reviewed upgrade commits")
    controllers = []
    for prefix, commit in zip(("source", "target"), commits):
        path = home / ".config/local-executor-bridge-releases" / commit / "config.json"
        need(stage._config_path_is_private(home, path), "reviewed upgrade config is not private")
        cfg = v6._decode_recovery(private_read(path))
        plan = stage.plan_for(home, cfg, commit)
        release = v6.verify_release(plan)
        need(release["config_path"] == path and release["config"] == cfg and
             release["manifest_sha256"] == review[prefix + "_manifest_sha256"] and
             v6.sha256(private_read(path)) == review[prefix + "_config_sha256"] and
             v6.sha256(release["plist_raw"]) == review[prefix + "_registration_sha256"],
             "reviewed release or configuration changed during recovery")
        controllers.append(Controller(home, plan, cfg, release, host))
    old, target = controllers
    need(stage.activation_config_delta(old.cfg, target.cfg) == review["config_delta"] and
         v6.sha256(marker_bytes(old.cfg, intent["nonce"])) == intent["marker_sha256"],
         "upgrade policy or marker identity changed")
    hold = UpgradeHold(old, target, review)
    hold.intent, hold.raw = intent, raw
    hold.validate_intent()
    if os.path.lexists(hold.old.marker):
        hold.validate_marker()
    return hold


def upgrade_run(hold):
    path = hold.active / "migration.json"
    if not os.path.lexists(path):
        return None, [], None
    value = v6._decode_recovery(private_read(path))
    need(set(value) == {"run_dir", "intent_sha256"} and
         value["intent_sha256"] == v6.sha256(hold.raw), "upgrade run binding changed")
    run = Path(value["run_dir"])
    need(run.parent == v6.recovery_vault(hold.home) and re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run.name),
         "upgrade run is outside the managed recovery vault")
    v6._private_recovery_dir(hold.home, run)
    need(v6._decode_recovery(v6._recovery_bytes(run / "plan.json")) == hold.target.plan,
         "upgrade run plan changed")
    raw = v6._recovery_bytes(run / "events.jsonl")
    events = v6._action_lines(raw)
    need(events and events[0].get("event") == "begin" and
         events[0].get("run_dir") == str(run) and
         events[0].get("release_commit") == hold.target.plan["release_commit"],
         "upgrade run evidence differs from the reviewed target")
    return run, events, v6.sha256(raw)


def upgrade_release_record(hold, ctl, pid):
    return {"keeper_pid": pid, "target": ctl.plan["release_commit"],
            "manifest_sha256": ctl.release["manifest_sha256"],
            "intent_sha256": v6.sha256(hold.raw)}



def restored_source_stopped(hold):
    """Positive stopped original registration after a sealed inverse."""
    hold.validate_marker()
    hold.old.validate_paths()
    report = v6.census(hold.home, hold.old.host, queues=True)
    services = report["services"]
    registrations = report["registrations"]
    need(len(registrations) == 1 and registrations[0].get("label") == KEEPER and
         registrations[0].get("file") == str(hold.old.registration) and
         registrations[0].get("plist_sha256") == v6.sha256(hold.old.release["plist_raw"]) and
         not report["unregistered_daemons"] and not report["daemon_processes"] and
         not report["approval_apps"] and
         all(not svc["loaded"] for svc in services.values()) and
         hold.old.host.disabled_labels().get(KEEPER) is True,
         "original registration is not the sole stopped, disabled owner")
    hold.old.clean_work(report)
    return report


def restore_source_intent(hold, run):
    return {"schema": 1, "kind": "restore_original_owner",
            "intent_sha256": v6.sha256(hold.raw), "migration_run": str(run),
            "source_commit": hold.old.plan["release_commit"],
            "source_manifest_sha256": hold.old.release["manifest_sha256"]}


def sealed_source_recovery(hold, run, names, present):
    """Classify only the sealed pre-bootstrap inverse and its exact restoration."""
    need(run is not None, "sealed recovery requires its exact migration run")
    need("point_of_no_automatic_return" not in names and "bootstrapped" not in names and
         "complete" not in names, "target bootstrap may have occurred; no inverse is safe")
    restore_path = hold.active / "restore-source-intent.json"
    if names[-1] == "rollback_prepared":
        need(present, "sealed inverse requires the original admission hold")
        need(not os.path.lexists(restore_path), "unexpected original-owner restoration intent")
        with hold.recovery_locks():
            recovery, _ = v6.recovery_snapshot(run, hold.home, hold.old.host, held_upgrade=hold)
        return "sealed_rollback", recovery
    need(names[-1] == "rollback_filesystem_restored" and
         os.path.lexists(run / "rollback-started.json"),
         "incomplete inverse; preserve all evidence")
    if os.path.lexists(restore_path):
        need(private_read(restore_path) == canonical(restore_source_intent(hold, run)),
             "original-owner restoration intent changed")
        return "verify_restored_source", None
    need(present, "original-owner restoration requires the admission hold")
    with hold.old.unowned_locks():
        report = restored_source_stopped(hold)
    return "restore_original", {"census_fingerprint": report["fingerprint"]}


def upgrade_reconciliation_preview(hold):
    """Only prove cancellation before mutation or completion of an exact owner.

    No automatic service replay or rollback. An intermediate stopped owner,
    changed artifacts, or an uncertain filesystem transition remains held.
    """
    hold.validate_intent()
    present = os.path.lexists(hold.old.marker)
    if present:
        hold.validate_marker()
    run, events, events_digest = upgrade_run(hold)
    names = [e.get("event") for e in events]
    release_file = hold.active / "release-intent.json"
    prior_release = (v6._decode_recovery(private_read(release_file))
                     if os.path.lexists(release_file) else None)
    recovery = None
    if "service_mutation_intent" not in names:
        v6.require_reconciled_runs(hold.home)
        ctl = hold.old
        ctl.validate_paths()
        pid, admission = ctl.owner(hold.intent, present)
        need(pid == hold.intent["initial_pid"], "original owner changed before recovery")
        step = "cancel_before_mutation"
    elif "point_of_no_automatic_return" not in names:
        step, recovery = sealed_source_recovery(hold, run, names, present)
        ctl = hold.old
        if step == "verify_restored_source":
            ctl.validate_paths()
            pid, admission = ctl.owner(hold.intent, present)
            need(pid != hold.intent["initial_pid"] and
                 ((present and admission == "drained") or
                  (not present and admission == "open" and prior_release is not None)),
                 "original owner restoration is unproven; never replay bootstrap")
            if present:
                report, _ = ctl.strict_census()
                ctl.clean_work(report)
            step = "finish_restored_source"
        else:
            need(prior_release is None, "unexpected release intent before restoration")
            pid = None
    else:
        need(run is not None and "point_of_no_automatic_return" in names and
             "rollback_prepared" in names and not any(n in names for n in
                 ("rollback_begin", "rollback_step", "rollback_filesystem_restored")) and
             not os.path.lexists(run / "rollback-started.json"),
             "upgrade stopped at an uncertain pre-bootstrap boundary; preserve hold for sealed recovery")
        # Verify the original preservation seal even after bootstrap; the log
        # may grow but its sealed evidence must never have changed.
        seal = v6._decode_recovery(v6._recovery_bytes(run / "rollback-prepared.json"))
        evidence = {name: v6.sha256(v6._recovery_bytes(run / name)) for name in v6.RECOVERY_FILES}
        need(seal == {"schema": 1, "run_id": run.name,
                      "manifest_sha256": hold.target.release["manifest_sha256"],
                      "evidence": evidence}, "upgrade preservation seal changed")
        ctl = hold.target
        ctl.validate_paths()
        pid, admission = ctl.owner(hold.intent, present)
        need(pid != hold.intent["initial_pid"], "target owner was not independently established")
        if present:
            need(admission == "drained", "target has not acknowledged the inherited hold")
            report, _ = ctl.strict_census()
            ctl.clean_work(report)
        else:
            need(prior_release is not None, "missing marker without reviewed release intent")
        step = "finish_verified_target"
    if prior_release is not None:
        need(pid is not None and prior_release == upgrade_release_record(hold, ctl, pid),
             "prior admission release intent differs from verified owner")
    released_path = hold.active / "released.json"
    if os.path.lexists(released_path):
        need(not present and prior_release is not None and
             v6._decode_recovery(private_read(released_path)) ==
             {"keeper_pid": pid, "intent_sha256": v6.sha256(hold.raw)},
             "prior release evidence is inconsistent")
    result = {"kind": "upgrade_reconciliation", "step": step, "keeper_pid": pid,
              "commit": ctl.plan["release_commit"], "manifest_sha256": ctl.release["manifest_sha256"],
              "intent_sha256": v6.sha256(hold.raw), "marker_present": present,
              "migration_run": str(run) if run else None, "events_sha256": events_digest,
              "recovery": recovery,
              "effect": (
                  "Reverse only the sealed pre-bootstrap filesystem changes; keep all services disabled and the hold intact."
                  if step == "sealed_rollback" else
                  "Restore only the exact original disabled keeper under its existing hold; no admission release until independently reviewed."
                  if step == "restore_original" else
                  "Verify the exact existing owner, release only this admission hold, preserve every journal; no service replay.")}
    result["fingerprint"] = v6.sha256(canonical(result))
    return result, ctl, run


def reconcile_upgrade(home, expected, host, fingerprint=None, *, bridge_menu=False):
    with v6.operator_mutation_guard(home):
        hold = load_upgrade_hold(home, expected, host)
        if bridge_menu:
            native_parent(hold.target, bridge_menu=True)
        else:
            native_parent(hold.target)
        review, ctl, run = upgrade_reconciliation_preview(hold)
        if fingerprint is None:
            return review
        need(review["fingerprint"] == fingerprint, "exact upgrade reconciliation review changed")
        if review["step"] == "sealed_rollback":
            with hold.recovery_locks():
                hold.validate_marker()
                v6._rollback_locked(run, home, host, review["recovery"]["fingerprint"],
                                    held_upgrade=hold)
            return {"status": "upgrade_rollback_filesystem_restored", "hold_retained": True,
                    "next": "review exact original-owner restoration"}
        if review["step"] == "restore_original":
            # Record intent before either launchctl action. A failure after
            # this point is never retried by this controller.
            with hold.old.unowned_locks():
                current = restored_source_stopped(hold)
                need(current["fingerprint"] == review["recovery"]["census_fingerprint"],
                     "stopped owner changed since restoration review")
                create_private(hold.active / "restore-source-intent.json",
                               canonical(restore_source_intent(hold, run)))
            hold.validate_marker()
            hold.old.validate_paths()
            host.launchctl("enable", f"gui/{host.uid}/{KEEPER}")
            host.launchctl("bootstrap", f"gui/{host.uid}", str(hold.old.registration))
            pid, admission = hold.old.owner(hold.intent, True)
            need(pid != hold.intent["initial_pid"] and admission == "drained",
                 "original owner has not acknowledged the hold")
            return {"status": "upgrade_original_owner_restored", "keeper_pid": pid,
                    "hold_retained": True, "next": "review admission release"}
        pid = review["keeper_pid"]
        record = upgrade_release_record(hold, ctl, pid)
        path = hold.active / "release-intent.json"
        if not os.path.lexists(path):
            create_private(path, canonical(record))
        else:
            need(private_read(path) == canonical(record), "release intent changed before reconciliation")
        if review["marker_present"]:
            hold.validate_marker()
            need(ctl.owner(hold.intent, True)[0] == pid, "reviewed owner changed")
            ctl.remove_marker(hold.intent)
        def opened():
            try:
                return ctl.owner(hold.intent, False) == (pid, "open")
            except (OSError, ValueError, KeyError, v6.Hold):
                return False
        v6.wait_until(host, opened, v6.HEALTH_WAIT_SECONDS, "verified owner with open admission")
        need(not os.path.lexists(hold.old.marker), "admission marker reappeared")
        released = hold.active / "released.json"
        payload = canonical({"keeper_pid": pid, "intent_sha256": v6.sha256(hold.raw)})
        if not os.path.lexists(released):
            create_private(released, payload)
        else:
            need(private_read(released) == payload, "release receipt changed")
        canary = {}
        if review["step"] == "finish_verified_target" and run is not None:
            canary = verify_upgrade_canary(hold, pid)
            events = v6._action_lines(v6._recovery_bytes(run / "events.jsonl"))
            if events[-1].get("event") != "complete":
                log = v6.RunLog(run)
                log.event("independent_upgrade_reconciliation", fingerprint=fingerprint, keeper_pid=pid)
                log.event("complete", keeper_pid=pid, release_commit=ctl.plan["release_commit"],
                          manifest_sha256=ctl.release["manifest_sha256"], admission_reopened=True, **canary)
        hold.archive()
        return {"status": "upgrade_reconciled", "step": review["step"],
                "keeper_pid": pid, "admission_reopened": True, **canary}


def installed_controller(home, commit, plan_path, plan_digest, host):
    need(stage.HASH.fullmatch(commit) is not None, "invalid reviewed release")
    cfg_path = home / ".config/local-executor-bridge-releases" / commit / "config.json"
    need(stage._config_path_is_private(home, cfg_path), "installed config is not private")
    cfg = v6._decode_recovery(private_read(cfg_path))
    plan = stage.reviewed_migration_plan(home, cfg, commit, plan_path, plan_digest)
    release = v6.verify_release(plan)
    need(release["config"] == cfg and release["config_path"] == cfg_path,
         "installed configuration changed")
    script = Path(__file__).resolve()
    need(script == Path(plan["release_dir"]) / "operator_quiescence.py" and
         v6.sha256(private_read(script, 1 << 20)) ==
         release["manifest"].get("operator_quiescence_sha256"),
         "quiescence controller is not the verified release asset")
    stage.require_qualification(home, cfg, plan)
    v6._canonical_recovery_plan(home, plan)
    v6._require_independent_vault(home, release)
    v6.require_reconciled_runs(home)
    return Controller(home, plan, cfg, release, host)


def native_parent(controller, *, bridge_menu=False):
    need(sys.platform == "darwin", "maintenance controller requires macOS")
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    getpath = lib.proc_pidpath
    getpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    getpath.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)
    parent = os.getppid()
    n = getpath(parent, buf, len(buf))
    bundle, executable, digest_key = (
        ("Local Executor Approval.app", "local-executor-approval", "approval_app_executable_sha256")
        if bridge_menu else
        ("Local Executor Maintenance.app", "local-executor-maintenance", "maintenance_app_executable_sha256")
    )
    expected = Path(controller.plan["release_dir"]) / bundle / "Contents/MacOS" / executable
    need(0 < n < len(buf) and os.getppid() == parent and
         Path(os.fsdecode(buf.value)) == expected and expected.resolve(strict=True) == expected,
         "direct parent is not the exact release's native operator interface")
    stage._operator_owned_directory(controller.home, expected.parent, controller.root)
    need(v6.sha256(private_read(expected, 64 << 20)) ==
         controller.release["manifest"].get(digest_key),
         "native parent executable differs from manifest")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preview", "apply"))
    parser.add_argument("--action", required=True, choices=("pause", "resume"))
    parser.add_argument("--expected", required=True)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--fingerprint")
    args = parser.parse_args(argv)
    need(sys.platform == "darwin" and not any(os.environ.get(k) for k in (
        "CHATGPT_SHELL_BRIDGE_REQUEST_ID", "LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID",
        "LOCAL_EXECUTOR_CALLER_STATE_DIR", "LOCAL_EXECUTOR_CALLER_DRIVE_ROOT_FOLDER_ID",
        "_LOCAL_EXECUTOR_NESTED_VALIDATION")), "mailbox or nested context refused")
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    host = v6.Host()
    v6.verify_operator_context(host)
    # The same independent guard serializes migration, rollback and retirement.
    # Re-read installed evidence inside it before preview or mutation.
    with v6.operator_mutation_guard(home):
        ctl = installed_controller(home, args.expected, args.plan, args.plan_sha256, host)
        native_parent(ctl)
        if args.command == "preview":
            need(args.fingerprint is None, "unexpected preview fingerprint")
            result = ctl.inspect(args.action)
        else:
            result = ctl.execute(args.action, args.fingerprint)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, v6.Hold) as exc:
        print("QUIESCENCE_HOLD: " + str(exc), file=sys.stderr)
        raise SystemExit(3)
