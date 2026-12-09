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
MAX_WIRE_BYTES = 8 * 1024 * 1024
MAX_CAPTURE_BYTES = 16 * 1024 * 1024
MAX_EVENTS = 16384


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
    allow_chat_messages: bool = False
    schema: int = 1

    @classmethod
    def parse(cls, raw):
        require(type(raw) is dict and type(raw.get("schema")) is int and raw["schema"] in (1, 2),
                "unsupported policy schema")
        keys = ("schema", "models", "max_context", "max_output_tokens",
                "max_prompt_bytes", "max_seconds", "allow_explicit_thinking", "preapproved")
        exact_keys(raw, keys + (("allow_chat_messages",) if raw["schema"] == 2 else ()))
        require(type(raw.get("allow_chat_messages", False)) is bool, "chat-message consent must be boolean")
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
            raw.get("allow_chat_messages", False), raw["schema"],
        )

    def as_dict(self):
        return {
            "schema": self.schema, "models": dict(self.models), "max_context": self.max_context,
            "max_output_tokens": self.max_output_tokens, "max_prompt_bytes": self.max_prompt_bytes,
            "max_seconds": self.max_seconds, "allow_explicit_thinking": self.allow_explicit_thinking,
            "preapproved": self.preapproved,
            **({"allow_chat_messages": self.allow_chat_messages} if self.schema == 2 else {}),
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


def validate_messages(messages, max_bytes):
    require(type(messages) is list and 1 <= len(messages) <= 64, "invalid message count")
    total = 0
    for message in messages:
        exact_keys(message, ("role", "content"))
        require(message["role"] in ("system", "user", "assistant"), "unsupported message role")
        text = message["content"]
        require(type(text) is str and bool(text.strip()) and "\x00" not in text, "invalid message text")
        try:
            total += len(text.encode("utf-8"))
        except UnicodeError as exc:
            raise ModelPolicyError("invalid message encoding") from exc
        require(total <= max_bytes, "message text exceeds policy")
    require(messages[-1]["role"] == "user", "last message must be user text")


def validate_request(raw, policy: ModelPolicy):
    require(type(raw) is dict and type(raw.get("schema")) is int and raw["schema"] in (1, 2),
            "unsupported model request schema")
    action = raw.get("action")
    if action == "status":
        require(raw["schema"] == 1, "status uses schema 1")
        exact_keys(raw, ("schema", "action"))
        return dict(raw)
    require(action == "generate", "unknown model action")
    keys = ("schema", "action", "model", "digest", "context", "max_tokens", "thinking")
    if raw["schema"] == 1:
        exact_keys(raw, keys + ("prompt",))
    else:
        require(policy.schema == 2 and policy.allow_chat_messages, "chat messages not enrolled")
        exact_keys(raw, keys + ("messages", "response_format", "temperature_milli"))
        validate_messages(raw["messages"], policy.max_prompt_bytes)
        require(raw["response_format"] in (None, "json"), "unsupported response format")
        if raw["temperature_milli"] is not None:
            bounded_int(raw["temperature_milli"], 0, 2000)
    name = model_name(raw["model"])
    digest = model_digest(raw["digest"])
    require(dict(policy.models).get(name) == digest, "model or digest not enrolled")
    if raw["schema"] == 1:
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
    require(route != "chat" and (method == "GET") == (body is None), "invalid fixed JSON route payload")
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


def _ollama_chat_stream(payload, deadline):
    """Fixed NDJSON chat route; enforce an outer process deadline as well."""
    require(type(payload) is dict and payload.get("stream") is True, "streaming chat required")
    remaining = deadline - time.monotonic()
    require(remaining > 0, "model deadline expired")
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=min(remaining, 10))
    try:
        conn.connect()
        conn.sock.settimeout(max(0.001, deadline - time.monotonic()))
        conn.request("POST", "/api/chat", body=canonical(payload),
                     headers={"Content-Type": "application/json", "Connection": "close"})
        response = conn.getresponse()
        require(response.status == 200, "local model chat HTTP request failed")
        total = count = 0
        while True:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "model deadline expired")
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            line = response.readline(min(1 << 20, MAX_WIRE_BYTES - total) + 1)
            if not line:
                break
            total += len(line)
            count += 1
            require(total <= MAX_WIRE_BYTES and count <= MAX_EVENTS
                    and len(line) <= 1 << 20 and line.endswith(b"\n"),
                    "incomplete or oversized local model event")
            value = json.loads(line)
            require(type(value) is dict, "invalid model stream event")
            yield value
        require(time.monotonic() <= deadline, "model deadline expired")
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


