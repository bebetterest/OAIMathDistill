"""Configurable jobs, fresh model review, resumability, and training export."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tomllib

from .backends import make_backend
from .artifacts import artifact_json, artifact_names, artifact_reference, compact_attempt
from .context import Context, DeferredCall
from .core import (REVIEW_SCHEMA, canonical, check_keys, digest, file_hash, positive, require_text,
                   save_json, text_hash, validate_candidate_controls, validate_candidate_text, validate_result, write_jsonl)
from .execution import GUARD, inspect_lock, run_lock
from .exclusions import candidate_hash, load_exclusions
from .methods import load_methods
from .sources import SourceLoader
from .reuse import generation_reuse

CONTEXT_METHODS = {"reading", "reflection", "exploration"}


def text_list(value, name):
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list of strings")
    for item in value:
        require_text(item, name)
    return value


class Plan:
    """Resolved configuration; constructing this object makes no model calls or writes."""

    def __init__(self, path: Path, output: Path | None = None):
        self.path = path.resolve()
        config_text = self.path.read_bytes().decode("utf-8")
        self.config_hash = text_hash(config_text)
        self.config = tomllib.loads(config_text)
        config = self.config
        check_keys(config, {"project_root", "source_root", "run", "backends", "generation", "review",
                            "sources", "methods", "method_files", "prompts"}, "configuration")
        try:
            canonical(config)
        except (ValueError, TypeError) as exc:
            raise ValueError("Configuration must contain finite JSON-compatible values; TOML dates are unsupported") from exc
        for name in ("project_root", "source_root"):
            if name in config:
                require_text(config[name], name)
        check_keys(config.get("run", {}), {"output", "concurrency", "prompt_seed", "job_order", "artifacts",
                                          "stop_after_failures", "call_retries", "retry_delay", "reuse_generation_from"}, "run")
        self.artifacts = config.get("run", {}).get("artifacts", "compact")
        if self.artifacts not in ("compact", "files"):
            raise ValueError("run.artifacts must be compact or files")
        self.stop_after_failures = config.get("run", {}).get("stop_after_failures", 0)
        if type(self.stop_after_failures) is not int or self.stop_after_failures < 0:
            raise ValueError("run.stop_after_failures must be a nonnegative integer")
        self.call_retries = config.get("run", {}).get("call_retries", 0)
        if type(self.call_retries) is not int or self.call_retries < 0:
            raise ValueError("run.call_retries must be a nonnegative integer")
        self.retry_delay = config.get("run", {}).get("retry_delay", 2)
        if type(self.retry_delay) not in (int, float) or not 0 <= self.retry_delay < float("inf"):
            raise ValueError("run.retry_delay must be nonnegative and finite")
        self.prompt_seed = config.get("run", {}).get("prompt_seed", True)
        if type(self.prompt_seed) is not bool:
            raise ValueError("run.prompt_seed must be a boolean")
        self.job_order = config.get("run", {}).get("job_order", "method")
        if self.job_order not in ("method", "source"):
            raise ValueError("run.job_order must be method or source")
        if "output" in config.get("run", {}):
            require_text(config["run"]["output"], "run.output")
        for name in ("generation", "review"):
            check_keys(config.get(name, {}), {"backend"}, name)
            if "backend" in config.get(name, {}):
                require_text(config[name]["backend"], f"{name}.backend")
        for name in ("sources", "methods"):
            if not isinstance(config.get(name, []), list):
                raise ValueError(f"{name} must be an array of tables")
        self.project = (self.path.parent / config.get("project_root", ".")).resolve()
        self.source_root = (self.project / config.get("source_root", "math")).resolve()
        self.output = (self.project / (output or config.get("run", {}).get("output", "runs/generation"))).resolve()
        if self.output.is_relative_to(self.source_root) or self.source_root.is_relative_to(self.output):
            raise ValueError("Output must be outside, and not an ancestor of, the upstream tree")
        self.concurrency = positive(config.get("run", {}).get("concurrency", 1), "concurrency", integer=True)
        plugin_paths = [(self.project / p).resolve() for p in text_list(config.get("method_files", []), "method_files")]
        self.methods = load_methods(plugin_paths)
        if not isinstance(config.get("prompts", {}), dict):
            raise ValueError("prompts must be a table")
        for value in config.get("prompts", {}).values():
            require_text(value, "prompt path")
        self.prompts = {name: (self.project / p).resolve() for name, p in config.get("prompts", {}).items()}
        for name, path in self.prompts.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or not path.is_file():
                raise ValueError(f"Invalid prompt override: {name}")
        self.backends = config.get("backends", {})
        if not isinstance(self.backends, dict):
            raise ValueError("backends must be a table")
        self.generator = config.get("generation", {}).get("backend")
        self.reviewer = config.get("review", {}).get("backend", self.generator)
        if self.generator not in self.backends or self.reviewer not in self.backends:
            raise ValueError("Generation and review must reference configured backends")
        for name, value in self.backends.items():
            if not isinstance(value, dict):
                raise ValueError("Each backend must be a table")
            if any(key in value for key in ("api_key", "token", "password")):
                raise ValueError("Use api_key_env rather than inline credentials")
            # Adapter construction validates configuration without making a request.
            make_backend(value).close()
        loader = SourceLoader(self.project, self.source_root)
        self.sources, self.source_groups = {}, {}
        for spec in config.get("sources", []):
            if not isinstance(spec, dict):
                raise ValueError("Each source must be a table")
            if not isinstance(spec.get("id"), str) or not spec["id"].strip() or spec["id"] in self.source_groups:
                raise ValueError("Sources need unique nonempty string ids")
            loaded = loader.load_many(spec)
            self.source_groups[spec["id"]] = [source.id for source in loaded]
            for source in loaded:
                if source.id in self.sources:
                    raise ValueError(f"Colliding expanded source id: {source.id}")
                self.sources[source.id] = source
        for key, members in self.source_groups.items():
            if key in self.sources and members != [key]:
                raise ValueError(f"Source group conflicts with an expanded source id: {key}")
        self.source_selection = loader.manifest_selections
        self.jobs = []
        ids = set()
        for number, spec in enumerate(config.get("methods", [])):
            check_keys(spec, {"name", "id", "enabled", "sources", "params"}, "method")
            if type(spec.get("enabled", True)) is not bool:
                raise ValueError("method.enabled must be a boolean")
            if not spec.get("enabled", True):
                continue
            method = require_text(spec.get("name"), "method.name")
            if method not in self.methods:
                raise ValueError(f"Unknown method: {method}")
            if not isinstance(spec.get("params", {}), dict):
                raise ValueError("method.params must be a table")
            if "id" in spec:
                require_text(spec["id"], "method.id")
            params = {"count": 1, **spec.get("params", {})}
            if method == "reading":
                params.setdefault("form", "qa")
            if method in CONTEXT_METHODS:
                params.setdefault("student_context", "unit")
                if params["student_context"] not in ("unit", "evidence"):
                    raise ValueError("student_context must be unit or evidence")
            positive(params["count"], "candidate count", integer=True)
            module = self.methods[method]
            if hasattr(module, "validate_params"):
                module.validate_params(params)
            selected = []
            for source_id in text_list(spec.get("sources", list(self.source_groups)), "method.sources"):
                if source_id in self.source_groups:
                    selected.extend(self.source_groups[source_id])
                elif source_id in self.sources:
                    selected.append(source_id)
                else:
                    raise ValueError(f"Unknown source: {source_id}")
            for source_id in selected:
                key = spec.get("id", f"{number}-{method}")
                job_id = method + "-" + digest({"key": key, "source": source_id, "params": params})[:16]
                if job_id in ids:
                    raise ValueError("Duplicate job; use distinct method instance ids")
                ids.add(job_id)
                self.jobs.append({"id": job_id, "method": method, "source_id": source_id, "params": params})
        if not self.jobs:
            raise ValueError("The configuration selects no jobs")
        if self.job_order == "source":
            source_order = {key: number for number, key in enumerate(self.sources)}
            self.jobs.sort(key=lambda job: source_order[job["source_id"]])
        self.reused_generation, reuse_dependencies = {}, set()
        if "reuse_generation_from" in config.get("run", {}):
            prior = require_text(config["run"]["reuse_generation_from"], "run.reuse_generation_from")
            if (self.project / prior).resolve() == self.output:
                raise ValueError("reuse_generation_from must refer to a different output directory")
            self.reused_generation, reuse_dependencies = generation_reuse(
                self.project / prior, self.jobs, self.sources, self.backends, self.generator)
        implementation = {str(p.relative_to(Path(__file__).parent)): file_hash(p)
                          for p in sorted(Path(__file__).parent.rglob("*")) if p.suffix in {".py", ".md"}}
        dependencies = [Path(__file__).parent.parent / "extract_sources.py", *plugin_paths, *self.prompts.values(),
                        *sorted(loader.dependencies), *sorted(reuse_dependencies)]
        implementation.update({str(p): file_hash(p) for p in dependencies})
        identity_config = {**config, "run": {k: v for k, v in config.get("run", {}).items() if k != "output"}}
        self.identity = {"format_version": 1, "config": identity_config, "jobs": self.jobs,
                         "sources": {k: s.snapshot() for k, s in self.sources.items()}, "implementation": implementation}
        if self.reused_generation:
            self.identity["reused_generation"] = self.reused_generation
        self.fingerprint = digest(self.identity)

    def assert_implementation_unchanged(self):
        if file_hash(self.path) != self.config_hash:
            raise ValueError("Configuration changed after loading; reload it and choose a new run if needed")
        for key, expected in self.identity["implementation"].items():
            path = Path(key) if Path(key).is_absolute() else Path(__file__).parent / key
            if file_hash(path) != expected:
                raise ValueError(f"Implementation or prompt changed during the run: {path}; use a new run directory")

    def output_status(self):
        if not self.output.exists():
            return "new"
        if (self.output / ".run.lock").exists():
            state = inspect_lock(self.output)["state"]
            return "stale_lock" if state == "stale" else "locked_unknown" if state == "unknown" else "locked"
        manifest = self.output / "run.json"
        if manifest.is_file():
            try:
                fingerprint = json.loads(manifest.read_text())["fingerprint"]
            except (ValueError, KeyError, TypeError):
                return "invalid_manifest"
            return "resumable" if fingerprint == self.fingerprint else "fingerprint_mismatch"
        return "occupied" if any(p.name != GUARD for p in self.output.iterdir()) else "new"

    def preview(self, *, include_prompts=True):
        result = []
        for job in self.jobs:
            source, module = self.sources[job["source_id"]], self.methods[job["method"]]
            context = Context(source, None, self.generator, None, self.prompts, job["params"],
                              prompt_seed=self.prompt_seed, artifacts=self.artifacts)
            if not include_prompts:
                request = {"note": "Prompt bodies omitted in summary mode"}
            else:
                request = module.preview(source, context, job["params"]) if hasattr(module, "preview") else {
                    "note": "Custom method has no preview(); generate() has not been executed"}
            result.append({**job, "input_mode": source.mode, "backend": self.generator, "request": request,
                           "source_characters": len(source.context_text()), "selection": source.provenance.get("selection")})
        known_methods = {"local_proof", "proof_completion", "proof_repair", "reading", "reflection", "exploration"}
        known_budget = all(job["method"] in known_methods for job in self.jobs)
        overview = {"jobs": len(self.jobs), "sources": len(self.sources), "source_selection": self.source_selection,
                    "method_jobs": dict(Counter(j["method"] for j in self.jobs)), "job_order": self.job_order,
                    "prompt_seed": self.prompt_seed, "artifacts": self.artifacts,
                    "stop_after_failures": self.stop_after_failures,
                    "call_retries": self.call_retries, "retry_delay": self.retry_delay,
                    "reused_generation_calls": sum(len(stages) for stages in self.reused_generation.values()),
                    "candidate_limit": sum(j["params"]["count"] for j in self.jobs),
                    "output_status": self.output_status(),
                    "concurrency": self.concurrency, "generation_backend": self.generator, "review_backend": self.reviewer,
                    "maximum_calls_before_retries": sum(1 + j["params"]["count"]
                                                         for j in self.jobs) if known_budget else None,
                    "backends": {name: {"kind": self.backends[name]["kind"],
                                       "model": self.backends[name]["model"],
                                       "timeout": self.backends[name].get("timeout", 120),
                                       "proxy_mode": self.backends[name].get("proxy_mode", "system"),
                                       "thinking": self.backends[name].get("extra", {}).get("thinking"),
                                       "reasoning_effort": self.backends[name].get("extra", {}).get("reasoning_effort")}
                                 for name in sorted({self.generator, self.reviewer})}}
        return {"fingerprint": self.fingerprint, "output": str(self.output), "overview": overview, "jobs": result}


def public_source(source):
    snapshot = source.snapshot()
    snapshot["files"] = {k: {f: v for f, v in record.items() if f != "absolute_path"}
                         for k, record in snapshot["files"].items()}
    return snapshot


def student_payload(source, method, item, params=None):
    instruction = item["instruction"]
    material_meta = {"policy": "instruction_only", "blocks": []}
    if method in CONTEXT_METHODS:
        material = source.student_material(item["evidence"], policy=(params or {}).get("student_context", "unit"))
        instruction = "Source excerpt:\n\n" + material["text"] + "\n\nTask:\n" + instruction
        material_meta = {k: v for k, v in material.items() if k != "text"}
        material_meta.update(text_sha256=text_hash(material["text"]), characters=len(material["text"]))
    return ([{"role": "user", "content": instruction}, {"role": "assistant", "content": item["answer"]}], material_meta)


def student_messages(source, method, item, params=None):
    return student_payload(source, method, item, params)[0]


def process_job(plan, job, backends, *, retry_failed=False, context_type=Context):
    source = plan.sources[job["source_id"]]
    module = plan.methods[job["method"]]
    folder = plan.output / "jobs" / job["id"]
    final = folder / "result.json"
    if final.exists():
        record = json.loads(final.read_text())
        if record["status"] != "failed" or not retry_failed:
            print(f"RESUME {job['id']} {record['status']}", flush=True)
            return record
    context = context_type(source, backends[plan.generator], plan.generator, folder, plan.prompts,
                      job["params"], retry_failed=retry_failed, assert_state=plan.assert_implementation_unchanged,
                      prompt_seed=plan.prompt_seed, artifacts=plan.artifacts,
                      call_retries=plan.call_retries, retry_delay=plan.retry_delay,
                      reuse=plan.reused_generation.get(job["id"], {}))
    record = {**job, "source": public_source(source), "candidates": []}
    try:
        source.assert_unchanged()
        generated = module.generate(source, context, job["params"])
        validate_result(generated, job["params"]["count"])
        for index, item in enumerate(generated["candidates"]):
            evidence = source.check_evidence(item["evidence"])
            messages, material_meta = student_payload(source, job["method"], item, job["params"])
            candidate = {"id": f"{job['id']}#{index}", "messages": messages,
                         "construction": item, "program_checks": {"schema": "passed", "source_locations": "passed",
                         "source_hashes": "passed", "generated_text_controls": "passed",
                         "generated_text_format": "passed",
                         "mathematical_proof_check": "not_performed",
                         "student_context_sufficiency": "not_programmatically_verified"},
                         "meta": {"method": job["method"], "params": job["params"], "source": public_source(source),
                                  "student_context": material_meta,
                                  "evidence": [{k: v for k, v in ref.items() if k != "text"} for ref in evidence],
                                  "run_fingerprint": plan.fingerprint,
                                  "generation_backend": plan.generator, "review_backend": plan.reviewer,
                                  "generation_seeds": dict(context.call_seeds)}}
            if context.call_origins:
                candidate["meta"]["generation_call_origins"] = dict(context.call_origins)
            record["candidates"].append(candidate)
            review_context = context_type(source, backends[plan.reviewer], plan.reviewer, folder, plan.prompts,
                                     job["params"], retry_failed=retry_failed, assert_state=plan.assert_implementation_unchanged,
                                     prompt_seed=plan.prompt_seed, artifacts=plan.artifacts,
                                     call_retries=plan.call_retries, retry_delay=plan.retry_delay)
            cited_text = source.render_ranges(evidence, numbered=True) or "No file citations; assess the supplied source text."
            # Review the student view first. Do not repeat reference answers or a passed-check label as authority.
            review_candidate = {"id": candidate["id"], "messages": messages,
                                "construction": {k: v for k, v in item.items() if k != "answer"},
                                "meta": {"source": {"id": source.id, "references": source.references},
                                         "student_context": material_meta}}
            stage_index = {"completed_stages": list(context.completed),
                           "note": "Earlier raw responses are retained in artifacts, not supplied as reference answers."}
            review_prompt = (context.prompt("system") + "\n\nTASK: REVIEW\n" + context.prompt("review") +
                             "\n\nMETHOD: " + job["method"] + "\nPARAMETERS: " + canonical(job["params"]) +
                             "\n\nSOURCE:\n" + source.context_text() +
                             "\n\nCITED NATIVE EVIDENCE (actual text with original line numbers):\n" + cited_text +
                             "\n\nCANDIDATE:\n" + canonical(review_candidate) +
                             "\n\nPRIVATE CONSTRUCTION STEPS:\n" + canonical(stage_index))

            def validate_review(value):
                if not value["reasons"] or any(not reason.strip() for reason in value["reasons"]) or not value["evidence_scope"].strip():
                    raise ValueError("A review needs concrete reasons and an evidence scope")

            candidate["review"] = review_context.call(f"review_{index}", review_prompt, REVIEW_SCHEMA, validate_review)
            candidate["meta"]["review_seed"] = review_context.call_seeds.get(f"review_{index}")
        source.assert_unchanged()
        record["status"] = "completed" if generated["candidates"] else "empty"
        record["empty_reason"] = generated["empty_reason"]
    except DeferredCall:
        raise
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = {"type": type(exc).__name__, "message": str(exc)}
    record["generation_seeds"] = dict(context.call_seeds)
    if context.call_origins:
        record["generation_call_origins"] = dict(context.call_origins)
    save_json(final, record)
    print(f"DONE {job['id']} {record['status']}", flush=True)
    return record


def trace_index(output: Path, manifest: dict) -> list[dict]:
    """Index every application call attempt without rewriting its original artifacts."""
    traces = []
    for job in manifest["identity"]["jobs"]:
        steps = output / "jobs" / job["id"] / "steps"
        for stage_dir in sorted(steps.glob("*")):
            checkpoint_file = stage_dir / "checkpoint.json"
            checkpoint = json.loads(checkpoint_file.read_text()) if checkpoint_file.is_file() else {}
            for attempt in sorted(stage_dir.glob("attempt-*")):
                names = artifact_names(attempt)
                trace = artifact_json(attempt, "trace.json") if "trace.json" in names else {}
                request = artifact_json(attempt, "request.json") if "request.json" in names else {}
                checkpointed = checkpoint.get("attempt") == attempt.name
                # Older runs have raw artifacts but no lifecycle metadata. Do not invent timings.
                status = trace.get("status", "completed" if checkpointed else
                                   "failed" if "error.json" in names else "unrecorded")
                traces.append({"job_id": job["id"], "source_id": job["source_id"], "method": job["method"],
                               "stage": stage_dir.name,
                               "purpose": "review" if stage_dir.name.startswith("review_") else "generation",
                               "backend": request.get("backend"), "backend_kind": trace.get("backend_kind"),
                               "attempt": attempt.name, "status": status, "status_scope": "application_call",
                               "checkpointed": checkpointed, "run_fingerprint": manifest["fingerprint"],
                               "started_at_utc": trace.get("started_at_utc"),
                               "finished_at_utc": trace.get("finished_at_utc"),
                               "elapsed_seconds": trace.get("elapsed_seconds"),
                               "random_seed": request.get("random_seed", trace.get("random_seed")),
                               "request_signature": request.get("signature", trace.get("signature")),
                               "checkpoint": str(checkpoint_file.relative_to(output)) if checkpointed else None,
                               "files": {name: artifact_reference(output, attempt, name) for name in names}})
    return traces


def export_run(output: Path) -> dict:
    with run_lock(output, operation="export"):
        return _export_run(output)


def compact_run(output: Path) -> dict:
    """Compact terminal call attempts under the run lock without invoking models."""
    with run_lock(output, operation="compact"):
        manifest = json.loads((output / "run.json").read_text())
        records, skipped = [], []
        for job in manifest["identity"]["jobs"]:
            for stage in sorted((output / "jobs" / job["id"] / "steps").glob("*")):
                for attempt in sorted(stage.glob("attempt-*")):
                    names = artifact_names(attempt)
                    trace = artifact_json(attempt, "trace.json") if "trace.json" in names else {}
                    if trace.get("status") == "started" or (not trace and
                            "error.json" not in names and not (stage / "checkpoint.json").exists()):
                        skipped.append(str(attempt.relative_to(output)))
                        continue
                    records.append({"attempt": str(attempt.relative_to(output)), **compact_attempt(attempt)})
        write_jsonl(output / "traces.jsonl", trace_index(output, manifest))
        return {"attempts": len(records), "skipped_unfinished": skipped,
                "logical_files": sum(r["files"] for r in records),
                "stored_payloads": sum(r["stored_payloads"] for r in records),
                "original_bytes": sum(r["original_bytes"] for r in records),
                "archive_bytes": sum(r["archive_bytes"] for r in records)}


def _export_run(output: Path) -> dict:
    manifest = json.loads((output / "run.json").read_text())
    exclusions = load_exclusions(output, manifest["fingerprint"])
    seen_exclusions = set()
    candidates, reviews, training, outcomes = [], [], [], []
    duplicates = set()
    candidate_counts = Counter()
    for job in manifest["identity"]["jobs"]:
        result_path = output / "jobs" / job["id"] / "result.json"
        record = json.loads(result_path.read_text()) if result_path.exists() else {
            **job, "status": "unfinished" if (result_path.parent / "steps").exists() else "pending", "candidates": []}
        outcomes.append({k: v for k, v in record.items() if k != "candidates"})
        candidate_counts[job["id"]] = len(record["candidates"])
        for candidate in record["candidates"]:
            candidates.append(candidate)
            if "review" in candidate:
                reviews.append({"id": candidate["id"], **candidate["review"]})
            checks = candidate["program_checks"]
            # Recheck old records too, without rewriting raw results or repairing text silently.
            for name, validate in (("generated_text_controls", validate_candidate_controls),
                                   ("generated_text_format", validate_candidate_text)):
                try:
                    validate(candidate["construction"])
                except (ValueError, KeyError, TypeError) as exc:
                    checks[name] = "failed"
                    checks[name + "_error"] = str(exc)
                else:
                    checks[name] = "passed"
                    checks.pop(name + "_error", None)
            key = digest(candidate["messages"])
            exclusion = exclusions.get(candidate["id"])
            if exclusion:
                if candidate_hash(candidate) != exclusion["candidate_sha256"]:
                    raise ValueError("Excluded candidate content changed; inspect its exclusion before exporting")
                seen_exclusions.add(candidate["id"])
                decision = {"status": "excluded", "exclusion": exclusion}
            elif not all(checks.get(k) == "passed" for k in ("schema", "source_locations", "source_hashes",
                                                            "generated_text_controls", "generated_text_format")):
                decision = {"status": "failed_program_checks"}
            elif record["status"] != "completed":
                decision = {"status": "incomplete_job"}
            elif candidate.get("review", {}).get("status") != "passed":
                decision = {"status": candidate.get("review", {}).get("status", "unreviewed")}
            elif key in duplicates:
                decision = {"status": "duplicate"}
            else:
                decision = {"status": "exported"}
                duplicates.add(key)
                training.append({"id": candidate["id"], "messages": candidate["messages"], "meta": {
                    **candidate["meta"], "review": candidate["review"], "program_checks": checks,
                    "evidence_label": "model_review_passed"}})
            candidate["export_decision"] = decision
    if seen_exclusions != set(exclusions):
        raise ValueError("Exclusions reference candidates missing from this run; inspect before exporting")
    traces = trace_index(output, manifest)
    for name, records in (("candidates", candidates), ("reviews", reviews), ("train", training), ("outcomes", outcomes),
                          ("traces", traces)):
        write_jsonl(output / f"{name}.jsonl", records)
    summary = {"jobs": len(outcomes), "job_statuses": dict(Counter(r["status"] for r in outcomes)),
               "candidates": len(candidates), "review_statuses": dict(Counter(r["status"] for r in reviews)),
               "exported": len(training), "run_fingerprint": manifest["fingerprint"],
               "candidate_export_statuses": dict(Counter(c["export_decision"]["status"] for c in candidates)),
               "export_checks": {"implementation_sha256": {name: file_hash(Path(__file__).parent / name)
                                     for name in ("runner.py", "core.py", "exclusions.py", "execution.py")},
                                 "exclusions_sha256": file_hash(output / "exclusions.json")
                                     if (output / "exclusions.json").exists() else None},
               "call_attempts": len(traces), "call_statuses": dict(Counter(r["status"] for r in traces))}
    save_json(output / "summary.json", summary)
    lines = ["# Generation run report", "", "## Observed execution", "", "```json", json.dumps(summary, indent=2), "```", "",
             "| Source | Method | Form | Outcome | Candidates |", "| --- | --- | --- | --- | --- |"]
    for outcome in outcomes:
        count = candidate_counts[outcome["id"]]
        lines.append(f"| {outcome['source_id']} | {outcome['method']} | {outcome['params'].get('form', '')} | {outcome['status']} | {count} |")
    lines += ["", "## Evidence boundary", "", "Program checks cover response structure, generated-text control characters, source locations, and source hashes. "
              "Text-format checks and content-bound local exclusions also gate export. Original model review labels are retained. "
              "Mathematical content is assessed by a separate model request, not an independent proof certificate. "
              "No model training or downstream improvement is demonstrated by this run."]
    (output / "report.md").write_text("\n".join(lines) + "\n")
    return summary


def run(plan: Plan, *, retry_failed=False):
    output = plan.output
    plan.assert_implementation_unchanged()
    output.mkdir(parents=True, exist_ok=True)
    with run_lock(output):
        return _run_locked(plan, retry_failed=retry_failed)


def _run_locked(plan: Plan, *, retry_failed=False):
    output = plan.output
    backends = {}
    try:
        manifest_file = output / "run.json"
        if manifest_file.exists():
            manifest = json.loads(manifest_file.read_text())
            if manifest.get("execution") == "batch":
                raise ValueError("Use the batch command for this output directory")
            if manifest["fingerprint"] != plan.fingerprint:
                raise ValueError("Source, method, prompt, or configuration changed; use a new output directory")
        elif any(p.name not in {".run.lock", GUARD} for p in output.iterdir()):
            raise ValueError("A new run needs an empty output directory")
        else:
            save_json(manifest_file, {"fingerprint": plan.fingerprint, "identity": plan.identity,
                                      "artifact_storage": plan.artifacts,
                                      "created_at_utc": datetime.now(timezone.utc).isoformat()})
        for source in plan.sources.values():
            source.assert_unchanged()
        backends = {name: make_backend(plan.backends[name]) for name in sorted({plan.generator, plan.reviewer})}
        pool = ThreadPoolExecutor(max_workers=plan.concurrency)
        futures = []
        pending, jobs = set(), iter(plan.jobs)
        failures, stop_reason = 0, None
        save_json(output / "execution.json", {"status": "running", "stop_after_failures": plan.stop_after_failures})

        def submit_next():
            job = next(jobs, None)
            if job is not None:
                future = pool.submit(process_job, plan, job, backends, retry_failed=retry_failed)
                futures.append(future)
                pending.add(future)

        try:
            for _ in range(plan.concurrency):
                submit_next()
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.remove(future)
                    record = future.result()
                    failures = failures + 1 if record["status"] == "failed" else 0
                    if plan.stop_after_failures and failures >= plan.stop_after_failures:
                        stop_reason = f"Stopped after {failures} consecutive execution failures; inspect before retrying."
                        break
                if stop_reason:
                    # Stop dispatching jobs, then preserve already-dispatched work and its review.
                    # Explicit interruption still cancels active calls in the handler below.
                    save_json(output / "execution.json", {"status": "draining", "stop_reason": stop_reason,
                              "dispatched_jobs_remaining": len(pending)})
                    print("STOP " + stop_reason + " Waiting for dispatched jobs to finish.", flush=True)
                    break
                for _ in done:
                    submit_next()
        except BaseException as exc:
            for future in futures:
                future.cancel()
            for backend in backends.values():
                backend.close()
            save_json(output / "execution.json", {"status": "interrupted" if not isinstance(exc, Exception) else "failed",
                                                  "error_type": type(exc).__name__})
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        for source in plan.sources.values():
            source.assert_unchanged()
        plan.assert_implementation_unchanged()
        summary = _export_run(output)
        save_json(output / "execution.json", {"status": "stopped" if stop_reason else "finished",
                                              "stop_reason": stop_reason,
                                              "pending_jobs": summary["job_statuses"].get("pending", 0)})
        return summary
    finally:
        for backend in backends.values():
            backend.close()
