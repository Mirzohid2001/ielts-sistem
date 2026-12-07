"""OpenAI Reading generate: service + admin (API mocked)."""
import json
import re
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from core.admin.test_admins import ReadingOpenAIGenerateForm
from core.models import Category, Question, ReadingPassage, Test, UserModuleAccess
from core.services.reading_openai_generate import (
    DEFAULT_SELECTED_TYPES,
    READING_GENERATE_TYPE_CODES,
    _call_openai_json,
    _count_reading_mark_slots,
    _enrich_reading_questions,
    _ensure_reading_blueprint,
    _heal_passages_quality,
    _normalize_raw_test,
    _openai_model,
    _passage_word_count,
    _stub_passages,
    _unwrap_test_object,
    _validate_reading_answer_grounding,
    _validate_reading_quality,
    generate_one_reading_test_dict,
    generate_reading_tests_with_openai,
)

User = get_user_model()

_PASSAGE_LINE = (
    'Researchers examined coastal systems, biological networks and publication practices '
    'across decades of carefully documented fieldwork and laboratory comparison. '
)


def _rich_passages():
    # Grounding: fill/summary javoblari matnda bo‘lishi shart
    p1_answers = (
        ' The great flood of 1953 changed policy. Walls used 62 steel plates. '
        'Gates open with the tide while sensors measure water pressure. '
        'Farms lost arable land and tourism needs careful management; the budget rose to 40 million. '
    )
    p2_answers = (
        ' The mould solved mazes using chemical cues and was compared to human memory. '
        'Networks formed after brief starvation and later models predicted traffic flows. '
    )
    p3_answers = (
        ' Pre-registration makes it hard to alter an analysis. Reports rely on design quality. '
        'Plans need proper verification. The deeper issue is the culture of science. '
    )
    p1 = (_PASSAGE_LINE * 50) + p1_answers
    p2_paras = []
    for L in 'ABCDEFG':
        p2_paras.append(f'{L} {_PASSAGE_LINE * 7}{p2_answers}')
    p2 = '\n'.join(p2_paras)
    p3 = (_PASSAGE_LINE * 50) + p3_answers
    return [
        {'order': 1, 'title': 'Rising Seas', 'subtitle': 'Coastal change', 'text': p1},
        {'order': 2, 'title': 'Slime Mould', 'text': p2},
        {'order': 3, 'title': 'Urban Design', 'subtitle': 'Science culture', 'text': p3},
    ]


def _sample_blueprint_paper(**overrides):
    notes_lines = [
        'Coastal defences — Notes',
        'History',
        '• Major flood year: ___',
        '• Walls use ___ steel',
        'Design',
        '• Gates open with the ___',
        '• Sensors measure water ___',
        'Impact',
        '• Farms lost ___ land',
        '• Tourism needs careful ___',
        '• Budget rose to ___ million',
    ]
    sent_lines = [
        'The mould solved mazes using ___ cues.',
        'Scientists compared it to human ___.',
        'Networks formed after brief ___.',
        'Later models predicted traffic ___.',
    ]
    questions = []
    for i, ans in enumerate(
        ['TRUE', 'FALSE', 'NOT GIVEN', 'TRUE', 'FALSE', 'TRUE'], start=1
    ):
        questions.append({
            'order': i, 'part': 1, 'group_title': 'Questions 1-6',
            'instruction': 'Do the following statements agree with the information?',
            'question_type': 'true_false_not_given',
            'question_text': f'Statement number {i} about coastal barriers.',
            'correct_answer': ans,
        })
    questions.append({
        'order': 7, 'part': 1, 'group_title': 'Questions 7-13',
        'instruction': 'Complete the notes below. Choose ONE WORD AND/OR A NUMBER from the passage.',
        'question_type': 'notes_completion',
        'question_text': '\n'.join(notes_lines),
        'correct_answers': ['1953', '62', 'tide', 'pressure', 'arable', 'management', '40'],
    })
    questions.append({
        'order': 14, 'part': 2, 'group_title': 'Questions 14-20',
        'instruction': 'Choose the correct heading for each paragraph.',
        'question_type': 'matching_headings',
        'question_text': 'Match headings to paragraphs A–G.',
        'items': [
            {'id': str(n), 'text': f'Paragraph {L}'}
            for n, L in enumerate('ABCDEFG', start=14)
        ],
        'headings': [
            {'id': rid, 'text': f'Heading {rid} about networks'}
            for rid in ('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii', 'viii', 'ix')
        ],
        'matching_correct': {
            str(n): rid for n, rid in zip(
                range(14, 21), ('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii')
            )
        },
    })
    questions.append({
        'order': 21, 'part': 2, 'group_title': 'Questions 21-22',
        'instruction': 'Choose TWO letters, A-E.',
        'question_type': 'mcq',
        'max_choices': 2,
        'question_text': 'Which TWO findings surprised the biologists?',
        'options': [
            {'letter': L, 'text': f'Finding {L.upper()} about the organism'}
            for L in 'abcde'
        ],
        'correct_answers': ['b', 'd'],
        'correct_answer': 'b,d',
    })
    questions.append({
        'order': 23, 'part': 2, 'group_title': 'Questions 23-26',
        'instruction': 'Complete the sentences. Choose NO MORE THAN TWO WORDS from the passage.',
        'question_type': 'sentence_completion',
        'question_text': '\n'.join(sent_lines),
        'correct_answers': ['chemical', 'memory', 'starvation', 'flows'],
    })
    for i in range(27, 32):
        questions.append({
            'order': i, 'part': 3, 'group_title': 'Questions 27-31',
            'instruction': 'Choose the correct letter, A, B, C or D.',
            'question_type': 'mcq',
            'question_text': f'What is the writer’s point in question {i}?',
            'options': [
                {'letter': L, 'text': f'Option {L.upper()} for stem {i}'}
                for L in 'abcd'
            ],
            'correct_answer': 'b',
        })
    for i, ans in enumerate(['YES', 'NO', 'NOT GIVEN', 'YES', 'NO'], start=32):
        questions.append({
            'order': i, 'part': 3, 'group_title': 'Questions 32-36',
            'instruction': 'Do the following statements agree with the claims of the writer?',
            'question_type': 'yes_no_not_given',
            'question_text': f'Claim number {i} about science culture.',
            'correct_answer': ans,
        })
    questions.append({
        'order': 37, 'part': 3, 'group_title': 'Questions 37-40',
        'instruction': 'Complete the summary using the list of words, A-I, below.',
        'question_type': 'summary_box',
        'question_text': (
            'Proposed solutions\n'
            'Pre-registration makes it hard to [37] an analysis. Reports rely on [38]. '
            'Plans need proper [39]. The deeper issue is the [40] of science.'
        ),
        'options': [
            {'letter': L, 'text': word}
            for L, word in zip(
                'abcdefghi',
                ['alter', 'design', 'verification', 'curiosity', 'accuracy',
                 'culture', 'novelty', 'replicate', 'training'],
            )
        ],
        'matching_correct': {'37': 'a', '38': 'b', '39': 'c', '40': 'f'},
    })
    data = {
        'title': 'AI Climate Reading',
        'difficulty': 'medium',
        'questions': questions,
    }
    data.update(overrides)
    return data


