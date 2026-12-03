"""Explicit, hash-bound reuse of completed generation calls across run versions."""

import hashlib
import json
from pathlib import Path
import re

from .artifacts import read_artifact
from .core import digest, file_hash
from .execution import run_status


def read_origin(origin):
    """Verify an original immutable call before reading its parsed response."""
    for path, expected in origin["files"].items():
        if file_hash(Path(path)) != expected:
            raise ValueError(f"Reused generation artifact changed: {path}")
    raw = read_artifact(Path(origin["attempt_directory"]), "response.json")
    if hashlib.sha256(raw).hexdigest() != origin["response_sha256"]:
        raise ValueError("Reused generation response hash mismatch")
    return json.loads(raw)


def generation_reuse(output, jobs, sources, backends, generator):
    """Freeze compatible completed calls; review calls are deliberately excluded."""
    output = Path(output).resolve()
    if run_status(output)["lock"]["state"] != "absent":
        raise ValueError("Stop and reconcile the source run before reusing its generation calls")
    manifest_path = output / "run.json"
    manifest = json.loads(manifest_path.read_text())
    identity = manifest["identity"]
    if digest(identity) != manifest["fingerprint"]:
        raise ValueError("Reuse source manifest fingerprint does not match its identity")
    prior_generator = identity["config"].get("generation", {}).get("backend", "codex")
    prior_settings = identity["config"]["backends"][prior_generator]
    # Runtime deadlines and chat response framing do not change model inputs.
    def semantic(settings):
        transport = {"timeout", "idle_timeout"}
        if settings.get("kind") == "chat":
            transport.update({"stream", "proxy_mode"})
        return {k: v for k, v in settings.items() if k not in transport}
    if prior_generator != generator or semantic(prior_settings) != semantic(backends[generator]):
        raise ValueError("Reused generation backend/model settings differ")
    previous = {job["id"]: job for job in identity["jobs"]}
    reused, dependencies = {}, {manifest_path}
    for job in jobs:
        if job["id"] not in previous:
            continue
        stages = output / "jobs" / job["id"] / "steps"
        for checkpoint in sorted(stages.glob("*/checkpoint.json")):
            stage = checkpoint.parent.name
            if stage.startswith("review_"):
                continue
            if not re.fullmatch(r"[a-z][a-z0-9_]*", stage):
                raise ValueError("Invalid reused generation stage")
            if previous[job["id"]] != job or identity["sources"][job["source_id"]] != sources[job["source_id"]].snapshot():
                raise ValueError("Reused generation job/source identity differs")
            stored = json.loads(checkpoint.read_text())
            if "imported_from" in stored:
                origin = stored["imported_from"]
            else:
                attempt = stored.get("attempt", "")
                if not re.fullmatch(r"attempt-[0-9]+", attempt):
                    raise ValueError("Invalid reused generation attempt")
                attempt_dir = checkpoint.parent / attempt
                raw = read_artifact(attempt_dir, "response.json")
                response_sha = hashlib.sha256(raw).hexdigest()
                if stored.get("response_sha256", response_sha) != response_sha:
                    raise ValueError("Reused checkpoint response hash mismatch")
                payload = attempt_dir / ("artifacts.zip" if (attempt_dir / "artifacts.zip").exists() else "response.json")
                origin = {"run_directory": str(output), "run_fingerprint": manifest["fingerprint"],
                          "job_id": job["id"], "stage": stage, "attempt_directory": str(attempt_dir),
                          "response_sha256": response_sha,
                          "files": {str(p): file_hash(p) for p in (manifest_path, checkpoint, payload)}}
            read_origin(origin)
            dependencies.add(checkpoint)
            dependencies.update(Path(p) for p in origin["files"])
            reused.setdefault(job["id"], {})[stage] = {
                "checkpoint": {k: stored[k] for k in ("signature", "request_signature", "random_seed", "retry_feedback") if k in stored},
                "origin": origin}
    if not reused:
        raise ValueError("The reuse source contains no compatible completed generation calls")
    return reused, dependencies
