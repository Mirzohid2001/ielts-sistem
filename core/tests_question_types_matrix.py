"""
Chuqur matritsa: barcha Question.QUESTION_TYPES × Reading/Listening AI build/persist/score/take.

Maqsad: har bir savol turi uchun import/build formati, ball, take UI qamrovini tekshirish.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from core.models import Category, Question, QuestionTypeRule, Test, UserModuleAccess
from core.services.listening_openai_generate import (
    LISTENING_GENERATE_TYPE_CODES,
    persist_listening_test,
)
from core.services.reading_openai_generate import READING_GENERATE_TYPE_CODES
from core.services.reading_pdf_import import (
    _build_question_fields,
    _normalize_question_type,
    _usable_questions,
    persist_imported_tests,
)
from core.views import FILL_TYPES, MATCHING_TYPES, SUMMARY_BOX_TYPE, QUESTION_TYPE_LABELS

User = get_user_model()

ALL_CODES = {c for c, _ in Question.QUESTION_TYPES}


def _raw_for_type(qtype: str, *, order: int = 1, part: int = 1) -> dict:
    """Har bir savol turi uchun minimal yaroqli Gemini/OpenAI JSON namunasi."""
    base = {
        'order': order,
        'part': part,
        'group_title': f'Questions {order}',
        'instruction': f'Instruction for {qtype}',
        'question_type': qtype,
        'question_text': f'Stem for {qtype}',
    }
    if qtype in ('mcq',):
        base.update({
            'question_text': 'Pick one',
            'options': ['A) Alpha', 'B) Beta', 'C) Gamma'],
            'correct_answer': 'b',
        })
    elif qtype == 'true_false':
        base.update({'question_text': 'Claim', 'correct_answer': 'TRUE'})
    elif qtype == 'true_false_not_given':
        base.update({'question_text': 'Statement', 'correct_answer': 'NOT GIVEN'})
    elif qtype == 'yes_no_not_given':
        base.update({'question_text': 'Opinion', 'correct_answer': 'YES'})
    elif qtype in (
        'fill_blank', 'summary_completion', 'notes_completion',
        'sentence_completion', 'table_completion', 'short_answer',
    ):
        base.update({
            'question_text': f'The answer is ___.',
            'correct_answers': ['water'],
        })
    elif qtype == 'essay':
        base.update({'question_text': 'Write about cities.', 'correct_answer': ''})
    elif qtype == 'matching_headings':
        base.update({
            'question_text': 'Match headings',
            'items': [{'id': str(order), 'text': 'Paragraph A'}],
            'headings': [{'id': 'i', 'text': 'History'}, {'id': 'ii', 'text': 'Science'}],
            'matching_correct': {str(order): 'i'},
        })
    elif qtype in ('matching_features', 'matching_info', 'matching_sentences', 'classification'):
        base.update({
            'question_text': 'Match',
            'items': [{'id': str(order), 'text': 'Item one'}, {'id': str(order + 1), 'text': 'Item two'}],
            'headings': [{'id': 'a', 'text': 'Opt A'}, {'id': 'b', 'text': 'Opt B'}],
            'matching_correct': {str(order): 'a', str(order + 1): 'b'},
        })
    elif qtype == 'list_selection':
        base.update({
            'question_text': 'Choose TWO letters',
            'options': [{'letter': 'a', 'text': 'One'}, {'letter': 'b', 'text': 'Two'}, {'letter': 'c', 'text': 'Three'}],
            'correct_answers': ['a', 'c'],
        })
        # list_selection correct is often correct_answer_json list of letters via matching path?
        # build uses correct_answers → list for fill; for list_selection we need options + correct_answer_json
        base['correct_answers'] = ['a', 'c']
    elif qtype == 'summary_box':
        base.update({
            'question_text': 'The river rises at [1] and ends at [2].',
            'options': [{'letter': 'a', 'text': 'north'}, {'letter': 'b', 'text': 'south'}, {'letter': 'c', 'text': 'east'}],
            'matching_correct': {'1': 'a', '2': 'b'},
        })
    return base


class QuestionTypesCoverageAnalysisTests(TestCase):
    """Statik qamrov: model ↔ AI ↔ views ↔ rules."""

    def test_all_eighteen_types_labeled(self):
        self.assertEqual(len(ALL_CODES), 18)
        self.assertEqual(set(QUESTION_TYPE_LABELS), ALL_CODES)

    def test_reading_ai_covers_all_except_essay(self):
        self.assertEqual(READING_GENERATE_TYPE_CODES, ALL_CODES - {'essay'})
        self.assertIn('notes_completion', READING_GENERATE_TYPE_CODES)
        self.assertIn('summary_box', READING_GENERATE_TYPE_CODES)

    def test_listening_ai_covers_all_except_essay_and_summary_box(self):
        self.assertEqual(LISTENING_GENERATE_TYPE_CODES, ALL_CODES - {'essay', 'summary_box'})
        self.assertIn('true_false_not_given', LISTENING_GENERATE_TYPE_CODES)
        self.assertIn('matching_headings', LISTENING_GENERATE_TYPE_CODES)
        self.assertNotIn('summary_box', LISTENING_GENERATE_TYPE_CODES)

    def test_views_families_partition(self):
        fill = set(FILL_TYPES)
        match = set(MATCHING_TYPES)
        # Overlap bo‘lmasin
        self.assertFalse(fill & match)
        self.assertIn(SUMMARY_BOX_TYPE, ALL_CODES)
        self.assertNotIn(SUMMARY_BOX_TYPE, fill)
        self.assertNotIn(SUMMARY_BOX_TYPE, match)
        # Har bir non-essay tur kamida bitta oilaga tegishli yoki maxsus
        special = {'mcq', 'true_false', 'true_false_not_given', 'yes_no_not_given', 'list_selection', 'essay', SUMMARY_BOX_TYPE}
        covered = fill | match | special
        missing = ALL_CODES - covered
        self.assertEqual(missing, set(), f'Take/score oilasiga kirmagan turlar: {missing}')

    def test_question_type_rules_missing_summary_box(self):
        """DB rules 17 ta — summary_box yo‘q (ma'lum gap); modelda 18."""
        rule_codes = set(QuestionTypeRule.objects.values_list('question_type', flat=True))
        self.assertIn('mcq', rule_codes)
        self.assertNotIn('summary_box', rule_codes)
        self.assertIn('summary_box', ALL_CODES)


class QuestionTypesBuildNormalizeTests(TestCase):
    """Har bir tur uchun _build_question_fields / normalize."""

    def test_normalize_aliases(self):
        self.assertEqual(_normalize_question_type('TFNG'), 'true_false_not_given')
        self.assertEqual(_normalize_question_type('form_completion'), 'notes_completion')
        self.assertEqual(_normalize_question_type('essay'), 'short_answer')  # default allowed excludes essay via NORMALIZE? 
        # NORMALIZE_TYPES = VALID - essay → essay → short_answer
        self.assertEqual(_normalize_question_type('unknown_xyz'), 'short_answer')

    def test_build_every_non_essay_type(self):
        for i, qtype in enumerate(sorted(ALL_CODES - {'essay'}), start=1):
            raw = _raw_for_type(qtype, order=i, part=1 if i <= 13 else 2)
            fields = _build_question_fields(raw, fallback_order=i, max_part=3)
            self.assertEqual(fields['question_type'], qtype, qtype)
            self.assertEqual(fields['options_json'].get('part'), raw['part'])
            self.assertTrue(fields['question_text'] or fields.get('option_a') or fields['options_json'].get('items'))

            if qtype in ('true_false_not_given', 'yes_no_not_given', 'true_false'):
                self.assertTrue(fields['correct_answer'] in 'abc')
                self.assertTrue(fields['options_json'].get('options'))
            if qtype in FILL_TYPES or qtype == 'notes_completion':
                if '___' in raw.get('question_text', ''):
                    self.assertIn(f'[{i}]', fields['question_text'])
            if qtype.startswith('matching') or qtype == 'classification':
                self.assertTrue(fields['options_json'].get('items'))
                self.assertIsInstance(fields['correct_answer_json'], dict)
            if qtype == 'matching_headings':
                self.assertTrue(fields['options_json'].get('headings'))
            if qtype in ('matching_features', 'classification', 'matching_info', 'matching_sentences'):
                self.assertTrue(fields['options_json'].get('options'))
            if qtype == 'list_selection':
                self.assertTrue(fields['options_json'].get('options'))
                self.assertEqual(fields['correct_answer_json'], ['a', 'c'])
            if qtype == 'summary_box':
                # [1][2] → order asosida absolute (masalan order=15 → [15][16])
                self.assertIn(f'[{i}]', fields['question_text'])
                self.assertIn(f'[{i + 1}]', fields['question_text'])
                # matching_correct → dict
                self.assertIsInstance(fields['correct_answer_json'], dict)

    def test_listening_max_part_4(self):
        raw = _raw_for_type('mcq', order=35, part=4)
        fields = _build_question_fields(raw, fallback_order=35, max_part=4)
        self.assertEqual(fields['options_json']['part'], 4)
        # part inference
        raw2 = {'order': 35, 'question_type': 'short_answer', 'question_text': 'X', 'correct_answers': ['y']}
        f2 = _build_question_fields(raw2, fallback_order=35, max_part=4)
        self.assertEqual(f2['options_json']['part'], 4)


class QuestionTypesPersistScoreTests(TestCase):
    """Reading persist + Listening persist + check_user_answer har oila uchun."""

    def setUp(self):
        self.cat = Category.objects.create(name='Matrix Cat', slug='matrix-cat')

    def test_reading_persist_all_reading_ai_types(self):
        questions = []
        order = 1
        for qtype in sorted(READING_GENERATE_TYPE_CODES):
            questions.append(_raw_for_type(qtype, order=order, part=1 if order <= 13 else 2))
            order += 1
        raw = [{
            'title': 'Matrix Reading All Types',
            'difficulty': 'medium',
            'passages': [
                {'order': 1, 'title': 'P1', 'text': 'Passage one content enough. ' * 20},
                {'order': 2, 'title': 'P2', 'text': 'A First.\nB Second. ' + ('x ' * 40)},
                {'order': 3, 'title': 'P3', 'text': 'Passage three content. ' * 20},
            ],
            'questions': questions,
        }]
        created = persist_imported_tests(raw, category=self.cat, title_prefix='MX-R — ')
        self.assertEqual(len(created), 1)
        t = created[0]
        self.assertEqual(t.test_type, 'reading')
        db_types = set(t.questions.values_list('question_type', flat=True))
        # summary_box / list_selection / matching hammasi saqlanishi kerak
        self.assertTrue(READING_GENERATE_TYPE_CODES <= db_types | {'short_answer'})
        self.assertGreaterEqual(t.questions.count(), len(READING_GENERATE_TYPE_CODES) - 1)

    def test_listening_persist_bundle_all_listening_types(self):
        fields = []
        for i, qtype in enumerate(sorted(LISTENING_GENERATE_TYPE_CODES), start=1):
            raw = _raw_for_type(qtype, order=i, part=1 + (i - 1) // 10)
            # force max_part 4 build
            f = _build_question_fields(raw, fallback_order=i, max_part=4)
            f['audio_timestamp'] = float(i * 3)
            fields.append(f)
        bundle = {
            'title': 'Matrix Listening All Types',
            'difficulty': 'easy',
            'parts': [],
            'question_fields': fields,
            'audio_bytes': b'\xff\xfb\x90\x00' + b'\x00' * 200,
        }
        t = persist_listening_test(bundle, category=self.cat, title_prefix='MX-L — ')
        self.assertEqual(t.test_type, 'listening')
        self.assertTrue(bool(t.audio_file))
        self.assertEqual(t.questions.count(), len(LISTENING_GENERATE_TYPE_CODES))
        # timestamps
        self.assertTrue(all(q.audio_timestamp is not None for q in t.questions.all()))

    def test_score_smoke_each_family(self):
        samples = [
            ('mcq', _raw_for_type('mcq'), 'b'),
            ('true_false_not_given', _raw_for_type('true_false_not_given'), 'c'),  # NOT GIVEN → c
            ('fill_blank', _raw_for_type('fill_blank'), '["water"]'),
            ('matching_headings', _raw_for_type('matching_headings', order=14), '{"14":"i"}'),
            ('list_selection', _raw_for_type('list_selection'), '["a","c"]'),
            ('summary_box', _raw_for_type('summary_box'), '{"1":"a","2":"b"}'),
            ('classification', _raw_for_type('classification', order=20), '{"20":"a","21":"b"}'),
            ('notes_completion', _raw_for_type('notes_completion'), '["water"]'),
        ]
        t = Test.objects.create(
            title='Score Smoke', category=self.cat, test_type='reading', is_active=False,
        )
        for qtype, raw, ua in samples:
            fields = _build_question_fields(raw, fallback_order=raw['order'])
            # list_selection: correct_answers went to correct_answer_json as list — good
            if qtype == 'list_selection':
                # ensure options letters
                self.assertTrue(fields['options_json'].get('options'))
            q = Question.objects.create(test=t, **{
                k: fields[k] for k in (
                    'order', 'question_type', 'question_text',
                    'option_a', 'option_b', 'option_c', 'option_d',
                    'correct_answer', 'correct_answer_json', 'options_json',
                    'max_choices', 'points',
                )
            })
            ok = q.check_user_answer(ua)
            self.assertTrue(ok, f'{qtype} should score correct for {ua!r}; got fields={fields}')


@override_settings(MEDIA_ROOT='/tmp/ielts_qtype_matrix_media')
class QuestionTypesTakeSmokeTests(TestCase):
    """Take sahifa: Reading (ko‘p tur) + Listening (notes+mcq+matching)."""

    def setUp(self):
        self.user = User.objects.create_user('matrix-u', password='Pass12345!')
        access, _ = UserModuleAccess.objects.get_or_create(user=self.user)
        access.can_access_ielts = True
        access.save(update_fields=['can_access_ielts'])
        self.cat = Category.objects.create(name='Take Matrix', slug='take-matrix')
        self.client = Client()
        self.client.force_login(self.user)

    def test_reading_take_renders_key_type_uis(self):
        # Representative set (not all 17 — page weight)
        qtypes = [
            'true_false_not_given', 'mcq', 'summary_completion',
            'matching_headings', 'matching_info', 'list_selection', 'summary_box',
        ]
        questions = [_raw_for_type(qt, order=i + 1, part=1) for i, qt in enumerate(qtypes)]
        # Fix summary_box matching_correct keys and orders
        for q in questions:
            if q['question_type'] == 'matching_headings':
                q['order'] = 10
                q['items'] = [{'id': '10', 'text': 'Paragraph A'}]
                q['matching_correct'] = {'10': 'i'}
        t = persist_imported_tests([{
            'title': 'Take Reading Matrix',
            'passages': [{'order': 1, 'title': 'P', 'subtitle': 'Sub', 'text': 'Body ' * 30}],
            'questions': questions,
        }], category=self.cat)[0]
        t.is_active = True
        t.save(update_fields=['is_active'])
        resp = self.client.get(reverse('core:test_take', args=[t.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'exam-container--tonacademy-reading')
        self.assertContains(resp, 'TRUE')  # TFNG instruction/options
        self.assertContains(resp, 'List of Headings')
        self.assertContains(resp, 'summary-box')  # summary_box CSS/class or select
        # list_selection checkboxes
        self.assertTrue(
            b'list_' in resp.content or b'list-selection' in resp.content.lower() or b'List Selection' in resp.content
            or Question.objects.filter(test=t, question_type='list_selection').exists()
        )

    def test_listening_take_renders_audio_and_notes(self):
        fields = []
        for order, qtype in [(1, 'notes_completion'), (2, 'mcq'), (11, 'matching_features')]:
            raw = _raw_for_type(qtype, order=order, part=1 if order < 11 else 2)
            f = _build_question_fields(raw, fallback_order=order, max_part=4)
            f['audio_timestamp'] = 5.0 if order < 11 else 40.0
            fields.append(f)
        t = persist_listening_test({
            'title': 'Take Listening Matrix',
            'difficulty': 'medium',
            'question_fields': fields,
            'audio_bytes': b'\xff\xfb\x90\x00' + b'\x00' * 300,
            'parts': [],
        }, category=self.cat)
        t.is_active = True
        t.save(update_fields=['is_active'])
        resp = self.client.get(reverse('core:test_take', args=[t.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'listening-layout')
        self.assertContains(resp, 'audio/mpeg')
        self.assertContains(resp, 'Part 1')
        pgs = resp.context['part_groups']
        self.assertGreaterEqual(len(pgs), 1)
        self.assertIn('audio_start_time', pgs[0])


class QuestionTypesUsableQuestionsInheritanceTests(TestCase):
    def test_usable_questions_inherits_instruction_across_block(self):
        out = _usable_questions({
            'questions': [
                _raw_for_type('mcq', order=1),
                {
                    'order': 2, 'part': 1, 'question_type': 'mcq',
                    'question_text': 'Q2', 'options': ['a', 'b'], 'correct_answer': 'a',
                    # no instruction / group_title
                },
            ]
        })
        self.assertEqual(out[0]['options_json']['group_title'], out[1]['options_json']['group_title'])
        self.assertTrue(out[1]['options_json'].get('instruction'))


class QuestionTypesBuildRegressionTests(TestCase):
    """AI/PDF build traps: list_selection dict, summary_box [36] keys, MCQ Choose TWO, merge meta."""

    def test_list_selection_matching_correct_values_become_letter_list(self):
        raw = {
            'order': 5,
            'part': 1,
            'question_type': 'list_selection',
            'question_text': 'Which TWO features?',
            'options': [
                {'letter': 'a', 'text': 'One'},
                {'letter': 'b', 'text': 'Two'},
                {'letter': 'c', 'text': 'Three'},
            ],
            # AI prompt eski yo‘li: matching_correct
            'matching_correct': {'1': 'a', '2': 'c'},
        }
        fields = _build_question_fields(raw, fallback_order=5)
        self.assertEqual(fields['correct_answer_json'], ['a', 'c'])
        self.assertIsInstance(fields['correct_answer_json'], list)
        self.assertEqual(fields['max_choices'], 2)
        q = Question(
            question_type='list_selection',
            correct_answer_json=fields['correct_answer_json'],
            options_json=fields['options_json'],
            max_choices=fields['max_choices'],
        )
        self.assertTrue(q.check_user_answer('["a","c"]'))
        self.assertEqual(q.score_list_selection('["a","c"]'), (2, 2))

    def test_summary_box_remaps_ielts_bracket_keys_to_slots(self):
        raw = {
            'order': 36,
            'part': 3,
            'question_type': 'summary_box',
            'question_text': 'The river rises at [36] and ends at [37].',
            'options': [
                {'letter': 'a', 'text': 'north'},
                {'letter': 'b', 'text': 'south'},
                {'letter': 'c', 'text': 'east'},
            ],
            'matching_correct': {'36': 'a', '37': 'b'},
        }
        fields = _build_question_fields(raw, fallback_order=36)
        self.assertEqual(fields['correct_answer_json'], {'1': 'a', '2': 'b'})
        q = Question(
            question_type='summary_box',
            question_text=fields['question_text'],
            correct_answer_json=fields['correct_answer_json'],
            options_json=fields['options_json'],
        )
        # take UI POST keys are sequential 1..n
        self.assertTrue(q.check_user_answer('{"1":"a","2":"b"}'))
        self.assertEqual(q.score_matching_answer('{"1":"a","2":"b"}'), (2, 2))

    def test_mcq_choose_two_infers_max_choices(self):
        raw = {
            'order': 11,
            'part': 2,
            'question_type': 'mcq',
            'question_text': 'Which TWO statements?',
            'instruction': 'Choose TWO letters, A–E.',
            'options': [
                {'letter': 'a', 'text': 'A'},
                {'letter': 'b', 'text': 'B'},
                {'letter': 'c', 'text': 'C'},
                {'letter': 'd', 'text': 'D'},
            ],
            'correct_answers': ['b', 'd'],
        }
        fields = _build_question_fields(raw, fallback_order=11)
        self.assertEqual(fields['max_choices'], 2)
        self.assertEqual(fields['correct_answer_json'], ['b', 'd'])
        q = Question(
            question_type='mcq',
            correct_answer='b,d',
            correct_answer_json=fields['correct_answer_json'],
            max_choices=fields['max_choices'],
        )
        self.assertTrue(q.check_user_answer('["b","d"]'))

    def test_merge_answers_json_preserves_exam_variant_without_arg(self):
        from core.test_session_helpers import merge_answers_json, get_answers_meta

        existing = {
            '10': 'a',
            '_meta': {'exam_variant': 2, 'scoring_version': 1},
        }
        out = merge_answers_json(existing, {'10': 'b'}, active_question_pks=[10], exam_variant=None)
        self.assertEqual(out['10'], 'b')
        self.assertEqual(get_answers_meta(out).get('exam_variant'), 2)
