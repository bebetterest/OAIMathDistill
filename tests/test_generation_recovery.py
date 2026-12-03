"""Regression coverage for captured JSON escapes and bounded call recovery."""

import json

from test_generation import Fixture, FakeBackend, candidate
from oaimathdistill.generation.artifacts import artifact_json
from oaimathdistill.generation.backends import TransientBackendError
from oaimathdistill.generation.core import RESULT_SCHEMA, file_hash, validate_result
from oaimathdistill.generation.runner import Plan


class RecoveryTests(Fixture):
    def plan(self, retries=2):
        config = self.config(['local_proof'], two_sources=False)
        config.write_text(config.read_text().replace('artifacts = "files"',
            f'artifacts = "compact"\ncall_retries = {retries}\nretry_delay = 0'))
        return Plan(config)

    def test_transient_failure_gets_new_attempt_seed_review_and_resumes(self):
        class Backend(FakeBackend):
            def complete(self, prompt, schema, folder, cwd):
                if folder.parent.name == 'generate' and folder.name == 'attempt-001':
                    self.calls.append((prompt, schema))
                    raise TransientBackendError('temporary fixture transport failure')
                return super().complete(prompt, schema, folder, cwd)
        plan, backend = self.plan(), Backend()
        before = file_hash(self.paper)
        summary = self.execute(plan, backend)
        self.assertEqual(summary['job_statuses'], {'completed': 1})
        self.assertEqual(summary['call_statuses'], {'failed': 1, 'completed': 2})
        attempts = sorted(plan.output.glob('jobs/*/steps/generate/attempt-*'))
        self.assertEqual(len(attempts), 2)
        requests = [artifact_json(p, 'request.json') for p in attempts]
        self.assertNotEqual(requests[0]['random_seed'], requests[1]['random_seed'])
        self.assertTrue(artifact_json(attempts[0], 'retry.json')['automatic_retry_scheduled'])
        self.assertNotIn('PREVIOUS ATTEMPT', requests[1]['prompt'])
        self.execute(plan, backend)
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(file_hash(self.paper), before)

    def test_bad_evidence_feedback_can_return_empty_and_skip_review(self):
        class Backend(FakeBackend):
            def complete(self, prompt, schema, folder, cwd):
                self.calls.append((prompt, schema))
                if folder.name == 'attempt-001':
                    return {'candidates': [candidate([{'path': 'unlisted.tex', 'start_line': 1, 'end_line': 2}])],
                            'empty_reason': None}
                return {'candidates': [], 'empty_reason': 'No suitable focal argument.'}
        plan, backend = self.plan(), Backend()
        summary = self.execute(plan, backend)
        self.assertEqual(summary['job_statuses'], {'empty': 1})
        self.assertEqual(len(backend.calls), 2)
        self.assertIn('outside the selected native files', backend.calls[1][0])
        self.assertIn('Do not fabricate citations', backend.calls[1][0])
        self.execute(plan, backend)
        self.assertEqual(len(backend.calls), 2)
        checkpoint = next(plan.output.glob('jobs/*/steps/generate/checkpoint.json'))
        saved = json.loads(checkpoint.read_text())
        saved['retry_feedback']['message'] = 'tampered feedback'
        checkpoint.write_text(json.dumps(saved))
        # Read the checkpoint through Context rather than the completed job cache.
        from oaimathdistill.generation.context import Context
        source = next(iter(plan.sources.values()))
        context = Context(source, backend, plan.generator, checkpoint.parent.parent.parent, plan.prompts, {'count': 1})
        # Use the original saved base prompt/params to isolate request identity validation.
        job = plan.jobs[0]
        context.params = job['params']
        prompt = context.generation_prompt('local_proof', source, job['params'])
        with self.assertRaisesRegex(ValueError, 'seed/request identity'):
            context.call('generate', prompt, RESULT_SCHEMA)

    def test_invalid_json_retries_but_unknown_backend_errors_do_not(self):
        class Backend(FakeBackend):
            def complete(self, prompt, schema, folder, cwd):
                if folder.parent.name == 'generate' and folder.name == 'attempt-001':
                    self.calls.append((prompt, schema))
                    raise json.JSONDecodeError('fixture invalid escape', 'bad', 0)
                return super().complete(prompt, schema, folder, cwd)
        plan, backend = self.plan(), Backend()
        self.assertEqual(self.execute(plan, backend)['exported'], 1)
        self.assertIn('output_parse', backend.calls[1][0])
        other = self.plan()
        other.output = self.root / 'runs/unknown'
        failed = FakeBackend(fail_stage='generate')
        self.assertEqual(self.execute(other, failed)['job_statuses'], {'failed': 1})
        self.assertEqual(len(failed.calls), 1)

    def test_exhaustion_keeps_all_attempts_and_manual_retry_still_required(self):
        class Backend(FakeBackend):
            def complete(self, prompt, schema, folder, cwd):
                self.calls.append((prompt, schema))
                raise TransientBackendError('fixture unavailable')
        plan, backend = self.plan(retries=1), Backend()
        summary = self.execute(plan, backend)
        self.assertEqual(summary['job_statuses'], {'failed': 1})
        self.assertEqual(summary['call_attempts'], 2)
        attempts = sorted(plan.output.glob('jobs/*/steps/generate/attempt-*'))
        self.assertFalse(artifact_json(attempts[-1], 'retry.json')['automatic_retry_scheduled'])
        self.execute(plan, backend)
        self.assertEqual(len(backend.calls), 2)
        self.execute(plan, backend, retry_failed=True)
        self.assertEqual(len(backend.calls), 4)

    def test_source_change_and_interrupt_never_retry(self):
        for interrupted in (False, True):
            class Backend(FakeBackend):
                def complete(inner, prompt, schema, folder, cwd):
                    inner.calls.append((prompt, schema))
                    if interrupted:
                        raise KeyboardInterrupt()
                    self.paper.write_text('Changed source.\n')
                    raise TransientBackendError('fixture connection reset')
            self.paper.write_bytes(b'Assume x > 0.\r\nThen x/x = 1.\r\n')
            plan, backend = self.plan(), Backend()
            plan.output = self.root / ('runs/interrupt' if interrupted else 'runs/changed')
            if interrupted:
                with self.assertRaises(KeyboardInterrupt):
                    self.execute(plan, backend)
            else:
                with self.assertRaisesRegex(ValueError, 'Source changed'):
                    self.execute(plan, backend)
            self.assertEqual(len(backend.calls), 1)

    def test_rejected_review_is_final_and_not_retried(self):
        plan, backend = self.plan(), FakeBackend(review='rejected')
        summary = self.execute(plan, backend)
        self.assertEqual(summary['review_statuses'], {'rejected': 1})
        self.assertEqual(len(backend.calls), 2)
        self.assertEqual(summary['exported'], 0)

    def test_review_output_retry_reuses_generation_and_has_its_own_checkpoint(self):
        class Backend(FakeBackend):
            def complete(self, prompt, schema, folder, cwd):
                if folder.parent.name == 'review_0' and folder.name == 'attempt-001':
                    self.calls.append((prompt, schema))
                    return {'status': 'passed', 'reasons': [], 'evidence_scope': ''}
                return super().complete(prompt, schema, folder, cwd)
        plan, backend = self.plan(), Backend()
        summary = self.execute(plan, backend)
        self.assertEqual(summary['exported'], 1)
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(len(list(plan.output.glob('jobs/*/steps/generate/attempt-*'))), 1)
        self.assertEqual(len(list(plan.output.glob('jobs/*/steps/review_0/attempt-*'))), 2)
        feedback = backend.calls[-1][0].split('PREVIOUS ATTEMPT FAILED PROGRAM CHECKS:', 1)[1]
        self.assertNotIn('Return no candidate', feedback)
        self.assertIn('review assessment', feedback)
        self.execute(plan, backend)
        self.assertEqual(len(backend.calls), 3)

    def test_invalid_retry_configuration_fails_without_backend_calls(self):
        for key, value in (('call_retries', '-1'), ('call_retries', 'true'), ('call_retries', '1.5'),
                           ('retry_delay', '-1'), ('retry_delay', 'true'), ('retry_delay', 'inf')):
            config = self.config(['reading'], two_sources=False)
            config.write_text(config.read_text().replace('artifacts = "files"',
                                                       f'artifacts = "files"\n{key} = {value}'))
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                Plan(config)

    def test_focal_failure_is_retained_and_replacement_must_actually_overlap(self):
        from oaimathdistill.generation.context import Context
        from oaimathdistill.generation.methods.common import single
        plan = self.plan()
        source = next(iter(plan.sources.values()))
        source.provenance['selection'] = {'focal_blocks': [
            {'path': 'math/preprints/selected/main.tex', 'start_line': 1, 'end_line': 1}]}
        class Backend(FakeBackend):
            def complete(self, prompt, schema, folder, cwd):
                self.calls.append((prompt, schema))
                line = 2 if folder.name == 'attempt-001' else 1
                item = candidate([{'path': 'math/preprints/selected/main.tex', 'start_line': line, 'end_line': line}])
                return {'candidates': [item], 'empty_reason': None}
        backend = Backend()
        context = Context(source, backend, 'fixture', self.root / 'focused', {}, {'count': 1},
                          call_retries=1, retry_delay=0)
        result = single(source, context, {'count': 1}, 'local_proof')
        self.assertEqual(result['candidates'][0]['evidence'][0]['start_line'], 1)
        first = self.root / 'focused/steps/generate/attempt-001'
        self.assertEqual(artifact_json(first, 'response.json')['candidates'][0]['evidence'][0]['start_line'], 2)
        self.assertIn('main.tex:1-1', backend.calls[1][0])
        self.assertIn('do not add an unrelated citation', backend.calls[1][0])
