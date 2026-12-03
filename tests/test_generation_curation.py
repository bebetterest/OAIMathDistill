"""Offline contracts for pinned exclusions, reference links, and context scopes."""

import json
from pathlib import Path

from test_generation import Fixture
from oaimathdistill.generation.core import text_hash
from oaimathdistill.generation.references import bib_entries, supplied_urls
from oaimathdistill.generation.runner import Plan, student_messages
from oaimathdistill.generation.sources import SourceLoader


TEXT = r'''\begin{document}
\section{Introduction}
Our goal is a positive quotient.
\section{Argument}
Throughout this section assume $x>0$.
\subsection{Division}
\begin{equation}\label{eq:q}x/x=1.\end{equation}
\subsection{Use}
Use \eqref{eq:q}, \Cref{eq:q,missing}, and \cite[Theorem 2]{Author,Other}.
\subsection{Organization}
Section~\ref{eq:q} contains the quotient.
\bibliography{refs}
\end{document}
'''


class SourceEnrichmentTests(Fixture):
    def loader(self, text=TEXT):
        self.paper.write_text(text)
        return SourceLoader(self.root, self.root / 'math')

    def test_reference_locations_bibliography_urls_and_missing_keys_are_explicit(self):
        loader = self.loader()
        bib = self.paper.parent / 'refs.bib'
        bib.write_text(r'''@article{Author,
title={A {Nested} title}, year="2024", doi={10.1234/a_b},
url={https://example.org/a%20b}, archivePrefix={arXiv}, eprint={2401.12345}}
''')
        self.tracked.append('preprints/selected/refs.bib')
        source = loader.load_many({'id': 'p', 'path': str(self.paper), 'units': [3],
                                  'repository_url': 'https://github.com/openai/math'})[0]
        refs = {(r['kind'], r['key']): r for r in source.references}
        target = refs['internal', 'eq:q']['targets'][0]
        self.assertEqual(target['start_line'], 7)
        self.assertIn('/blob/fixture-revision/preprints/selected/main.tex#L7-L7', target['source_url'])
        self.assertIn('/blob/fixture-revision/', source.blocks[0]['source_url'])
        self.assertEqual(refs['internal', 'missing']['status'], 'unresolved')
        self.assertEqual(refs['bibliographic', 'Other']['status'], 'unresolved')
        article = refs['bibliographic', 'Author']['targets'][0]
        self.assertEqual(article['title'], 'A {Nested} title')
        self.assertEqual(article['urls'], ['https://example.org/a%20b', 'https://doi.org/10.1234/a_b',
                                           'https://arxiv.org/abs/2401.12345'])
        self.assertIn('https://doi.org/10.1234/a_b', source.context_text())
        self.assertIn('linked content is not supplied', source.context_text())
        self.assertIn('references', source.snapshot())
        # A link does not expand the allowed mathematical evidence ranges.
        with self.assertRaisesRegex(ValueError, 'beyond'):
            source.check_evidence([{'path': target['path'], 'start_line': 7, 'end_line': 7}])
        bib.write_text(bib.read_text() + '\nChanged.\n')
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            source.assert_unchanged()

    def test_inline_bibliography_duplicate_labels_nested_captions_and_range_commands(self):
        text = r'''\begin{document}
\section{Body}
\label{duplicate}\label{duplicate}
\caption{A figure\label{fig:a}}
\crefrange{fig:a}{missing} and \ref*{duplicate} and \citep{A}.
\begin{thebibliography}{9}
\bibitem[A]{A} An article. \url{https://example.org/article}
\end{thebibliography}
\end{document}
'''
        source = self.loader(text).load_many({'id': 'p', 'path': str(self.paper)})[0]
        refs = {r['key']: r for r in source.references}
        self.assertEqual(refs['fig:a']['status'], 'resolved')
        self.assertEqual(refs['missing']['status'], 'unresolved')
        self.assertEqual(refs['duplicate']['status'], 'ambiguous')
        self.assertEqual(refs['A']['targets'][0]['urls'], ['https://example.org/article'])
        self.assertNotIn('An article.', source.text)

    def test_bibliography_in_excluded_environment_or_formatting_group_and_external_label_stubs(self):
        refs = self.paper.parent / 'refs.tex'
        refs.write_text('\\bibitem{A} An article. \\url{https://example.org/article}\n')
        labels = self.paper.parent / 'companion.tex'
        labels.write_text('\\newlabel{other:lemma}{{2.1}{}{}{}{}}\n')
        self.tracked.extend(['preprints/selected/refs.tex', 'preprints/selected/companion.tex'])
        for bibliography in ('\\begin{thebibliography}{9}\n\\input{refs}\n\\end{thebibliography}',
                             '{\\raggedright\\input{refs}}'):
            text = ('\\input{companion}\n\\begin{document}\n\\section{Body}\n'
                    'Use \\cite{A} and \\ref{other:lemma}.\n' + bibliography + '\n\\end{document}\n')
            source = self.loader(text).load_many({'id': 'p', 'path': str(self.paper)})[0]
            links = {r['key']: r for r in source.references}
            self.assertEqual(links['A']['status'], 'resolved')
            self.assertEqual(links['other:lemma']['status'], 'external_label_only')
            self.assertEqual(links['other:lemma']['targets'][0]['target_kind'], 'external_label_stub')
            self.assertIn('math/preprints/selected/refs.tex', source.files)
            self.assertNotIn('An article.', source.text)

    def test_section_context_is_shared_without_repeating_it_for_the_first_child(self):
        sources = self.loader().load_many({'id': 'p', 'path': str(self.paper), 'context': 'section_intro'})
        first, second = sources[1:3]
        self.assertEqual(first.provenance['selection']['context_blocks'], [])
        self.assertIn('Throughout this section assume', second.text)
        self.assertIn('Focal passage:', second.text)
        self.assertNotIn('Our goal is', second.text)
        self.assertEqual(second.provenance['selection']['focal_blocks'][0]['start_line'], 8)
        context_block = second.provenance['selection']['context_blocks'][0]
        context_ref = {k: context_block[k] for k in ('path', 'start_line', 'end_line')}
        with self.assertRaisesRegex(ValueError, 'focal unit'):
            second.check_evidence([context_ref])
        focal_ref = {k: second.provenance['selection']['focal_blocks'][0][k]
                     for k in ('path', 'start_line', 'end_line')}
        self.assertEqual(len(second.check_evidence([context_ref, focal_ref])), 2)
        messages = student_messages(second, 'reading', {'instruction': 'Explain the quotient.',
                                                       'answer': 'The quotient equals one.', 'evidence': []})
        self.assertIn('Throughout this section assume', messages[0]['content'])
        self.assertNotIn('Reference links', messages[0]['content'])
        self.assertIn('Reference links', second.context_text())

    def test_paper_context_is_optional_and_not_duplicated_inside_introduction(self):
        sources = self.loader().load_many({'id': 'p', 'path': str(self.paper), 'context': 'paper_intro'})
        self.assertEqual(sources[0].provenance['selection']['context_blocks'], [])
        self.assertIn('Our goal is a positive quotient.', sources[2].text)
        bare = self.loader().load_many({'id': 'p', 'path': str(self.paper)})[2]
        self.assertNotIn('Our goal is', bare.text)
        self.assertEqual(bare.provenance['selection']['focal_text_sha256'],
                         sources[2].provenance['selection']['focal_text_sha256'])

    def test_heading_only_section_prefix_and_missing_paper_introduction_add_no_context(self):
        text = r'''\begin{document}
\section*[Short]{Argument}\label{sec:arg}
\subsection{One}
First deduction.
\subsection{Two}
Second deduction.
\end{document}
'''
        for policy in ('section_intro', 'paper_intro'):
            sources = self.loader(text).load_many({'id': 'p', 'path': str(self.paper), 'context': policy})
            self.assertEqual(sources[1].provenance['selection']['context_blocks'], [])

    def test_context_and_links_count_toward_the_character_guard(self):
        loader = self.loader()
        bare = loader.load_many({'id': 'p', 'path': str(self.paper), 'units': [3]})[0]
        with self.assertRaisesRegex(ValueError, 'max_chars'):
            loader.load_many({'id': 'p', 'path': str(self.paper), 'units': [3], 'context': 'paper_intro',
                              'max_chars': len(bare.text) + 10})
        for settings in ({'context': []}, {'repository_url': 'http://github.com/a/b'},
                         {'repository_url': 'https://example.org/a/b'},
                         {'unit': 'file', 'context': 'paper_intro'}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                loader.load_many({'id': 'p', 'path': str(self.paper), **settings})

    def test_intro_budget_omits_whole_context_with_explicit_reason_and_preserves_focus(self):
        loader = self.loader()
        sources = loader.load_many({'id': 'p', 'path': str(self.paper), 'context': 'section_intro',
                                    'context_max_chars': 10})
        source = sources[2]
        self.assertEqual(source.provenance['selection']['context_status'], 'over_budget')
        self.assertEqual(source.provenance['selection']['context_blocks'], [])
        self.assertIn('Supporting introduction omitted', source.context_text())
        self.assertIn('Use \\eqref{eq:q}', source.text)
        self.assertNotIn('Throughout this section assume', source.text)
        self.assertEqual(source.blocks, source.provenance['selection']['focal_blocks'])
        for options in ({'context_max_chars': 10}, {'context': 'paper_intro', 'context_max_chars': 0}):
            with self.assertRaises(ValueError):
                loader.load_many({'id': 'p', 'path': str(self.paper), **options})


class UnitPolicyTests(Fixture):
    def setup_policy(self):
        self.paper.write_text(TEXT)
        self.manifest = self.root / 'manifest.json'
        self.manifest.write_text(json.dumps({'format_version': 1, 'source_revision': 'fixture-revision',
            'ordering': 'manuscript_id_then_unit_index',
            'manuscripts': [{'id': 'selected', 'path': 'preprints/selected/main.tex'}], 'excluded': []}))
        source = SourceLoader(self.root, self.root / 'math').load_many({'id': 'p', 'path': str(self.paper)})[-1]
        self.policy = self.root / 'policy.json'
        data = {'format_version': 1, 'source_revision': 'fixture-revision', 'unit': 'subsection',
                'exclusions': [{'manuscript_id': 'selected', 'unit_index': 4,
                    'text_sha256': text_hash(source.text), 'category': 'navigation',
                    'reason': 'Pure section navigation without mathematical content.'}]}
        self.policy.write_text(json.dumps(data))
        return data

    def spec(self, **options):
        return {'id': 'p', 'manifest': 'manifest.json', 'unit_policy': 'policy.json', **options}

    def test_exclusion_precedes_window_and_keeps_original_unit_ids_and_reasons(self):
        self.setup_policy()
        loader = SourceLoader(self.root, self.root / 'math')
        sources = loader.load_many(self.spec())
        self.assertEqual([s.id for s in sources], ['p/selected::0001', 'p/selected::0002', 'p/selected::0003'])
        self.assertEqual(len(loader.manifest_selections['p']['excluded_units_encountered']), 1)
        self.assertIn(self.policy.resolve(), loader.dependencies)
        with self.assertRaisesRegex(ValueError, 'Only 3'):
            loader.load_many(self.spec(limit=4))
        self.assertEqual(loader.load_many(self.spec(offset=2, limit=1))[0].id, 'p/selected::0003')
        # The exclusion hash is independent of optional supporting context.
        self.assertEqual(len(loader.load_many(self.spec(context='paper_intro'))), 3)

    def test_policy_rejects_stale_hash_revision_unknown_duplicate_and_invalid_units(self):
        original = self.setup_policy()
        exclusion = original['exclusions'][0]
        changes = [{'source_revision': 'other'}, {'format_version': True}, {'unit': 'section'},
            {'exclusions': [exclusion, exclusion]}, {'exclusions': [{**exclusion, 'manuscript_id': 'unknown'}]},
            {'exclusions': [{**exclusion, 'unit_index': 0}]},
            {'exclusions': [{**exclusion, 'unit_index': 40}]},
            {'exclusions': [{**exclusion, 'text_sha256': 'f' * 64}]}]
        for change in changes:
            self.policy.write_text(json.dumps({**original, **change}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                SourceLoader(self.root, self.root / 'math').load_many(self.spec())

    def test_policy_is_rechecked_before_model_calls(self):
        self.setup_policy()
        config = self.config(['reading'], two_sources=False)
        text = config.read_text().replace('path = "math/preprints/selected/main.tex"\nranges = [[1, 2]]',
            'manifest = "manifest.json"\nunit_policy = "policy.json"')
        config.write_text(text)
        plan = Plan(config)
        policy = json.loads(self.policy.read_text())
        policy['exclusions'][0]['reason'] += ' Reviewed.'
        self.policy.write_text(json.dumps(policy))
        with self.assertRaisesRegex(ValueError, 'changed'):
            plan.assert_implementation_unchanged()

    def test_window_counts_retained_units_after_an_early_exclusion(self):
        policy = self.setup_policy()
        first = SourceLoader(self.root, self.root / 'math').load_many({'id': 'p', 'path': str(self.paper)})[0]
        policy['exclusions'][0].update(unit_index=1, text_sha256=text_hash(first.text))
        self.policy.write_text(json.dumps(policy))
        source = SourceLoader(self.root, self.root/'math').load_many(self.spec(offset=1, limit=1))[0]
        self.assertEqual(source.id, 'p/selected::0003')
        self.assertEqual(source.provenance['selection']['corpus_unit_index'], 2)
        self.assertEqual(source.provenance['selection']['corpus_raw_unit_index'], 3)
