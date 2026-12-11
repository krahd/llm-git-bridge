"""Durable project evaluation steps over exact ordinary model receipts.

The offline driver can request data, not execute inference or host commands.
The bridge issues one immutable, project-bound mailbox request at a time.
Its existing local-model journal and independent reconciliation remain the
authority for whether inference was submitted or completed.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import os
from pathlib import Path
import sys

from local_model import exact_keys, mailbox_identity, model_digest, require
from project_model_protocol import (
    MAX_ENVELOPE, MAX_DRIVER_EVENT, canonical, decode, driver_envelope,
    driver_next, identifier, make_receipt, sha, validate_ledger,
)
from project_model_profiles import (
    MAX_SPEC, private_directory, read_exact, read_record, storage, verify_bundle,
)

MAX_RECEIPT = 16 * 1024 * 1024
MAX_RESULT = 64 * 1024 * 1024


def validate_evaluation(value):
    exact_keys(value, ("schema", "action", "project_id", "profile_sha256",
                       "job_id", "expected_receipts"))
    require(type(value["schema"]) is int and value["schema"] == 1 and
            value["action"] in ("status", "step"), "unsupported project evaluation action")
    identifier(value["project_id"])
    identifier(value["job_id"])
    model_digest(value["profile_sha256"])
    require(type(value["expected_receipts"]) is int and 0 <= value["expected_receipts"] <= 128,
            "invalid expected receipt count")
    return value


def validate_binding(value):
    exact_keys(value, ("schema", "project_id", "profile_sha256", "job_id", "call"))
    require(type(value["schema"]) is int and value["schema"] == 1 and
            type(value["call"]) is int and 1 <= value["call"] <= 128,
            "invalid project inference binding")
    identifier(value["project_id"])
    identifier(value["job_id"])
    model_digest(value["profile_sha256"])
    return value


def release_context(bridge, cfg, *, require_model=True):
    root = Path(cfg["allowed_root"]).resolve()
    model = bridge.registered_operation_from_config(cfg, "local-model", "generate", root)
    home, _, manifest = bridge.local_model_release_evidence(model, cfg)
    for name in ("project_model_protocol", "project_model_profiles", "project_model_broker"):
        path = model.executable.parent / (name + ".py")
        require(manifest.get(name + "_sha256") == sha(
            bridge._private_release_bytes(path, home, 1 << 20)),
            "project broker differs from installed manifest")
    require(Path(__file__).resolve() == model.executable.parent / "project_model_broker.py",
            "project broker is not from the installed release")
    if not require_model:
        return home, root, None, None
    policy, profile_digest, _ = bridge.local_model_policy_for_release(model, cfg)
    require(policy.preapproved and policy.schema == 2 and policy.allow_chat_messages,
            "project broker requires enrolled multi-role inference")
    return home, root, policy, profile_digest


def discover_profiles(bridge, cfg):
    home, agent_root, model, model_profile_sha = release_context(bridge, cfg)
    root = storage(home, agent_root)
    current = private_directory(root / "current", home, agent_root)
    profiles = []
    names = []
    for path in current.iterdir():
        names.append(path)
        if len(names) > 32:
            raise ValueError("too many project profiles for bounded discovery")
    for path in sorted(names):
        try:
            project_id = identifier(path.stem)
            require(path.name == project_id + ".json", "unexpected project pointer name")
            pointer = decode(read_exact(path, MAX_SPEC, private=True))
            record_sha = pointer["record_sha256"]
            record, policy = read_record(root, project_id, record_sha, home, agent_root)
            if (record["mailbox"] == mailbox_identity(cfg) and
                    record["model_profile_sha256"] == model_profile_sha and
                    record["model_policy_sha256"] == model.identity):
                profiles.append({"project_id": project_id, "profile_sha256": record_sha,
                                 "max_calls": policy.as_dict()["max_calls"]})
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return {"schema": 1, "actions": ["status", "step"], "profiles": profiles,
            "runtime_checks": "verify_at_execution"} if profiles else None


def load_context(bridge, cfg, project_id, record_sha):
    home, agent_root, model, profile_sha = release_context(bridge, cfg)
    root = storage(home, agent_root)
    record, policy = read_record(root, project_id, record_sha, home, agent_root)
    require(record["mailbox"] == mailbox_identity(cfg) and
            record["model_profile_sha256"] == profile_sha and
            record["model_policy_sha256"] == model.identity,
            "project profile belongs to a different mailbox or model enrolment")
    return home, agent_root, root, model, record, policy


def evaluation_plan(bridge, cfg, value):
    validate_evaluation(value)
    _, _, _, model, record, policy = load_context(
        bridge, cfg, value["project_id"], value["profile_sha256"])
    require(value["expected_receipts"] <= policy.as_dict()["max_calls"],
            "expected receipts exceed reviewed budget")
    return {"project_model_evaluation": value, "project_policy_sha256": policy.identity,
            "project_model_profile_sha256": record["model_profile_sha256"],
            "project_model_policy_sha256": model.identity}


@contextmanager
def context_lock(bridge, cfg, project_id, profile_sha):
    # Match native enrolment lock order: local-model profile, then project
    # profile. Revocation waits/refuses while a new exact step is admitted.
    home, agent_root, model, model_profile_sha = release_context(bridge, cfg)
    model_lock = bridge._open_model_lock(
        home / "Library/Application Support/llm-git-bridge/.local-model-profile.lock",
        shared=True)
    try:
        root = storage(home, agent_root)
        with bridge._open_model_lock(root / ".review.lock", shared=True):
            yield load_context(bridge, cfg, project_id, profile_sha)
    finally:
        model_lock.close()


def job_identity(cfg, value, policy, model, record):
    return {"schema": 1, "kind": "project_model_job", "mailbox": mailbox_identity(cfg),
            "project_id": value["project_id"], "job_id": value["job_id"],
            "profile_sha256": value["profile_sha256"], "policy_sha256": policy.identity,
            "model_profile_sha256": record["model_profile_sha256"],
            "model_policy_sha256": model.identity}


def job_directory(cfg, value, home, agent_root, *, create=False):
    base = Path(cfg["state_dir"]).resolve() / "project-model-jobs"
    return private_directory(base / value["project_id"] / value["job_id"],
                             home, agent_root, create=create)


def ledger(folder, policy, model, cfg, value):
    max_calls = policy.as_dict()["max_calls"]
    receipts = []
    for number in range(1, max_calls + 1):
        path = folder / f"receipt-{number:03d}.json"
        if not os.path.lexists(path):
            break
        receipts.append(decode(read_exact(path, MAX_RECEIPT, private=True), MAX_RECEIPT))
    validate_ledger(policy, model, receipts)
    # No hidden later receipts or conflicting pending records.
    permitted = {"job.json", "gate.lock", "report.json"}
    permitted.update(f"receipt-{number:03d}.json" for number in range(1, len(receipts) + 1))
    permitted.update(f"pending-{number:03d}.json" for number in range(
        1, min(max_calls, len(receipts) + 1) + 1))
    entries = set()
    for path in folder.iterdir():
        entries.add(path.name)
        require(len(entries) <= 2 * max_calls + 3, "unexpected job journal size")
    require(entries <= permitted, "unexpected or noncontiguous project journal")
    for number in range(1, len(receipts) + 1):
        expected = pending_request(cfg, value, policy, {"call": number, "request": receipts[number-1]["request"]})
        require(read_exact(folder / f"pending-{number:03d}.json", MAX_ENVELOPE, private=True) ==
                pending_bytes(expected), "receipt differs from durable pending request")
    return receipts


def pending_request(cfg, value, policy, next_call):
    binding = {"schema": 1, "project_id": value["project_id"],
               "profile_sha256": value["profile_sha256"], "job_id": value["job_id"],
               "call": next_call["call"]}
    rid = "project-" + sha(canonical({"mailbox": mailbox_identity(cfg), "binding": binding}))
    return {"protocol": 1, "id": rid, "operation_id": rid,
            "cwd": str(Path(cfg["allowed_root"]).resolve()), "write_scope": "auto",
            "timeout_seconds": policy.as_dict()["max_step_seconds"],
            "explanation": "Execute one exact reviewed project-model evaluation call.",
            "trusted_operation": {"name": "local-model", "action": "generate",
                                  "parameters": next_call["request"]},
            "project_model_binding": binding}


def pending_bytes(request):
    # A single exact UTF-8 representation, including BOM, also works with
    # the measured Google Docs text export adapter. Preserve it verbatim.
    return b"\xef\xbb\xbf" + canonical(request)


def verify_pending(raw, cfg, value, policy, model, receipts):
    parsed = decode(raw, MAX_ENVELOPE)
    require(type(parsed.get("trusted_operation")) is dict, "invalid project pending operation")
    params = parsed["trusted_operation"].get("parameters")
    require(type(params) is dict and "messages" in params and "response_format" in params,
            "invalid pending inference parameters")
    call = len(receipts) + 1
    next_call = driver_next(policy, model, receipts, canonical({
        "schema": 1, "kind": "next", "call": call, "messages": params["messages"],
        "response_format": params["response_format"]}))
    require(raw == pending_bytes(pending_request(cfg, value, policy, next_call)),
            "pending inference bytes differ from reviewed scope")
    return parsed


def verified_receipt(bridge, cfg, raw, request, record, policy, model, call):
    home = Path.home().resolve()
    folder = Path(cfg["state_dir"]).resolve() / "requests" / request["id"]
    if not os.path.lexists(folder / "finished.json"):
        return None, ("awaiting_admitted_receipt" if os.path.lexists(folder / "request.json")
                      or os.path.lexists(folder / "started.json") else "awaiting_exact_receipt")
    if os.path.lexists(folder / "active.json"):
        return None, "awaiting_admitted_receipt"
    require(bridge._private_release_bytes(folder / "request.json", home, MAX_ENVELOPE + 1) == raw,
            "model request journal differs from project intent")
    finished = decode(bridge._private_release_bytes(folder / "finished.json", home))
    result_raw = bridge._private_release_bytes(folder / "result.json", home, MAX_RESULT + 1)
    result = decode(result_raw, MAX_RESULT)
    require(type(result.get("protocol")) is int and result["protocol"] == 1 and
            result.get("kind") == "result" and finished == {"status": result.get("status"), "request_sha256": sha(raw)} and
            result.get("id") == request["id"] and result.get("request_sha256") == sha(raw),
            "model terminal marker differs from exact request")
    if finished["status"] != "completed" or result.get("exit_code") != 0:
        # Never retry a blocked, rejected or indeterminate project call.
        return None, "blocked_" + ("indeterminate" if finished["status"] == "indeterminate" else "terminal_failure")
    started = decode(bridge._private_release_bytes(folder / "started.json", home))
    require(started.get("request_sha256") == sha(raw) and
            result.get("local_model_receipt_verified") is True and
            result.get("local_model_reconciliation_required") is False,
            "model inference lacks exact verified admission and completion")
    plan = result.get("write_scope")
    # Result metadata is not sufficient: verify the actual worker stream and
    # the installed profile identities, including the outer project binding.
    require(type(plan) is dict and plan.get("project_model_binding") == request["project_model_binding"] and
            plan.get("local_model_profile_sha256") == record["model_profile_sha256"] and
            plan.get("local_model_policy_sha256") == model.identity,
            "model receipt escaped project enrolment")
    stream = bridge.model_stream_evidence(folder / "model-stream.ndjson", plan, request)
    require(all(result.get(key) == value for key, value in stream.items()),
            "durable worker stream differs from result")
    payload = bridge.local_model_worker_result(result, plan, request)
    require(payload == result.get("local_model_result"), "worker payload differs from published receipt")
    directory = bridge._model_gate_directory(cfg, create=False)
    rid = request["id"]
    active, _ = bridge.local_model_active(directory, cfg)
    if active is not None and active["request_id"] == rid:
        return None, "awaiting_admitted_receipt"
    intent_raw = bridge._private_release_bytes(directory / ("intent-" + rid + ".json"), home)
    intent = decode(intent_raw)
    require(intent.get("request_id") == rid and intent.get("operation_id") == request["operation_id"] and
            intent.get("request_sha256") == sha(raw) and intent.get("mailbox") == mailbox_identity(cfg) and
            intent.get("profile_sha256") == record["model_profile_sha256"] and
            intent.get("model_request_sha256") == payload["request_sha256"] and
            intent.get("model_policy_sha256") == model.identity,
            "model attempt does not bind the exact project receipt")
    completed = directory / ("completed-" + rid + ".json")
    reconciled = directory / ("reconciled-" + rid + ".json")
    if os.path.lexists(completed):
        evidence = decode(bridge._private_release_bytes(completed, home))
        require(evidence == {"schema": 1, "kind": "local_model_attempt_completed",
                            "intent_sha256": sha(intent_raw), "result_sha256": sha(result_raw)},
                "model completion evidence changed")
    elif os.path.lexists(reconciled):
        evidence = decode(bridge._private_release_bytes(reconciled, home))
        require(evidence.get("kind") == "local_model_reconciliation_review" and
                evidence.get("request_id") == rid and evidence.get("intent_sha256") == sha(intent_raw) and
                evidence.get("result_sha256") == sha(result_raw) and evidence.get("terminal_result_verified") is True,
                "independent reconciliation does not prove this terminal result")
    else:
        return None, "awaiting_admitted_receipt"
    return make_receipt(policy, model, call,
                        request["trusted_operation"]["parameters"], payload), "verified"


def driver_argv(bridge, home, agent_root, bundle, record):
    require(sys.platform == "darwin" and bridge.SANDBOX_EXEC.is_file(),
            "project driver requires macOS Seatbelt")
    esc = bridge._sbpl_string
    runtime = Path(record["runtime"]["path"])
    # No inherited credentials/environment. Node's permission model limits
    # project code to bundle reads, no subprocesses/addons/workers; Seatbelt
    # independently denies every network and filesystem write.
    parts = ["(version 1)", "(allow default)", "(deny network*)",
             "(deny file-read-data)", "(deny file-write*)", '(allow file-write* (literal "/dev/null"))',
             "(deny process-fork)",
             "(deny signal (require-not (target self)))",
             f'(deny file-read* (subpath "{esc(str(home))}"))',
             f'(deny file-read* (subpath "{esc(str(agent_root))}"))',
             f'(allow file-read* (subpath "{esc(str(bundle))}"))',
             f'(allow file-read-data (subpath "{esc(str(bundle))}"))']
    # Allow read data only for the sealed bundle, the reviewed runtime and
    # ordinary OS/runtime libraries. The Node permission model further
    # limits JavaScript filesystem access to the sealed bundle.
    # Apple's dyld shared-cache location has several spellings across
    # macOS releases. Permit the OS Cryptex, not the entire Preboot or
    # System/Volumes/Data hierarchy (which may contain user data).
    roots = [Path("/System/Library"), Path("/System/Cryptexes/OS"),
             Path("/System/Volumes/Preboot/Cryptexes/OS"),
             Path("/private/preboot/Cryptexes/OS"),
             Path("/usr/lib"), Path("/usr/share"),
             Path("/private/var/db/dyld"), Path("/private/var/db/timezone")]
    # A standalone /usr/local/bin/node must not grant all of /usr/local.
    if runtime.parent in (Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
        roots.append(runtime.parent.parent / "lib")
    else:
        roots.append(runtime.parent.parent)
    if runtime.is_relative_to(Path("/opt/homebrew/Cellar")):
        roots.append(Path("/opt/homebrew/Cellar"))
    if runtime.is_relative_to(Path("/usr/local/Cellar")):
        roots.append(Path("/usr/local/Cellar"))
    for root in roots:
        parts.append(f'(allow file-read-data (subpath "{esc(str(root))}"))')
    # Hosted kernel evidence: dyld aborts when the literal root directory
    # itself is denied file-read-data. Permit that directory entry only;
    # do not allow the "/" subtree or relax the general read-data denial.
    for node in ("/", "/dev/null", "/dev/urandom", "/dev/random", "/private/etc/localtime", "/usr/bin/env", str(runtime)):
        parts.append(f'(allow file-read-data (literal "{node}"))')
    parts.extend(["(deny process-exec)",
                  '(allow process-exec (literal "/usr/bin/env"))',
                  f'(allow process-exec (literal "{esc(str(runtime))}"))'])
    for parent in bundle.parents:
        parts.append(f'(allow file-read-metadata (literal "{esc(str(parent))}"))')
        if parent == home.parent:
            break
    return [str(bridge.SANDBOX_EXEC), "-p", "".join(parts), "/usr/bin/env", "-i",
            "PATH=/usr/bin:/bin", "LANG=en_US.UTF-8", str(runtime),
            # Offline drivers do not need TLS or host OpenSSL configuration.
            # Use the already permitted empty device, not Homebrew etc/ or
            # configuration that could load unreviewed providers or includes.
            "--openssl-config=/dev/null",
            "--permission", "--allow-fs-read=" + str(bundle), str(bundle / record["driver"])]


def run_driver(bridge, cfg, context, value, receipts, timeout, on_spawn):
    home, agent_root, root, model, record, policy = context
    bundle = verify_bundle(root, record, policy, home, agent_root)
    envelope = driver_envelope(policy, model, value["job_id"], receipts)
    result = bridge.run_shell(bundle, "offline reviewed project driver", envelope,
                             min(timeout, 30), cfg.get("shell", bridge.DEFAULT_SHELL),
                             MAX_DRIVER_EVENT, on_spawn=on_spawn,
                             argv_override=driver_argv(bridge, home, agent_root, bundle, record))
    require(type(result.get("exit_code")) is int and result["exit_code"] == 0 and
            all(result.get(key) is False for key in ("timed_out", "aborted_by_daemon_shutdown",
                                                     "streams_incomplete", "output_limited")),
            "offline driver did not return an exact bounded result")
    raw = base64.b64decode(result["stdout_b64"], validate=True)
    # Verify the immutable copy and runtime again before trusting output.
    verify_bundle(root, record, policy, home, agent_root)
    return driver_next(policy, model, receipts, raw)


def advance(bridge, cfg, value, expected_plan, timeout, on_spawn, *, runner=run_driver):
    validate_evaluation(value)
    with context_lock(bridge, cfg, value["project_id"], value["profile_sha256"]) as context:
        home, agent_root, root, model, record, policy = context
        require(evaluation_plan(bridge, cfg, value) == expected_plan, "project admission changed")
        folder = job_directory(cfg, value, home, agent_root, create=value["action"] == "step")
        with bridge._open_model_lock(folder / "gate.lock", create=value["action"] == "step"):
            identity = canonical(job_identity(cfg, value, policy, model, record))
            job = folder / "job.json"
            if not os.path.lexists(job):
                require(value["action"] == "step" and value["expected_receipts"] == 0 and
                        all(path.name == "gate.lock" for path in folder.iterdir()),
                        "uninitialised project job")
                bridge.atomic_create(job, identity)
            require(read_exact(job, MAX_SPEC, private=True) == identity,
                    "job ID already belongs to another review")
            receipts = ledger(folder, policy, model, cfg, value)
            require(value["expected_receipts"] == len(receipts) or value["action"] == "status",
                    "receipt count changed; inspect status")
            summary = {"exit_code": 0, "project_id": value["project_id"], "job_id": value["job_id"],
                       "profile_sha256": value["profile_sha256"]}
            report = folder / "report.json"
            if os.path.lexists(report):
                terminal = decode(read_exact(report, MAX_DRIVER_EVENT, private=True), MAX_DRIVER_EVENT)
                require(terminal.get("call_count") == len(receipts) and terminal.get("kind") in ("complete", "failed") and
                        terminal.get("profile_sha256") == policy.identity and
                        terminal.get("report_sha256") == sha(canonical(terminal["report"])),
                        "project terminal report is inconsistent")
                return {**summary, "receipt_count": len(receipts), "disposition": terminal["kind"],
                        "project_report": terminal}
            number = len(receipts) + 1
            pending = folder / f"pending-{number:03d}.json"
            if os.path.lexists(pending):
                raw = read_exact(pending, MAX_ENVELOPE, private=True)
                request = verify_pending(raw, cfg, value, policy, model, receipts)
                receipt, disposition = verified_receipt(bridge, cfg, raw, request, record, policy, model, number)
                if receipt is None or value["action"] == "status":
                    return {**summary, "receipt_count": len(receipts),
                            "disposition": disposition,
                            "pending_request_id": request["id"], "pending_request_sha256": sha(raw),
                            **({"pending_request_b64": base64.b64encode(raw).decode("ascii"),
                                "submission_advice": "Reconcile exact mailbox identity before submitting; never replay an ambiguous upload."}
                               if disposition == "awaiting_exact_receipt" else {})}
                updated = [*receipts, receipt]
                validate_ledger(policy, model, updated)
                bridge.atomic_create(folder / f"receipt-{number:03d}.json", canonical(receipt))
                receipts = updated
            if value["action"] == "status":
                return {**summary, "receipt_count": len(receipts), "disposition": "ready"}
            next_event = runner(bridge, cfg, context, value, receipts, timeout, on_spawn)
            if next_event["kind"] != "inference":
                bridge.atomic_create(report, canonical(next_event))
                return {**summary, "receipt_count": len(receipts), "disposition": next_event["kind"],
                        "project_report": next_event}
            raw = pending_bytes(pending_request(cfg, value, policy, next_event))
            require(len(raw) <= cfg.get("max_request_bytes", bridge.DEFAULT_MAX_REQUEST_BYTES),
                    "project inference exceeds mailbox request ceiling")
            verify_pending(raw, cfg, value, policy, model, receipts)
            pending = folder / f"pending-{next_event['call']:03d}.json"
            bridge.atomic_create(pending, raw)
            return {**summary, "receipt_count": len(receipts), "disposition": "awaiting_exact_receipt",
                    "pending_request_id": decode(raw)["id"], "pending_request_sha256": sha(raw),
                    "pending_request_b64": base64.b64encode(raw).decode("ascii"),
                    "submission_advice": "Submit these exact bytes only after confirming no prior upload or journal."}


@contextmanager
def admit_inference(bridge, cfg, binding, raw):
    """Hold current project profile through durable model STARTED admission."""
    validate_binding(binding)
    home, agent_root, root, model, record, policy = load_context(
        bridge, cfg, binding["project_id"], binding["profile_sha256"])
    with bridge._open_model_lock(root / ".review.lock", shared=True):
        home, agent_root, root, model, record, policy = load_context(
            bridge, cfg, binding["project_id"], binding["profile_sha256"])
        folder = job_directory(cfg, binding, home, agent_root)
        with bridge._open_model_lock(folder / "gate.lock"):
            require(read_exact(folder / "job.json", MAX_SPEC, private=True) ==
                    canonical(job_identity(cfg, binding, policy, model, record)), "project job changed")
            receipts = ledger(folder, policy, model, cfg, binding)
            require(binding["call"] == len(receipts) + 1 and
                    not os.path.lexists(folder / "report.json"), "project call no longer pending")
            expected = read_exact(folder / f"pending-{binding['call']:03d}.json",
                                  MAX_ENVELOPE, private=True)
            require(expected == raw, "project inference does not match exact durable request")
            verify_pending(raw, cfg, binding, policy, model, receipts)
            yield
