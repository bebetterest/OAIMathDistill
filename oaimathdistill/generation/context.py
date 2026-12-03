"""Render editable prompts and checkpoint individual model calls."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from .core import canonical, digest, file_hash, save_json, validate_json
from .artifacts import compact_attempt, read_artifact
from .backends import TransientBackendError
from .reuse import read_origin


class DeferredCall(Exception):
    """The current execution path has queued a request that is still pending."""


class _RetryableCall(Exception):
    def __init__(self, error, kind):
        self.error, self.kind = error, kind


class Context:
    def __init__(self, source, backend, backend_name, folder, prompt_paths, params, *, retry_failed=False,
                 assert_state=None, prompt_seed=True, artifacts="compact", call_retries=0, retry_delay=2, reuse=None):
        self.source = source
        self.backend = backend
        self.backend_name = backend_name
        self.folder = folder
        self.prompt_paths = prompt_paths
        self.params = params
        self.completed = {}
        self.call_seeds = {}
        self.reuse, self.call_origins = reuse or {}, {}
        self.retry_failed = retry_failed
        self.assert_state = assert_state
        self.prompt_seed = prompt_seed
        if artifacts not in {"compact", "files"}:
            raise ValueError("artifacts must be compact or files")
        self.artifacts = artifacts
        if type(call_retries) is not int or call_retries < 0:
            raise ValueError("call_retries must be a nonnegative integer")
        if type(retry_delay) not in (int, float) or not 0 <= retry_delay < float("inf"):
            raise ValueError("retry_delay must be nonnegative and finite")
        self.call_retries, self.retry_delay = call_retries, retry_delay

    def prompt(self, name):
        path = self.prompt_paths.get(name, Path(__file__).parent / "prompts" / f"{name}.md")
        return Path(path).read_text(encoding="utf-8")

    def generation_prompt(self, method, source, params):
        if method in {"reading", "reflection", "exploration"}:
            visibility = "The student receives the complete supplied fragment."
            visibility += (" Do not repeat that excerpt in instruction. Additional source-specific prerequisites must "
                           "be stated in instruction or included in the cited supporting ranges.")
        else:
            visibility = ("The student receives only instruction, with no automatic source excerpt. State all necessary "
                          "source-specific definitions, conditions, and allowed lemmas there. Do not reveal the requested "
                          "proof, missing inference, or correction as a premise.")
        if "construction_checks" in self.prompt_paths:
            construction_checks = self.prompt("construction_checks")
        else:
            construction_checks = (
                "1. Choose a worthwhile bounded task about the focal material, not its shared introduction. "
                "No suitable task is a normal outcome.\n"
                "2. Identify the definitions, notation, hypotheses, and facts the chosen task actually needs.\n"
                "3. Write a self-sufficient student task under the contract above. Use precise dimensions, "
                "quantifiers, constants, and mathematical terminology.\n"
                "4. Select exact evidence using original line labels. Include each definition or source fact used, "
                "and finish its sentence, formula, or mathematical statement. Avoid unrelated introductory remarks, "
                "roadmaps, and bibliography. Do not guess a range from the layout of the prompt.\n"
                "For a focused file-backed task, at least one citation MUST intersect a focal passage range and support "
                "the actual task. A task derived solely from another section fails even within the same paper. "
                "Never append an irrelevant focal citation to bypass this rule. If the focal passage has only an "
                "overview and no suitable argument for this method, return no candidate.\n"
                "5. Recheck the actual student view, the answer, and every citation. In basis give a concise "
                "fact-to-range mapping; separate source statements from your deductions. Report remaining limits "
                "in uncertainty. Return a finished result, not a placeholder or a promise of later tool use.\n"
            )
        text = (self.prompt("system") + "\n\nTASK: GENERATION\nMETHOD:\n" + self.prompt(method) +
                "\n\nPARAMETERS (count is an upper bound):\n" + canonical(params) +
                "\n\nSTUDENT INPUT CONTRACT:\n" + visibility +
                "\n\nCONSTRUCTION CHECKS:\n" + construction_checks +
                "\n\nSOURCE MATERIAL:\n" + source.context_text() +
                "\n\nReturn only the requested JSON object. If unsuitable, return "
                '{"candidates": [], "empty_reason": "specific reason"}. '
                "Each candidate needs instruction, answer, evidence, basis, uncertainty. "
                "All fields are required; uncertainty may be empty. Evidence is an array of "
                "{path, start_line, end_line}. For direct text without paths use an empty array. "
                "The student cannot search, browse, open links, or inspect files. A title, author, "
                "citation key, or URL cannot substitute for the content of a necessary result. "
                "If that content is absent from the allowed material, choose a task not requiring it "
                "or return no candidate; do not reconstruct it from memory or bibliography metadata.")
        if self.folder is None and self.prompt_seed:
            text += "\n\nRandom seed: <generated-and-recorded-for-each-new-call>"
        return text

    @staticmethod
    def seeded_prompt(prompt, seed):
        return prompt + f"\n\nRandom seed: {seed}" if seed is not None else prompt

    def check_seed_exclusion(self, result):
        if not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
            return
        seeds = [seed for seed in self.call_seeds.values() if seed is not None]
        for candidate in result["candidates"]:
            if not isinstance(candidate, dict):
                continue
            if any(seed in candidate.get(field, "") for seed in seeds for field in ("instruction", "answer")
                   if isinstance(candidate.get(field), str)):
                raise ValueError("Student content contains a prompt seed; keep seed strings out of student messages")

    @staticmethod
    def feedback_prompt(prompt, feedback):
        if feedback is None:
            return prompt
        common = (prompt + "\n\nPREVIOUS ATTEMPT FAILED PROGRAM CHECKS:\n" + canonical(feedback) +
                  "\nProduce a fresh finished response matching the requested schema. Treat the diagnostic as "
                  "validation feedback, not source evidence. Recheck JSON escaping.")
        if feedback.get("purpose") == "review":
            return (common + " Return a review assessment of the supplied candidate with status, reasons, and "
                    "evidence_scope. Keep the candidate unchanged and report substantive problems as rejected "
                    "or needs_review, with specific reasons.")
        return (common + " Recheck the actual focal ranges. Do not fabricate citations or add irrelevant focal "
                "citations. Return no candidate with a specific reason if this method has no suitable grounded "
                "task. A later independent review still evaluates mathematical quality.")

    def call(self, stage, prompt, schema, validator=None):
        feedback = None
        delay = min(60, self.retry_delay)
        for retry in range(self.call_retries + 1):
            try:
                return self._call(stage, prompt, schema, validator, feedback=feedback, automatic_retry=retry > 0,
                                  retries_left=self.call_retries - retry, retry_delay=delay)
            except _RetryableCall as failure:
                if retry == self.call_retries:
                    raise failure.error from None
                if failure.kind != "transient_transport":
                    feedback = {"kind": failure.kind, "message": str(failure.error)[:4000],
                                "purpose": "review" if stage.startswith("review_") else "generation"}
                print(f"RETRY {self.folder.name} {stage} {failure.kind} "
                      f"({retry + 1}/{self.call_retries}, delay={delay}s)", flush=True)
                time.sleep(delay)
                delay = min(60, delay * 2)

    def new_seed(self, stage):
        return secrets.token_hex(16) if self.prompt_seed else None

    def _call(self, stage, prompt, schema, validator, *, feedback, automatic_retry, retries_left, retry_delay):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", stage):
            raise ValueError("Stage names must be lower-case identifiers")
        if self.assert_state:
            self.assert_state()
        self.source.assert_unchanged()
        # Request identity is stable across recovery; each real attempt has its own seed.
        signature = digest({"backend": self.backend_name, "prompt": prompt, "schema": schema,
                            "prompt_seed": self.prompt_seed})
        stage_dir = self.folder / "steps" / stage
        checkpoint = stage_dir / "checkpoint.json"
        imported = None
        if not checkpoint.exists() and stage in self.reuse:
            reused = self.reuse[stage]
            if reused["checkpoint"]["signature"] != signature:
                raise ValueError("Reused generation prompt/schema changed; remove reuse or select compatible calls")
            imported = {**reused["checkpoint"], "imported_from": reused["origin"]}
            # Persist only after the shared signature, response, and content checks pass.
        if imported is not None or checkpoint.exists():
            stored = imported if imported is not None else json.loads(checkpoint.read_text())
            if stored["signature"] != signature:
                raise ValueError("A checkpoint request changed; choose a new run directory")
            seed = stored.get("random_seed")
            request_signature = digest({"backend": self.backend_name,
                                        "prompt": self.seeded_prompt(self.feedback_prompt(prompt, stored.get("retry_feedback")), seed),
                                        "schema": schema})
            if stored.get("request_signature") != request_signature:
                raise ValueError("Checkpoint seed/request identity is inconsistent; inspect the saved call")
            self.call_seeds[stage] = seed
            if "imported_from" in stored:
                if self.reuse.get(stage, {}).get("origin") != stored["imported_from"]:
                    raise ValueError("Imported checkpoint origin does not match the frozen reuse plan")
                result = read_origin(stored["imported_from"])
                self.call_origins[stage] = stored["imported_from"]
                print(f"REUSE {self.folder.name} {stage} {stored['imported_from']['run_fingerprint']}", flush=True)
            elif "result" in stored:
                result = stored["result"]
            else:
                attempt_name = stored.get("attempt", "")
                if not re.fullmatch(r"attempt-[0-9]+", attempt_name):
                    raise ValueError("Invalid checkpoint attempt reference")
                raw = read_artifact(stage_dir / attempt_name, "response.json")
                if hashlib.sha256(raw).hexdigest() != stored.get("response_sha256"):
                    raise ValueError("Checkpoint response hash mismatch; inspect the saved call")
                result = json.loads(raw)
        else:
            stage_dir.mkdir(parents=True, exist_ok=True)
            attempts = sorted(stage_dir.glob("attempt-*"))
            if attempts and not (self.retry_failed or automatic_retry):
                raise ValueError(f"Unfinished call {stage}; inspect it and use --retry-failed to try again")
            numbers = [int(p.name[8:]) for p in attempts if p.name[8:].isdigit()]
            attempt = stage_dir / f"attempt-{max(numbers, default=0) + 1:03d}"
            attempt.mkdir()
            seed = self.new_seed(stage)
            self.call_seeds[stage] = seed
            actual_prompt = self.seeded_prompt(self.feedback_prompt(prompt, feedback), seed)
            request_signature = digest({"backend": self.backend_name, "prompt": actual_prompt, "schema": schema})
            save_json(attempt / "request.json", {"backend": self.backend_name, "prompt": actual_prompt,
                      "schema": schema, "random_seed": seed, "signature": request_signature, "base_signature": signature})
            started = time.monotonic()
            trace = {"format_version": 2, "source_id": self.source.id, "stage": stage,
                     "purpose": "review" if stage.startswith("review_") else "generation",
                     "backend": self.backend_name, "backend_kind": getattr(self.backend, "kind", "custom"),
                     "signature": request_signature, "base_signature": signature, "random_seed": seed,
                     "attempt": attempt.name, "status": "started",
                     "started_at_utc": datetime.now(timezone.utc).isoformat()}
            save_json(attempt / "trace.json", trace)
            print(f"CALL {self.source.id} {self.folder.name} {stage}", flush=True)
            retry_kind = None
            try:
                try:
                    result = self.backend.complete(actual_prompt, schema, attempt, self.source.root)
                except (TransientBackendError, json.JSONDecodeError) as exc:
                    retry_kind = "transient_transport" if isinstance(exc, TransientBackendError) else "output_parse"
                    raise
                save_json(attempt / "response.json", result)
                try:
                    validate_json(result, schema)
                    self.check_seed_exclusion(result)
                    if validator:
                        validator(result)
                except ValueError:
                    retry_kind = "output_validation"
                    raise
                self.source.assert_unchanged()
                if self.assert_state:
                    self.assert_state()
                stored = {"signature": signature, "request_signature": request_signature,
                          "random_seed": seed, "attempt": attempt.name}
                if feedback is not None:
                    stored["retry_feedback"] = feedback
                if self.artifacts == "compact":
                    stored.update(format_version=2, response_sha256=file_hash(attempt / "response.json"))
                else:
                    stored["result"] = result
                save_json(checkpoint, stored)
                trace["status"] = "completed"
            except BaseException as exc:
                trace["status"] = "failed" if isinstance(exc, Exception) else "interrupted"
                save_json(attempt / "error.json", {"type": type(exc).__name__, "message": str(exc)})
                if retry_kind:
                    save_json(attempt / "retry.json", {"kind": retry_kind, "eligible": True,
                              "automatic_retry_scheduled": retries_left > 0,
                              "remaining_retries": retries_left, "delay_seconds": retry_delay if retries_left else None})
                    raise _RetryableCall(exc, retry_kind) from exc
                raise
            finally:
                trace["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
                trace["elapsed_seconds"] = time.monotonic() - started
                save_json(attempt / "trace.json", trace)
                if self.artifacts == "compact":
                    compact_attempt(attempt)
        validate_json(result, schema)
        self.check_seed_exclusion(result)
        if validator:
            validator(result)
        if imported is not None:
            save_json(checkpoint, imported)
        self.completed[stage] = result
        return result
