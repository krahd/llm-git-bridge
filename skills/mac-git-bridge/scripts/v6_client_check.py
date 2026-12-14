#!/usr/bin/env python3
"""Offline Local Executor Bridge v6 client envelope checks; never submits commands."""
import argparse
import base64
import binascii
import hashlib
import json
import re
import sys
from pathlib import Path

ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z", re.ASCII)
SCOPES = {"auto", "read_only", "repository", "system"}
STATUSES = {"completed", "rejected", "indeterminate"}


class CheckError(ValueError):
    pass


def _unique_pairs(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise CheckError(f"duplicate JSON key: {key}")
        data[key] = value
    return data


def _reject_constant(value):
    raise CheckError("nonfinite JSON value")


def _load(path, limit=2 * 1024 * 1024):
    with Path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise CheckError("file exceeds bounded envelope size")
    try:
        parsed = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_pairs,
                            parse_constant=_reject_constant)
    except (ValueError, UnicodeError) as exc:
        raise CheckError(f"invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CheckError("expected JSON object")
    return parsed, raw


def _sha(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _model_parameters(value):
    if type(value) is not dict or type(value.get("schema")) is not int or value["schema"] not in (1, 2):
        raise CheckError("invalid local-model schema")
    if value.get("action") == "status":
        if value["schema"] != 1 or set(value) != {"schema", "action"}:
            raise CheckError("invalid local-model status parameters")
        return
    keys = {"schema", "action", "model", "digest", "context", "max_tokens", "thinking"}
    extra = {"prompt"} if value["schema"] == 1 else {"messages", "response_format", "temperature_milli"}
    if value.get("action") != "generate" or set(value) != keys | extra:
        raise CheckError("invalid local-model generation parameters")
    name = value["model"]
    if (type(name) is not str or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,127})?:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)
            or name.lower().endswith(("-cloud", ":cloud")) or not _sha(value["digest"])):
        raise CheckError("invalid explicit local model tag or digest")
    if value["schema"] == 1:
        texts = [value["prompt"]]
    else:
        messages = value["messages"]
        if (type(messages) is not list or not 1 <= len(messages) <= 64
                or any(type(x) is not dict or set(x) != {"role", "content"}
                       or x["role"] not in ("system", "user", "assistant") for x in messages)
                or messages[-1]["role"] != "user" or value["response_format"] not in (None, "json")):
            raise CheckError("invalid model messages or response format")
        temperature = value["temperature_milli"]
        if temperature is not None and (type(temperature) is not int or not 0 <= temperature <= 2000):
            raise CheckError("invalid model temperature")
        texts = [x["content"] for x in messages]
    if any(type(text) is not str or not text.strip() or "\x00" in text for text in texts):
        raise CheckError("invalid model prompt")
    try:
        size = sum(len(text.encode("utf-8")) for text in texts)
    except UnicodeError as exc:
        raise CheckError("invalid model prompt encoding") from exc
    if size > 131072:
        raise CheckError("model prompt exceeds absolute contract bound")
    context, tokens = value["context"], value["max_tokens"]
    if (type(context) is not int or not 512 <= context <= 32768 or
            type(tokens) is not int or not 1 <= tokens <= 4096 or tokens >= context
            or (value["thinking"] is not None and type(value["thinking"]) is not bool)):
        raise CheckError("invalid model context, output or thinking bounds")


def check_request(path):
    d, raw = _load(path)
    return _check_request_bytes(path, d, raw)


