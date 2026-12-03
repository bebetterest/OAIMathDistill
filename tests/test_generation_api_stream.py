"""Offline SSE protocol, transcript preservation, and incomplete-stream checks."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_generation_http_transport import incomplete_http
from oaimathdistill.generation.backends import BackendError, ChatBackend
from oaimathdistill.generation.core import RESULT_SCHEMA


def frames(*, usage_only=False, done=True, finish="stop", usage=True):
    answer = json.dumps({"candidates": [], "empty_reason": "Stream fixture only."})
    chunks = [{"id": "stream-fixture", "model": "fixture", "choices": [{
        "index": 0, "delta": {"role": "assistant", "reasoning_content": "Thinking fixture-secret."},
        "finish_reason": None}]}]
    for text in (answer[:20], answer[20:]):
        chunks.append({"id": "stream-fixture", "model": "fixture", "choices": [{
            "index": 0, "delta": {"content": text}, "finish_reason": None}]})
    final = {"id": "stream-fixture", "model": "fixture", "choices": [{
        "index": 0, "delta": {}, "finish_reason": finish}]}
    tokens = {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20,
              "completion_tokens_details": {"reasoning_tokens": 5}}
    if usage and not usage_only:
        final["usage"] = tokens
    chunks.append(final)
    if usage and usage_only:
        chunks.append({"id": "stream-fixture", "model": "fixture", "choices": [], "usage": tokens})
    raw = b": keepalive\n\n" + b"".join(
        b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks)
    return raw + (b"data: [DONE]\n\n" if done else b"")


class APIStreamingTests(unittest.TestCase):
    def test_complete_sse_preserves_reasoning_final_usage_and_raw_events(self):
        for usage_only in (False, True):
            raw = frames(usage_only=usage_only)
            with self.subTest(usage_only=usage_only), incomplete_http(raw) as (url, requests), tempfile.TemporaryDirectory() as directory, patch.dict(
                "os.environ", {"TEST_STREAM_KEY": "fixture-secret"}
            ):
                folder = Path(directory)
                backend = ChatBackend({"base_url": url, "model": "fixture", "stream": True,
                                       "api_key_env": "TEST_STREAM_KEY"})
                self.assertEqual(backend.complete("test", RESULT_SCHEMA, folder, folder),
                                 {"candidates": [], "empty_reason": "Stream fixture only."})
                self.assertEqual(len(requests), 1)
                self.assertTrue(requests[0]["stream"])
                self.assertEqual(requests[0]["stream_options"], {"include_usage": True})
                self.assertEqual((folder / "http_response.sse").read_bytes(),
                                 raw.replace(b"fixture-secret", b"[REDACTED]"))
                body = json.loads((folder / "http_response.json").read_text())
                self.assertEqual(body["choices"][0]["message"]["reasoning_content"], "Thinking [REDACTED].")
                self.assertEqual(body["usage"]["completion_tokens_details"]["reasoning_tokens"], 5)
                self.assertEqual(body["_oaimathdistill_assembly"]["source"], "http_response.sse")
                self.assertTrue(json.loads((folder / "http_transport.json").read_text())["complete_payload_accepted"])
                self.assertTrue(json.loads((folder / "stream-progress.json").read_text())["done_received"])

    def test_incomplete_streams_fail_once_and_preserve_received_bytes(self):
        for kind, raw in (("missing_done", frames(done=False)),
                          ("missing_usage", frames(usage=False)),
                          ("malformed_event", b"data: {bad JSON}\n\ndata: [DONE]\n\n")):
            with self.subTest(kind=kind), incomplete_http(raw) as (url, requests), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                with self.assertRaises(BackendError):
                    ChatBackend({"base_url": url, "model": "fixture", "stream": True}).complete(
                        "test", RESULT_SCHEMA, folder, folder)
                self.assertEqual(len(requests), 1)
                self.assertTrue((folder / "http_response.sse").read_bytes())
                self.assertFalse((folder / "http_response.json").exists())
                self.assertFalse(json.loads((folder / "http_transport.json").read_text())["complete_payload_accepted"])

    def test_length_limit_is_not_a_successful_completion(self):
        with incomplete_http(frames(finish="length")) as (url, requests), tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with self.assertRaisesRegex(BackendError, "incomplete"):
                ChatBackend({"base_url": url, "model": "fixture", "stream": True}).complete(
                    "test", RESULT_SCHEMA, folder, folder)
            self.assertEqual(len(requests), 1)
            self.assertEqual(json.loads((folder / "usage.json").read_text())["total_tokens"], 20)
            self.assertFalse(json.loads((folder / "http_transport.json").read_text())["complete_payload_accepted"])

    def test_stream_flag_requires_boolean_and_options_cannot_override_usage_capture(self):
        for override in ({"stream": "true"}, {"extra": {"stream_options": {"include_usage": False}}}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                ChatBackend({"base_url": "https://models.example.invalid", "model": "fixture", **override})
