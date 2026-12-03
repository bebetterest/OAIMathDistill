"""Student input contains actual mathematical material, not provenance lookups."""

import json

from test_generation import Fixture, candidate
from oaimathdistill.generation.core import REVIEW_SCHEMA, text_hash
from oaimathdistill.generation.context import Context
from oaimathdistill.generation.runner import Plan, student_messages, student_payload
from oaimathdistill.generation.sources import SourceLoader


TEXT = r'''\begin{document}
\section{A local quotient}
Allowed lemma: if $a>0$ and $b>0$, then $a/b>0$.
The background reference is \cite{External}.
\bibliography{refs}
\end{document}
'''


class StudentContextTests(Fixture):
    def focused_source(self):
        self.paper.write_text(r'''\begin{document}
\section{Definitions}
Let $r,s\ge2$ and let $h_C$ denote the support function.
Write $|C|$ for the volume in the ambient dimension.
\section{Product argument}
Assume $A$ and $B$ are full-dimensional polytopes.
\begin{proof}
\[
h_{\Pi(A\times B)}(u,v)
= |B|h_{\Pi A}(u)+|A|h_{\Pi B}(v).
\]
\end{proof}
\section{Unrelated result}
This material is outside the selected unit.
\end{document}
''')
        return SourceLoader(self.root, self.root/'math').load_many(
            {'id': 'p', 'path': str(self.paper), 'units': [2]})[0]

    def test_numbered_teacher_material_preserves_original_addresses_and_raw_student_text(self):
        source = self.focused_source()
        before, snapshot = self.paper.read_bytes(), source.snapshot()
        teacher = source.context_text()
        self.assertIn('5: \\section{Product argument}', teacher)
        self.assertIn('10: = |B|h_{\\Pi A}(u)+|A|h_{\\Pi B}(v).', teacher)
        self.assertIn('not part of the TeX', teacher)
        evidence = [{'path': 'math/preprints/selected/main.tex', 'start_line': 9, 'end_line': 9}]
        student = source.student_context(evidence)
        self.assertIn('= |B|h_{\\Pi A}(u)+|A|h_{\\Pi B}(v).', student)
        self.assertNotIn('10: =', student)
        self.assertEqual(self.paper.read_bytes(), before)
        self.assertEqual(source.snapshot(), snapshot)

    def test_whole_unit_repairs_narrow_citation_context_for_all_context_methods(self):
        source = self.focused_source()
        evidence = [{'path': 'math/preprints/selected/main.tex', 'start_line': 9, 'end_line': 9}]
        item = candidate(evidence)
        for method in ('reading', 'reflection', 'exploration'):
            with self.subTest(method=method):
                messages, meta = student_payload(source, method, item)
                self.assertIn(source.text, messages[0]['content'])
                self.assertIn('= |B|h_{\\Pi A}(u)+|A|h_{\\Pi B}(v).\n\\]', messages[0]['content'])
                self.assertEqual(meta['policy'], 'supplied_fragment')
                self.assertEqual(meta['text_sha256'], text_hash(source.text))
                self.assertEqual(meta['blocks'], source.blocks)
                self.assertNotIn('outside the selected unit', messages[0]['content'])

    def test_fragment_contract_and_proof_tasks_do_not_attach_source_proof(self):
        source = self.focused_source()
        item = candidate([{'path': 'math/preprints/selected/main.tex', 'start_line': 9, 'end_line': 9}])
        messages, meta = student_payload(source, 'reading', item, {'student_context': 'evidence'})
        self.assertEqual(meta['policy'], 'supplied_fragment')
        self.assertIn('= |B|h_', messages[0]['content'])
        for method in ('local_proof', 'proof_completion', 'proof_repair'):
            messages, meta = student_payload(source, method, item)
            self.assertEqual(messages[0]['content'], item['instruction'])
            self.assertEqual(meta, {'policy': 'instruction_only', 'blocks': []})

    def test_generation_contract_matches_actual_context_policy(self):
        source = self.focused_source()
        context = Context(source, None, 'fixture', None, {}, {})
        for policy in ('unit', 'evidence'):
            prompt = context.generation_prompt('reading', source, {'count': 1, 'student_context': policy})
            self.assertIn('complete supplied fragment', prompt)
            self.assertIn('TASK: GENERATION', prompt)
            self.assertIn('9: h_{\\Pi(A\\times B)}(u,v)', prompt)
        proof = context.generation_prompt('local_proof', source, {'count': 1})
        self.assertIn('no automatic source excerpt', proof)

    def test_context_policy_validation_is_offline_and_enters_job_identity(self):
        config = self.config(['reading'], two_sources=False)
        unit = Plan(config)
        self.assertEqual(unit.jobs[0]['params']['student_context'], 'unit')
        text = config.read_text().replace('form = "qa"', 'form = "qa", student_context = "evidence"')
        config.write_text(text)
        evidence = Plan(config)
        self.assertNotEqual(unit.jobs[0]['id'], evidence.jobs[0]['id'])
        self.assertNotEqual(unit.fingerprint, evidence.fingerprint)
        config.write_text(text.replace('student_context = "evidence"', 'student_context = "guess"'))
        with self.assertRaisesRegex(ValueError, 'student_context'):
            Plan(config)

    def prepare(self):
        self.paper.write_text(TEXT)
        (self.paper.parent/'refs.bib').write_text(
            '@article{External, title={Unseen external research}, year={2020}, '
            'url={https://example.org/external-result}}\n')
        self.tracked.append('preprints/selected/refs.bib')
        return SourceLoader(self.root, self.root/'math')

    def test_student_content_keeps_native_text_and_full_metadata_without_appended_links(self):
        source = self.prepare().load_many({'id': 'p', 'path': str(self.paper),
                    'repository_url': 'https://github.com/openai/math'})[0]
        before = source.snapshot()
        for method in ('reading', 'reflection', 'exploration'):
            messages = student_messages(source, method, candidate())
            user = messages[0]['content']
            self.assertIn('if $a>0$ and $b>0$, then $a/b>0$', user)
            self.assertIn(r'\cite{External}', user)  # Preserve original native text.
            self.assertNotIn('Reference links', user)
            self.assertNotIn('Unseen external research', user)
            self.assertNotIn('https://example.org/external-result', user)
        self.assertIn('Unseen external research', source.context_text())
        self.assertIn('https://example.org/external-result', source.context_text())
        self.assertEqual(source.snapshot(), before)
        self.assertEqual(before['references'][0]['targets'][0]['title'], 'Unseen external research')

    def test_proof_methods_keep_concrete_premises_in_the_instruction(self):
        source = self.prepare().load_many({'id': 'p', 'path': str(self.paper)})[0]
        item = candidate()
        item['instruction'] = 'Assume a>0 and b>0. You may use: positive divided by positive is positive. Show a/b>0.'
        for method in ('local_proof', 'proof_completion', 'proof_repair'):
            self.assertEqual(student_messages(source, method, item)[0]['content'], item['instruction'])

    def test_reviewed_export_uses_student_text_and_retains_reference_provenance(self):
        self.prepare()
        config = self.config(['reading'], two_sources=False)
        config.write_text(config.read_text().replace('ranges = [[1, 2]]',
            'repository_url = "https://github.com/openai/math"').replace('count = 1', 'count = 2'))
        plan = Plan(config)
        test = self

        class Backend:
            def __init__(self):
                self.calls = []

            def close(self):
                pass

            def complete(self, prompt, schema, folder, cwd):
                self.calls.append(prompt)
                if schema == REVIEW_SCHEMA:
                    test.assertIn('actual user\nmessages are the complete student input', prompt)
                    value = json.loads(prompt.split('\n\nCANDIDATE:\n', 1)[1].split(
                        '\n\nPRIVATE CONSTRUCTION STEPS:\n', 1)[0])
                    test.assertIn('TASK: REVIEW', prompt)
                    test.assertNotIn('answer', value['construction'])
                    test.assertNotIn('program_checks', value)
                    index = json.loads(prompt.split('\n\nPRIVATE CONSTRUCTION STEPS:\n', 1)[1].split('\n\nRandom seed:', 1)[0])
                    test.assertEqual(index['completed_stages'], ['generate'])
                    test.assertNotIn('candidates', index)
                    user = value['messages'][0]['content']
                    test.assertNotIn('Reference links', user)
                    test.assertNotIn('https://example.org/external-result', user)
                    test.assertIn('https://example.org/external-result', json.dumps(value['meta']['source']))
                    # A fixture decision checks status propagation, not model judgment.
                    missing = 'unavailable Theorem 9' in value['construction']['instruction']
                    return {'status': 'rejected' if missing else 'passed',
                        'reasons': ['The required external statement is absent from the student input.' if missing
                                    else 'The supplied lemma and its conditions appear in the actual student input.'],
                        'evidence_scope': 'Offline fixture decision, not a live model sufficiency assessment.'}
                test.assertIn('The student cannot search', prompt)
                evidence = [{'path': 'math/preprints/selected/main.tex', 'start_line': 3, 'end_line': 4}]
                supported, missing = candidate(evidence), candidate(evidence)
                supported.update(instruction='Using the allowed local lemma, explain why a/b is positive.',
                                 answer='The supplied lemma applies because a>0 and b>0.')
                missing.update(instruction='Apply unavailable Theorem 9 of External to evaluate its determinant.',
                               answer='The determinant is one by that theorem.')
                return {'candidates': [supported, missing], 'empty_reason': None}

        backend = Backend()
        summary = self.execute(plan, backend)
        self.assertEqual(summary['review_statuses'], {'passed': 1, 'rejected': 1})
        self.assertEqual(summary['exported'], 1)
        row = json.loads((plan.output/'train.jsonl').read_text())
        self.assertNotIn('Reference links', row['messages'][0]['content'])
        self.assertIn('Allowed lemma:', row['messages'][0]['content'])
        self.assertEqual(row['meta']['program_checks']['student_context_sufficiency'], 'not_programmatically_verified')
        self.assertTrue(row['meta']['source']['references'])
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(self.execute(plan, backend)['exported'], 1)
        self.assertEqual(len(backend.calls), 3)
