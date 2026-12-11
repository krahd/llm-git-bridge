"""Pure contract for a reviewed, offline project-model evaluation driver.

No process, filesystem, network or mailbox authority is granted by this
module. The independent native controller must pin the actual runtime and
bundle, and the supervising broker must persist every exact call intent and
verify its worker receipt before releasing it to the project driver.

A driver is replayable over already verified model data. It may propose one
new typed inference or return a report. Replaying *local code and receipts*
is not permission to replay an uncertain model inference.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

from local_model import (ModelPolicy, ModelPolicyError, bounded_int, exact_keys,
                         model_digest, model_name, request_identity, require,
                         validate_request)

ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z", re.ASCII)
COMMIT = re.compile(r"[0-9a-f]{40}\Z", re.ASCII)
MAX_ENVELOPE = 16 * 1024 * 1024
MAX_DRIVER_EVENT = 2 * 1024 * 1024


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=True, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("ascii")
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ModelPolicyError("invalid project protocol data") from exc


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw, limit=MAX_ENVELOPE):
    require(type(raw) is bytes and 0 < len(raw) <= limit, "invalid project protocol size")
    def unique(pairs):
        value = {}
        for k, v in pairs:
            require(k not in value, "duplicate project protocol field")
            value[k] = v
        return value
    def nonfinite(value):
        raise ModelPolicyError("nonfinite project protocol value")
    try:
        parsed = json.loads(raw, object_pairs_hook=unique, parse_constant=nonfinite)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ModelPolicyError("invalid project protocol JSON") from exc
    require(type(parsed) is dict, "project protocol must be an object")
    return parsed


def identifier(value):
    require(type(value) is str and ID.fullmatch(value), "invalid project identifier")
    return value


@dataclass(frozen=True)
class ProjectPolicy:
    """Exact reviewed data; paths and runtime verification belong to the owner.

    A plan is opaque project-specific data, not an executable, path, URL,
    transport option or approval. The broker never interprets plan values as
    commands. This version supports one immutable plan per reviewed profile.
    """
    raw: bytes

    @classmethod
    def parse(cls, value):
        exact_keys(value, ("schema", "project_id", "source_commit", "bundle_sha256",
                          "driver_sha256", "runtime_sha256", "model", "digest",
                          "context", "max_tokens", "thinking", "temperature_milli",
                          "max_calls", "max_total_prompt_bytes", "max_reserved_tokens",
                          "max_receipt_bytes", "max_report_bytes", "max_step_seconds", "plan"))
        require(type(value["schema"]) is int and value["schema"] == 1, "unsupported project profile")
        identifier(value["project_id"])
        require(type(value["source_commit"]) is str and COMMIT.fullmatch(value["source_commit"]),
                "project source must be an exact commit")
        for k in ("bundle_sha256", "driver_sha256", "runtime_sha256", "digest"):
            model_digest(value[k])
        model_name(value["model"])
        context = bounded_int(value["context"], 512, 32768)
        tokens = bounded_int(value["max_tokens"], 1, 4096)
        require(tokens < context, "invalid project token budget")
        require(value["thinking"] is None or type(value["thinking"]) is bool,
                "invalid project thinking setting")
        if value["temperature_milli"] is not None:
            bounded_int(value["temperature_milli"], 0, 2000)
        bounded_int(value["max_calls"], 1, 128)
        bounded_int(value["max_total_prompt_bytes"], 1, 4 * 1024 * 1024)
        bounded_int(value["max_reserved_tokens"], tokens, 131072)
        bounded_int(value["max_receipt_bytes"], 4096, 12 * 1024 * 1024)
        bounded_int(value["max_report_bytes"], 1024, MAX_DRIVER_EVENT // 2)
        bounded_int(value["max_step_seconds"], 1, 270)
        require(type(value["plan"]) is dict and len(canonical(value["plan"])) <= 8192,
                "invalid reviewed project plan")
        return cls(canonical(value))

    def as_dict(self):
        return decode(self.raw)

    @property
    def identity(self):
        return sha(self.raw)


def _request(policy, model_policy, messages, response_format):
    p = policy.as_dict()
    require(isinstance(model_policy, ModelPolicy) and model_policy.schema == 2
            and model_policy.allow_chat_messages, "owner has not enrolled multi-role inference")
    require(p["max_step_seconds"] <= model_policy.max_seconds,
            "project step exceeds enrolled model deadline")
    return validate_request({
        "schema": 2, "action": "generate", "model": p["model"], "digest": p["digest"],
        "context": p["context"], "max_tokens": p["max_tokens"], "thinking": p["thinking"],
        "temperature_milli": p["temperature_milli"],
        "messages": messages, "response_format": response_format,
    }, model_policy)


def _prompt_bytes(request):
    return sum(len(m["content"].encode("utf-8")) for m in request["messages"])


def _verify_result(request, model_policy, result):
    require(type(result) is dict and type(result.get("schema")) is int and result["schema"] == 1
            and result.get("action") == "generate" and type(result.get("request_schema")) is int
            and result["request_schema"] == 2 and result.get("cloud_disabled") is True
            and result.get("policy_sha256") == model_policy.identity
            and result.get("request_sha256") == request_identity(request, model_policy),
            "project model receipt identity mismatch")
    for k in ("model", "digest", "context", "max_tokens", "response_format", "temperature_milli"):
        require(k in result and type(result[k]) is type(request[k]) and result[k] == request[k],
                "project model receipt differs from requested settings")
    require("thinking_setting" in result and
            type(result["thinking_setting"]) is type(request["thinking"]) and
            result["thinking_setting"] == request["thinking"], "project thinking setting changed")
    require(type(result.get("content")) is str and type(result.get("thinking")) is str and
            result.get("done_reason") in ("stop", "length"), "incomplete model result")
    metrics = result.get("metrics")
    require(type(metrics) is dict and type(metrics.get("eval_count")) is int and
            0 <= metrics["eval_count"] <= request["max_tokens"], "invalid model token evidence")
    require(len(canonical(result)) <= 12 * 1024 * 1024, "project model result exceeds receipt bound")


def make_receipt(policy, model_policy, call, request, result):
    """Caller must independently verify the fixed worker's complete receipt.

    This verifies the typed content/identity and constructs canonical data
    for private durable storage; it does not prove a worker actually ran.
    """
    bounded_int(call, 1, policy.as_dict()["max_calls"])
    checked = _request(policy, model_policy, request["messages"], request["response_format"])
    require(canonical(checked) == canonical(request), "model request escaped reviewed project settings")
    _verify_result(checked, model_policy, result)
    return {"schema": 1, "call": call, "request": checked,
            "request_sha256": request_identity(checked, model_policy),
            "result": result, "result_sha256": sha(canonical(result))}


def validate_ledger(policy, model_policy, receipts):
    p = policy.as_dict()
    require(type(receipts) is list and len(receipts) <= p["max_calls"], "invalid project receipt count")
    # Validate the enrolled model even before there is a first receipt.
    _request(policy, model_policy, [{"role": "user", "content": "x"}], None)
    prompt_bytes = reserved_tokens = receipt_bytes = 0
    for call, item in enumerate(receipts, 1):
        exact_keys(item, ("schema", "call", "request", "request_sha256", "result", "result_sha256"))
        require(type(item["schema"]) is int and item["schema"] == 1 and
                type(item["call"]) is int and item["call"] == call, "noncontiguous project receipt ledger")
        require(type(item["request"]) is dict and "messages" in item["request"] and
                "response_format" in item["request"], "invalid project receipt request")
        expected = make_receipt(policy, model_policy, call, item["request"], item["result"])
        require(canonical(item) == canonical(expected), "project receipt bytes or digest changed")
        prompt_bytes += _prompt_bytes(item["request"])
        reserved_tokens += p["max_tokens"]
        receipt_bytes += len(canonical(item))
        require(prompt_bytes <= p["max_total_prompt_bytes"] and
                reserved_tokens <= p["max_reserved_tokens"] and receipt_bytes <= p["max_receipt_bytes"],
                "project receipt ledger exceeds reviewed budget")
    return {"calls": len(receipts), "prompt_bytes": prompt_bytes,
            "reserved_tokens": reserved_tokens, "receipt_bytes": receipt_bytes}


def driver_envelope(policy, model_policy, job_id, receipts):
    identifier(job_id)
    budgets = validate_ledger(policy, model_policy, receipts)
    p = policy.as_dict()
    # The project receives only model content and the evidence needed to
    # reproduce its application state, not internal reasoning or host paths.
    history = [{"call": item["call"], "request": item["request"],
                "request_sha256": item["request_sha256"], "result_sha256": item["result_sha256"],
                "content": item["result"]["content"], "metrics": item["result"]["metrics"]}
               for item in receipts]
    value = {"schema": 1, "kind": "project-model-replay", "job_id": job_id,
             "project_id": p["project_id"], "profile_sha256": policy.identity,
             "source_commit": p["source_commit"], "model_policy_sha256": model_policy.identity,
             "plan": p["plan"], "model": {k: p[k] for k in
                 ("model", "digest", "context", "max_tokens", "thinking", "temperature_milli")},
             "max_report_bytes": p["max_report_bytes"], "budget_used": budgets, "receipts": history}
    raw = canonical(value)
    require(len(raw) <= MAX_ENVELOPE, "project driver input exceeds bound")
    return raw


def driver_next(policy, model_policy, receipts, raw_event):
    """Return a single bounded request or report; never execute driver output."""
    p = policy.as_dict()
    used = validate_ledger(policy, model_policy, receipts)
    event = decode(raw_event, MAX_DRIVER_EVENT)
    require(type(event.get("schema")) is int and event["schema"] == 1,
            "unsupported project driver event")
    if event.get("kind") == "next":
        exact_keys(event, ("schema", "kind", "call", "messages", "response_format"))
        call = used["calls"] + 1
        require(type(event["call"]) is int and event["call"] == call <= p["max_calls"],
                "project call sequence or count exceeds reviewed budget")
        request = _request(policy, model_policy, event["messages"], event["response_format"])
        require(used["prompt_bytes"] + _prompt_bytes(request) <= p["max_total_prompt_bytes"]
                and used["reserved_tokens"] + p["max_tokens"] <= p["max_reserved_tokens"]
                and used["receipt_bytes"] < p["max_receipt_bytes"],
                "project call would exceed reviewed cumulative budget")
        return {"kind": "inference", "call": call, "request": request,
                "request_sha256": request_identity(request, model_policy),
                "profile_sha256": policy.identity}
    require(event.get("kind") in ("complete", "failed"), "unknown project driver event")
    exact_keys(event, ("schema", "kind", "call_count", "report"))
    require(type(event["call_count"]) is int and event["call_count"] == used["calls"],
            "project driver did not consume exact receipt ledger")
    require(type(event["report"]) is dict and len(canonical(event["report"])) <= p["max_report_bytes"],
            "project driver report exceeds reviewed bound")
    return {"kind": event["kind"], "call_count": used["calls"],
            "report": event["report"], "report_sha256": sha(canonical(event["report"])),
            "profile_sha256": policy.identity}
