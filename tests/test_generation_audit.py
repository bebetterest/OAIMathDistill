"""Regression tests for escaped paragraphs, post-review exclusions, and stale runs."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_generation import FakeBackend, Fixture, candidate
from oaimathdistill.generation.core import validate_candidate_text
from oaimathdistill.generation.execution import inspect_lock, recover_stale_run, run_lock, run_status
from oaimathdistill.generation.exclusions import exclude_candidate
from oaimathdistill.generation.runner import Plan, export_run


class TextAndExclusionTests(Fixture):
    def test_decoded_paragraph_escapes_fail_without_damaging_math(self):
        for field in ("instruction", "answer"):
            for text in (r"First.\n\nNext.", r"First.\r\n\r\nNext."):
                with self.subTest(field=field, text=text), self.assertRaisesRegex(ValueError, "literal paragraph"):
                    validate_candidate_text({**candidate(), field: text})
        for text in ("First.\n\nNext.", "First.\r\n\r\nNext.",
                     r"\nabla f \neq \nu; \newcommand{\N}{\mathbb N}",
                     r"\begin{matrix}a\\n\\n\end{matrix}"):
            validate_candidate_text({**candidate(), "answer": text})

    def test_bad_paragraph_is_preserved_and_retried_before_review(self):
        class ParagraphBackend(FakeBackend):
            def complete(self, *args):
                value = super().complete(*args)
                if len(self.calls) == 1:
                    value["candidates"][0]["answer"] = r"First.\n\nNext."
                return value

        config = self.config(["reading"], two_sources=False)
        config.write_text(config.read_text().replace("concurrency = 1", "concurrency = 1\ncall_retries = 1\nretry_delay = 0"))
        plan, backend = Plan(config), ParagraphBackend()
        summary = self.execute(plan, backend)
        self.assertEqual(summary["exported"], 1)
        self.assertEqual(len(backend.calls), 3)
        self.assertIn("literal paragraph", backend.calls[1][0])
        step = plan.output / "jobs" / plan.jobs[0]["id"] / "steps/generate"
        original = json.loads((step / "attempt-001/response.json").read_text())
        self.assertEqual(original["candidates"][0]["answer"], r"First.\n\nNext.")
        self.assertEqual(json.loads((step / "checkpoint.json").read_text())["attempt"], "attempt-002")

    def test_historical_passed_paragraph_escapes_are_excluded_at_export(self):
        plan = Plan(self.config(["reading"], two_sources=False))
        self.execute(plan, FakeBackend())
        path = next(plan.output.glob("jobs/*/result.json"))
        value = json.loads(path.read_text())
        item = value["candidates"][0]
        item["construction"]["answer"] = r"First.\n\nNext."
        item["messages"][1]["content"] = item["construction"]["answer"]
        path.write_text(json.dumps(value))
        original = path.read_bytes()
        summary = export_run(plan.output)
        self.assertEqual(summary["exported"], 0)
        self.assertEqual(summary["review_statuses"], {"passed": 1})
        self.assertEqual(summary["candidate_export_statuses"], {"failed_program_checks": 1})
        derived = json.loads((plan.output / "candidates.jsonl").read_text())
        self.assertEqual(derived["program_checks"]["generated_text_controls"], "passed")
        self.assertEqual(derived["program_checks"]["generated_text_format"], "failed")
        self.assertEqual(path.read_bytes(), original)

    def test_exclusion_overrides_passed_review_without_rewriting_originals(self):
        plan = Plan(self.config(["reading"], two_sources=False))
        self.execute(plan, FakeBackend())
        path = next(plan.output.glob("jobs/*/result.json"))
        original = path.read_bytes()
        identifier = json.loads(original)["candidates"][0]["id"]
        first = exclude_candidate(plan.output, identifier, "A counterexample disproves permanence.", "Exact two-step recurrence.")
        second = exclude_candidate(plan.output, identifier, "A counterexample disproves permanence.", "Exact two-step recurrence.")
        self.assertEqual(first, second)
        for _ in range(2):
            summary = export_run(plan.output)
            self.assertEqual(summary["review_statuses"], {"passed": 1})
            self.assertEqual(summary["candidate_export_statuses"], {"excluded": 1})
            self.assertEqual((plan.output / "train.jsonl").read_text(), "")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(Plan(plan.path).fingerprint, plan.fingerprint)
        with self.assertRaisesRegex(ValueError, "exactly one existing"):
            exclude_candidate(plan.output, "missing#0", "Reason", "Evidence")
        with self.assertRaisesRegex(ValueError, "different content or reasons"):
            exclude_candidate(plan.output, identifier, "Another reason", "Evidence")
        value = json.loads(original)
        value["candidates"][0]["construction"]["answer"] = "Changed after exclusion"
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "Excluded candidate content changed"):
            export_run(plan.output)
        self.assertEqual((plan.output / "train.jsonl").read_text(), "")

    def test_exclusion_from_another_run_and_missing_candidates_fail_closed(self):
        plan = Plan(self.config(["reading"], two_sources=False))
        self.execute(plan, FakeBackend())
        path = next(plan.output.glob("jobs/*/result.json"))
        identifier = json.loads(path.read_text())["candidates"][0]["id"]
        exclude_candidate(plan.output, identifier, "Reason", "Evidence")
        exclusions = plan.output / "exclusions.json"
        value = json.loads(exclusions.read_text())
        value["run_fingerprint"] = "other-run"
        exclusions.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "different run"):
            export_run(plan.output)
        value["run_fingerprint"] = plan.fingerprint
        exclusions.write_text(json.dumps(value))
        path.unlink()
        with self.assertRaisesRegex(ValueError, "missing from this run"):
            export_run(plan.output)


class ExecutionStateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "run.json").write_text("{}")
        (self.root / "execution.json").write_text('{"status":"running"}')

    def test_legacy_dead_pid_is_observed_and_recovered_with_a_snapshot(self):
        lock = self.root / ".run.lock"
        lock.write_text("321456789\n")
        before = (self.root / "execution.json").read_bytes()
        with patch("oaimathdistill.generation.execution.os.kill", side_effect=ProcessLookupError):
            observed = run_status(self.root)
            self.assertEqual(observed["status"], "interrupted")
            self.assertEqual((self.root / "execution.json").read_bytes(), before)
            self.assertTrue(lock.exists())
            recovered = recover_stale_run(self.root)
        self.assertEqual(recovered["status"], "interrupted")
        self.assertFalse(recovered["needs_recovery"])
        self.assertFalse(lock.exists())
        snapshot = json.loads(next((self.root / "recovery").glob("state-*.json")).read_text())
        self.assertEqual(snapshot["original_lock_text"], "321456789\n")
        self.assertEqual(snapshot["original_execution"]["status"], "running")
        recover_stale_run(self.root)
        self.assertEqual(len(list((self.root / "recovery").glob("state-*.json"))), 1)

    def test_live_and_unknown_legacy_owners_are_never_removed(self):
        path = self.root / ".run.lock"
        for error in (None, PermissionError("cannot inspect")):
            path.write_text(str(os.getpid()))
            with patch("oaimathdistill.generation.execution.os.kill", side_effect=error):
                with self.assertRaisesRegex(ValueError, "active or unverified"):
                    recover_stale_run(self.root)
            self.assertTrue(path.exists())
        for value in ("not a pid", json.dumps({"pid": os.getpid(), "hostname": "different-host.invalid"})):
            path.write_text(value)
            with self.assertRaisesRegex(ValueError, "active or unverified"):
                recover_stale_run(self.root)
            self.assertEqual(path.read_text(), value)

    def test_active_guard_blocks_recovery_and_other_writers(self):
        with run_lock(self.root):
            self.assertEqual(run_status(self.root)["status"], "running")
            with self.assertRaisesRegex(ValueError, "locked"):
                recover_stale_run(self.root)
            with self.assertRaisesRegex(ValueError, "locked"):
                with run_lock(self.root):
                    self.fail("A second writer entered")
            self.assertTrue((self.root / ".run.lock").exists())
        self.assertFalse((self.root / ".run.lock").exists())

    def test_released_os_lock_does_not_confuse_reused_pid_with_active_writer(self):
        (self.root / ".run.guard").touch()
        (self.root / ".run.lock").write_text(json.dumps({"format_version": 1, "pid": os.getpid(),
                                                        "hostname": socket.gethostname()}))
        self.assertEqual(inspect_lock(self.root)["state"], "stale")
        self.assertEqual(recover_stale_run(self.root)["status"], "interrupted")

    def test_hard_process_exit_releases_guard_but_preserves_recoverable_metadata(self):
        script = ("import os, sys; from pathlib import Path; "
                  "from oaimathdistill.generation.execution import run_lock\n"
                  "with run_lock(Path(sys.argv[1])):\n    os._exit(0)\n")
        subprocess.run([sys.executable, "-B", "-c", script, str(self.root)], check=True,
                       cwd=Path(__file__).resolve().parents[1], timeout=10)
        self.assertEqual(inspect_lock(self.root)["state"], "stale")
        self.assertEqual(recover_stale_run(self.root)["status"], "interrupted")
        self.assertFalse((self.root / ".run.lock").exists())

    def test_missing_lock_does_not_leave_running_status_forever(self):
        self.assertEqual(run_status(self.root)["status"], "interrupted")
        recovered = recover_stale_run(self.root)
        self.assertEqual(recovered["recorded_execution"]["status"], "interrupted")
        self.assertTrue((self.root / "recovery").is_dir())
