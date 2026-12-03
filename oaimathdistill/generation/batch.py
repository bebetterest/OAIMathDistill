"""Stage generation and review calls for the OpenAI Batch API."""

from collections import defaultdict
from datetime import datetime, timezone
import json
import re
import secrets
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request

from .backends import BackendError, ChatBackend, parse_chat_response
from .context import Context, DeferredCall
from .core import canonical, digest, file_hash, save_json
from .execution import GUARD, run_lock
from .runner import _export_run, process_job

BASE_URL = "https://api.openai.com/v1"
ENDPOINT = "/v1/chat/completions"
TERMINAL = {"completed", "failed", "expired", "cancelled"}
MAX_REQUESTS = 10_000
MAX_BYTES = 20_000_000


def read_json(path):
    return json.loads(path.read_bytes())


def read_rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def api_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid OpenAI resource ID")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BatchAPI:
    def __init__(self, backend, cwd):
        self.key = backend.credential(cwd)
        self.timeout = backend.config.get("timeout", 120)
        self.opener, _ = backend._opener()
        self.opener.add_handler(NoRedirect())

    def request(self, path, data=None, *, content_type="application/json", binary=False):
        if isinstance(data, dict):
            data = canonical(data).encode()
        headers = {"Content-Type": content_type, "Authorization": f"Bearer {self.key}"}
        with self.opener.open(Request(BASE_URL + path, data, headers), timeout=self.timeout) as response:
            return response.read() if binary else json.load(response)

    def upload(self, path):
        boundary = secrets.token_hex(24)
        prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nbatch\r\n'
                  f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                  'Content-Type: application/jsonl\r\n\r\n').encode()
        data = prefix + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        return self.request("/files", data, content_type=f"multipart/form-data; boundary={boundary}")

    def find_submission(self, metadata):
        query = {"limit": 100}
        while True:
            page = self.request("/batches?" + urlencode(query))
            for entry in page["data"]:
                if entry.get("metadata") == metadata:
                    return entry
            if not page["has_more"]:
                return None
            query["after"] = api_id(page["last_id"])


class BatchBackend(ChatBackend):
    """Render requests and replay verified provider rows through the regular call checks."""

    kind = "batch"

    def __init__(self, config, run_id, received):
        super().__init__(config)
        if self.url != BASE_URL + "/chat/completions" or config.get("stream") or not config.get("api_key_env"):
            raise ValueError("Batch requires the official OpenAI base URL, stream = false, and api_key_env")
        self.run_id = run_id
        self.received = received
        self.pending = {}

    def row(self, custom_id, prompt, schema):
        return {"custom_id": custom_id, "method": "POST", "url": ENDPOINT,
                "body": self.payload(prompt, schema)}

    def complete(self, prompt, schema, folder, cwd):
        stage = folder.parent.name
        custom_id = f"{folder.parents[2].name}-{stage}"
        row = self.row(custom_id, prompt, schema)
        request_hash, batch_id, result = self.received[custom_id]
        if digest(row) != request_hash:
            raise BackendError(f"Saved batch input differs from reconstructed request {custom_id}")
        response = result.get("response") or {}
        save_json(folder / "batch_receipt.json", {"batch_id": batch_id, "custom_id": custom_id,
                  "request_sha256": request_hash, "status_code": response.get("status_code"),
                  "request_id": response.get("request_id"), "error": result.get("error")})
        if result.get("error") or response.get("status_code") != 200:
            raise BackendError(f"Batch request {custom_id} did not return a successful response")
        return parse_chat_response(response["body"], folder)


class BatchContext(Context):
    def custom_id(self, stage):
        return f"{self.folder.name}-{stage}"

    def new_seed(self, stage):
        if self.prompt_seed:
            return digest([self.backend.run_id, self.custom_id(stage)])[:32]
        return None

    def call(self, stage, prompt, schema, validator=None):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", stage):
            raise ValueError("Stage names must be lower-case identifiers")
        checkpoint = self.folder / "steps" / stage / "checkpoint.json"
        custom_id = self.custom_id(stage)
        if not checkpoint.is_file() and stage not in self.reuse and custom_id not in self.backend.received:
            if self.assert_state:
                self.assert_state()
            self.source.assert_unchanged()
            seeded = self.seeded_prompt(prompt, self.new_seed(stage))
            self.backend.pending[custom_id] = self.backend.row(custom_id, seeded, schema)
            raise DeferredCall()
        # A replay after interruption reads the same provider row and makes no new model request.
        self.retry_failed = True
        return super().call(stage, prompt, schema, validator)


