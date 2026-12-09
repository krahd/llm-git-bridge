"""v6.1 local-model request contract and fixed Ollama adapter.

This module grants no permission. The independent operator must enrol the
policy, and the bridge must bind the verified installed helper, scope and
operation identity before invoking it. Do not expose an arbitrary HTTP client.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
import re
import time


class ModelPolicyError(ValueError):
    pass


MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,127})?:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ModelPolicyError(message)


def exact_keys(value, keys):
    require(type(value) is dict and set(value) == set(keys), "invalid object fields")


def bounded_int(value, low, high):
    require(type(value) is int and low <= value <= high, "integer outside policy bounds")
    return value


def model_name(value):
    require(type(value) is str and MODEL.fullmatch(value) is not None,
            "model requires an explicit tag")
    require(not value.lower().endswith("-cloud") and not value.lower().endswith(":cloud"),
            "remote model is not permitted")
    return value


def model_digest(value):
    require(type(value) is str and DIGEST.fullmatch(value) is not None,
            "invalid model digest")
    return value


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


@dataclass(frozen=True)
class ModelPolicy:
    models: tuple[tuple[str, str], ...]
    max_context: int
    max_output_tokens: int
    max_prompt_bytes: int
    max_seconds: int
    allow_explicit_thinking: bool
    preapproved: bool

    @classmethod
    def parse(cls, raw):
        exact_keys(raw, ("schema", "models", "max_context", "max_output_tokens",
                         "max_prompt_bytes", "max_seconds", "allow_explicit_thinking", "preapproved"))
        require(type(raw["schema"]) is int and raw["schema"] == 1, "unsupported policy schema")
        models = raw["models"]
        require(type(models) is dict and 1 <= len(models) <= 64, "invalid model allowlist")
        for key in ("allow_explicit_thinking", "preapproved"):
            require(type(raw[key]) is bool, "policy consent must be boolean")
        return cls(
            tuple(sorted((model_name(name), model_digest(digest)) for name, digest in models.items())),
            bounded_int(raw["max_context"], 512, 32768),
            bounded_int(raw["max_output_tokens"], 1, 4096),
            bounded_int(raw["max_prompt_bytes"], 1, 131072),
            bounded_int(raw["max_seconds"], 1, 270),
            raw["allow_explicit_thinking"], raw["preapproved"],
        )

    def as_dict(self):
        return {
            "schema": 1, "models": dict(self.models), "max_context": self.max_context,
            "max_output_tokens": self.max_output_tokens, "max_prompt_bytes": self.max_prompt_bytes,
            "max_seconds": self.max_seconds, "allow_explicit_thinking": self.allow_explicit_thinking,
            "preapproved": self.preapproved,
        }

    @property
    def identity(self):
        return hashlib.sha256(canonical(self.as_dict())).hexdigest()


def mailbox_identity(cfg):
    keys = ("drive_root_folder_id", "bridge_instance_id", "allowed_root")
    require(all(type(cfg.get(k)) is str and bool(cfg[k]) for k in keys),
            "invalid mailbox identity for model profile")
    return {key: cfg[key] for key in keys}


def service_pin(value):
    exact_keys(value, ("executable", "sha256"))
    path = value["executable"]
    require(type(path) is str and path.startswith("/") and "\x00" not in path
            and len(path.encode("utf-8")) <= 4096 and ".." not in path.split("/"),
            "invalid reviewed Ollama executable path")
    model_digest(value["sha256"])
    return dict(value)


def profile_policy(record, cfg):
    exact_keys(record, ("schema", "mailbox", "enabled", "service_policy", "policy",
                        "service_pin", "previous_sha256"))
    require(type(record["schema"]) is int and record["schema"] == 1
            and record["mailbox"] == mailbox_identity(cfg)
            and type(record["enabled"]) is bool,
            "local-model profile identity mismatch")
    if record["previous_sha256"] is not None:
        model_digest(record["previous_sha256"])
    if not record["enabled"]:
        require(record["policy"] is None and record["service_pin"] is None and record["service_policy"] == "disabled",
                "invalid disabled profile")
        return None
    require(record["service_policy"] == "owner-reviewed-local-only",
            "local-only service review missing")
    service_pin(record["service_pin"])
    return ModelPolicy.parse(record["policy"])


def local_inventory_for_review(tags):
    """Select only exact, uniquely named installed local-looking entries.

    The native owner review must independently establish that the service
    cannot proxy inference upstream. Model metadata alone cannot prove it.
    """
    require(type(tags) is dict and type(tags.get("models")) is list
            and len(tags["models"]) <= 4096, "invalid local model inventory")
    entries = tags["models"]
    result = {}
    counts = {}
    for entry in entries:
        if type(entry) is dict and type(entry.get("name")) is str:
            counts[entry["name"]] = counts.get(entry["name"], 0) + 1
    for entry in entries:
        if type(entry) is not dict:
            continue
        try:
            name = model_name(entry.get("name"))
            digest = model_digest(entry.get("digest"))
        except ModelPolicyError:
            continue
        if (counts[name] == 1 and type(entry.get("size")) is int and entry["size"] > 0
                and not entry.get("remote_host") and not entry.get("remote_model")):
            result[name] = digest
    require(1 <= len(result) <= 64, "no eligible local models or too many to review together")
    return dict(sorted(result.items()))


def validate_request(raw, policy: ModelPolicy):
    require(type(raw) is dict and type(raw.get("schema")) is int and raw["schema"] == 1,
            "unsupported model request schema")
    action = raw.get("action")
    if action == "status":
        exact_keys(raw, ("schema", "action"))
        return dict(raw)
    require(action == "generate", "unknown model action")
    exact_keys(raw, ("schema", "action", "model", "digest", "prompt", "context",
                     "max_tokens", "thinking"))
    name = model_name(raw["model"])
    digest = model_digest(raw["digest"])
    require(dict(policy.models).get(name) == digest, "model or digest not enrolled")
    prompt = raw["prompt"]
    require(type(prompt) is str and bool(prompt.strip()) and "\x00" not in prompt,
            "prompt must be nonempty text")
    try:
        length = len(prompt.encode("utf-8"))
    except UnicodeError as exc:
        raise ModelPolicyError("invalid prompt encoding") from exc
    require(length <= policy.max_prompt_bytes, "prompt exceeds policy")
    context = bounded_int(raw["context"], 512, policy.max_context)
    tokens = bounded_int(raw["max_tokens"], 1, policy.max_output_tokens)
    require(tokens < context, "output limit must be below context")
    thinking = raw["thinking"]
    require(thinking is None or (type(thinking) is bool and policy.allow_explicit_thinking),
            "thinking override not enrolled")
    return dict(raw)


def request_identity(raw, policy):
    return hashlib.sha256(canonical({
        "policy_sha256": policy.identity, "request": validate_request(raw, policy),
    })).hexdigest()


# The transport has no destination argument, proxy, redirect, path or
# arbitrary method. The caller MUST also enforce an outer process deadline.
_ROUTES = {"tags": ("GET", "/api/tags"), "version": ("GET", "/api/version"),
           "status": ("GET", "/api/status"), "show": ("POST", "/api/show"),
           "ps": ("GET", "/api/ps"),
           "chat": ("POST", "/api/chat")}


def _ollama_json(route, body, deadline):
    method, path = _ROUTES[route]
    require((method == "GET") == (body is None), "invalid fixed route payload")
    remaining = deadline - time.monotonic()
    require(remaining > 0, "model deadline expired")
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=min(remaining, 10))
    try:
        conn.connect()
        conn.sock.settimeout(max(0.001, deadline - time.monotonic()))
        conn.request(method, path, body=None if body is None else canonical(body),
                     headers={"Content-Type": "application/json", "Connection": "close"})
        response = conn.getresponse()
        require(response.status == 200, "local model HTTP request failed")
        # No redirect is followed; no server-supplied URLs are ever used.
        data = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "model deadline expired")
            # HTTPConnection may detach the socket for Connection: close.
            # The outer process deadline also covers slow headers/body.
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            block = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - len(data)))
            if not block:
                break
            data.extend(block)
            require(len(data) <= MAX_RESPONSE_BYTES, "model response exceeds limit")
        require(time.monotonic() <= deadline, "model deadline expired")
        obj = json.loads(bytes(data))
        require(type(obj) is dict, "invalid local model response")
        return obj
    finally:
        conn.close()


def require_local_service(transport, deadline):
    # Ollama exposes the effective cloud policy, including both environment
    # and server config, on /api/status. Missing support is not proof of
    # local-only operation. Do not probe by submitting an actual cloud request.
    status = transport("status", None, deadline)
    cloud = status.get("cloud") if type(status) is dict else None
    require(type(cloud) is dict and cloud.get("disabled") is True
            and cloud.get("source") in ("env", "config", "both"),
            "Ollama must report cloud inference disabled")
    return cloud["source"]


def require_local_model_details(transport, name, deadline):
    details = transport("show", {"model": name}, deadline)
    require(type(details) is dict and not details.get("remote_host")
            and not details.get("remote_model") and not details.get("error")
            and type(details.get("details")) is dict,
            "model metadata does not identify an eligible local model")
    # Reject explicit remote markers even in successful /api/show responses.
    nested = details["details"]
    require(not nested.get("remote_host") and not nested.get("remote_model"),
            "model metadata identifies a remote model")


def enrolled_inventory(tags, policy):
    require(type(tags) is dict and type(tags.get("models")) is list, "invalid local model inventory")
    entries = tags["models"]
    require(len(entries) <= 4096, "local model inventory exceeds limit")
    result = []
    for name, digest in policy.models:
        matches = [x for x in entries if type(x) is dict and x.get("name") == name]
        if len(matches) != 1:
            continue
        entry = matches[0]
        if (entry.get("digest") == digest and type(entry.get("size")) is int
                and entry["size"] > 0 and not entry.get("remote_host")
                and not entry.get("remote_model")):
            result.append({"model": name, "digest": digest, "size": entry["size"]})
    return result


def execute(raw, policy: ModelPolicy, *, transport=_ollama_json):
    """Return data only. No file writes, subprocesses, or model-management APIs.

    The local Ollama daemon is a separate trust boundary. Inventory checks
    reject remote markers and changed tags, but cannot prove that another
    process did not change a tag during inference or that Ollama cannot
    proxy upstream. Enrolment/acceptance must establish local-only service
    policy independently. Require the service's effective cloud-disabled
    report before and after inference. No automatic retry of a timed-out inference.
    """
    request = validate_request(raw, policy)
    start = time.monotonic()
    deadline = start + policy.max_seconds
    before = enrolled_inventory(transport("tags", None, deadline), policy)
    identity = request_identity(request, policy)
    cloud_source = require_local_service(transport, deadline)
    if request["action"] == "status":
        return {"schema": 1, "action": "status", "policy_sha256": policy.identity,
                "request_sha256": identity, "models": before,
                "cloud_disabled": True, "cloud_policy_source": cloud_source}
    name, digest = request["model"], request["digest"]
    require(any(x["model"] == name and x["digest"] == digest for x in before),
            "enrolled model missing, ambiguous, remote or changed")
    require_local_model_details(transport, name, deadline)
    version = transport("version", None, deadline).get("version")
    require(type(version) is str and 0 < len(version) <= 128, "invalid Ollama version")
    payload = {
        "model": name, "messages": [{"role": "user", "content": request["prompt"]}],
        "stream": False, "options": {"num_ctx": request["context"], "num_predict": request["max_tokens"]},
        "keep_alive": 0,
    }
    if request["thinking"] is not None:
        payload["think"] = request["thinking"]
    response = transport("chat", payload, deadline)
    require(not response.get("remote_host") and not response.get("remote_model"),
            "remote inference response refused")
    require(response.get("done") is True and response.get("model") == name,
            "incomplete or mismatched model response")
    message = response.get("message")
    require(type(message) is dict and message.get("role") == "assistant", "invalid model message")
    content, thinking = message.get("content"), message.get("thinking", "")
    require(type(content) is str and type(thinking) is str, "invalid model text")
    require(not message.get("tool_calls"), "tool execution not supported")
    require(len(content.encode("utf-8")) + len(thinking.encode("utf-8")) <= MAX_RESPONSE_BYTES,
            "model text exceeds limit")
    require(require_local_service(transport, deadline) == cloud_source,
            "Ollama cloud policy changed during inference")
    require_local_model_details(transport, name, deadline)
    after = enrolled_inventory(transport("tags", None, deadline), policy)
    require(any(x["model"] == name and x["digest"] == digest for x in after),
            "enrolled model changed during inference; result not accepted")
    require(time.monotonic() <= deadline, "model deadline expired")
    metrics = {}
    for key in ("total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration",
                "eval_count", "eval_duration"):
        value = response.get(key)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            metrics[key] = value
    require(metrics.get("eval_count", 0) <= request["max_tokens"],
            "model exceeded requested output token budget")
    return {"schema": 1, "action": "generate", "policy_sha256": policy.identity,
            "request_sha256": identity, "model": name, "digest": digest,
            "ollama_version": version, "cloud_disabled": True, "cloud_policy_source": cloud_source,
            "context": request["context"],
            "max_tokens": request["max_tokens"], "thinking_setting": request["thinking"],
            "content": content, "thinking": thinking, "metrics": metrics,
            "elapsed_seconds": time.monotonic() - start}


def main():
    import sys
    try:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        require(len(raw) <= 1024 * 1024, "worker request exceeds limit")
        envelope = json.loads(raw)
        exact_keys(envelope, ("policy", "request"))
        result = execute(envelope["request"], ModelPolicy.parse(envelope["policy"]))
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
        return 0
    except ModelPolicyError as exc:
        print("local-model refused: " + str(exc), file=sys.stderr)
    except (OSError, ValueError, http.client.HTTPException):
        # Do not echo server content, prompts or credential-like diagnostics.
        print("local-model transport or response failed", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
