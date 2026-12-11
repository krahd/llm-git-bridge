"""Contract tests for typed local-model execution; no live model required."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_model as lm


NAME = "qwen4:35b-a3b-q4_K_M"
DIGEST = "a" * 64


class LocalModelTests(unittest.TestCase):
    def setUp(self):
        self.raw_policy = {"schema": 1, "models": {NAME: DIGEST}, "max_context": 16384,
                           "max_output_tokens": 512, "max_prompt_bytes": 1024,
                           "max_seconds": 30, "allow_explicit_thinking": True,
                           "preapproved": False}
        self.policy = lm.ModelPolicy.parse(self.raw_policy)
        self.request = {"schema": 1, "action": "generate", "model": NAME, "digest": DIGEST,
                        "prompt": "hello", "context": 8192, "max_tokens": 128, "thinking": None}
        self.entry = {"name": NAME, "digest": DIGEST, "size": 123}
        self.calls = []

    def transport(self, route, body, deadline):
        self.calls.append((route, body))
        if route == "tags":
            return {"models": [self.entry]}
        if route == "status":
            return {"cloud": {"disabled": True, "source": "env"}}
        if route == "show":
            return {"details": {"format": "gguf"}}
        if route == "version":
            return {"version": "fixture"}
        if route == "chat":
            return {"model": NAME, "done": True, "done_reason": "stop", "message": {"role": "assistant",
                    "content": "untrusted text", "thinking": "reasoning"}, "eval_count": 12}
        self.fail("unexpected route")

    def execute(self, request, *, transport=None, stream_transport=None, emit=None):
        transport = transport or self.transport
        if stream_transport is None:
            stream_transport = lambda payload, deadline: iter([transport("chat", payload, deadline)])
        return lm.execute(request, self.policy, transport=transport,
                          stream_transport=stream_transport, emit=emit)

    def test_generation_is_data_and_fixed_options(self):
        result = self.execute(self.request, transport=self.transport)
        self.assertEqual([x[0] for x in self.calls], ["tags", "status", "show", "version", "chat", "status", "show", "tags"])
        payload = self.calls[4][1]
        self.assertEqual(payload, {"model": NAME, "messages": [{"role": "user", "content": "hello"}],
                                  "stream": True, "options": {"num_ctx": 8192, "num_predict": 128},
                                  "keep_alive": 0})
        self.assertEqual(result["digest"], DIGEST)
        self.assertEqual(result["content"], "untrusted text")
        self.assertEqual(result["thinking"], "reasoning")
        self.assertEqual(result["metrics"]["eval_count"], 12)
        self.assertEqual(result["request_sha256"], lm.request_identity(self.request, self.policy))

    def test_chat_schema_requires_independent_policy_and_preserves_roles_and_format(self):
        messages = [{"role": "system", "content": "Return structured data"},
                    {"role": "user", "content": "first"},
                    {"role": "assistant", "content": "prior"},
                    {"role": "user", "content": "next"}]
        request = dict(self.request, schema=2, messages=messages, response_format="json", temperature_milli=700)
        del request["prompt"]
        with self.assertRaises(lm.ModelPolicyError):
            self.execute(request)
        self.assertEqual(self.calls, [])
        legacy_identity = self.policy.identity
        self.policy = lm.ModelPolicy.parse(dict(self.raw_policy, schema=2, allow_chat_messages=True))
        self.assertNotEqual(self.policy.identity, legacy_identity)
        result = self.execute(request)
        self.assertEqual(self.calls[4][1]["messages"], messages)
        self.assertEqual(self.calls[4][1]["format"], "json")
        self.assertEqual(self.calls[4][1]["options"]["temperature"], 0.7)
        self.assertEqual(result["temperature_milli"], 700)
        self.assertEqual(result["request_schema"], 2)
        self.assertEqual(result["response_format"], "json")
        self.assertEqual(result["request_sha256"], lm.request_identity(request, self.policy))
        for bad in (dict(request, response_format={"type": "object"}),
                    dict(request, temperature_milli=True), dict(request, temperature_milli=2001),
                    dict(request, messages=[{"role": "tool", "content": "bad"}]),
                    dict(request, messages=[{"role": "user", "content": "x"*1025}]),
                    dict(request, messages=[{"role": "user", "content": "x", "images": []}]),
                    dict(request, messages=[{"role": "assistant", "content": "bad"}])):
            with self.assertRaises(lm.ModelPolicyError):
                lm.validate_request(bad, self.policy)
        self.assertEqual(lm.ModelPolicy.parse(self.raw_policy).as_dict(), self.raw_policy)

    def test_status_only_lists_enrolled_models(self):
        self.assertEqual(self.execute({"schema": 1, "action": "status"},
                         transport=self.transport)["models"], [
                             {"model": NAME, "digest": DIGEST, "size": 123}])
        self.assertEqual(self.calls, [("tags", None), ("status", None)])

    def test_rejects_untyped_or_overbroad_requests_before_transport(self):
        for change in ({"schema": True}, {"action": "pull"}, {"url": "http://example.org"},
                       {"tools": []}, {"options": {}}, {"model": "qwen4"}, {"digest": "b"*64},
                       {"context": True}, {"context": 32768}, {"max_tokens": 513},
                       {"prompt": "x"*1025}, {"thinking": "high"}, {"prompt": "\ud800"}):
            with self.subTest(change=change), self.assertRaises(lm.ModelPolicyError):
                self.execute(dict(self.request, **change), transport=self.transport)
        self.assertEqual(self.calls, [])

    def test_explicit_thinking_and_policy_identity(self):
        request = dict(self.request, thinking=False)
        self.execute(request, transport=self.transport)
        self.assertIs(self.calls[4][1]["think"], False)
        other = lm.ModelPolicy.parse(dict(self.raw_policy, allow_explicit_thinking=False))
        with self.assertRaises(lm.ModelPolicyError):
            lm.validate_request(request, other)
        self.assertNotEqual(other.identity, self.policy.identity)
        self.assertNotEqual(lm.request_identity(self.request, other),
                            lm.request_identity(self.request, self.policy))

    def test_missing_changed_remote_or_ambiguous_model(self):
        for entry in (dict(self.entry, digest="b"*64), dict(self.entry, remote_host="example.org"),
                      dict(self.entry, remote_model="cloud"), dict(self.entry, size=0)):
            self.entry = entry
            with self.assertRaises(lm.ModelPolicyError):
                self.execute(self.request, transport=self.transport)
            self.assertEqual(self.calls[-1], ("status", None))
        duplicate = {"models": [self.entry, self.entry]}
        self.assertEqual(lm.enrolled_inventory(duplicate, self.policy), [])

    def test_postflight_changed_digest_refuses_result(self):
        def transport(route, body, deadline):
            result = self.transport(route, body, deadline)
            if route == "chat":
                self.entry = dict(self.entry, digest="b"*64)
            return result
        with self.assertRaisesRegex(lm.ModelPolicyError, "changed during inference"):
            self.execute(self.request, transport=transport)

    def test_incomplete_or_tool_response_refused(self):
        for delta in ({"done": False}, {"model": "different:tag"},
                      {"message": {"role": "assistant", "content": "x", "tool_calls": [{}]}},
                      {"eval_count": 129}):
            def transport(route, body, deadline):
                result = self.transport(route, body, deadline)
                return dict(result, **delta) if route == "chat" else result
            with self.assertRaises(lm.ModelPolicyError):
                self.execute(self.request, transport=transport)

    def test_cloud_enabled_missing_or_malformed_service_policy_refused_before_chat(self):
        for response in ({}, {"cloud": {"disabled": False, "source": "none"}},
                         {"cloud": {"disabled": True, "source": "none"}},
                         {"cloud": {"disabled": 1, "source": "env"}}):
            def transport(route, body, deadline):
                result = self.transport(route, body, deadline)
                return response if route == "status" else result
            self.calls.clear()
            with self.assertRaisesRegex(lm.ModelPolicyError, "cloud inference disabled"):
                self.execute(self.request, transport=transport)
            self.assertNotIn("chat", [x[0] for x in self.calls])

    def test_remote_details_and_postflight_policy_change_fail_closed(self):
        def remote(route, body, deadline):
            result = self.transport(route, body, deadline)
            return {"details": {}, "remote_host": "example.invalid"} if route == "show" else result
        with self.assertRaises(lm.ModelPolicyError):
            self.execute(self.request, transport=remote)
        self.assertNotIn("chat", [x[0] for x in self.calls])
        self.calls.clear()
        def changed(route, body, deadline):
            result = self.transport(route, body, deadline)
            if route == "status" and ("chat", next((x[1] for x in self.calls if x[0] == "chat"), None)) in self.calls:
                return {"cloud": {"disabled": False, "source": "none"}}
            return result
        with self.assertRaises(lm.ModelPolicyError):
            self.execute(self.request, transport=changed)
        self.assertIn("chat", [x[0] for x in self.calls])

    def test_real_stream_accumulation_and_terminal_identity(self):
        events = []
        def stream(payload, deadline):
            yield {"model": NAME, "done": False, "message": {"role": "assistant",
                                                            "content": "", "thinking": "think"}}
            yield {"model": NAME, "done": False, "message": {"role": "assistant", "content": "answer"}}
            yield {"model": NAME, "done": True, "done_reason": "stop",
                   "message": {"role": "assistant", "content": ""}, "eval_count": 7}
        result = self.execute(self.request, stream_transport=stream, emit=events.append)
        events.append(lm.terminal_event(result))
        raw = b"".join(lm.canonical(event) + b"\n" for event in events)
        expected = {"action": "generate", "request_sha256": result["request_sha256"],
                    "policy_sha256": self.policy.identity, "model": NAME, "digest": DIGEST}
        self.assertEqual(lm.parse_worker_stream(raw, expected), result)
        self.assertEqual(result["content"], "answer")
        self.assertEqual(result["thinking"], "think")
        self.assertIsNotNone(result["first_delta_seconds"])
        truncated = raw[:raw.rfind(b'\n', 0, len(raw)-1)+1] + b'{"schema":1'
        with self.assertRaises(lm.ModelPolicyError):
            lm.parse_worker_stream(truncated, expected)
        partial = lm.parse_worker_stream(truncated, expected, partial=True)
        self.assertEqual(partial["content"], "answer")
        self.assertFalse(partial["verified_complete"])
        self.assertTrue(partial["invalid_or_torn_tail"])
        events[-1]["result"]["content_sha256"] = "f"*64
        forged = b"".join(lm.canonical(event) + b"\n" for event in events)
        with self.assertRaises(lm.ModelPolicyError):
            lm.parse_worker_stream(forged, expected)

    def test_incomplete_stream_preserves_only_emitted_partial(self):
        events = []
        def stream(payload, deadline):
            yield {"model": NAME, "done": False, "message": {"role": "assistant", "content": "partial"}}
        with self.assertRaisesRegex(lm.ModelPolicyError, "without terminal"):
            self.execute(self.request, stream_transport=stream, emit=events.append)
        self.assertEqual([event["event"] for event in events], ["begin", "delta"])
        self.assertEqual(events[-1]["content"], "partial")

    def test_transport_pinned_and_does_not_follow_redirect(self):
        with patch.object(lm.http.client, "HTTPConnection") as constructor:
            conn = constructor.return_value
            conn.getresponse.return_value.status = 302
            with self.assertRaises(lm.ModelPolicyError):
                lm._ollama_json("tags", None, lm.time.monotonic() + 10)
            constructor.assert_called_once_with("127.0.0.1", 11434, timeout=unittest.mock.ANY)
            self.assertEqual(conn.request.call_args.args[:2], ("GET", "/api/tags"))
            conn.close.assert_called_once()

    def test_policy_rejects_unknown_fields_and_bool_limits(self):
        for delta in ({"schema": True}, {"endpoint": "https://example.org"}, {"max_seconds": True},
                      {"max_output_tokens": 4097}, {"models": {"qwen4:cloud": DIGEST}},
                      {"preapproved": 1}):
            with self.assertRaises(lm.ModelPolicyError):
                lm.ModelPolicy.parse(dict(self.raw_policy, **delta))


class PreflightReceiptTests(unittest.TestCase):
    def test_no_begin_exact_preflight_only(self):
        expected = {"action": "generate", "request_sha256": "a"*64,
                    "policy_sha256": "b"*64, "model": "fixture:tag", "digest": "c"*64}
        event = {"schema": 1, "event": "preflight-refused", "inference_submitted": False, **expected}
        raw = lm.canonical(event) + b"\n"
        self.assertEqual(lm.parse_preflight_refusal(raw, expected), event)
        for invalid in (raw + raw, raw[:-1],
                        lm.canonical(dict(event, inference_submitted=True)) + b"\n",
                        lm.canonical(dict(event, request_sha256="d"*64)) + b"\n"):
            with self.assertRaises(lm.ModelPolicyError):
                lm.parse_preflight_refusal(invalid, expected)

if __name__ == "__main__":
    unittest.main()
