"""Failure guards drain dispatched jobs; explicit interruption still cancels."""

import json
import threading
import time

from test_generation import Fixture, FakeBackend
from oaimathdistill.generation.backends import BackendError
from oaimathdistill.generation.runner import Plan


class DrainingTests(Fixture):
    def plan(self):
        config = self.config(['reading', 'proof_repair', 'local_proof'], two_sources=False)
        config.write_text(config.read_text().replace('concurrency = 1', 'concurrency = 2\nstop_after_failures = 1'))
        return Plan(config)

    def test_failure_guard_preserves_dispatched_generation_and_its_review(self):
        plan = self.plan()
        started = threading.Event()

        class Backend(FakeBackend):
            closed = False

            def close(self):
                self.closed = True

            def complete(self, prompt, schema, folder, cwd):
                job, stage = folder.parents[2].name, folder.parent.name
                if job.startswith('proof_repair-'):
                    if not started.wait(5):
                        raise AssertionError('The other job never started')
                    self.calls.append((prompt, schema))
                    raise BackendError('Fixture transport failure')
                if stage == 'generate':
                    started.set()
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if self.closed:
                            raise AssertionError('Automatic guard cancelled a dispatched job')
                        state = json.loads((plan.output / 'execution.json').read_text())
                        if state['status'] == 'draining':
                            break
                        time.sleep(0.01)
                    else:
                        raise AssertionError('Failure guard did not enter draining state')
                if self.closed:
                    raise AssertionError('Review backend was closed before dispatch completed')
                return super().complete(prompt, schema, folder, cwd)

        backend = Backend()
        result = self.execute(plan, backend)
        self.assertEqual(result['job_statuses'], {'completed': 1, 'failed': 1, 'pending': 1})
        self.assertEqual(result['exported'], 1)
        self.assertEqual(len(backend.calls), 3)
        self.assertTrue(backend.closed)
        self.assertEqual(json.loads((plan.output / 'execution.json').read_text())['status'], 'stopped')
        self.assertFalse((plan.output / '.run.lock').exists())

    def test_explicit_interruption_closes_active_calls(self):
        plan = self.plan()
        started, closed = threading.Event(), threading.Event()

        class Backend(FakeBackend):
            def close(self):
                closed.set()

            def complete(self, prompt, schema, folder, cwd):
                if folder.parents[2].name.startswith('proof_repair-'):
                    if not started.wait(5):
                        raise AssertionError('The other job never started')
                    raise KeyboardInterrupt()
                started.set()
                if not closed.wait(5):
                    raise AssertionError('Explicit interruption did not cancel the active backend')
                raise BackendError('Fixture call cancelled')

        with self.assertRaises(KeyboardInterrupt):
            self.execute(plan, Backend())
        self.assertTrue(closed.is_set())
        self.assertFalse((plan.output / '.run.lock').exists())
        self.assertEqual(json.loads((plan.output / 'execution.json').read_text())['status'], 'interrupted')
