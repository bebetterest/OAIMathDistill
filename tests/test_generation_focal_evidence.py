"""Native API evidence supports the focal unit while literal text needs no locations."""


from test_generation import Fixture, candidate
from oaimathdistill.generation.methods.common import check_result
from oaimathdistill.generation.sources import SourceLoader


class FocalEvidenceTests(Fixture):
    def source_with_introduction(self):
        self.paper.write_text(r"""\begin{document}
\section{Local argument}
Background: positivity permits division.
\subsection{First task}
Another independent local argument.
\subsection{Target}
Assume x > 0. Then x/x = 1.
\end{document}
""")
        sources = SourceLoader(self.root, self.root / 'math').load_many({
            'id': 'paper', 'path': str(self.paper), 'unit': 'subsection',
            'context': 'section_intro', 'context_max_chars': 8000})
        return next(s for s in sources if s.provenance['selection']['heading_path'][-1]['title'] == 'Target')

    def ref(self, line):
        return {'path': 'math/preprints/selected/main.tex', 'start_line': line, 'end_line': line}

    def test_api_intro_only_citations_fail_before_candidate_review(self):
        source = self.source_with_introduction()
        self.assertEqual(source.mode, 'fragment')
        self.assertTrue(source.provenance['selection']['context_blocks'])
        with self.assertRaisesRegex(ValueError, 'focal unit'):
            check_result(source, {'candidates': [candidate([self.ref(3)])], 'empty_reason': None}, {'count': 1})

    def test_file_backed_focus_requires_actual_focal_evidence(self):
        source = self.source_with_introduction()
        with self.assertRaisesRegex(ValueError, 'file/line citation'):
            source.check_evidence([])
        with self.assertRaisesRegex(ValueError, 'focal unit'):
            source.check_evidence([self.ref(3)])
        refs = source.check_evidence([self.ref(3), self.ref(7)])
        self.assertEqual(len(refs), 2)
        self.assertIn('x/x = 1', refs[1]['text'])

    def test_explicit_native_ranges_need_evidence_but_literal_text_does_not(self):
        loader = SourceLoader(self.root, self.root / 'math')
        native = loader.load({'id': 'native', 'path': str(self.paper), 'ranges': [[1, 2]]})
        with self.assertRaisesRegex(ValueError, 'file/line citation'):
            native.check_evidence([])
        literal = loader.load({'id': 'literal', 'text': 'Assume x > 0. Then x/x = 1.'})
        self.assertEqual(literal.check_evidence([]), [])

    def test_no_suitable_candidate_remains_a_valid_empty_result(self):
        source = self.source_with_introduction()
        value = {'candidates': [], 'empty_reason': 'No worthwhile task for this method.'}
        self.assertEqual(check_result(source, value, {'count': 1}), value)