def write_shards(directory, wave, backends):
    shards = []
    for name, backend in backends.items():
        pending = backend.pending.values()
        data, count = bytearray(), 0

        def flush():
            index = len(shards) + 1
            path = directory / f"wave-{wave:03d}-{index:03d}.jsonl"
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(data)
            temporary.replace(path)
            shards.append({"name": path.stem, "backend": name, "wave": wave,
                           "input_sha256": file_hash(path), "requests": count})
            data.clear()

        for row in pending:
            encoded = (canonical(row) + "\n").encode()
            if len(encoded) > MAX_BYTES:
                raise ValueError(f"Batch request {row['custom_id']} exceeds the shard size limit")
            if count == MAX_REQUESTS or len(data) + len(encoded) > MAX_BYTES:
                flush()
                count = 0
            data.extend(encoded)
            count += 1
        if count:
            flush()
    return shards


def checked_input(directory, shard):
    path = directory / (shard["name"] + ".jsonl")
    if file_hash(path) != shard["input_sha256"]:
        raise ValueError(f"Batch input changed: {path.name}")
    return path


def submit_shard(api, directory, state_path, state, shard):
    path = checked_input(directory, shard)
    metadata = {"run_id": state["run_id"], "shard": shard["name"]}
    if shard.get("submitting"):
        remote = api.find_submission(metadata)
        if remote is None:
            raise ValueError(f"Submission of {shard['name']} is unresolved; inspect OpenAI and rerun submit to reconcile")
    else:
        if "input_file_id" not in shard:
            shard["input_file_id"] = api_id(api.upload(path)["id"])
            save_json(state_path, state)
        shard["submitting"] = True
        save_json(state_path, state)
        try:
            remote = api.request("/batches", {"input_file_id": shard["input_file_id"],
                                 "endpoint": ENDPOINT, "completion_window": "24h", "metadata": metadata})
        except HTTPError as exc:
            if exc.code in {400, 401, 403, 404, 413, 422, 429}:
                shard.pop("submitting")
                save_json(state_path, state)
            raise
    if remote.get("input_file_id") != shard["input_file_id"] or remote.get("endpoint") != ENDPOINT:
        raise ValueError("Provider batch does not match the recorded input file and endpoint")
    shard["batch_id"] = api_id(remote["id"])
    shard["remote_status"] = remote["status"]
    shard.pop("submitting", None)
    save_json(state_path, state)


def collect_shard(api, directory, state_path, state, shard):
    batch_id = api_id(shard["batch_id"])
    remote = api.request("/batches/" + batch_id)
    if remote.get("id") != batch_id or remote.get("input_file_id") != shard["input_file_id"]:
        raise ValueError("Provider batch metadata differs from the stored submission")
    shard["remote_status"] = remote["status"]
    save_json(state_path, state)
    if remote["status"] not in TERMINAL:
        return
    receipts = {}
    for kind in ("output", "error"):
        if not remote.get(kind + "_file_id"):
            continue
        file_id = api_id(remote[kind + "_file_id"])
        path = directory / f"{shard['name']}.{kind}.jsonl"
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(api.request("/files/" + file_id + "/content", binary=True))
        temporary.replace(path)
        receipts[kind] = {"file_id": file_id, "sha256": file_hash(path)}
    save_json(directory / f"{shard['name']}.remote.json", remote)
    for _ in received_rows(directory, {**shard, "receipts": receipts}):
        pass
    shard["receipts"] = receipts
    save_json(state_path, state)