def execute(raw, policy: ModelPolicy, *, transport=_ollama_json,
            stream_transport=_ollama_chat_stream, emit=None):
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
        "model": name, "messages": (request["messages"] if request["schema"] == 2
                                    else [{"role": "user", "content": request["prompt"]}]),
        "stream": True, "options": {"num_ctx": request["context"], "num_predict": request["max_tokens"]},
        "keep_alive": 0,
    }
    if request["schema"] == 2:
        if request["response_format"] == "json":
            payload["format"] = "json"
        if request["temperature_milli"] is not None:
            payload["options"]["temperature"] = request["temperature_milli"] / 1000
    if request["thinking"] is not None:
        payload["think"] = request["thinking"]
    if emit is not None:
        emit({"schema": 1, "event": "begin", "action": "generate",
              "request_sha256": identity, "policy_sha256": policy.identity,
              "model": name, "digest": digest})
    inference_start = time.monotonic()
    content_parts, thinking_parts = [], []
    text_bytes = count = 0
    first_delta = None
    response = None
    stream = iter(stream_transport(payload, deadline))
    try:
        for chunk in stream:
            count += 1
            require(count <= MAX_EVENTS and response is None, "unexpected event after terminal response")
            require(type(chunk) is dict and not chunk.get("error")
                    and not chunk.get("remote_host") and not chunk.get("remote_model"),
                    "invalid or remote inference response refused")
            require(type(chunk.get("done")) is bool and chunk.get("model") == name,
                    "incomplete or mismatched model response")
            message = chunk.get("message")
            require(type(message) is dict and message.get("role") == "assistant",
                    "invalid model message")
            content, thinking = message.get("content"), message.get("thinking", "")
            require(type(content) is str and type(thinking) is str, "invalid model text")
            require(not message.get("tool_calls"), "tool execution not supported")
            text_bytes += len(content.encode("utf-8")) + len(thinking.encode("utf-8"))
            require(text_bytes <= MAX_RESPONSE_BYTES, "model text exceeds limit")
            if content or thinking:
                if first_delta is None:
                    first_delta = time.monotonic() - inference_start
                content_parts.append(content)
                thinking_parts.append(thinking)
                if emit is not None:
                    emit({"schema": 1, "event": "delta", "content": content, "thinking": thinking})
            if chunk["done"]:
                response = chunk
            require(time.monotonic() <= deadline, "model deadline expired")
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()
    require(response is not None, "model stream ended without terminal response")
    require(response.get("done_reason") in ("stop", "length"), "invalid model terminal reason")
    content, thinking = "".join(content_parts), "".join(thinking_parts)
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
    require("eval_count" in metrics and metrics["eval_count"] <= request["max_tokens"],
            "model exceeded requested output token budget")
    return {"schema": 1, "action": "generate", "policy_sha256": policy.identity,
            "request_sha256": identity, "model": name, "digest": digest,
            "ollama_version": version, "cloud_disabled": True, "cloud_policy_source": cloud_source,
            "context": request["context"],
            "max_tokens": request["max_tokens"], "thinking_setting": request["thinking"],
            **({"request_schema": 2, "response_format": request["response_format"],
                "temperature_milli": request["temperature_milli"]}
               if request["schema"] == 2 else {}),
            "content": content, "thinking": thinking, "metrics": metrics,
            "done_reason": response["done_reason"], "first_delta_seconds": first_delta,
            "elapsed_seconds": time.monotonic() - start}


def terminal_event(result):
    payload = dict(result)
    if payload["action"] == "generate":
        for field in ("content", "thinking"):
            raw = payload.pop(field).encode("utf-8")
            payload[field + "_bytes"] = len(raw)
            payload[field + "_sha256"] = hashlib.sha256(raw).hexdigest()
    return {"schema": 1, "event": "complete", "result": payload}


def parse_preflight_refusal(raw, expected):
    require(expected.get("action") == "generate", "only generation has a preflight hold")
    require(type(raw) is bytes and raw.endswith(b"\n") and raw.count(b"\n") == 1
            and len(raw) <= 4096, "invalid preflight refusal stream")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate preflight field")
            result[key] = value
        return result
    event = json.loads(raw, object_pairs_hook=unique)
    want = {"schema": 1, "event": "preflight-refused", "inference_submitted": False, **expected}
    require(type(event) is dict and type(event.get("schema")) is int
            and event.get("inference_submitted") is False and event == want,
            "preflight refusal identity mismatch")
    return event


