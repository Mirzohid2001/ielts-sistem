"""OpenAI Listening generate: script + TTS + admin (API mocked)."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from core.admin.test_admins import ListeningOpenAIGenerateForm
from core.models import Category, Question, Test, UserModuleAccess
from core.services.listening_openai_generate import (
    DEFAULT_LISTENING_TYPES,
    LISTENING_GENERATE_TYPE_CODES,
    _assign_timestamps,
    _chunk_text,
    _enrich_listening_questions,
    _canonicalize_listening_row_orders,
    _ensure_listening_blueprint,
    _flatten_nested_listening_questions,
    _flatten_segments,
    _listening_scaffold_gap_errors,
    _normalize_listening_payload,
    _normalize_voice,
    _part_from_order,
    _strip_listening_part_like_manual,
    _validate_listening_answer_grounding,
    _validate_listening_quality,
    generate_listening_tests_with_openai,
    generate_one_listening_bundle,
)
from core.services.reading_pdf_import import _normalize_question_type

User = get_user_model()

# Minimal fake mp3 header-ish bytes
FAKE_MP3 = b'\xff\xfb\x90\x00' + b'\x00' * 200

_RICH_LINE = (
    'The centre opens early each weekday and staff guide visitors carefully through '
    'the booking process while explaining every option in clear simple English. '
)


def _mcq(order: int, stem: str, correct: str = 'b', *, max_choices: int = 1, n_opts: int = 3):
    letters = 'abcde'[: max(3, n_opts)]
    opts = [{'letter': L, 'text': f'Option {L.upper()} for Q{order} detail'} for L in letters]
    row = {
        'order': order,
        'part': 2 if order <= 20 else 3,
        'group_title': (
            f'Questions {order}-{order + 1}' if max_choices >= 2 else f'Questions {order}'
        ),
        'instruction': (
            'Choose TWO letters, A-E.' if max_choices >= 2 else 'Choose the correct letter, A, B or C.'
        ),
        'question_type': 'mcq',
        'question_text': stem,
        'options': opts[:n_opts] if max_choices < 2 else opts[:5],
        'correct_answer': correct,
    }
    if max_choices >= 2:
        row['max_choices'] = 2
        row['correct_answers'] = ['b', 'c']
        row['correct_answer'] = 'b,c'
        row['options'] = [
            {'letter': L, 'text': f'Feature {L.upper()} about the research project'} for L in 'abcde'
        ]
    return row


def _sample_rich_parts():
    """Har part ≥400 belgi — paper/script validation + answer grounding uchun."""
    parts = []
    voices = [
        [
            ('alloy', 'You will hear a conversation about a community booking.'),
            ('nova', 'Hello, I would like to reserve a place for the weekend course.'),
            ('onyx', (
                'Certainly. Your surname is Parker and first name Helen. '
                'The address is Bridge Street, postcode AB12, telephone 07700. '
                'The course name is pottery starting on the 14th for six weeks. '
                'Dietary needs vegetarian, and you heard via a leaflet.'
            )),
        ],
        [
            ('fable', (
                'Welcome to Willow Farm. The farm shop sells vegetables, visitors park near the barn, '
                'the guided walk lasts one hour, and children under five enter free. '
                'The cafe opens at nine and volunteers must bring boots. '
                'Two free facilities are the car park and picnic area; guides emphasise safety and wildlife.'
            )),
        ],
        [
            ('nova', 'I think the survey shows a clear trend in city centres.'),
            ('echo', 'Yes, especially when comparing urban and rural samples.'),
            ('nova', 'Sample size was small; they collected data using interviews; main limitation was time.'),
            ('echo', 'Next year climate; funding from the council; students present via posters.'),
            ('nova', 'Comment A about methods; Comment B; Comment C; Comment D about methods.'),
        ],
        [
            ('onyx', (
                'Today we examine glacial retreat. Ice moves by creep and leaves moraine. '
                'Deep valleys called glens form with sharp aretes and lakes in cirques. '
                'Rivers change course, soil becomes more acidic, tourism needs management, '
                'farms lose land, and scientists measure annual retreat.'
            )),
        ],
    ]
    for i, segs in enumerate(voices, start=1):
        expanded = []
        for voice, text in segs:
            expanded.append({
                'voice': voice,
                'text': (text + ' ' + _RICH_LINE * 3).strip(),
                'pause_after': 0.4,
            })
        # padding segments so char count >> 400
        for j in range(10):
            expanded.append({
                'voice': segs[j % len(segs)][0],
                'text': f'{_RICH_LINE} Detail point {j + 1} for part {i}.',
                'pause_after': 0.3,
            })
        parts.append({'part': i, 'title': f'Section {i}', 'segments': expanded})
    return parts


def _sample_blueprint_paper(**overrides):
    """Qo‘lda Full Listening Mock 11 uslubi — paper quality gate uchun."""
    form_lines = [
        'Write NO MORE THAN TWO WORDS AND/OR A NUMBER for each answer.',
        '',
        'Riverside Community Centre — Booking Form',
        'Example: Day of visit — Saturday',
        'Personal details',
        '1 Surname [1]',
        '2 First name [2]',
        '3 Address: [3] Street',
        '4 Postcode [4]',
        '5 Telephone [5]',
        'Course details',
        '6 Course name [6]',
        '7 Start date [7]',
        '8 Length of course: [8] weeks',
        'Additional information',
        '9 Dietary needs [9]',
        '10 How did you hear? [10]',
    ]
    notes_lines = [
        'Write ONE WORD ONLY for each answer.',
        '',
        'Glacial Landscapes — Lecture Notes',
        'Formation',
        '• Ice moves by [31]',
        '• Debris left as [32]',
        'Erosion',
        '• Deep valleys called [33]',
        '• Sharp ridges known as [34]',
        '• Lakes formed in [35]',
        'Impacts',
        '• Rivers change [36]',
        '• Soil becomes more [37]',
        '• Tourism needs careful [38]',
        '• Local farms lose [39]',
        '• Scientists measure annual [40]',
    ]
    questions = [
        {
            'order': 1, 'part': 1,
            'question_type': 'notes_completion',
            'question_text': '\n'.join(form_lines),
            'correct_answers': [
                'Parker', 'Helen', 'Bridge', 'AB12', '07700',
                'pottery', '14|14th|fourteenth', 'six|6', 'vegetarian', 'leaflet',
            ],
            'audio_timestamp': 8.0,
        },
        _mcq(11, 'The farm shop sells mainly?', 'b'),
        _mcq(12, 'Visitors should park near the?', 'a'),
        _mcq(13, 'The guided walk lasts?', 'c'),
        _mcq(14, 'Children under 5 are?', 'b'),
        _mcq(15, 'The cafe opens at?', 'a'),
        _mcq(16, 'Volunteers must bring?', 'c'),
        _mcq(17, 'Which TWO facilities are free?', 'b', max_choices=2, n_opts=5),
        _mcq(19, 'Which TWO points do guides emphasise?', 'b', max_choices=2, n_opts=5),
        _mcq(21, 'The sample size was?', 'a'),
        _mcq(22, 'They collected data using?', 'b'),
        _mcq(23, 'The main limitation was?', 'c'),
        _mcq(24, 'Next year they will study?', 'a'),
        _mcq(25, 'Funding comes from?', 'b'),
        _mcq(26, 'Students present findings via?', 'c'),
        {
            'order': 27, 'part': 3,
            'question_type': 'matching_features',
            'question_text': (
                'What comment does each speaker make? Choose FOUR answers from the box '
                'and write the correct letter, A-F, next to Questions 27-30.'
            ),
            'items': [
                {'id': '27', 'text': 'Speaker A view'},
                {'id': '28', 'text': 'Speaker B view'},
                {'id': '29', 'text': 'Speaker C view'},
                {'id': '30', 'text': 'Speaker D view'},
            ],
            'headings': [
                {'id': L, 'text': f'Comment {L.upper()} about methods'} for L in 'abcdef'
            ],
            'matching_correct': {'27': 'a', '28': 'b', '29': 'c', '30': 'd'},
        },
        {
            'order': 31, 'part': 4,
            'question_type': 'notes_completion',
            'question_text': '\n'.join(notes_lines),
            'correct_answers': [
                'creep', 'moraine', 'glens', 'aretes', 'cirques',
                'course', 'acidic', 'management', 'land', 'retreat',
            ],
        },
    ]
    data = {
        'title': 'AI Hotel Listening',
        'difficulty': 'medium',
        'questions': questions,
    }
    data.update(overrides)
    return data


def _sample_listening_payload(**overrides):
    """Normalize/TTS unit-testlari + two-pass generate mocklari uchun to‘liq payload."""
    paper = _sample_blueprint_paper(**{
        k: v for k, v in overrides.items() if k != 'parts'
    })
    data = {
        'title': paper['title'],
        'difficulty': paper.get('difficulty', 'medium'),
        'parts': overrides.get('parts') or _sample_rich_parts(),
        'questions': paper['questions'],
    }
    # title/difficulty overrides already in paper; allow full replace
    for k, v in overrides.items():
        if k != 'parts':
            data[k] = v
    if 'parts' in overrides:
        data['parts'] = overrides['parts']
    return data


def _two_pass_side_effect(paper=None, parts=None):
    """generate_one_listening_bundle: 1) questions JSON, 2+) script parts."""
    paper_payload = paper if paper is not None else _sample_blueprint_paper()
    script_parts = parts if parts is not None else _sample_rich_parts()

    def _fn(*args, **kwargs):
        user = kwargs.get('user') or ''
        if 'Write the 4-part audio script' in user or 'QUESTION PAPER JSON' in user:
            return {'parts': script_parts}
        return dict(paper_payload)

    return _fn


class ListeningOpenAIUnitTests(TestCase):
    def test_types_exclude_essay_and_summary_box(self):
        self.assertNotIn('essay', LISTENING_GENERATE_TYPE_CODES)
        self.assertNotIn('summary_box', LISTENING_GENERATE_TYPE_CODES)
        self.assertIn('matching_headings', LISTENING_GENERATE_TYPE_CODES)
        self.assertIn('true_false_not_given', LISTENING_GENERATE_TYPE_CODES)
        self.assertIn('notes_completion', LISTENING_GENERATE_TYPE_CODES)
        self.assertTrue(set(DEFAULT_LISTENING_TYPES) <= LISTENING_GENERATE_TYPE_CODES)

    def test_normalize_notes_completion_alias(self):
        self.assertEqual(_normalize_question_type('form_completion'), 'notes_completion')

    def test_normalize_voice(self):
        self.assertEqual(_normalize_voice('NOVA'), 'nova')
        self.assertEqual(_normalize_voice('robot'), 'alloy')

    def test_chunk_text_splits_long(self):
        text = ('Sentence one. ' * 400)
        chunks = _chunk_text(text, limit=200)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 220 for c in chunks))

    def test_flatten_segments_tracks_parts(self):
        flat, starts = _flatten_segments(_sample_listening_payload()['parts'])
        self.assertIn(1, starts)
        self.assertTrue(any(s.get('text') for s in flat))
        self.assertEqual(starts[1], 0.0)

    def test_normalize_payload_keeps_tfng_drops_essay(self):
        raw = _sample_listening_payload()
        raw['questions'].append({
            'order': 3, 'part': 1, 'question_type': 'true_false_not_given',
            'question_text': 'X', 'correct_answer': 'TRUE',
        })
        raw['questions'].append({
            'order': 4, 'part': 1, 'question_type': 'essay',
            'question_text': 'Write essay',
        })
        out = _normalize_listening_payload(raw, difficulty='easy')
        types = [q['question_type'] for q in out['questions']]
        self.assertIn('true_false_not_given', types)
        self.assertNotIn('essay', types)

    def test_part_from_order_cambridge_bands(self):
        self.assertEqual(_part_from_order(1), 1)
        self.assertEqual(_part_from_order(10), 1)
        self.assertEqual(_part_from_order(11), 2)
        self.assertEqual(_part_from_order(25), 3)
        self.assertEqual(_part_from_order(40), 4)

    def test_enrich_forces_part_and_mcq_options(self):
        rows = _enrich_listening_questions([
            {
                'order': 15,
                'part': 1,  # noto‘g‘ri — 15 → part 2
                'question_type': 'mcq',
                'question_text': 'When?',
                'options': ['A) Morning', 'B) Noon', 'C) Night'],
                'correct_answer': 'B',
            }
        ])
        self.assertEqual(rows[0]['part'], 2)
        self.assertEqual(len(rows[0]['options']), 3)
        self.assertEqual(rows[0]['options'][0]['letter'], 'a')
        self.assertEqual(rows[0]['correct_answer'], 'b')

    def test_enrich_aliases_fill_blank_to_notes(self):
        rows = _enrich_listening_questions([
            {
                'order': 1,
                'question_type': 'fill_blank',
                'question_text': 'Name: ___',
                'correct_answers': ['Parker'],
            },
            {
                'order': 31,
                'question_type': 'table_completion',
                'question_text': 'A ___ B ___',
                'correct_answers': ['x', 'y'],
            },
        ])
        self.assertEqual(rows[0]['question_type'], 'notes_completion')
        self.assertEqual(rows[1]['question_type'], 'notes_completion')

    def test_ensure_blueprint_restores_missing_bands(self):
        """MCQ / Choose TWO / matching / Part4 notes yo‘q bo‘lsa — qo‘lda mock ketma-ketligi scaffold."""
        thin = [
            {
                'order': 1, 'part': 1, 'group_title': 'Questions 1-10',
                'question_type': 'notes_completion',
                'question_text': '\n'.join(f'{i} field [{i}]' for i in range(1, 11)),
                'correct_answers': [f'a{i}' for i in range(1, 11)],
            },
            {
                'order': 11, 'part': 2, 'question_type': 'mcq',
                'question_text': 'Only one MCQ',
                'options': [{'letter': L, 'text': f'Opt {L}'} for L in 'abc'],
                'correct_answer': 'a',
            },
        ]
        fixed = _ensure_listening_blueprint(thin)
        by_order = {int(q['order']): q for q in fixed}
        self.assertEqual(by_order[1]['question_type'], 'notes_completion')
        self.assertIn('[1]', by_order[1]['question_text'])
        self.assertEqual(by_order[17]['question_type'], 'mcq')
        self.assertEqual(int(by_order[17].get('max_choices') or 1), 2)
        self.assertEqual(by_order[19]['question_type'], 'mcq')
        self.assertEqual(int(by_order[19].get('max_choices') or 1), 2)
        self.assertEqual(by_order[27]['question_type'], 'matching_features')
        self.assertEqual(by_order[31]['question_type'], 'notes_completion')
        self.assertIn('[31]', by_order[31]['question_text'])
        self.assertIn('[40]', by_order[31]['question_text'])
        for i in (11, 12, 13, 14, 15, 16):
            self.assertEqual(by_order[i]['question_type'], 'mcq')
            self.assertEqual(int(by_order[i].get('max_choices') or 1), 1)
        p3_singles = [
            o for o in range(21, 27)
            if o in by_order
            and by_order[o]['question_type'] == 'mcq'
            and int(by_order[o].get('max_choices') or 1) < 2
        ]
        self.assertGreaterEqual(len(p3_singles), 4)
        stub_parts = [
            {'part': i, 'segments': [{'text': 'x' * 500} for _ in range(12)]}
            for i in range(1, 5)
        ]
        errs = [
            e for e in _validate_listening_quality(
                {'parts': stub_parts, 'questions': fixed}
            )
            if not e.startswith('Part ')
        ]
        self.assertEqual(errs, [])

    def test_part4_underscores_convert_to_absolute(self):
        from core.services.reading_pdf_import import _build_question_fields
        fields = _build_question_fields(
            {
                'order': 31,
                'part': 4,
                'question_type': 'notes_completion',
                'question_text': '\n'.join('• ___' for _ in range(10)),
                'correct_answers': ['a'] * 10,
            },
            fallback_order=31,
            max_part=4,
        )
        self.assertIn('[31]', fields['question_text'])
        self.assertIn('[40]', fields['question_text'])
        self.assertNotIn('___', fields['question_text'])

    def test_part4_blanks_follow_group_title_not_row_order(self):
        """Manual: order=15 (qator) lekin Questions 31-40 → [31]…[40]."""
        from core.services.reading_pdf_import import _build_question_fields
        fields = _build_question_fields(
            {
                'order': 15,
                'part': 4,
                'group_title': 'Questions 31-40',
                'question_type': 'notes_completion',
                'question_text': '\n'.join('• ___' for _ in range(10)),
                'correct_answers': ['a'] * 10,
            },
            fallback_order=15,
            max_part=4,
        )
        self.assertIn('[31]', fields['question_text'])
        self.assertIn('[40]', fields['question_text'])
        self.assertNotIn('[15]', fields['question_text'])

    def test_canonicalize_row_orders_like_manual(self):
        raw = _ensure_listening_blueprint([])
        # Blueprint hali IELTS order kalitlari
        self.assertIn(31, {int(q['order']) for q in raw})
        rows = _canonicalize_listening_row_orders(raw)
        orders = [int(q['order']) for q in rows]
        self.assertEqual(orders, list(range(1, len(rows) + 1)))
        p4 = next(q for q in rows if '31-40' in str(q.get('group_title') or ''))
        self.assertIn('[31]', p4['question_text'])
        self.assertEqual(int(p4['order']), len(rows))
        fields = [
            {
                'order': q['order'],
                'options_json': {'part': q.get('part'), 'group_title': q.get('group_title')},
            }
            for q in rows
        ]
        _strip_listening_part_like_manual(fields)
        self.assertTrue(all('part' not in f['options_json'] for f in fields))
        self.assertTrue(all('group_title' not in f['options_json'] for f in fields))
        self.assertTrue(all(f['options_json'].get('ui_prompt_text_style') == 'engnovate' for f in fields))

    def test_validate_flags_mcq_without_options(self):
        data = _normalize_listening_payload(_sample_listening_payload(), difficulty='medium')
        # break MCQ options
        for q in data['questions']:
            if q['question_type'] == 'mcq':
                q['options'] = []
        errs = _validate_listening_quality(data)
        self.assertTrue(any('MCQ' in e for e in errs))

    def test_validate_flags_missing_choose_two_without_map(self):
        data = _normalize_listening_payload(_sample_listening_payload(), difficulty='medium')
        # Choose TWO larni olib tashlash — map yo‘q sampleda Part2/3 yetarli emas deb xato
        data['questions'] = [
            q for q in data['questions']
            if not (q['question_type'] == 'mcq' and int(q.get('max_choices') or 1) >= 2)
        ]
        errs = _validate_listening_quality(data)
        self.assertTrue(any('Choose TWO' in e for e in errs))

    def test_validate_flags_short_script_parts(self):
        data = _normalize_listening_payload(_sample_listening_payload(), difficulty='medium')
        data['parts'] = [
            {'part': i, 'segments': [{'voice': 'alloy', 'text': 'Too short.'}]}
            for i in range(1, 5)
        ]
        errs = _validate_listening_quality(data)
        self.assertTrue(any(e.startswith('Part ') and 'qisqa' in e for e in errs))
        self.assertTrue(any('segment' in e.lower() for e in errs))

    def test_blueprint_sample_passes_quality(self):
        data = _normalize_listening_payload(_sample_listening_payload(), difficulty='medium')
        self.assertEqual(_validate_listening_quality(data), [])
        self.assertEqual(_validate_listening_answer_grounding(data), [])

    def test_grounding_flags_missing_form_answer(self):
        data = _normalize_listening_payload(_sample_listening_payload(), difficulty='medium')
        for q in data['questions']:
            if q.get('question_type') == 'notes_completion' and int(q.get('order') or 0) == 1:
                q['correct_answers'] = list(q['correct_answers'])
                q['correct_answers'][0] = 'ZZZNOTINSCRIPT'
                break
        errs = _validate_listening_answer_grounding(data)
        self.assertTrue(any('Grounding' in e for e in errs))

    def test_count_mark_slots_multi_blank_and_matching(self):
        from core.services.listening_openai_generate import _count_listening_mark_slots
        qs = [
            {
                'question_type': 'notes_completion',
                'question_text': 'A ___ B ___ C ___',
                'correct_answers': ['a', 'b', 'c'],
            },
            {
                'question_type': 'mcq', 'max_choices': 2,
                'options': [{'letter': x, 'text': x} for x in 'abcde'],
                'correct_answers': ['b', 'c'],
            },
            {
                'question_type': 'matching_info',
                'items': [{'id': str(i), 'text': f'x{i}'} for i in range(15, 21)],
                'matching_correct': {str(i): 'a' for i in range(15, 21)},
            },
        ]
        self.assertEqual(_count_listening_mark_slots(qs), 3 + 2 + 6)

    def test_assign_timestamps_fills_missing(self):
        fields = [
            {'order': 1, 'options_json': {'part': 1}},
            {'order': 11, 'options_json': {'part': 2}, 'audio_timestamp': 100},
        ]
        _assign_timestamps(fields, {1: 0.0, 2: 80.0})
        self.assertIsNotNone(fields[0]['audio_timestamp'])
        self.assertEqual(fields[1]['audio_timestamp'], 100.0)

    def test_assign_timestamps_force_from_parts_ignores_openai(self):
        fields = [
            {'order': 1, 'options_json': {'part': 1}, 'audio_timestamp': 999},
            {'order': 11, 'options_json': {'part': 2}, 'audio_timestamp': 3},  # part 2 dan oldin
        ]
        _assign_timestamps(
            fields,
            {1: 0.0, 2: 40.0, 3: 80.0},
            total_duration=120.0,
            force_from_parts=True,
        )
        self.assertLess(fields[0]['audio_timestamp'], 40.0)
        self.assertGreaterEqual(fields[1]['audio_timestamp'], 40.0)
        self.assertLess(fields[1]['audio_timestamp'], 80.0)

    def test_normalize_autofills_part_numbers_and_rejects_empty_script(self):
        raw = _sample_listening_payload()
        for p in raw['parts']:
            p.pop('part', None)
        out = _normalize_listening_payload(raw, difficulty='medium')
        self.assertEqual(out['parts'][0]['part'], 1)
        with self.assertRaises(ValueError):
            _normalize_listening_payload(
                {'title': 'X', 'parts': [{'part': 1, 'segments': [{'text': ''}]}], 'questions': [{'order': 1, 'question_type': 'mcq', 'question_text': 'Q', 'options': ['a']}]},
                difficulty='easy',
            )

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_generate_bundle_with_mocked_tts(self, mock_json, mock_tts):
        mock_json.side_effect = _two_pass_side_effect()
        mock_tts.return_value = (FAKE_MP3, {1: 0.0, 2: 40.0, 3: 80.0, 4: 120.0}, 160.0)
        bundle = generate_one_listening_bundle(
            difficulty='medium',
            question_types=['notes_completion', 'mcq', 'short_answer', 'fill_blank'],
            with_audio=True,
        )
        self.assertTrue(bundle['audio_bytes'])
        self.assertGreaterEqual(len(bundle['question_fields']), 10)
        orders = [f['order'] for f in bundle['question_fields']]
        self.assertEqual(orders, list(range(1, len(orders) + 1)))
        # Manual parity: part/group_title/instruction yo‘q; ui stillari bor
        for f in bundle['question_fields']:
            oj = f.get('options_json') or {}
            self.assertNotIn('part', oj)
            self.assertNotIn('group_title', oj)
            self.assertNotIn('instruction', oj)
            self.assertEqual(oj.get('ui_prompt_text_style'), 'engnovate')
        # IELTS raqamlar blank/item da qoladi
        texts = ' '.join(str(f.get('question_text') or '') for f in bundle['question_fields'])
        self.assertIn('[1]', texts)
        self.assertIn('[31]', texts)
        self.assertGreaterEqual(mock_json.call_count, 2)

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_persist_creates_listening_with_audio(self, mock_json, mock_tts):
        mock_json.side_effect = _two_pass_side_effect()
        mock_tts.return_value = (FAKE_MP3, {1: 0.0, 2: 30.0, 3: 60.0, 4: 90.0}, 120.0)
        cat = Category.objects.create(name='L Gen', slug='l-gen')
        created = generate_listening_tests_with_openai(
            category=cat,
            test_count=1,
            question_types=['notes_completion', 'mcq', 'fill_blank', 'short_answer'],
            title_prefix='L — ',
            with_audio=True,
        )
        self.assertEqual(len(created), 1)
        t = created[0]
        self.assertEqual(t.test_type, 'listening')
        self.assertFalse(t.is_active)
        self.assertTrue(t.title.startswith('L — '))
        self.assertTrue(bool(t.audio_file))
        self.assertGreaterEqual(t.questions.count(), 10)
        q1 = Question.objects.get(test=t, order=1)
        self.assertEqual(q1.question_type, 'notes_completion')
        self.assertIsNone((q1.options_json or {}).get('part'))
        self.assertIsNotNone(q1.audio_timestamp)
        # TTS bilan timestamp part 1 oynasida (OpenAI 8.0 emas, force_from_parts)
        self.assertLess(q1.audio_timestamp, 30.0)
        self.assertIn('[1]', q1.question_text)  # ___ → absolute bracket
        # Qo‘lda mock kabi: order 1..N ketma-ket (IELTS 31–40 blankda)
        orders = list(
            Question.objects.filter(test=t).order_by('order').values_list('order', flat=True)
        )
        self.assertEqual(orders, list(range(1, len(orders) + 1)))
        self.assertGreaterEqual(len(orders), 10)
        q_p4 = Question.objects.filter(test=t, question_type='notes_completion').order_by('-order').first()
        self.assertIsNotNone(q_p4)
        self.assertIn('[31]', q_p4.question_text)
        self.assertIn('[40]', q_p4.question_text)
        # part saqlanmasin — ruchnoy Full Listening Mock kabi
        for q in t.questions.all():
            self.assertIsNone((q.options_json or {}).get('part'))
        types = list(
            Question.objects.filter(test=t).order_by('order').values_list('question_type', flat=True)
        )
        self.assertEqual(types[0], 'notes_completion')
        self.assertIn('mcq', types)
        self.assertIn('matching_features', types)
        # Qo‘lda mock kabi: group_title/instruction options_json da yo‘q
        for q in t.questions.all():
            oj = q.options_json or {}
            self.assertNotIn('group_title', oj)
            self.assertNotIn('instruction', oj)
            self.assertEqual(oj.get('ui_prompt_text_style'), 'engnovate')

    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_without_audio_skips_tts(self, mock_json):
        mock_json.side_effect = _two_pass_side_effect()
        cat = Category.objects.create(name='L NoAudio', slug='l-no-audio')
        created = generate_listening_tests_with_openai(
            category=cat,
            question_types=['mcq', 'notes_completion', 'fill_blank', 'short_answer'],
            with_audio=False,
        )
        self.assertEqual(len(created), 1)
        self.assertFalse(bool(created[0].audio_file))
        # Audio yo‘q: OpenAI timestamp saqlanishi mumkin
        q1 = Question.objects.get(test=created[0], order=1)
        self.assertEqual(q1.audio_timestamp, 8.0)

    @patch('core.services.listening_openai_generate._call_openai_tts')
    def test_synthesize_builds_mp3_from_segments(self, mock_tts):
        from core.services.listening_openai_generate import synthesize_listening_audio
        mock_tts.return_value = FAKE_MP3
        audio, starts, total = synthesize_listening_audio(_sample_listening_payload()['parts'])
        self.assertTrue(len(audio) >= 64)
        self.assertIn(1, starts)
        self.assertEqual(starts[1], 0.0)
        self.assertGreater(total, 0)
        self.assertTrue(mock_tts.called)

    @patch.dict('os.environ', {'OPENAI_API_KEY': ''}, clear=False)
    def test_tts_requires_api_key(self):
        from core.services.listening_openai_generate import _call_openai_tts
        with self.assertRaises(ValueError) as ctx:
            _call_openai_tts('Hello world', voice='nova')
        self.assertIn('OPENAI_API_KEY', str(ctx.exception))

    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_test_count_clamped_to_3(self, mock_json):
        mock_json.side_effect = _two_pass_side_effect()
        cat = Category.objects.create(name='L Clamp', slug='l-clamp')
        created = generate_listening_tests_with_openai(
            category=cat,
            test_count=99,
            question_types=['mcq'],
            with_audio=False,
        )
        self.assertEqual(len(created), 3)
        # Har bir test: paper + script (kamida 2); repair bo‘lmasa 6
        self.assertGreaterEqual(mock_json.call_count, 6)
        self.assertLessEqual(mock_json.call_count, 18)

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_second_failure_keeps_first(self, mock_json, mock_tts):
        # 1-test: paper + script; 2-test: paper chaqiruvida xato
        good = _two_pass_side_effect(paper=_sample_blueprint_paper(title='First L'))
        calls = {'n': 0}

        def _side(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] <= 2:
                return good(*args, **kwargs)
            raise ValueError('boom')

        mock_json.side_effect = _side
        mock_tts.return_value = (FAKE_MP3, {1: 0.0}, 10.0)
        cat = Category.objects.create(name='L Partial', slug='l-partial')
        before = Test.objects.count()
        with self.assertRaises(ValueError):
            generate_listening_tests_with_openai(
                category=cat,
                test_count=2,
                question_types=['mcq', 'notes_completion'],
                with_audio=True,
            )
        self.assertEqual(Test.objects.count(), before + 1)


@override_settings(MEDIA_ROOT='/tmp/ielts_test_media_listening')
class ListeningOpenAIDeepTests(TestCase):
    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_take_page_has_audio_and_parts(self, mock_json, mock_tts):
        mock_json.side_effect = _two_pass_side_effect()
        mock_tts.return_value = (FAKE_MP3, {1: 0.0, 2: 25.0, 3: 50.0, 4: 75.0}, 100.0)
        user = User.objects.create_user('l-reader', password='Pass12345!')
        access, _ = UserModuleAccess.objects.get_or_create(user=user)
        access.can_access_ielts = True
        access.save(update_fields=['can_access_ielts'])
        cat = Category.objects.create(name='L Take', slug='l-take')
        t = generate_listening_tests_with_openai(
            category=cat,
            question_types=['notes_completion', 'mcq', 'short_answer', 'fill_blank'],
            with_audio=True,
        )[0]
        t.is_active = True
        t.save(update_fields=['is_active'])
        client = Client()
        client.force_login(user)
        resp = client.get(reverse('core:test_take', args=[t.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'listening-layout')
        self.assertContains(resp, 'audio/mpeg')
        self.assertContains(resp, 'Part 1')
        # Qo‘lda mock uslubi: form + MCQ (+ Choose TWO), map majburiy emas
        self.assertContains(resp, 'Booking Form')
        self.assertContains(resp, 'Part 4')
        pgs = resp.context['part_groups']
        self.assertGreaterEqual(len(pgs), 2)
        # Listen From Here / part audio_start_time
        self.assertIn('audio_start_time', pgs[0])
        q1 = Question.objects.get(test=t, order=1)
        self.assertAlmostEqual(float(pgs[0]['audio_start_time']), float(q1.audio_timestamp), places=1)

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_matching_features_persists_and_scores(self, mock_json, mock_tts):
        mock_json.side_effect = _two_pass_side_effect()
        mock_tts.return_value = (FAKE_MP3, {1: 0.0, 2: 20.0, 3: 40.0, 4: 60.0}, 80.0)
        cat = Category.objects.create(name='L Match', slug='l-match')
        t = generate_listening_tests_with_openai(
            category=cat,
            question_types=['matching_features', 'notes_completion', 'mcq', 'short_answer', 'fill_blank'],
            with_audio=True,
        )[0]
        q = Question.objects.filter(test=t, question_type='matching_features').first()
        self.assertIsNotNone(q)
        # DB order ketma-ket; IELTS 27–30 items da
        self.assertEqual(q.options_json['items'][0]['num'], 27)
        self.assertEqual(q.options_json['options'][0]['letter'], 'a')
        self.assertIsInstance(q.correct_answer_json, dict)
        self.assertTrue(q.check_user_answer('{"27":"a","28":"b","29":"c","30":"d"}'))


class ListeningOpenAIFormTests(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name='LF', slug='lf-cat', is_active=True)

    def test_empty_types_defaults_to_blueprint(self):
        form = ListeningOpenAIGenerateForm(data={
            'category': self.cat.pk,
            'difficulty': 'medium',
            'test_count': 1,
            'question_types': [],
        })
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['question_types'], list(DEFAULT_LISTENING_TYPES))

    def test_valid(self):
        form = ListeningOpenAIGenerateForm(data={
            'category': self.cat.pk,
            'difficulty': 'hard',
            'test_count': 1,
            'question_types': ['mcq', 'notes_completion'],
            'with_audio': True,
        })
        self.assertTrue(form.is_valid())


class ListeningOpenAIAdminTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('ladmin', 'l@b.c', 'Pass12345!')
        self.cat = Category.objects.create(name='LA', slug='la-cat', is_active=True)
        self.client = Client()
        self.client.force_login(self.admin)
        self.url = reverse('admin:core_test_generate_listening_openai')

    def test_page_loads(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'OpenAI dan Listening yaratish')
        self.assertContains(resp, 'TTS')

    def test_changelist_link(self):
        resp = self.client.get(reverse('admin:core_test_changelist'))
        self.assertContains(resp, reverse('admin:core_test_generate_listening_openai'))

    @patch('core.admin.test_admins.generate_listening_tests_with_openai')
    def test_post_calls_service(self, mock_gen):
        mock_gen.return_value = [
            Test.objects.create(
                title='Mock L', category=self.cat, test_type='listening', is_active=False,
            )
        ]
        resp = self.client.post(self.url, {
            'category': self.cat.pk,
            'difficulty': 'easy',
            'test_count': 1,
            'question_types': ['mcq', 'notes_completion'],
            'topic_hint': 'hotel',
            'title_prefix': 'L — ',
            'with_audio': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs['difficulty'], 'easy')
        self.assertTrue(kwargs['with_audio'])
        self.assertEqual(kwargs['topic_hint'], 'hotel')

    @patch('core.admin.test_admins.generate_listening_tests_with_openai')
    def test_post_shows_error(self, mock_gen):
        mock_gen.side_effect = ValueError('OPENAI_API_KEY topilmadi')
        resp = self.client.post(self.url, {
            'category': self.cat.pk,
            'difficulty': 'medium',
            'test_count': 1,
            'question_types': ['mcq'],
            'with_audio': 'on',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'OPENAI_API_KEY')

    def test_staff_without_add_perm_redirects(self):
        staff = User.objects.create_user('lstaff', password='Pass12345!', is_staff=True)
        client = Client()
        client.force_login(staff)
        resp = client.get(self.url)
        self.assertEqual(resp.status_code, 302)

    def test_change_form_has_listening_link(self):
        t = Test.objects.create(
            title='X', category=self.cat, test_type='listening', is_active=False,
        )
        resp = self.client.get(reverse('admin:core_test_change', args=[t.pk]))
        self.assertContains(resp, reverse('admin:core_test_generate_listening_openai'))


def _real_openai_shape_rows():
    """OpenAI haqiqiy javobidan: question_type YO‘Q, qo‘lda mock ketma-ketligi."""
    rows = [
        {
            'order': 1, 'part': 1,
            'instruction': 'Complete the form below. Write ONE WORD AND/OR A NUMBER for each answer.',
            'question_text': (
                'Community Centre Booking Form\n\nExample\nName: John Smith\n\nPersonal details\n'
                'Name: [1] \nContact number: [2] \nEmail: [3] \n\nCourse details\n'
                'Course name: [4] \nStart date: [5] \nDuration: [6] weeks\n\n'
                'Additional information\nPreferred time: [7] \nSpecial requirements: [8] \n'
                'Payment method: [9] \nDiscount code: [10]'
            ),
            'correct_answers': ['Emily', '5551234', 'emily@example.com', 'Art Class', 'March 5',
                                '6', 'Evening', 'Wheelchair access', 'Credit card', 'SPRING20'],
        },
    ]
    for o in (11, 12, 13, 14, 15, 16):
        rows.append({
            'order': o, 'part': 2,
            'instruction': 'Choose the correct letter, A, B or C.',
            'question_text': f'Real OpenAI question {o}?',
            'options': [
                {'letter': 'a', 'text': 'First'}, {'letter': 'b', 'text': 'Second'},
                {'letter': 'c', 'text': 'Third'},
            ],
            'correct_answer': 'a',
        })
    for o, stem in ((17, 'Which TWO facilities matter?'), (19, 'Which TWO risks are discussed?')):
        rows.append({
            'order': o, 'part': 2,
            'instruction': 'Choose TWO letters, A-E.',
            'question_text': stem,
            'options': [
                {'letter': L, 'text': f'Option {L.upper()}'} for L in 'abcde'
            ],
            'correct_answers': ['b', 'c'],
        })
    for o in (21, 22, 23, 24, 25, 26):
        rows.append({
            'order': o, 'part': 3,
            'instruction': 'Choose the correct letter, A, B or C.',
            'question_text': f'Real OpenAI question {o}?',
            'options': [
                {'letter': 'a', 'text': 'One'}, {'letter': 'b', 'text': 'Two'}, {'letter': 'c', 'text': 'Three'},
            ],
            'correct_answer': 'b',
        })
    rows.append({
        'order': 27, 'part': 3,
        'instruction': (
            'What comment… Choose FOUR answers from the box and select the correct letter, A-F, '
            'next to Questions 27-30.'
        ),
        'items': [{'id': str(n), 'text': f'Speaker {n}'} for n in range(27, 31)],
        'headings': [{'id': L, 'text': f'Comment {L.upper()}'} for L in 'abcdef'],
        'matching_correct': {'27': 'a', '28': 'd', '29': 'c', '30': 'e'},
    })
    rows.append({
        'order': 31, 'part': 4,
        'instruction': 'Complete the notes below. Write ONE WORD ONLY for each answer.',
        'question_text': (
            'Lecture on the History of Scientific Discoveries\n\nIntroduction\n- Overview of key scientific [31] \n\n'
            'Early Discoveries\n- Focus on ancient [32] \n- Contributions of early [33] \n\n'
            'Middle Ages\n- Development of scientific [34] \n- Influence of [35] scholars\n\n'
            'Renaissance\n- Revival of [36] thought\n- Invention of the [37] \n\n'
            'Modern Era\n- Rise of [38] sciences\n- Impact of technological [39] \n\n'
            'Conclusion\n- Future [40] in scientific research'
        ),
        'correct_answers': ['discoveries', 'civilizations', 'philosophers', 'methods', 'Islamic',
                            'classical', 'telescope', 'natural', 'advancements', 'trends'],
    })
    return rows



class ListeningOpenAIRealShapeTests(TestCase):
    """OpenAI question_type yubormagan javob: real matn saqlansin, shablon yozilmasin."""

    def test_rows_without_question_type_keep_openai_text(self):
        data = _normalize_listening_payload(
            {'title': 'T', 'difficulty': 'medium', 'parts': _sample_rich_parts(),
             'questions': _real_openai_shape_rows()},
            difficulty='medium',
        )
        out = {q['order']: q for q in _ensure_listening_blueprint(data['questions'])}
        self.assertEqual(out[1]['question_type'], 'notes_completion')
        self.assertIn('Community Centre Booking Form', out[1]['question_text'])
        self.assertEqual(out[11]['question_type'], 'mcq')
        self.assertEqual(out[11]['question_text'], 'Real OpenAI question 11?')
        self.assertEqual(out[15]['question_type'], 'mcq')
        self.assertEqual(out[17]['max_choices'], 2)
        self.assertEqual(out[27]['question_type'], 'matching_features')
        self.assertIn('Lecture on the History of Scientific Discoveries', out[31]['question_text'])
        self.assertEqual(out[21]['question_type'], 'mcq')
        self.assertEqual(int(out[21].get('max_choices') or 1), 1)
        blob = ' '.join(str(q.get('question_text') or '') for q in out.values())
        self.assertNotIn('What does the speaker say in question', blob)
        self.assertNotIn('Community Centre — Booking Form', blob)
        self.assertNotIn('Finding 27', str(out[27].get('items')))

    def test_complete_openai_shape_has_no_gap_errors(self):
        data = _normalize_listening_payload(
            {'title': 'T', 'difficulty': 'medium', 'parts': _sample_rich_parts(),
             'questions': _real_openai_shape_rows()},
            difficulty='medium',
        )
        self.assertEqual(_listening_scaffold_gap_errors(data['questions']), [])

    def test_thin_paper_reports_missing_blocks(self):
        data = _normalize_listening_payload(
            {'title': 'T', 'difficulty': 'medium', 'parts': _sample_rich_parts(),
             'questions': [q for q in _real_openai_shape_rows() if q['order'] == 31]},
            difficulty='medium',
        )
        errs = _listening_scaffold_gap_errors(data['questions'])
        self.assertEqual(len(errs), 1)
        self.assertIn('Form 1–10', errs[0])
        self.assertIn('MCQ 11–16', errs[0])
        self.assertIn('Matching 27–30', errs[0])
        self.assertNotIn('Notes 31–40', errs[0])

    def test_dict_options_and_matching_maps_normalize(self):
        rows = _enrich_listening_questions([
            {
                'order': 11, 'question_type': 'mcq',
                'question_text': 'Stem?',
                'options': {'a': 'One', 'b': 'Two', 'c': 'Three'},
                'correct_answer': 'b',
            },
            {
                'order': 27, 'question_type': 'matching_features',
                'question_text': 'Match',
                'items': {'27': 'A', '28': 'B', '29': 'C', '30': 'D'},
                'headings': {'A': 'Comment A', 'B': 'Comment B', 'C': 'Comment C',
                             'D': 'Comment D', 'E': 'Comment E', 'F': 'Comment F'},
                'matching_correct': {'27': 'B', '28': 'A', '29': 'D', '30': 'F'},
            },
        ])
        self.assertEqual(
            rows[0]['options'],
            [{'letter': 'a', 'text': 'One'}, {'letter': 'b', 'text': 'Two'}, {'letter': 'c', 'text': 'Three'}],
        )
        self.assertEqual(rows[1]['items'][0], {'id': '27', 'text': 'A'})
        self.assertEqual(rows[1]['headings'][0]['id'], 'a')
        self.assertEqual(rows[1]['matching_correct']['27'], 'b')

    def test_infers_question_type_from_structure(self):
        rows = _enrich_listening_questions([
            {'order': 12, 'options': [{'letter': 'a', 'text': 'x'}, {'letter': 'b', 'text': 'y'}]},
            {'order': 15, 'items': [{'id': '15', 'text': 'A'}], 'headings': [{'id': 'a', 'text': 'A'}]},
            {'order': 27, 'items': [{'id': '27', 'text': 'A'}], 'matching_correct': {'27': 'a'}},
            {'order': 31, 'question_text': 'Notes [31] and [32]', 'correct_answers': ['a', 'b']},
        ])
        types = {r['order']: r['question_type'] for r in rows}
        self.assertEqual(types, {12: 'mcq', 15: 'matching_info', 27: 'matching_features', 31: 'notes_completion'})

    def test_nested_mcq_block_is_flattened_to_orders(self):
        nested = {
            'order': 11, 'part': 2, 'group_title': 'Questions 11-14',
            'instruction': 'Choose the correct letter, A, B or C.',
            'questions': [
                {
                    'stem': f'Stem {i}?',
                    'options': [{'letter': 'a', 'text': 'A1'}, {'letter': 'b', 'text': 'B1'},
                                {'letter': 'c', 'text': 'C1'}],
                    'correct_answer': 'a',
                }
                for i in range(4)
            ],
        }
        out = _flatten_nested_listening_questions([nested])
        self.assertEqual([r['order'] for r in out], [11, 12, 13, 14])
        self.assertEqual(out[0]['question_text'], 'Stem 0?')
        self.assertEqual(out[3]['group_title'], 'Questions 11-14')
        self.assertTrue(all('questions' not in r for r in out))

    def test_marker_followed_by_underscores_counts_once(self):
        rows = _enrich_listening_questions([{
            'order': 1, 'question_type': 'notes_completion',
            'question_text': 'Name: [1] ________ Smith\nEmail: [2] ______',
            'correct_answers': ['John', 'x'],
        }])
        self.assertEqual(rows[0]['question_text'], 'Name: [1] Smith\nEmail: [2]')

    def test_nested_and_underscore_output_passes_quality(self):
        rows = _real_openai_shape_rows()
        rows[0]['question_text'] = rows[0]['question_text'].replace('[1] ', '[1] ________ ')
        mcq = [r for r in rows if r['order'] in (11, 12, 13, 14)]
        rows = [r for r in rows if r['order'] not in (11, 12, 13, 14)]
        rows.append({
            'order': 11, 'part': 2, 'group_title': 'Questions 11-14',
            'instruction': 'Choose the correct letter, A, B or C.',
            'questions': [
                {'stem': r['question_text'], 'options': r['options'], 'correct_answer': r['correct_answer']}
                for r in mcq
            ],
        })
        data = _normalize_listening_payload(
            {'title': 'T', 'difficulty': 'medium', 'parts': _sample_rich_parts(), 'questions': rows},
            difficulty='medium',
        )
        self.assertEqual(_listening_scaffold_gap_errors(data['questions']), [])
        filled = _ensure_listening_blueprint(data['questions'])
        quality = [
            e for e in _validate_listening_quality({**data, 'questions': filled, 'parts': [
                {'part': i, 'segments': [{'text': 'x' * 500} for _ in range(12)]} for i in range(1, 5)
            ]})
            if not e.startswith('Part ')
        ]
        self.assertEqual(quality, [])
        orders = sorted(q['order'] for q in filled)
        self.assertEqual(
            orders,
            [1, 11, 12, 13, 14, 15, 16, 17, 19, 21, 22, 23, 24, 25, 26, 27, 31],
        )

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_generate_refuses_placeholder_fill(self, mock_json, mock_tts):
        thin = {
            'title': 'Thin', 'difficulty': 'medium', 'parts': _sample_rich_parts(),
            'questions': [q for q in _real_openai_shape_rows() if q['order'] == 31],
        }
        mock_json.side_effect = lambda *a, **k: dict(thin)
        with self.assertRaises(ValueError) as ctx:
            generate_one_listening_bundle(difficulty='medium', with_audio=False)
        self.assertIn('OpenAI savol bloklarini', str(ctx.exception))
        self.assertEqual(mock_json.call_count, 3)
        mock_tts.assert_not_called()