def received_rows(directory, shard):
    path = checked_input(directory, shard)
    expected = {row["custom_id"]: digest(row) for row in read_rows(path)}
    if len(expected) != shard["requests"]:
        raise ValueError("Batch input contains repeated or missing request IDs")
    seen = set()
    for kind, receipt in shard["receipts"].items():
        path = directory / f"{shard['name']}.{kind}.jsonl"
        if file_hash(path) != receipt["sha256"]:
            raise ValueError(f"Saved batch result changed: {path.name}")
        for row in read_rows(path):
            custom_id = row["custom_id"]
            if custom_id not in expected or custom_id in seen:
                raise ValueError(f"Unexpected or repeated batch response ID: {custom_id}")
            seen.add(custom_id)
            yield custom_id, (expected[custom_id], shard["batch_id"], row)
    missing = expected.keys() - seen
    if missing and shard["remote_status"] == "completed":
        raise ValueError(f"Completed batch {shard['batch_id']} is missing {len(missing)} response rows")
    for custom_id in missing:
        error = {"code": "no_provider_output", "batch_status": shard["remote_status"]}
        yield custom_id, (expected[custom_id], shard["batch_id"], {"error": error})


def batch_run(plan, action):
    """Prepare a wave, submit it explicitly, or collect results without submitting new calls."""
    if plan.call_retries or plan.stop_after_failures:
        raise ValueError("Batch requires call_retries = 0 and stop_after_failures = 0; already queued calls run remotely")
    plan.assert_implementation_unchanged()
    names = sorted({plan.generator, plan.reviewer})
    # Validate the route before creating a run or accessing credentials.
    backends = {name: BatchBackend(plan.backends[name], None, {}) for name in names}
    output = plan.output
    if action != "prepare" and not (output / "batch-state.json").is_file():
        raise ValueError("Prepare this batch before submitting or collecting")
    output.mkdir(parents=True, exist_ok=True)
    with run_lock(output, operation="batch-" + action):
        return _batch_locked(plan, action, backends)


def _batch_locked(plan, action, backends):
    output = plan.output
    manifest_path, state_path = output / "run.json", output / "batch-state.json"
    directory = output / "batches"
    if manifest_path.is_file():
        manifest = read_json(manifest_path)
        if manifest.get("execution") != "batch" or manifest["fingerprint"] != plan.fingerprint:
            raise ValueError("Batch configuration or sources changed; use a new output directory")
    else:
        if any(p.name not in {".run.lock", GUARD} for p in output.iterdir()):
            raise ValueError("A new batch run needs an empty output directory")
        save_json(manifest_path, {"fingerprint": plan.fingerprint, "identity": plan.identity,
                  "execution": "batch", "artifact_storage": plan.artifacts,
                  "created_at_utc": datetime.now(timezone.utc).isoformat()})
    if not state_path.is_file():
        save_json(state_path, {"run_id": secrets.token_hex(16), "wave": 0, "shards": []})
    state = read_json(state_path)
    directory.mkdir(exist_ok=True)
    active = [s for s in state["shards"] if s["wave"] == state["wave"]]
    if action in {"submit", "collect"}:
        apis = {}
        for shard in active:
            submitted = "batch_id" in shard
            if (action == "submit" and submitted) or (action == "collect" and (not submitted or "receipts" in shard)):
                continue
            name = shard["backend"]
            if name not in apis:
                apis[name] = BatchAPI(backends[name], plan.project)
            if action == "submit":
                submit_shard(apis[name], directory, state_path, state, shard)
            else:
                collect_shard(apis[name], directory, state_path, state, shard)
    if not state.get("finished") and (not active or all("receipts" in shard for shard in active)):
        received = defaultdict(dict)
        for shard in active:
            for custom_id, receipt in received_rows(directory, shard):
                target = received[shard["backend"]]
                if custom_id in target:
                    raise ValueError(f"Repeated request across batch shards: {custom_id}")
                target[custom_id] = receipt
        for name, backend in backends.items():
            backend.run_id = state["run_id"]
            backend.received = received[name]
        for job in plan.jobs:
            try:
                process_job(plan, job, backends, context_type=BatchContext)
            except DeferredCall:
                pass
        plan.assert_implementation_unchanged()
        state["wave"] += 1
        shards = write_shards(directory, state["wave"], backends)
        state["shards"].extend(shards)
        state["finished"] = not shards
        summary = _export_run(output)
        save_json(state_path, state)
    else:
        summary = read_json(output / "summary.json") if (output / "summary.json").is_file() else {}
    current = [shard for shard in state["shards"] if shard["wave"] == state["wave"]]
    return {"output": str(output), "wave": state["wave"], "finished": state.get("finished", False),
            "shards": current, "results": summary}
