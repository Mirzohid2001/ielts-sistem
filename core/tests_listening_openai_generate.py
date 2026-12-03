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
    _flatten_segments,
    _normalize_listening_payload,
    _normalize_voice,
    _part_from_order,
    _validate_listening_quality,
    generate_listening_tests_with_openai,
    generate_one_listening_bundle,
)
from core.services.reading_pdf_import import _normalize_question_type

User = get_user_model()

# Minimal fake mp3 header-ish bytes
FAKE_MP3 = b'\xff\xfb\x90\x00' + b'\x00' * 200


def _sample_listening_payload(**overrides):
    data = {
        'title': 'AI Hotel Listening',
        'difficulty': 'medium',
        'parts': [
            {
                'part': 1,
                'title': 'Section 1',
                'segments': [
                    {'voice': 'alloy', 'role': 'narrator', 'text': 'You will hear a conversation.', 'pause_after': 0.8},
                    {'voice': 'nova', 'role': 'woman', 'text': 'Good morning, I need a room for two nights.', 'pause_after': 0.4},
                    {'voice': 'onyx', 'role': 'man', 'text': 'Certainly. May I have your name? It is Parker.', 'pause_after': 0.4},
                ],
            },
            {
                'part': 2,
                'segments': [
                    {'voice': 'fable', 'text': 'Welcome to the campus tour. The library opens at nine.', 'pause_after': 0.5},
                ],
            },
            {
                'part': 3,
                'segments': [
                    {'voice': 'nova', 'text': 'I think the study shows a clear trend.', 'pause_after': 0.3},
                    {'voice': 'echo', 'text': 'Yes, especially in urban areas.', 'pause_after': 0.3},
                ],
            },
            {
                'part': 4,
                'segments': [
                    {'voice': 'onyx', 'text': 'Today we examine glacial retreat and its effects on rivers.', 'pause_after': 0.5},
                ],
            },
        ],
        'questions': [
            {
                'order': 1, 'part': 1, 'group_title': 'Questions 1-2',
                'instruction': 'ONE WORD AND/OR A NUMBER',
                'question_type': 'notes_completion',
                'question_text': 'Name: ___',
                'correct_answers': ['Parker'],
                'audio_timestamp': 8.0,
            },
            {
                'order': 2, 'part': 1, 'group_title': 'Questions 1-2',
                'question_type': 'notes_completion',
                'question_text': 'Nights: ___',
                'correct_answers': ['two'],
            },
            {
                'order': 11, 'part': 2, 'group_title': 'Questions 11',
                'question_type': 'mcq',
                'question_text': 'Library opens at?',
                'options': ['A) 8', 'B) 9', 'C) 10'],
                'correct_answer': 'b',
            },
            {
                'order': 21, 'part': 3, 'group_title': 'Questions 21',
                'question_type': 'short_answer',
                'question_text': 'Where is the trend strongest?',
                'correct_answers': ['urban areas'],
            },
            {
                'order': 31, 'part': 4, 'group_title': 'Questions 31',
                'question_type': 'fill_blank',
                'question_text': 'Topic: glacial ___',
                'correct_answers': ['retreat'],
            },
        ],
    }
    data.update(overrides)
    return data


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

    def test_validate_flags_mcq_without_options(self):
        data = _normalize_listening_payload(_sample_listening_payload(), difficulty='medium')
        # break MCQ options
        for q in data['questions']:
            if q['question_type'] == 'mcq':
                q['options'] = []
        errs = _validate_listening_quality(data)
        self.assertTrue(any('MCQ' in e for e in errs))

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
        mock_json.return_value = _sample_listening_payload()
        mock_tts.return_value = (FAKE_MP3, {1: 0.0, 2: 40.0, 3: 80.0, 4: 120.0}, 160.0)
        bundle = generate_one_listening_bundle(
            difficulty='medium',
            question_types=['notes_completion', 'mcq', 'short_answer', 'fill_blank'],
            with_audio=True,
        )
        self.assertTrue(bundle['audio_bytes'])
        self.assertGreaterEqual(len(bundle['question_fields']), 4)
        parts = {f['options_json']['part'] for f in bundle['question_fields']}
        self.assertTrue(parts >= {1, 2, 3, 4} or 4 in parts or 1 in parts)

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_persist_creates_listening_with_audio(self, mock_json, mock_tts):
        mock_json.return_value = _sample_listening_payload()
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
        self.assertGreaterEqual(t.questions.count(), 4)
        q1 = Question.objects.get(test=t, order=1)
        self.assertEqual(q1.question_type, 'notes_completion')
        self.assertEqual(q1.options_json.get('part'), 1)
        self.assertIsNotNone(q1.audio_timestamp)
        # TTS bilan timestamp part 1 oynasida (OpenAI 8.0 emas, force_from_parts)
        self.assertLess(q1.audio_timestamp, 30.0)
        self.assertIn('[1]', q1.question_text)  # ___ → bracket

    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_without_audio_skips_tts(self, mock_json):
        mock_json.return_value = _sample_listening_payload()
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
        mock_json.return_value = _sample_listening_payload()
        cat = Category.objects.create(name='L Clamp', slug='l-clamp')
        created = generate_listening_tests_with_openai(
            category=cat,
            test_count=99,
            question_types=['mcq'],
            with_audio=False,
        )
        self.assertEqual(len(created), 3)
        # Har bir test: asosiy + ixtiyoriy quality-repair chaqiruvi
        self.assertGreaterEqual(mock_json.call_count, 3)
        self.assertLessEqual(mock_json.call_count, 6)

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_second_failure_keeps_first(self, mock_json, mock_tts):
        # 1-test: draft + repair; 2-test: asosiy chaqiruvda xato
        mock_json.side_effect = [
            _sample_listening_payload(title='First L'),
            _sample_listening_payload(title='First L repair'),
            ValueError('boom'),
        ]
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
        mock_json.return_value = _sample_listening_payload()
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
        pgs = resp.context['part_groups']
        self.assertGreaterEqual(len(pgs), 2)
        # Listen From Here / part audio_start_time
        self.assertIn('audio_start_time', pgs[0])
        q1 = Question.objects.get(test=t, order=1)
        self.assertAlmostEqual(float(pgs[0]['audio_start_time']), float(q1.audio_timestamp), places=1)

    @patch('core.services.listening_openai_generate.synthesize_listening_audio')
    @patch('core.services.listening_openai_generate._call_openai_json')
    def test_matching_features_persists_and_scores(self, mock_json, mock_tts):
        payload = _sample_listening_payload()
        payload['questions'].append({
            'order': 22, 'part': 3, 'group_title': 'Questions 22-23',
            'question_type': 'matching_features',
            'question_text': 'Match the speaker',
            'items': [{'id': '22', 'text': 'Speaker A view'}, {'id': '23', 'text': 'Speaker B view'}],
            'headings': [{'id': 'a', 'text': 'Optimistic'}, {'id': 'b', 'text': 'Cautious'}],
            'matching_correct': {'22': 'a', '23': 'b'},
        })
        mock_json.return_value = payload
        mock_tts.return_value = (FAKE_MP3, {1: 0.0, 2: 20.0, 3: 40.0, 4: 60.0}, 80.0)
        cat = Category.objects.create(name='L Match', slug='l-match')
        t = generate_listening_tests_with_openai(
            category=cat,
            question_types=['matching_features', 'notes_completion', 'mcq', 'short_answer', 'fill_blank'],
            with_audio=True,
        )[0]
        q = Question.objects.get(test=t, order=22)
        self.assertEqual(q.question_type, 'matching_features')
        self.assertEqual(q.options_json['items'][0]['num'], 22)
        self.assertEqual(q.options_json['options'][0]['letter'], 'a')
        self.assertIsInstance(q.correct_answer_json, dict)
        self.assertTrue(q.check_user_answer('{"22":"a","23":"b"}'))


class ListeningOpenAIFormTests(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name='LF', slug='lf-cat', is_active=True)

    def test_requires_types(self):
        form = ListeningOpenAIGenerateForm(data={
            'category': self.cat.pk,
            'difficulty': 'medium',
            'test_count': 1,
            'question_types': [],
        })
        self.assertFalse(form.is_valid())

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