def _sample_openai_payload(**overrides):
    paper = _sample_blueprint_paper(**{
        k: v for k, v in overrides.items() if k not in ('passages', 'questions')
    })
    data = {
        'title': paper.get('title', 'AI Climate Reading'),
        'difficulty': paper.get('difficulty', 'medium'),
        'passages': overrides.get('passages') or _rich_passages(),
        'questions': overrides.get('questions') or paper['questions'],
    }
    for k, v in overrides.items():
        if k not in ('passages', 'questions'):
            data[k] = v
    return data


def _two_pass_side_effect(paper=None, passages=None):
    paper_payload = paper if paper is not None else _sample_blueprint_paper()
    passage_payload = passages if passages is not None else _rich_passages()

    def _fn(*args, **kwargs):
        user = kwargs.get('user') or ''
        if 'Write exactly 3 Reading passages' in user or 'QUESTION PAPER JSON' in user:
            return {'passages': passage_payload}
        # Chunked primary: Part 1/2/3 alohida
        qs = list(paper_payload.get('questions') or [])
        if 'Part 1 questions only' in user or 'Create Part 1' in user:
            return {
                'title': paper_payload.get('title'),
                'questions': [q for q in qs if int(q.get('order') or 0) <= 13],
            }
        if 'Part 2 questions only' in user or 'Create Part 2' in user:
            return {
                'questions': [q for q in qs if 14 <= int(q.get('order') or 0) <= 26],
            }
        if 'Part 3 questions only' in user or 'Create Part 3' in user:
            return {
                'questions': [q for q in qs if int(q.get('order') or 0) >= 27],
            }
        return dict(paper_payload)

    return _fn