def _check_request_bytes(path, d, raw):
    rid = d.get("id")
    if not isinstance(rid, str) or ID_RE.fullmatch(rid) is None:
        raise CheckError("invalid lowercase ASCII request id")
    if Path(path).name != f"{rid}.json":
        raise CheckError("request filename must match id")
    if type(d.get("protocol")) is not int or d["protocol"] != 1:
        raise CheckError("expected protocol 1")
    cwd = d.get("cwd")
    if not isinstance(cwd, str) or not cwd.startswith("/") or ".." in Path(cwd).parts:
        raise CheckError("cwd must be an absolute path without parent traversal")
    trusted = d.get("trusted_operation")
    proposal = d.get("maintenance_proposal")
    model_control = d.get("local_model_control")
    evaluation = d.get("project_model_evaluation")
    binding = d.get("project_model_binding")
    command = d.get("command")
    def project_fields(value, fields):
        if (type(value) is not dict or set(value) != fields or type(value["schema"]) is not int
                or value["schema"] != 1 or not _sha(value["profile_sha256"])
                or not all(type(value[k]) is str and ID_RE.fullmatch(value[k])
                           for k in ("project_id", "job_id"))):
            raise CheckError("invalid project model identity")
    if binding is not None:
        project_fields(binding, {"schema", "project_id", "profile_sha256", "job_id", "call"})
        if (type(binding["call"]) is not int or not 1 <= binding["call"] <= 128
                or type(trusted) is not dict or trusted.get("name") != "local-model"
                or trusted.get("action") != "generate" or evaluation is not None
                or proposal is not None or model_control is not None):
            raise CheckError("invalid project model binding")
    if evaluation is not None:
        project_fields(evaluation, {"schema", "action", "project_id", "profile_sha256",
                                    "job_id", "expected_receipts"})
        if (evaluation["action"] not in ("status", "step") or
                type(evaluation["expected_receipts"]) is not int or
                not 0 <= evaluation["expected_receipts"] <= 128 or
                command is not None or proposal is not None or model_control is not None
                or trusted is not None or "stdin_b64" in d or
                type(d.get("operation_id")) is not str or not ID_RE.fullmatch(d["operation_id"])):
            raise CheckError("invalid project evaluation request")
    elif model_control is not None:
        if (command is not None or proposal is not None or trusted is not None or "stdin_b64" in d
                or type(model_control) is not dict
                or set(model_control) != {"schema", "action", "target_request_id",
                                          "target_request_sha256", "target_operation_id"}
                or type(model_control["schema"]) is not int or model_control["schema"] != 1
                or model_control["action"] != "cancel"
                or not all(type(model_control[k]) is str and ID_RE.fullmatch(model_control[k])
                           for k in ("target_request_id", "target_operation_id"))
                or type(model_control["target_request_sha256"]) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", model_control["target_request_sha256"])
                or not isinstance(d.get("operation_id"), str) or not ID_RE.fullmatch(d["operation_id"])):
            raise CheckError("invalid exact local-model cancellation")
    elif proposal is not None:
        if (command is not None or trusted is not None or "stdin_b64" in d
                or type(proposal) is not dict
                or set(proposal) != {"schema", "action", "current_commit", "target_commit"}
                or type(proposal["schema"]) is not int or proposal["schema"] != 1
                or proposal["action"] != "propose-update"
                or not all(type(proposal[k]) is str and re.fullmatch(r"[0-9a-f]{40}", proposal[k])
                           for k in ("current_commit", "target_commit"))
                or proposal["current_commit"] == proposal["target_commit"]
                or not isinstance(d.get("operation_id"), str)
                or not ID_RE.fullmatch(d["operation_id"])):
            raise CheckError("invalid advisory maintenance proposal")
    elif trusted is not None:
        if isinstance(trusted, dict) and trusted.get("name") == "local-model":
            if (command is not None or set(trusted) != {"name", "action", "parameters"}
                    or trusted.get("action") not in ("status", "generate")
                    or type(trusted["parameters"]) is not dict
                    or trusted["parameters"].get("action") != trusted["action"]
                    or type(trusted["parameters"].get("schema")) is not int
                    or trusted["parameters"]["schema"] not in (1, 2) or "stdin_b64" in d):
                raise CheckError("invalid typed local-model operation")
            _model_parameters(trusted["parameters"])
        elif command is not None or not isinstance(trusted, dict) or set(trusted) != {"name", "action"} or any(not isinstance(v, str) for v in trusted.values()):
            raise CheckError("invalid trusted_operation (or combined shell command)")
        opid = d.get("operation_id")
        if not isinstance(opid, str) or not ID_RE.fullmatch(opid):
            raise CheckError("trusted_operation requires valid operation_id")
    elif not isinstance(command, str) or not command or len(command.encode("utf-8")) > 256 * 1024:
        raise CheckError("missing or oversized command")
    explanation = d.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip() or len(explanation.encode("utf-8")) > 4096:
        raise CheckError("missing or oversized explanation")
    timeout = d.get("timeout_seconds", 60)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise CheckError("timeout_seconds must be an integer in 1..300")
    scope = d.get("write_scope", "auto")
    if not isinstance(scope, str) or scope not in SCOPES:
        raise CheckError("invalid write_scope")
    if (trusted is not None or proposal is not None or model_control is not None or evaluation is not None) and (scope != "auto" or d.get("stdin_b64") is not None):
        raise CheckError("trusted_operation requires auto scope and no stdin")
    opid = d.get("operation_id")
    if opid is not None and (not isinstance(opid, str) or not ID_RE.fullmatch(opid)):
        raise CheckError("invalid operation_id")
    if "stdin_b64" in d:
        if not isinstance(d["stdin_b64"], str):
            raise CheckError("stdin_b64 must be a string")
        try:
            raw_stdin = base64.b64decode(d["stdin_b64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise CheckError("invalid stdin_b64") from exc
        if len(raw_stdin) > 1024 * 1024:
            raise CheckError("stdin exceeds 1 MiB")
    return {"id": rid, "sha256": hashlib.sha256(raw).hexdigest(), "write_scope": scope}


def _check_model_result(d, params):
    plan, result = d.get("write_scope"), d.get("local_model_result")
    if (type(plan) is not dict or type(result) is not dict
            or d.get("local_model_receipt_verified") is not True
            or d.get("local_model_reconciliation_required") is not False
            or d.get("stdout_capture_failed") is not False
            or d.get("local_model_worker_cancelled", False) is not False
            or any(d.get(k) is not False for k in ("timed_out", "streams_incomplete",
                                                   "output_limited", "aborted_by_daemon_shutdown"))):
        raise CheckError("local-model receipt is not verified and complete")
    policy = plan.get("local_model_policy_sha256")
    if not _sha(policy):
        raise CheckError("missing local-model policy identity")
    identity = hashlib.sha256(_canonical({"policy_sha256": policy, "request": params})).hexdigest()
    if (plan.get("local_model_request_sha256") != identity or result.get("request_sha256") != identity
            or result.get("policy_sha256") != policy or result.get("action") != params["action"]
            or type(result.get("schema")) is not int or result["schema"] != 1
            or result.get("cloud_disabled") is not True):
        raise CheckError("local-model request or policy identity mismatch")
    try:
        raw = base64.b64decode(d["stdout_b64"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise CheckError("invalid local-model stream encoding") from exc
    digest = hashlib.sha256(raw).hexdigest()
    if (len(raw) > 16 * 1024 * 1024 or not raw.endswith(b"\n") or
            type(d.get("stdout_bytes")) is not int or type(d.get("local_model_stream_bytes")) is not int
            or d["stdout_bytes"] != len(raw) or d["local_model_stream_bytes"] != len(raw)
            or d.get("stdout_sha256") != digest or d.get("local_model_stream_sha256") != digest):
        raise CheckError("local-model stream digest mismatch")
    lines = raw.split(b"\n")[:-1]
    if not 1 <= len(lines) <= 16386:
        raise CheckError("local-model stream event count exceeds bound")
    terminal = None
    begun = False
    parts = {"content": [], "thinking": []}
    size = 0
    for index, line in enumerate(lines):
        try:
            event = json.loads(line, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
        except (ValueError, UnicodeError) as exc:
            raise CheckError("invalid local-model stream event") from exc
        if type(event) is not dict or type(event.get("schema")) is not int or event["schema"] != 1 or terminal is not None:
            raise CheckError("invalid or trailing local-model stream event")
        if event.get("event") == "begin":
            expected = {"schema": 1, "event": "begin", "action": "generate", "request_sha256": identity,
                        "policy_sha256": policy, "model": params.get("model"), "digest": params.get("digest")}
            if index != 0 or params["action"] != "generate" or event != expected:
                raise CheckError("local-model begin identity mismatch")
            begun = True
        elif event.get("event") == "delta":
            if not begun or set(event) != {"schema", "event", "content", "thinking"} or not all(type(event[k]) is str for k in parts):
                raise CheckError("invalid local-model delta")
            try:
                size += sum(len(event[k].encode("utf-8")) for k in parts)
            except UnicodeError as exc:
                raise CheckError("invalid local-model text encoding") from exc
            if size > 2 * 1024 * 1024:
                raise CheckError("local-model stream text exceeds bound")
            for k in parts:
                parts[k].append(event[k])
        elif event.get("event") == "complete":
            if (set(event) != {"schema", "event", "result"} or type(event["result"]) is not dict
                    or (params["action"] == "generate" and not begun)
                    or (params["action"] == "status" and index != 0)):
                raise CheckError("invalid local-model terminal event")
            terminal = event["result"]
            if begun:
                for k in parts:
                    content = "".join(parts[k])
                    data = content.encode("utf-8")
                    if (k in terminal or type(terminal.get(k + "_bytes")) is not int
                            or terminal.pop(k + "_bytes") != len(data)
                            or terminal.pop(k + "_sha256", None) != hashlib.sha256(data).hexdigest()):
                        raise CheckError("local-model terminal text digest mismatch")
                    terminal[k] = content
        else:
            raise CheckError("unexpected local-model stream event")
    try:
        matched = terminal is not None and _canonical(terminal) == _canonical(result)
    except (ValueError, UnicodeError) as exc:
        raise CheckError("invalid local-model terminal payload") from exc
    if not matched:
        raise CheckError("local-model terminal payload differs from captured stream")
    if params["action"] == "generate":
        if (any(result.get(k) != params[k] for k in ("model", "digest", "context", "max_tokens"))
                or type(result.get("context")) is not int or type(result.get("max_tokens")) is not int
                or _canonical(result.get("thinking_setting")) != _canonical(params["thinking"])
                or result.get("done_reason") not in ("stop", "length")
                or type(result.get("metrics")) is not dict
                or type(result["metrics"].get("eval_count")) is not int
                or not 0 <= result["metrics"]["eval_count"] <= params["max_tokens"]):
            raise CheckError("local-model result differs from requested model or bounds")
        if params["schema"] == 2 and (type(result.get("request_schema")) is not int
                or result["request_schema"] != 2 or "response_format" not in result
                or result["response_format"] != params["response_format"]
                or "temperature_milli" not in result
                or type(result["temperature_milli"]) is not type(params["temperature_milli"])
                or result["temperature_milli"] != params["temperature_milli"]):
            raise CheckError("local-model result differs from requested format")
    return {"model_receipt_verified": True, "model_request_sha256": identity}


def check_result(path, request_path):
    request, raw_request = _load(request_path)
    expected = _check_request_bytes(request_path, request, raw_request)
    d, _ = _load(path, 64 * 1024 * 1024)
    if type(d.get("protocol")) is not int or d.get("protocol") != 1 or d.get("kind") != "result":
        raise CheckError("not a protocol-1 result")
    if d.get("id") != expected["id"] or Path(path).name != f"{expected['id']}.json":
        raise CheckError("result ID/filename does not match request")
    if d.get("request_sha256") != expected["sha256"]:
        raise CheckError("result request hash does not match exact request bytes")
    status = d.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        raise CheckError("unknown or missing terminal status")
    if status != "completed":
        raise CheckError(f"request did not complete: {status}")
    code = d.get("exit_code")
    if type(code) is not int or code != 0:
        raise CheckError(f"command failed (exit_code={code!r})")
    if any(d.get(k, False) is not False for k in ("timed_out", "output_limited",
             "streams_incomplete", "aborted_by_daemon_shutdown", "stdout_capture_failed")):
        raise CheckError("command timed out or output was incomplete")
    details = {}
    trusted = request.get("trusted_operation")
    if type(trusted) is dict and trusted.get("name") == "local-model":
        details = _check_model_result(d, trusted["parameters"])
    if request.get("project_model_binding") is not None:
        if d.get("write_scope", {}).get("project_model_binding") != request["project_model_binding"]:
            raise CheckError("project inference receipt lost its binding")
    if request.get("project_model_evaluation") is not None:
        evaluation = request["project_model_evaluation"]
        if (any(d.get(key) != evaluation[key] for key in ("project_id", "job_id", "profile_sha256"))
                or type(d.get("receipt_count")) is not int or not 0 <= d["receipt_count"] <= 128
                or d.get("disposition") not in ("ready", "awaiting_exact_receipt", "verified",
                    "awaiting_admitted_receipt", "blocked_indeterminate", "blocked_terminal_failure", "complete", "failed")):
            raise CheckError("project evaluation receipt identity mismatch")
        if d["disposition"] == "awaiting_exact_receipt":
            try:
                pending = base64.b64decode(d["pending_request_b64"], validate=True)
                rid = d["pending_request_id"]
                if not isinstance(rid, str) or hashlib.sha256(pending).hexdigest() != d["pending_request_sha256"]:
                    raise ValueError("pending request digest")
                if not pending.startswith(b"\xef\xbb\xbf"):
                    raise ValueError("pending request encoding")
                parsed = json.loads(pending.decode("utf-8-sig"), object_pairs_hook=_unique_pairs,
                                    parse_constant=_reject_constant)
                _check_request_bytes(Path(rid + ".json"), parsed, pending)
                binding = parsed.get("project_model_binding")
                if binding != {"schema": 1, "project_id": evaluation["project_id"],
                               "profile_sha256": evaluation["profile_sha256"],
                               "job_id": evaluation["job_id"], "call": d["receipt_count"] + 1}:
                    raise ValueError("pending binding")
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                raise CheckError("project pending request is not exact") from exc
        if d["disposition"] in ("complete", "failed"):
            terminal = d.get("project_report")
            if (type(terminal) is not dict or terminal.get("kind") != d["disposition"]
                    or terminal.get("call_count") != d["receipt_count"]
                    or type(terminal.get("report")) is not dict
                    or not _sha(terminal.get("report_sha256"))):
                raise CheckError("project terminal report identity mismatch")
            raw_report = json.dumps(terminal["report"], ensure_ascii=True, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("ascii")
            if hashlib.sha256(raw_report).hexdigest() != terminal["report_sha256"]:
                raise CheckError("project terminal report digest mismatch")
        details = {"project_evaluation_verified": True, "disposition": d["disposition"],
                   "receipt_count": d["receipt_count"]}
    if request.get("local_model_control") is not None:
        if (d.get("local_model_control") != request["local_model_control"]
                or type(d.get("cancellation_requested")) is not bool
                or d.get("server_stopped_verified") is not False
                or d.get("disposition") != ("requested" if d["cancellation_requested"] else "no_exact_live_attempt")):
            raise CheckError("invalid exact cancellation receipt")
        details = {"cancellation_requested": d["cancellation_requested"], "server_stopped_verified": False}
    if request.get("maintenance_proposal") is not None:
        if (d.get("proposal_id") != request["id"] or not _sha(d.get("proposal_sha256"))
                or d.get("target_commit") != request["maintenance_proposal"]["target_commit"]
                or d.get("service_changes") is not False or d.get("operator_review_required") is not True):
            raise CheckError("invalid advisory proposal receipt")
        details = {"proposal_receipt_verified": True, "service_changes": False}
    return {"id": expected["id"], "status": "completed", "exit_code": 0,
            "request_hash_verified": True, **details}


def check_health(path):
    d, _ = _load(path)
    if not re.fullmatch(r"6(?:\.[0-9]+)*", str(d.get("bridge_version"))):
        raise CheckError("not a v6 daemon")
    if d.get("build_code_integrity") != "matches_manifest":
        raise CheckError("installed build manifest is not verified")
    for key in ("drive_root_folder_id", "requests_folder_id", "results_folder_id"):
        if not isinstance(d.get(key), str) or not d[key]:
            raise CheckError(f"missing pinned {key}")
    state = d.get("state", {})
    if not isinstance(state, dict):
        raise CheckError("invalid state object")
    return {"bridge_version": "6", "build_source_commit": d.get("build_source_commit"),
            "pinned_folders_present": True, "started_without_finished": state.get("started_without_finished")}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="mode", required=True)
    for mode in ("health", "request", "result"):
        q = sub.add_parser(mode)
        q.add_argument("path", help="local JSON file, never uploaded by this script")
        if mode == "result":
            q.add_argument("--request", required=True, help="exact raw request file used for upload")
    args = p.parse_args(argv)
    try:
        out = (check_health(args.path) if args.mode == "health" else
               check_request(args.path) if args.mode == "request" else
               check_result(args.path, args.request))
    except (OSError, CheckError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, **out}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
