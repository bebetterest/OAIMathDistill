"""Retain truncated HTTP bodies and recover only complete provider responses."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from oaimathdistill.generation.backends import BackendError, ChatBackend
from oaimathdistill.generation.core import RESULT_SCHEMA


@contextmanager
def incomplete_http(body):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
            self.wfile.flush()
            # Deliberately omit the terminating zero-size HTTP chunk.
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class IncompleteHTTPTests(unittest.TestCase):
    def body(self):
        return {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"candidates": [], "empty_reason": "Fixture only."}),
            "reasoning_content": "Provider fixture with fixture-secret."}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}

    def test_complete_json_and_final_usage_survive_missing_http_terminator(self):
        body = json.dumps(self.body()).encode()
        with incomplete_http(body) as (url, requests), tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"TEST_HTTP_KEY": "fixture-secret"}
        ):
            folder = Path(directory)
            backend = ChatBackend({"base_url": url, "model": "fixture", "api_key_env": "TEST_HTTP_KEY"})
            self.assertEqual(backend.complete("test", RESULT_SCHEMA, folder, folder),
                             {"candidates": [], "empty_reason": "Fixture only."})
            self.assertEqual(len(requests), 1)
            self.assertTrue(json.loads((folder / "http_transport.json").read_text())["complete_payload_accepted"])
            self.assertEqual(json.loads((folder / "usage.json").read_text()), self.body()["usage"])
            raw = json.loads((folder / "http_response.json").read_text())
            self.assertEqual(raw["choices"][0]["message"]["reasoning_content"], "Provider fixture with [REDACTED].")
            self.assertNotIn(b"fixture-secret", (folder / "http_partial_response.bin").read_bytes())

    def test_partial_json_is_retained_and_never_accepted(self):
        body = json.dumps(self.body()).encode()[:-12]
        with incomplete_http(body) as (url, requests), tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with self.assertRaisesRegex(BackendError, "not complete JSON"):
                ChatBackend({"base_url": url, "model": "fixture"}).complete("test", RESULT_SCHEMA, folder, folder)
            self.assertEqual(len(requests), 1)
            self.assertEqual((folder / "http_partial_response.bin").read_bytes(), body)
            self.assertFalse(json.loads((folder / "http_transport.json").read_text())["complete_payload_accepted"])

    def test_final_usage_and_finished_choice_are_required_for_recovery(self):
        for variant in ("missing_usage", "inconsistent_usage", "length", "tool_calls"):
            value = self.body()
            if variant == "missing_usage":
                value.pop("usage")
            elif variant == "inconsistent_usage":
                value["usage"]["total_tokens"] = 100
            elif variant == "length":
                value["choices"][0]["finish_reason"] = "length"
            else:
                value["choices"][0]["message"]["tool_calls"] = [{"id": "unexpected"}]
            with self.subTest(variant=variant), incomplete_http(json.dumps(value).encode()) as (url, requests), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                with self.assertRaises(BackendError):
                    ChatBackend({"base_url": url, "model": "fixture"}).complete("test", RESULT_SCHEMA, folder, folder)
                self.assertEqual(len(requests), 1)
                self.assertFalse(json.loads((folder / "http_transport.json").read_text())["complete_payload_accepted"])