class ReadingOpenAIGenerateUnitTests(TestCase):
    def test_reading_types_exclude_essay_only(self):
        self.assertNotIn('essay', READING_GENERATE_TYPE_CODES)
        self.assertIn('notes_completion', READING_GENERATE_TYPE_CODES)
        self.assertIn('true_false_not_given', READING_GENERATE_TYPE_CODES)
        self.assertTrue(set(DEFAULT_SELECTED_TYPES) <= READING_GENERATE_TYPE_CODES)

    def test_normalize_unwraps_tests_array(self):
        raw = _normalize_raw_test({'tests': [_sample_openai_payload()]}, difficulty='hard')
        self.assertEqual(raw['title'], 'AI Climate Reading')
        self.assertEqual(raw['difficulty'], 'medium')  # payload o‘z difficulty
        self.assertEqual(len(raw['passages']), 3)

    def test_normalize_requires_passages_and_questions(self):
        with self.assertRaises(ValueError):
            _normalize_raw_test({'title': 'X', 'passages': [], 'questions': []}, difficulty='easy')

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_generate_one_calls_openai(self, mock_call):
        mock_call.side_effect = _two_pass_side_effect()
        out = generate_one_reading_test_dict(
            difficulty='easy',
            question_types=['mcq', 'true_false_not_given'],
            topic_hint='oceans',
        )
        self.assertEqual(out['title'], 'AI Climate Reading')
        self.assertGreaterEqual(mock_call.call_count, 4)  # Part1+2+3 + passages
        first_user = mock_call.call_args_list[0].kwargs['user']
        self.assertIn('oceans', first_user)
        self.assertIn('Part 1', first_user)
        self.assertIn('true_false_not_given', first_user)

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_generate_persists_inactive_reading(self, mock_call):
        mock_call.side_effect = _two_pass_side_effect()
        cat = Category.objects.create(name='AI Gen', slug='ai-gen-reading')
        created = generate_reading_tests_with_openai(
            category=cat,
            difficulty='medium',
            test_count=1,
            question_types=['true_false_not_given', 'matching_headings', 'mcq'],
            title_prefix='AI — ',
        )
        self.assertEqual(len(created), 1)
        t = created[0]
        self.assertFalse(t.is_active)
        self.assertEqual(t.test_type, 'reading')
        self.assertTrue(t.title.startswith('AI — '))
        self.assertIn('OpenAI', t.description)
        self.assertEqual(ReadingPassage.objects.filter(test=t).count(), 3)
        self.assertGreaterEqual(Question.objects.filter(test=t).count(), 10)
        q14 = Question.objects.get(test=t, order=14)
        self.assertEqual(q14.question_type, 'matching_headings')
        self.assertEqual(q14.options_json['items'][0]['num'], 14)
        self.assertIsInstance(q14.correct_answer_json, dict)
        q37 = Question.objects.get(test=t, order=37)
        self.assertEqual(q37.question_type, 'summary_box')

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_generate_two_tests_two_calls(self, mock_call):
        mock_call.side_effect = _two_pass_side_effect()
        cat = Category.objects.create(name='AI Two', slug='ai-two')
        created = generate_reading_tests_with_openai(
            category=cat,
            test_count=2,
            question_types=['mcq'],
        )
        self.assertEqual(len(created), 2)
        # Har test: Part1+2+3 + passages
        self.assertGreaterEqual(mock_call.call_count, 8)

    def test_generate_empty_types_uses_blueprint(self):
        with patch('core.services.reading_openai_generate._call_openai_json') as mock_call:
            mock_call.side_effect = _two_pass_side_effect()
            out = generate_one_reading_test_dict(question_types=[])
            self.assertEqual(out['title'], 'AI Climate Reading')
            self.assertEqual(_validate_reading_quality(out), [])

    def test_generate_ignores_invalid_types_keeps_blueprint(self):
        with patch('core.services.reading_openai_generate._call_openai_json') as mock_call:
            mock_call.side_effect = _two_pass_side_effect()
            out = generate_one_reading_test_dict(
                question_types=['essay', 'mcq', 'notes_completion', 'bogus'],
            )
            self.assertGreaterEqual(len(out['questions']), 10)
            self.assertEqual(_validate_reading_quality(out), [])

    def test_ensure_blueprint_fixes_empty_mcq_and_summary_box(self):
        """Admin xatosi: summary_box + MCQ variant matnlari — scaffold to‘ldirsin."""
        broken = _sample_blueprint_paper()['questions']
        for q in broken:
            if q.get('question_type') == 'mcq':
                q['options'] = [{'A': ''}, {'B': ''}, {'C': ''}, {'D': ''}]
            if q.get('question_type') == 'summary_box':
                q['question_text'] = 'No slots here'
                q['options'] = []
                q['matching_correct'] = []
        fixed = _ensure_reading_blueprint(broken)
        errs = [
            e for e in _validate_reading_quality(
                {'passages': _stub_passages(), 'questions': fixed}
            )
            if not e.startswith('Passage ')
        ]
        self.assertEqual(errs, [])
        mcq = [q for q in fixed if q.get('question_type') == 'mcq']
        self.assertTrue(all(
            sum(1 for o in (q.get('options') or []) if isinstance(o, dict) and o.get('text'))
            >= (5 if int(q.get('max_choices') or 1) >= 2 else 4)
            for q in mcq
        ))
        boxes = [q for q in fixed if q.get('question_type') == 'summary_box']
        self.assertTrue(boxes)
        self.assertGreaterEqual(len(re.findall(r'\[[^\]]+\]', boxes[0]['question_text'])), 4)

    def test_heal_passages_pads_length_and_grounding(self):
        data = _normalize_raw_test(_sample_openai_payload(), difficulty='medium')
        # Break: short passages + missing answer word
        data['passages'][0]['text'] = 'Short coastal text without keywords.'
        data['passages'][1]['text'] = 'B Only one lettered paragraph here about mould.'
        data['passages'][2]['text'] = 'Short science culture paragraph.'
        for q in data['questions']:
            if q.get('question_type') == 'notes_completion':
                q['correct_answers'] = list(q['correct_answers'])
                q['correct_answers'][0] = 'ZZZUNIQUEWORD'
                break
        healed = _heal_passages_quality(data)
        for i, p in enumerate(healed['passages'], start=1):
            self.assertGreaterEqual(_passage_word_count(p['text']), 450, msg=f'P{i}')
        letters = set(re.findall(r'(?m)^([A-G])\b', healed['passages'][1]['text']))
        self.assertGreaterEqual(len(letters), 5)
        self.assertIn('zzzuniqueword', healed['passages'][0]['text'].casefold())
        self.assertEqual(_validate_reading_quality(healed), [])
        self.assertEqual(
            [e for e in _validate_reading_answer_grounding(healed) if not e.startswith('Grounding ogohlantirish')],
            [],
        )

    def test_enrich_heals_matching_correct_list_and_text_list(self):
        """Live gpt-4o: matching_correct as list; sentence question_text as list."""
        healed = _enrich_reading_questions([
            {
                'order': 14, 'part': 2, 'question_type': 'matching_headings',
                'items': [
                    {'id': str(n), 'text': f'Paragraph {L}'}
                    for n, L in enumerate('ABCDEFG', 14)
                ],
                'headings': [
                    {r: f'H {r}'}
                    for r in ('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii', 'viii', 'ix')
                ],
                'matching_correct': ['i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii'],
            },
            {
                'order': 21, 'part': 2, 'question_type': 'mcq', 'max_choices': 2,
                'options': [{L: f'Opt {L}'} for L in 'ABCDE'],
                'correct_answers': ['B', 'D'],
            },
            {
                'order': 23, 'part': 2, 'question_type': 'sentence_completion',
                'question_text': [
                    '23. Cue is ___.',
                    '24. Like ___.',
                    '25. After ___.',
                    '26. Predict ___.',
                ],
                'correct_answers': ['chemical', 'memory', 'starvation', 'flows'],
            },
        ])
        h14 = healed[0]
        self.assertIsInstance(h14['matching_correct'], dict)
        self.assertEqual(h14['matching_correct']['14'], 'i')
        self.assertEqual(h14['matching_correct']['20'], 'vii')
        self.assertEqual(h14['headings'][0].get('id'), 'i')
        self.assertTrue(h14['headings'][0].get('text'))
        h21 = healed[1]
        self.assertEqual(h21['options'][0]['letter'], 'a')
        self.assertIn('Opt', h21['options'][0]['text'])
        h23 = healed[2]
        self.assertIsInstance(h23['question_text'], str)
        self.assertGreaterEqual(h23['question_text'].count('___'), 4)
        paper = {
            'title': 'ListHeal',
            'difficulty': 'medium',
            'passages': _stub_passages(),
            'questions': _sample_blueprint_paper()['questions'],
        }
        # inject live shapes into blueprint
        for q in paper['questions']:
            if q.get('order') == 14:
                q['matching_correct'] = ['i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii']
            if q.get('order') == 23:
                q['question_text'] = str(q['question_text']).splitlines()
        norm = _normalize_raw_test(paper, difficulty='medium')
        errs = [
            e for e in _validate_reading_quality(norm)
            if not e.startswith('Passage ')
        ]
        self.assertEqual(errs, [])

    def test_enrich_heals_live_openai_type_aliases_and_inference(self):
        """gpt-4o often omits question_type (Part1) or uses key 'type' (Part2)."""
        raw_qs = [
            {
                'order': 1, 'part': 1, 'group_title': 'Questions 1-6',
                'instruction': 'TRUE/FALSE/NOT GIVEN',
                'question_text': 'Sea levels rose.',
                'correct_answer': 'TRUE',
            },
            {
                'order': 7, 'part': 1, 'group_title': 'Questions 7-13',
                'instruction': 'Complete the notes.',
                'question_text': '\n'.join('• ___' for _ in range(7)),
                'correct_answers': ['a', 'b', 'c', 'd', 'e', 'f', 'g'],
            },
            {
                'order': 14, 'part': 2, 'type': 'matching_headings',
                'group_title': 'Questions 14-20',
                'items': [
                    {'id': str(n), 'text': f'Paragraph {L}'}
                    for n, L in enumerate('ABCDEFG', 14)
                ],
                'headings': [
                    {'id': r, 'text': f'H {r}'}
                    for r in ('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii', 'viii', 'ix')
                ],
                'matching_correct': {
                    str(n): r for n, r in zip(
                        range(14, 21), ('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii'),
                    )
                },
            },
            {
                'order': 21, 'part': 2, 'type': 'mcq', 'max_choices': 2,
                'options': [{'id': L, 'text': f'Opt {L}'} for L in 'ABCDE'],
                'correct_answers': ['A', 'D'],
            },
            {
                'order': 23, 'part': 2, 'type': 'sentence_completion',
                'items': [
                    {'id': '23', 'text': 'Cue is ___.'},
                    {'id': '24', 'text': 'Like ___.'},
                    {'id': '25', 'text': 'After ___.'},
                    {'id': '26', 'text': 'Predict ___.'},
                ],
                'correct_answers': ['chemical', 'memory', 'starvation', 'flows'],
            },
        ]
        healed = _enrich_reading_questions(raw_qs)
        by_order = {q['order']: q for q in healed}
        self.assertEqual(by_order[1]['question_type'], 'true_false_not_given')
        self.assertEqual(by_order[7]['question_type'], 'notes_completion')
        self.assertEqual(by_order[14]['question_type'], 'matching_headings')
        self.assertEqual(by_order[21]['question_type'], 'mcq')
        self.assertEqual(by_order[21]['max_choices'], 2)
        self.assertEqual(by_order[23]['question_type'], 'sentence_completion')
        self.assertGreaterEqual(by_order[23]['question_text'].count('___'), 4)

        live_full = _sample_blueprint_paper()
        stripped = []
        for q in live_full['questions']:
            row = dict(q)
            qt = row.pop('question_type', '')
            if int(row.get('order') or 0) <= 13:
                pass  # omit type — infer
            else:
                row['type'] = qt
            if int(row.get('order') or 0) == 23:
                lines = str(row.get('question_text') or '').splitlines()
                row['items'] = [
                    {'id': str(23 + i), 'text': line}
                    for i, line in enumerate(lines) if '___' in line
                ]
                row['question_text'] = ''
            stripped.append(row)
        norm = _normalize_raw_test(
            {
                'title': 'LiveShape',
                'difficulty': 'medium',
                'passages': _stub_passages(),
                'questions': stripped,
            },
            difficulty='medium',
        )
        errs = [
            e for e in _validate_reading_quality(norm)
            if not e.startswith('Passage ')
        ]
        self.assertEqual(errs, [])
        self.assertGreaterEqual(_count_reading_mark_slots(norm['questions']), 38)

    def test_normalize_falls_back_invalid_difficulty(self):
        raw = _normalize_raw_test(
            _sample_openai_payload(difficulty='insane'),
            difficulty='hard',
        )
        self.assertEqual(raw['difficulty'], 'hard')

    def test_normalize_strips_empty_passages_and_essay(self):
        payload = _sample_openai_payload()
        payload['passages'] = [
            {'order': 1, 'text': '   '},
            {'order': 2, 'text': 'Real passage body here.'},
            'not-a-dict',
        ]
        payload['questions'] = [
            {'order': 1, 'question_type': 'essay', 'question_text': 'Write essay'},
            {
                'order': 2,
                'part': 1,
                'question_type': 'mcq',
                'question_text': 'Pick',
                'options': ['a', 'b'],
                'correct_answer': 'a',
            },
            'x',
        ]
        raw = _normalize_raw_test(payload, difficulty='easy')
        self.assertEqual(len(raw['passages']), 1)
        self.assertEqual(len(raw['questions']), 1)
        self.assertEqual(raw['questions'][0]['question_type'], 'mcq')

    def test_unwrap_skips_non_dict_tests_entries(self):
        wrapped = {
            'tests': [
                None,
                'x',
                {'title': 'Ok', 'passages': [{'text': 'p'}], 'questions': [{'question_text': 'q'}]},
            ]
        }
        out = _unwrap_test_object(wrapped)
        self.assertEqual(out['title'], 'Ok')

    @patch.dict('os.environ', {'OPENAI_READING_MODEL': 'gpt-reading', 'OPENAI_MODEL': 'gpt-4o-mini'}, clear=False)
    def test_openai_model_prefers_reading_env(self):
        self.assertEqual(_openai_model(), 'gpt-reading')

    @patch.dict('os.environ', {'OPENAI_READING_MODEL': '', 'OPENAI_MODEL': 'gpt-4o-mini'}, clear=False)
    def test_openai_model_ignores_generic_mini(self):
        self.assertEqual(_openai_model(), 'gpt-4o')

    def test_call_openai_json_requires_api_key(self):
        with patch.dict('os.environ', {'OPENAI_API_KEY': ''}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                _call_openai_json(system='s', user='u')
            self.assertIn('OPENAI_API_KEY', str(ctx.exception))

    @patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test'}, clear=False)
    @patch('urllib.request.urlopen')
    def test_call_openai_json_parses_fenced_content(self, mock_urlopen):
        payload = {'title': 'Fenced', 'passages': [{'text': 'abc'}], 'questions': [{'q': 1}]}
        body = {
            'choices': [{
                'message': {
                    'content': '```json\n' + json.dumps(payload) + '\n```',
                }
            }]
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(body).encode('utf-8')
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        mock_urlopen.return_value = mock_resp
        data = _call_openai_json(system='s', user='u')
        self.assertEqual(data['title'], 'Fenced')

    @patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test'}, clear=False)
    @patch('urllib.request.urlopen')
    def test_call_openai_json_rejects_empty_content(self, mock_urlopen):
        body = {'choices': [{'message': {'content': '   '}}]}
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(body).encode('utf-8')
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        mock_urlopen.return_value = mock_resp
        with self.assertRaises(ValueError) as ctx:
            _call_openai_json(system='s', user='u')
        self.assertIn('bo‘sh', str(ctx.exception))

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_generate_clamps_test_count_and_difficulty(self, mock_call):
        mock_call.side_effect = _two_pass_side_effect()
        cat = Category.objects.create(name='Clamp', slug='clamp-ai')
        created = generate_reading_tests_with_openai(
            category=cat,
            difficulty='weird',
            test_count=99,
            question_types=['mcq'],
        )
        self.assertEqual(len(created), 5)  # max 5
        self.assertGreaterEqual(mock_call.call_count, 20)  # 5 × (Part1+2+3 + passages)
        self.assertEqual(created[0].difficulty, 'medium')

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_second_call_failure_keeps_first_test(self, mock_call):
        good = _two_pass_side_effect(paper=_sample_blueprint_paper(title='First OK'))
        calls = {'n': 0}

        def _side(*args, **kwargs):
            calls['n'] += 1
            # First test: 3 parts + 1 passages = 4 calls
            if calls['n'] <= 4:
                return good(*args, **kwargs)
            raise ValueError('OpenAI timeout')

        mock_call.side_effect = _side
        cat = Category.objects.create(name='Partial', slug='partial-ai')
        before = Test.objects.count()
        with self.assertRaises(ValueError):
            generate_reading_tests_with_openai(
                category=cat,
                test_count=2,
                question_types=['mcq'],
            )
        self.assertEqual(Test.objects.count(), before + 1)
        self.assertTrue(Test.objects.filter(title__contains='First OK').exists())

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_empty_passages_after_normalize_raises(self, mock_call):
        # Chunked paper OK, passages empty → fail on passage stage
        full = _sample_blueprint_paper()
        p1 = {'title': full['title'], 'questions': [q for q in full['questions'] if int(q['order']) <= 13]}
        p2 = {'questions': [q for q in full['questions'] if 14 <= int(q['order']) <= 26]}
        p3 = {'questions': [q for q in full['questions'] if int(q['order']) >= 27]}
        empty_pass = {'passages': [{'order': 1, 'text': '   '}]}

        def _side(*args, **kwargs):
            user = kwargs.get('user') or ''
            if 'Write exactly 3 Reading passages' in user or 'QUESTION PAPER JSON' in user:
                return empty_pass
            if 'Part 1' in user:
                return p1
            if 'Part 2' in user:
                return p2
            if 'Part 3' in user:
                return p3
            return full

        mock_call.side_effect = _side
        cat = Category.objects.create(name='EmptyP', slug='empty-p-ai')
        with self.assertRaises(ValueError):
            generate_reading_tests_with_openai(category=cat, question_types=['mcq'])

    def test_blueprint_sample_passes_quality(self):
        data = _normalize_raw_test(_sample_openai_payload(), difficulty='medium')
        self.assertEqual(_validate_reading_quality(data), [])
        self.assertEqual(_validate_reading_answer_grounding(data), [])

    def test_grounding_flags_missing_notes_answer(self):
        data = _normalize_raw_test(_sample_openai_payload(), difficulty='medium')
        for q in data['questions']:
            if q.get('question_type') == 'notes_completion':
                q['correct_answers'] = list(q['correct_answers'])
                q['correct_answers'][0] = 'ZZZNOTINPASSAGE'
                break
        errs = _validate_reading_answer_grounding(data)
        self.assertTrue(any('Grounding' in e for e in errs))

    def test_validate_flags_missing_summary_box(self):
        data = _normalize_raw_test(_sample_openai_payload(), difficulty='medium')
        data['questions'] = [
            q for q in data['questions']
            if str(q.get('question_type')) != 'summary_box'
        ]
        errs = _validate_reading_quality(data)
        self.assertTrue(any('summary_box' in e for e in errs))

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_thin_paper_retries_then_clear_error(self, mock_call):
        thin = {
            'title': 'Thin',
            'difficulty': 'medium',
            'questions': [
                {
                    'order': i, 'part': 1, 'question_type': 'mcq',
                    'question_text': f'Q{i}?',
                    'options': [
                        {'letter': 'a', 'text': 'A'},
                        {'letter': 'b', 'text': 'B'},
                        {'letter': 'c', 'text': 'C'},
                        {'letter': 'd', 'text': 'D'},
                    ],
                    'correct_answer': 'a',
                }
                for i in range(1, 9)
            ],
        }
        mock_call.return_value = thin
        with self.assertRaises(ValueError) as ctx:
            generate_one_reading_test_dict(difficulty='medium')
        # Thin OpenAI paper endi scaffold bilan yopiladi; keyin passages yiqiladi
        msg = str(ctx.exception).casefold()
        self.assertTrue(
            'passage' in msg or 'to‘liq reading' in msg or 'sifati past' in msg,
            msg=str(ctx.exception),
        )
        self.assertGreaterEqual(mock_call.call_count, 3)

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_chunked_fallback_builds_full_paper(self, mock_call):
        thin = {
            'title': 'Thin',
            'difficulty': 'medium',
            'questions': [
                {
                    'order': 1, 'part': 1, 'question_type': 'mcq',
                    'question_text': 'Only one?',
                    'options': [
                        {'letter': L, 'text': L} for L in 'abcd'
                    ],
                    'correct_answer': 'a',
                }
            ],
        }
        full = _sample_blueprint_paper()
        # Split full paper into 3 part responses for chunked path
        p1 = {'title': full['title'], 'questions': [q for q in full['questions'] if int(q['order']) <= 13]}
        p2 = {'questions': [q for q in full['questions'] if 14 <= int(q['order']) <= 26]}
        p3 = {'questions': [q for q in full['questions'] if int(q['order']) >= 27]}
        passages = {'passages': _rich_passages()}

        def _side(*args, **kwargs):
            user = kwargs.get('user') or ''
            if 'Write exactly 3 Reading passages' in user or 'QUESTION PAPER JSON' in user:
                return passages
            if 'Part 1 questions only' in user or 'Part 1 ONLY' in user:
                return p1
            if 'Part 2 questions only' in user or 'Part 2 ONLY' in user:
                return p2
            if 'Part 3 questions only' in user or 'Part 3 ONLY' in user:
                return p3
            return thin  # full-paper attempts

        mock_call.side_effect = _side
        out = generate_one_reading_test_dict(difficulty='medium', topic_hint='climate')
        self.assertEqual(_validate_reading_quality(out), [])
        self.assertGreaterEqual(_count_reading_mark_slots(out['questions']), 38)

    def test_validate_flags_empty_tfng_answer(self):
        data = _normalize_raw_test(_sample_openai_payload(), difficulty='medium')
        for q in data['questions']:
            if q.get('question_type') == 'true_false_not_given':
                q['correct_answer'] = ''
                break
        errs = _validate_reading_quality(data)
        self.assertTrue(any('TFNG' in e and 'javob' in e for e in errs))

    def test_summary_box_underscores_convert_on_persist(self):
        from core.services.reading_pdf_import import _build_question_fields
        fields = _build_question_fields({
            'order': 37,
            'part': 3,
            'question_type': 'summary_box',
            'question_text': 'Title\nHard to ___ plans; need ___ and ___; culture of ___.',
            'options': [{'letter': L, 'text': L} for L in 'abcdefghi'],
            'matching_correct': {'1': 'a', '2': 'b', '3': 'c', '4': 'f'},
        }, fallback_order=37)
        self.assertIn('[37]', fields['question_text'])
        self.assertIn('[40]', fields['question_text'])
        self.assertNotIn('___', fields['question_text'])


class ReadingOpenAIGenerateDeepTests(TestCase):
    """Take UI + summary fill + matching — OpenAI payload → persist → student page."""

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_pipeline_to_take_page(self, mock_call):
        passages = _rich_passages()
        passages[0]['title'] = 'North Sea'
        passages[0]['subtitle'] = 'Dutch barriers'
        mock_call.side_effect = _two_pass_side_effect(
            paper=_sample_blueprint_paper(title='Deep OpenAI Reading'),
            passages=passages,
        )
        user = User.objects.create_user('openai-reader', password='Pass12345!')
        access, _ = UserModuleAccess.objects.get_or_create(user=user)
        access.can_access_ielts = True
        access.save(update_fields=['can_access_ielts'])
        cat = Category.objects.create(name='Deep AI', slug='deep-ai-take')
        created = generate_reading_tests_with_openai(
            category=cat,
            question_types=['true_false_not_given', 'summary_completion', 'matching_headings', 'mcq'],
            title_prefix='GEN — ',
        )
        t = created[0]
        self.assertFalse(t.is_active)
        q7 = Question.objects.get(test=t, order=7)
        self.assertIn('[7]', q7.question_text)
        self.assertIn('[13]', q7.question_text)
        # Qo‘lda mock kabi: TFNG 1–6 + notes 7 + … to‘liq ketma-ketlik
        orders = list(
            Question.objects.filter(test=t).order_by('order').values_list('order', flat=True)
        )
        for need in (1, 2, 3, 4, 5, 6, 7, 14, 21, 23, 27, 32, 37):
            self.assertIn(need, orders)
        q14 = Question.objects.get(test=t, order=14)
        self.assertTrue(q14.check_user_answer(
            '{"14":"i","15":"ii","16":"iii","17":"iv","18":"v","19":"vi","20":"vii"}'
        ))

        t.is_active = True
        t.save(update_fields=['is_active'])
        client = Client()
        client.force_login(user)
        resp = client.get(reverse('core:test_take', args=[t.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'exam-container--tonacademy-reading')
        self.assertContains(resp, 'READING PASSAGE 1')
        self.assertContains(resp, 'Dutch barriers')
        self.assertContains(resp, 'Questions 1-6')
        self.assertContains(resp, 'List of Headings')
        self.assertContains(resp, 'Paragraph A')
        self.assertContains(resp, 'data-order="14"')
        self.assertContains(resp, 'data-order="27"')
        self.assertContains(resp, 'inline-blank-input')
        pgs = resp.context['part_groups']
        self.assertEqual(len(pgs), 3)
        self.assertGreaterEqual(pgs[1]['question_count'], 3)


class ReadingOpenAIGenerateFormTests(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name='Form Cat', slug='form-ai-cat', is_active=True)
        Category.objects.create(name='Off', slug='off-ai', is_active=False)

    def test_only_active_categories(self):
        form = ReadingOpenAIGenerateForm()
        qs = list(form.fields['category'].queryset)
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0].pk, self.cat.pk)

    def test_empty_types_defaults_to_blueprint(self):
        form = ReadingOpenAIGenerateForm(
            data={
                'category': self.cat.pk,
                'difficulty': 'medium',
                'test_count': 1,
                'question_types': [],
                'topic_hint': '',
                'title_prefix': '',
            }
        )
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['question_types'], list(DEFAULT_SELECTED_TYPES))

    def test_rejects_test_count_out_of_range(self):
        form = ReadingOpenAIGenerateForm(
            data={
                'category': self.cat.pk,
                'difficulty': 'easy',
                'test_count': 6,
                'question_types': ['mcq'],
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn('test_count', form.errors)

    def test_valid_form(self):
        form = ReadingOpenAIGenerateForm(
            data={
                'category': self.cat.pk,
                'difficulty': 'hard',
                'test_count': 2,
                'question_types': ['mcq', 'true_false_not_given'],
                'topic_hint': 'space',
                'title_prefix': 'AI — ',
            }
        )
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['test_count'], 2)


class ReadingOpenAIGenerateAdminTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('aiadmin', 'a@b.c', 'Pass12345!')
        self.cat = Category.objects.create(name='Admin AI', slug='admin-ai', is_active=True)
        self.client = Client()
        self.client.force_login(self.admin)
        self.url = reverse('admin:core_test_generate_reading_openai')

    def test_page_loads(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'OpenAI dan Reading yaratish')
        self.assertContains(resp, 'OPENAI_API_KEY')

    def test_changelist_has_openai_link(self):
        resp = self.client.get(reverse('admin:core_test_changelist'))
        self.assertContains(resp, reverse('admin:core_test_generate_reading_openai'))

    @patch('core.admin.test_admins.generate_reading_tests_with_openai')
    def test_post_creates_via_service(self, mock_gen):
        mock_gen.return_value = [
            Test.objects.create(
                title='Mock AI',
                category=self.cat,
                test_type='reading',
                is_active=False,
            )
        ]
        resp = self.client.post(
            self.url,
            {
                'category': self.cat.pk,
                'difficulty': 'hard',
                'test_count': 1,
                'question_types': ['mcq', 'true_false_not_given'],
                'topic_hint': 'biology',
                'title_prefix': 'AI — ',
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_gen.assert_called_once()
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs['difficulty'], 'hard')
        self.assertEqual(kwargs['topic_hint'], 'biology')
        self.assertEqual(kwargs['title_prefix'], 'AI — ')
        self.assertIn('mcq', kwargs['question_types'])

    @patch('core.admin.test_admins.generate_reading_tests_with_openai')
    def test_post_shows_error(self, mock_gen):
        mock_gen.side_effect = ValueError('OPENAI_API_KEY topilmadi')
        resp = self.client.post(
            self.url,
            {
                'category': self.cat.pk,
                'difficulty': 'medium',
                'test_count': 1,
                'question_types': ['mcq'],
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'OPENAI_API_KEY')

    def test_staff_without_add_perm_redirects(self):
        staff = User.objects.create_user('staffai', password='Pass12345!', is_staff=True)
        client = Client()
        client.force_login(staff)
        resp = client.get(self.url)
        self.assertEqual(resp.status_code, 302)

    def test_anonymous_redirects(self):
        client = Client()
        resp = client.get(self.url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login', resp.url.replace(reverse('admin:login'), '/login'))

    @patch('core.admin.test_admins.generate_reading_tests_with_openai')
    def test_post_empty_created_warns(self, mock_gen):
        mock_gen.return_value = []
        resp = self.client.post(
            self.url,
            {
                'category': self.cat.pk,
                'difficulty': 'medium',
                'test_count': 1,
                'question_types': ['mcq'],
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Hech qanday test')

    def test_change_form_has_openai_link(self):
        t = Test.objects.create(
            title='Manual',
            category=self.cat,
            test_type='reading',
            is_active=False,
        )
        resp = self.client.get(reverse('admin:core_test_change', args=[t.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse('admin:core_test_generate_reading_openai'))
