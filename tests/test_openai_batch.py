"""Offline Batch API lifecycle and result admission checks."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from unittest.mock import patch

from test_generation import Fixture, candidate
from oaimathdistill.generation.artifacts import artifact_json
from oaimathdistill.generation.batch import batch_run
from oaimathdistill.generation.runner import Plan, export_run, run


@contextmanager
def batch_fixture():
    calls, inputs, batches = [], {}, {}
    flags = {"lose_first_receipt": False}

    class Handler(BaseHTTPRequestHandler):
        def send_json(self, value):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer fixture-batch-key"
            calls.append(("POST", self.path))
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/files":
                assert b'name="purpose"\r\n\r\nbatch' in data
                file_id = f"file-{len(inputs)}"
                inputs[file_id] = [json.loads(line) for line in data.splitlines() if line.startswith(b"{")]
                self.send_json({"id": file_id})
            elif self.path == "/v1/batches":
                body = json.loads(data)
                assert body["completion_window"] == "24h"
                assert body["endpoint"] == "/v1/chat/completions"
                batch_id = f"batch-{len(batches)}"
                batch = {**body, "id": batch_id, "status": "in_progress",
                         "output_file_id": "output-" + batch_id}
                batches[batch_id] = batch
                if flags["lose_first_receipt"]:
                    flags["lose_first_receipt"] = False
                    self.close_connection = True
                else:
                    self.send_json(batch)

        def do_GET(self):
            calls.append(("GET", self.path))
            resource = self.path.split("/")[-1]
            if self.path.startswith("/v1/batches?"):
                self.send_json({"data": list(batches.values()), "has_more": False})
            elif self.path.startswith("/v1/batches/"):
                self.send_json(batches[resource])
            elif self.path.startswith("/v1/files/output-"):
                batch_id = self.path.split("/")[-2].removeprefix("output-")
                rows = []
                for request in inputs[batches[batch_id]["input_file_id"]]:
                    body = request["body"]
                    prompt = body["messages"][0]["content"]
                    assert body["stream"] is False
                    if "\n\nCANDIDATE:\n" in prompt:
                        assert "CITED NATIVE EVIDENCE" in prompt
                        assert "1: Assume x > 0." in prompt
                        result = {"status": "passed", "reasons": ["Fixture assessment."],
                                  "evidence_scope": "Transport only."}
                    elif request["custom_id"].startswith("reading"):
                        item = candidate([{"path": "math/preprints/selected/main.tex", "start_line": 1, "end_line": 2}])
                        result = {"candidates": [item], "empty_reason": None}
                    else:
                        result = {"candidates": [], "empty_reason": "No suitable fixture task."}
                    rows.append({"custom_id": request["custom_id"], "error": None,
                                 "response": {"status_code": 200, "request_id": "req-fixture", "body": {
                                     "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
                                     "usage": {"total_tokens": 7}}}})
                if flags.get("duplicate"):
                    rows += rows[:1]
                self.send_response(200)
                self.end_headers()
                self.wfile.write("".join(json.dumps(row) + "\n" for row in reversed(rows)).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        with patch("oaimathdistill.generation.batch.BASE_URL", url), patch.dict(
            "os.environ", {"OPENAI_API_KEY": "fixture-batch-key"}
        ):
            yield url, calls, batches, flags
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


class OpenAIBatchTests(Fixture):
    def plan(self, url):
        config = self.config(["reading", "local_proof"], two_sources=False)
        config.write_text(config.read_text().replace("https://models.example.invalid/v1", url)
                          .replace('model = "fixture"', 'model = "fixture"\napi_key_env = "OPENAI_API_KEY"'))
        return Plan(config)

    def test_two_waves_validate_review_export_and_never_implicitly_submit(self):
        with batch_fixture() as (url, calls, batches, _):
            plan = self.plan(url)
            before_sources = self.paper.read_bytes()
            prepared = batch_run(plan, "prepare")
            self.assertEqual(sum(s["requests"] for s in prepared["shards"]), 2)
            self.assertEqual(prepared, batch_run(plan, "prepare"))
            self.assertEqual(calls, [])
            with self.assertRaisesRegex(ValueError, "batch command"):
                run(plan)
            batch_run(plan, "submit")
            batch_run(plan, "submit")
            self.assertEqual(len(batches), 1)
            batch_run(plan, "collect")
            self.assertEqual(len(batches), 1)
            batches["batch-0"]["status"] = "completed"
            pending_review = batch_run(plan, "collect")
            self.assertEqual(sum(s["requests"] for s in pending_review["shards"]), 1)
            self.assertEqual(pending_review["results"]["job_statuses"], {"empty": 1, "unfinished": 1})
            self.assertEqual(pending_review["results"]["exported"], 0)
            self.assertEqual(len(batches), 1)
            batch_run(plan, "submit")
            batches["batch-1"]["status"] = "completed"
            finished = batch_run(plan, "collect")
            self.assertTrue(finished["finished"])
            self.assertEqual(finished["results"]["job_statuses"], {"completed": 1, "empty": 1})
            self.assertEqual(finished["results"]["exported"], 1)
            self.assertEqual(finished["results"]["call_attempts"], 3)
            self.assertEqual(export_run(plan.output), finished["results"])
            self.assertEqual(len(batches), 2)
            self.assertEqual(self.paper.read_bytes(), before_sources)
            row = json.loads((plan.output / "train.jsonl").read_text())
            self.assertNotEqual(row["meta"]["generation_seeds"]["generate"], row["meta"]["review_seed"])
            steps = plan.output / "jobs" / plan.jobs[0]["id"] / "steps"
            self.assertEqual(artifact_json(steps / "review_0/attempt-001", "batch_receipt.json")["batch_id"], "batch-1")
            self.assertEqual(artifact_json(steps / "generate/attempt-001", "usage.json"), {"total_tokens": 7})
            before = list(calls)
            self.assertEqual(batch_run(plan, "collect"), finished)
            self.assertEqual(calls, before)

    def test_lost_create_receipt_is_reconciled_without_a_second_submission(self):
        from http.client import RemoteDisconnected

        with batch_fixture() as (url, calls, batches, flags):
            plan = self.plan(url)
            batch_run(plan, "prepare")
            flags["lose_first_receipt"] = True
            with self.assertRaises(RemoteDisconnected):
                batch_run(plan, "submit")
            self.assertEqual(len(batches), 1)
            state = batch_run(plan, "submit")
            self.assertEqual(state["shards"][0]["batch_id"], "batch-0")
            self.assertEqual(calls.count(("POST", "/v1/batches")), 1)

    def test_duplicate_result_aborts_admission_and_can_be_recollected(self):
        with batch_fixture() as (url, _, batches, flags):
            plan = self.plan(url)
            batch_run(plan, "prepare")
            batch_run(plan, "submit")
            batches["batch-0"]["status"] = "completed"
            flags["duplicate"] = True
            with self.assertRaisesRegex(ValueError, "repeated batch response"):
                batch_run(plan, "collect")
            self.assertFalse(list(plan.output.glob("jobs/*/result.json")))
            flags["duplicate"] = False
            self.assertEqual(batch_run(plan, "collect")["shards"][0]["requests"], 1)