def parse_worker_stream(raw, expected, *, partial=False):
    """Verify the worker's data-only stream. Partial text is never a result."""
    require(type(raw) is bytes and len(raw) <= MAX_CAPTURE_BYTES, "invalid worker stream size")
    require(type(expected) is dict and expected["action"] in ("status", "generate"),
            "invalid worker stream identity")
    action = expected["action"]
    binding = {"schema": 1, "event": "begin", "action": action,
               "request_sha256": expected["request_sha256"],
               "policy_sha256": expected["policy_sha256"]}
    if action == "generate":
        binding.update(model=expected["model"], digest=expected["digest"])
    parts = {"content": [], "thinking": []}
    size = 0
    begun = False
    terminal = None
    count = 0
    corrupt = False
    # NDJSON is delimited only by LF; JSON text can contain Unicode line
    # separators, and a partial final byte sequence is not a complete event.
    for line in raw.split(b"\n")[:-1]:
        try:
            count += 1
            require(count <= MAX_EVENTS + 2 and terminal is None, "unexpected trailing worker event")
            event = json.loads(line)
            require(type(event) is dict and type(event.get("schema")) is int and event["schema"] == 1,
                    "invalid worker event")
            if event.get("event") == "begin":
                require(action == "generate" and count == 1 and event == binding,
                        "worker begin identity mismatch")
                begun = True
            elif event.get("event") == "delta":
                require(begun and set(event) == {"schema", "event", "content", "thinking"}
                        and all(type(event[field]) is str for field in parts), "invalid worker delta")
                delta_size = sum(len(event[field].encode("utf-8")) for field in parts)
                require(size + delta_size <= MAX_RESPONSE_BYTES, "worker delta exceeds bound")
                size += delta_size
                for field in parts:
                    parts[field].append(event[field])
            elif event.get("event") == "complete":
                require(set(event) == {"schema", "event", "result"}
                        and (begun if action == "generate" else count == 1),
                        "invalid worker terminal event")
                payload = event["result"]
                require(type(payload) is dict and type(payload.get("schema")) is int
                        and payload["schema"] == 1 and payload.get("cloud_disabled") is True
                        and payload.get("action") == action
                        and all(payload.get(key) == expected[key]
                                for key in ("request_sha256", "policy_sha256")),
                        "worker terminal identity mismatch")
                if action == "generate":
                    require(all(payload.get(key) == expected[key] for key in ("model", "digest")),
                            "worker terminal model mismatch")
                    require(payload.get("done_reason") in ("stop", "length"),
                            "worker terminal reason invalid")
                    for field in parts:
                        text = "".join(parts[field])
                        data = text.encode("utf-8")
                        require(field not in payload and type(payload.get(field+"_bytes")) is int
                                and payload.pop(field+"_bytes") == len(data)
                                and payload.pop(field+"_sha256") == hashlib.sha256(data).hexdigest(),
                                "worker terminal text digest mismatch")
                        payload[field] = text
                terminal = payload
            else:
                raise ModelPolicyError("unknown worker event")
        except (ValueError, TypeError, KeyError, UnicodeError):
            if not partial:
                raise
            corrupt = True
            break
    if not partial:
        require(raw.endswith(b"\n") and terminal is not None and not corrupt,
                "worker stream has no complete terminal event")
        return terminal
    if not begun:
        return None
    return {"schema": 1, "kind": "unverified_local_model_partial",
            "request_sha256": expected["request_sha256"],
            "policy_sha256": expected["policy_sha256"],
            "model": expected["model"], "digest": expected["digest"],
            "content": "".join(parts["content"]), "thinking": "".join(parts["thinking"]),
            "terminal_event_seen": terminal is not None,
            "invalid_or_torn_tail": corrupt or not raw.endswith(b"\n"),
            "verified_complete": False}


def main():
    import sys
    expected = None
    begun = False
    def emit(event):
        nonlocal begun
        if event.get("event") == "begin":
            begun = True
        print(json.dumps(event, ensure_ascii=True, allow_nan=False,
                         separators=(",", ":")), flush=True)
    try:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        require(len(raw) <= 1024 * 1024, "worker request exceeds limit")
        envelope = json.loads(raw)
        exact_keys(envelope, ("policy", "request"))
        policy = ModelPolicy.parse(envelope["policy"])
        request = validate_request(envelope["request"], policy)
        if request["action"] == "generate":
            expected = {"schema": 1, "event": "preflight-refused", "action": "generate",
                        "request_sha256": request_identity(request, policy),
                        "policy_sha256": policy.identity, "model": request["model"],
                        "digest": request["digest"], "inference_submitted": False}
        result = execute(request, policy, emit=emit)
        emit(terminal_event(result))
        return 0
    except ModelPolicyError as exc:
        print("local-model refused: " + str(exc), file=sys.stderr)
    except (OSError, ValueError, http.client.HTTPException):
        # Do not echo server content, prompts or credential-like diagnostics.
        print("local-model transport or response failed", file=sys.stderr)
    if expected is not None and not begun:
        emit(expected)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
