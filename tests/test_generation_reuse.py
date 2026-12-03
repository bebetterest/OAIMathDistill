"""Completed generation reuse keeps original provenance and fresh review calls."""

import json
from pathlib import Path

from test_generation import Fixture, FakeBackend
from oaimathdistill.generation.core import file_hash
from oaimathdistill.generation.runner import Plan


class GenerationReuseTests(Fixture):
    def test_chat_stream_transport_change_reuses_completed_generation(self):
        config = self.api_config('https://models.example.invalid/v1', literal=False)
        original = Plan(config)
        self.execute(original, FakeBackend(fail_stage='review_0'))
        next_config = self.root / 'stream.toml'
        text = config.read_text().replace('output = "runs/test"',
            'output = "runs/stream"\nreuse_generation_from = "runs/test"')
        text = text.replace('model = "generation-fixture"', 'model = "generation-fixture"\nstream = true')
        next_config.write_text(text)
        backend = FakeBackend()
        plan = Plan(next_config)
        self.assertEqual(self.execute(plan, backend)['exported'], 1)
        self.assertEqual(len(backend.calls), 1)
        self.assertIn('TASK: REVIEW', backend.calls[0][0])

    def test_chat_proxy_route_change_reuses_completed_generation(self):
        config = self.api_config('https://models.example.invalid/v1', literal=False)
        original = Plan(config)
        self.execute(original, FakeBackend(fail_stage='review_0'))
        next_config = self.root / 'direct.toml'
        text = config.read_text().replace('output = "runs/test"',
            'output = "runs/direct"\nreuse_generation_from = "runs/test"')
        text = text.replace('model = "generation-fixture"', 'model = "generation-fixture"\nproxy_mode = "direct"')
        next_config.write_text(text)
        backend = FakeBackend()
        plan = Plan(next_config)
        self.assertEqual(self.execute(plan, backend)['exported'], 1)
        self.assertEqual(len(backend.calls), 1)
        self.assertIn('TASK: REVIEW', backend.calls[0][0])
        self.assertEqual(plan.preview(include_prompts=False)['overview']['backends']['fixture']['proxy_mode'], 'direct')

    def prepare_reuse(self, *, empty=False, compact=False):
        config = self.config(['reading'], two_sources=False)
        if compact:
            config.write_text(config.read_text().replace('artifacts = "files"', 'artifacts = "compact"'))
        original = Plan(config)
        self.execute(original, FakeBackend(empty=empty, fail_stage=None if empty else 'review_0'))
        before = {str(p): file_hash(p) for p in original.output.rglob('*') if p.is_file()}
        next_config = self.root / 'next.toml'
        next_config.write_text(config.read_text().replace('output = "runs/test"',
            'output = "runs/next"\nreuse_generation_from = "runs/test"'))
        return original, next_config, before

    def test_completed_generation_is_reused_without_copying_calls_or_repeating_model_work(self):
        original, config, before = self.prepare_reuse()
        next_plan = Plan(config)
        backend = FakeBackend()
        summary = self.execute(next_plan, backend)
        self.assertEqual(len(backend.calls), 1)
        self.assertIn('TASK: REVIEW', backend.calls[0][0])
        self.assertEqual(summary['exported'], 1)
        self.assertEqual(summary['call_attempts'], 1)
        job_id = next_plan.jobs[0]['id']
        record = json.loads((next_plan.output / 'jobs' / job_id / 'result.json').read_text())
        origin = record['candidates'][0]['meta']['generation_call_origins']['generate']
        self.assertEqual(origin['run_fingerprint'], original.fingerprint)
        self.assertEqual(record['candidates'][0]['meta']['run_fingerprint'], next_plan.fingerprint)
        old_cp = json.loads((original.output / 'jobs' / job_id / 'steps/generate/checkpoint.json').read_text())
        self.assertEqual(record['generation_seeds']['generate'], old_cp['random_seed'])
        self.assertEqual([p.name for p in (next_plan.output / 'jobs' / job_id / 'steps/generate').iterdir()], ['checkpoint.json'])
        self.assertTrue(all(file_hash(Path(p)) == sha for p, sha in before.items()))
        self.execute(next_plan, backend)
        self.assertEqual(len(backend.calls), 1)

    def test_compact_empty_generation_reuse_skips_generation_and_review(self):
        original, config, _ = self.prepare_reuse(empty=True, compact=True)
        backend = FakeBackend()
        summary = self.execute(Plan(config), backend)
        self.assertEqual(summary['job_statuses'], {'empty': 1})
        self.assertEqual(backend.calls, [])
        self.assertEqual(summary['call_attempts'], 0)
        self.assertEqual(len(list(original.output.rglob('artifacts.zip'))), 1)

    def test_model_or_source_change_rejects_reuse_before_calls(self):
        _, config, _ = self.prepare_reuse()
        config.write_text(config.read_text().replace('model = "fixture"', 'model = "different-model"'))
        with self.assertRaisesRegex(ValueError, 'backend/model'):
            Plan(config)
        config.write_text(config.read_text().replace('model = "different-model"', 'model = "fixture"'))
        self.paper.write_text('Different material.\nStill two lines.\n')
        with self.assertRaisesRegex(ValueError, 'source identity'):
            Plan(config)

    def test_prompt_change_does_not_regenerate_or_consume_reused_call(self):
        _, config, _ = self.prepare_reuse()
        prompt = self.root / 'reading.md'
        prompt.write_text('A different generation request.')
        config.write_text(config.read_text() + '\n[prompts]\nreading = "reading.md"\n')
        backend = FakeBackend()
        summary = self.execute(Plan(config), backend)
        self.assertEqual(summary['job_statuses'], {'failed': 1})
        self.assertEqual(backend.calls, [])

    def test_modified_original_response_fails_closed(self):
        original, config, _ = self.prepare_reuse(compact=True)
        plan = Plan(config)
        archive = next(original.output.glob('jobs/*/steps/generate/attempt-*/artifacts.zip'))
        archive.write_bytes(archive.read_bytes() + b'tampered')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.execute(plan, FakeBackend())

    def test_seed_tampering_is_detected_without_a_generation_or_review_call(self):
        original, config, _ = self.prepare_reuse()
        checkpoint = next(original.output.glob('jobs/*/steps/generate/checkpoint.json'))
        stored = json.loads(checkpoint.read_text())
        stored['random_seed'] = 'incorrect'
        checkpoint.write_text(json.dumps(stored))
        backend = FakeBackend()
        summary = self.execute(Plan(config), backend)
        self.assertEqual(summary['job_statuses'], {'failed': 1})
        self.assertEqual(backend.calls, [])
