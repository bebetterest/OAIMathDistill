"""Lossless compaction, recovery, legacy reads, and backend trajectory contracts."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from test_generation import Fixture, FakeBackend, candidate, http_fixture
from oaimathdistill.generation.artifacts import (
    ARCHIVE, artifact_json, artifact_names, compact_attempt, read_artifact, read_reference,
)
from oaimathdistill.generation.context import Context
from oaimathdistill.generation.core import RESULT_SCHEMA
from oaimathdistill.generation.runner import Plan, compact_run, export_run, run, run_lock


class ArchiveTests(unittest.TestCase):
    def test_round_trip_deduplicates_identical_bytes_and_preserves_invalid_raw_output(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            files = {'answer.json': b'{"value":1}\n', 'response.json': b'{"value":1}\n',
                     'events.jsonl': b'{"tool":"read"}\ninvalid final bytes\xff\n',
                     'nested/stderr.txt': b'failure\r\n', 'empty.txt': b''}
            for name, data in files.items():
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(data)
            stats = compact_attempt(folder)
            self.assertEqual(stats['files'], 5)
            self.assertEqual(stats['stored_payloads'], 4)
            self.assertEqual({p.name for p in folder.iterdir()}, {ARCHIVE})
            self.assertEqual(artifact_names(folder), sorted(files))
            for name, data in files.items():
                self.assertEqual(read_artifact(folder, name), data)
            archive = (folder / ARCHIVE).read_bytes()
            compact_attempt(folder)
            self.assertEqual((folder / ARCHIVE).read_bytes(), archive)

    def test_failed_archive_publication_keeps_all_originals(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'events.jsonl').write_bytes(b'original raw data\n')
            with patch.object(Path, 'replace', side_effect=OSError('fixture disk failure')):
                with self.assertRaisesRegex(OSError, 'disk failure'):
                    compact_attempt(folder)
            self.assertEqual((folder / 'events.jsonl').read_bytes(), b'original raw data\n')
            self.assertFalse((folder / ARCHIVE).exists())
            self.assertFalse((folder / (ARCHIVE + '.tmp')).exists())

    def test_interrupted_unlink_recovers_from_published_archive_without_rewriting_it(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'request.json').write_bytes(b'{}')
            (folder / 'response.json').write_bytes(b'{"ok":true}')
            original = Path.unlink
            def fail_response(path, *args, **kwargs):
                if path.name == 'response.json':
                    raise OSError('fixture interrupted cleanup')
                return original(path, *args, **kwargs)
            with patch.object(Path, 'unlink', fail_response):
                with self.assertRaisesRegex(OSError, 'interrupted cleanup'):
                    compact_attempt(folder)
            saved = (folder / ARCHIVE).read_bytes()
            compact_attempt(folder)
            self.assertEqual((folder / ARCHIVE).read_bytes(), saved)
            self.assertEqual(read_artifact(folder, 'request.json'), b'{}')
            self.assertEqual(read_artifact(folder, 'response.json'), b'{"ok":true}')
            self.assertEqual({p.name for p in folder.iterdir()}, {ARCHIVE})

    def test_changed_payload_is_rejected_even_with_a_valid_zip_crc(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'response.json').write_bytes(b'{"ok":true}')
            compact_attempt(folder)
            with zipfile.ZipFile(folder / ARCHIVE) as bundle:
                contents = {name: bundle.read(name) for name in bundle.namelist()}
            contents['files/response.json'] = b'{"ok":false}'
            with zipfile.ZipFile(folder / ARCHIVE, 'w') as bundle:
                for name, data in contents.items():
                    bundle.writestr(name, data)
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                read_artifact(folder, 'response.json')

    def test_changed_loose_copy_and_unsafe_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'response.json').write_bytes(b'original')
            compact_attempt(folder)
            (folder / 'response.json').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'differs'):
                compact_attempt(folder)
            self.assertEqual((folder / 'response.json').read_bytes(), b'changed')
            for name in ('../secret', '/secret', 'nested/../secret', 'a#b'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    read_artifact(folder, name)
            with self.assertRaises(ValueError):
                read_reference(folder, '../secret')

    def test_artifact_cli_prints_exact_bytes_and_lists_logical_names(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            data = b'raw events\r\nwith exact line breaks\n'
            (folder / 'events.jsonl').write_bytes(data)
            compact_attempt(folder)
            command = [sys.executable, '-B', '-m', 'oaimathdistill.generation', 'artifact', str(folder)]
            self.assertEqual(subprocess.check_output(command + ['events.jsonl']), data)
            self.assertEqual(subprocess.check_output(command).decode().strip(), 'events.jsonl')


class CompactPipelineTests(Fixture):
    def compact_config(self, methods=None, **kwargs):
        config = self.config(methods, **kwargs)
        config.write_text(config.read_text().replace('artifacts = "files"\n', ''))
        return config

    def test_default_compact_mode_all_methods_both_inputs_and_lightweight_resume(self):
        from oaimathdistill.generation.methods import load_methods
        plan = Plan(self.compact_config([*load_methods(), 'reading']))
        self.assertEqual(plan.artifacts, 'compact')
        backend = FakeBackend()
        summary = self.execute(plan, backend)
        self.assertEqual(summary['jobs'], 14)
        self.assertEqual(summary['call_attempts'], 28)
        self.assertFalse(list(plan.output.rglob('generated.json')))
        attempts = list(plan.output.glob('jobs/*/steps/*/attempt-*'))
        self.assertEqual(len(attempts), 28)
        for folder in attempts:
            self.assertEqual({p.name for p in folder.iterdir()}, {ARCHIVE})
            request = artifact_json(folder, 'request.json')
            self.assertTrue(request['prompt'].endswith('Random seed: ' + request['random_seed']))
            checkpoint = json.loads((folder.parent / 'checkpoint.json').read_text())
            self.assertEqual(checkpoint['format_version'], 2)
            self.assertNotIn('result', checkpoint)
        traces = [json.loads(line) for line in (plan.output / 'traces.jsonl').read_text().splitlines()]
        for trace in traces:
            for reference in trace['files'].values():
                read_reference(plan.output, reference)
        before = (plan.output / 'train.jsonl').read_bytes()
        self.assertEqual(self.execute(plan, backend), summary)
        self.assertEqual(len(backend.calls), 28)
        self.assertEqual((plan.output / 'train.jsonl').read_bytes(), before)

    def test_failed_review_retry_reuses_compact_generation_and_retains_failed_attempt(self):
        plan = Plan(self.compact_config(['proof_repair'], two_sources=False))
        backend = FakeBackend(fail_stage='review_0')
        self.assertEqual(self.execute(plan, backend)['job_statuses'], {'failed': 1})
        steps = plan.output / 'jobs' / plan.jobs[0]['id'] / 'steps'
        first = steps / 'review_0/attempt-001'
        saved = (first / ARCHIVE).read_bytes()
        seed = artifact_json(first, 'request.json')['random_seed']
        self.assertEqual(artifact_json(first, 'trace.json')['status'], 'failed')
        backend.fail_stage = None
        self.assertEqual(self.execute(plan, backend, retry_failed=True)['exported'], 1)
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual((first / ARCHIVE).read_bytes(), saved)
        self.assertNotEqual(artifact_json(steps / 'review_0/attempt-002', 'request.json')['random_seed'], seed)

    def test_empty_and_interrupted_calls_keep_complete_compact_records(self):
        plan = Plan(self.compact_config(['proof_repair'], two_sources=False))
        self.assertEqual(self.execute(plan, FakeBackend(empty=True))['call_attempts'], 1)
        self.assertFalse(list(plan.output.glob('jobs/*/steps/review_*')))
        folder = self.root / 'interrupted'
        backend = FakeBackend()
        backend.complete = lambda *args: (_ for _ in ()).throw(KeyboardInterrupt())
        context = Context(plan.sources['fragment'], backend, 'fixture', folder, {}, {})
        with self.assertRaises(KeyboardInterrupt):
            context.call('generate', 'Interrupted compact request.', RESULT_SCHEMA)
        attempt = folder / 'steps/generate/attempt-001'
        self.assertEqual(artifact_json(attempt, 'trace.json')['status'], 'interrupted')
        self.assertIn('request.json', artifact_names(attempt))
        self.assertIn('error.json', artifact_names(attempt))

    def test_compact_api_retains_returned_thinking_and_http_payloads(self):
        def reply(payload):
            result = ({'status': 'passed', 'reasons': ['Fixture only.'], 'evidence_scope': 'Transport only.'}
                      if payload['model'] == 'review-fixture' else {'candidates': [candidate()], 'empty_reason': None})
            return {'choices': [{'finish_reason': 'stop', 'message': {
                'content': json.dumps(result), 'reasoning_content': 'Exact returned fixture reasoning.'}}]}
        with http_fixture(reply) as (url, requests):
            config = self.api_config(url, literal=True)
            config.write_text(config.read_text().replace('artifacts = "files"\n', ''))
            plan = Plan(config)
            self.assertEqual(run(plan)['exported'], 1)
            self.assertEqual(len(requests), 2)
            for folder in plan.output.glob('jobs/*/steps/*/attempt-*'):
                raw = artifact_json(folder, 'http_response.json')
                self.assertEqual(raw['choices'][0]['message']['reasoning_content'], 'Exact returned fixture reasoning.')
                self.assertIn('messages', artifact_json(folder, 'http_request.json')['body'])

    def test_legacy_compaction_preserves_bytes_exports_and_is_idempotent(self):
        plan, backend = Plan(self.config(['reading'], two_sources=False)), FakeBackend()
        self.execute(plan, backend)
        before = {p: {name: read_artifact(p, name) for name in artifact_names(p)}
                  for p in plan.output.glob('jobs/*/steps/*/attempt-*')}
        training = (plan.output / 'train.jsonl').read_bytes()
        self.assertEqual(compact_run(plan.output)['attempts'], 2)
        for folder, files in before.items():
            for name, data in files.items():
                self.assertEqual(read_artifact(folder, name), data)
        self.assertEqual(compact_run(plan.output)['attempts'], 2)
        self.assertEqual(export_run(plan.output)['exported'], 1)
        self.assertEqual((plan.output / 'train.jsonl').read_bytes(), training)
        self.assertEqual(self.execute(plan, backend)['call_attempts'], 2)
        self.assertEqual(len(backend.calls), 2)

    def test_compaction_respects_active_lock_and_skips_unfinished_attempts(self):
        plan = Plan(self.config(['reading'], two_sources=False))
        self.execute(plan, FakeBackend())
        with run_lock(plan.output), self.assertRaisesRegex(ValueError, 'locked'):
            compact_run(plan.output)
        folder = next(plan.output.glob('jobs/*/steps/generate/attempt-001'))
        trace = json.loads((folder / 'trace.json').read_text())
        trace['status'] = 'started'
        (folder / 'trace.json').write_text(json.dumps(trace))
        result = compact_run(plan.output)
        self.assertEqual(len(result['skipped_unfinished']), 1)
        self.assertTrue((folder / 'request.json').is_file())

    def test_invalid_checkpoint_response_hash_fails_before_new_calls(self):
        plan, backend = Plan(self.compact_config(['reading'], two_sources=False)), FakeBackend()
        context = Context(plan.sources['fragment'], backend, 'fixture', self.root / 'calls', {}, {})
        context.call('generate', 'Fixed request.', RESULT_SCHEMA)
        checkpoint = self.root / 'calls/steps/generate/checkpoint.json'
        stored = json.loads(checkpoint.read_text())
        stored['response_sha256'] = '0' * 64
        checkpoint.write_text(json.dumps(stored))
        with self.assertRaisesRegex(ValueError, 'response hash mismatch'):
            Context(plan.sources['fragment'], backend, 'fixture', self.root / 'calls', {}, {}).call(
                'generate', 'Fixed request.', RESULT_SCHEMA)
        self.assertEqual(len(backend.calls), 1)

    def test_failure_limit_stops_new_jobs_and_keeps_pending_work_resumable(self):
        config = self.compact_config(['reading', 'proof_repair', 'local_proof'], two_sources=False)
        config.write_text(config.read_text().replace('concurrency = 1', 'concurrency = 1\nstop_after_failures = 2'))
        plan, backend = Plan(config), FakeBackend(fail_stage='generate')
        summary = self.execute(plan, backend)
        self.assertEqual(summary['job_statuses'], {'failed': 2, 'pending': 1})
        self.assertEqual(len(backend.calls), 2)
        self.assertEqual(json.loads((plan.output / 'execution.json').read_text())['status'], 'stopped')
        self.assertFalse((plan.output / '.run.lock').exists())
        backend.fail_stage = None
        self.assertEqual(self.execute(plan, backend, retry_failed=True)['job_statuses'], {'completed': 3})
        self.assertEqual(len(backend.calls), 8)
        self.assertEqual(json.loads((plan.output / 'execution.json').read_text())['status'], 'finished')

    def test_rejections_and_empty_results_do_not_trigger_execution_failure_limit(self):
        for label, backend in (('rejected', FakeBackend(review='rejected')), ('empty', FakeBackend(empty=True))):
            config = self.compact_config(['reading', 'proof_repair'], two_sources=False)
            config.write_text(config.read_text().replace('concurrency = 1', 'concurrency = 1\nstop_after_failures = 1'))
            plan = Plan(config, Path('runs/' + label))
            summary = self.execute(plan, backend)
            self.assertNotIn('pending', summary['job_statuses'])
            self.assertNotIn('failed', summary['job_statuses'])
            self.assertEqual(json.loads((plan.output / 'execution.json').read_text())['status'], 'finished')
