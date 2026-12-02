"""OpenAI Reading generate: service + admin (API mocked)."""
import json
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
    _normalize_raw_test,
    _openai_model,
    _unwrap_test_object,
    generate_one_reading_test_dict,
    generate_reading_tests_with_openai,
)

User = get_user_model()


def _sample_openai_payload(**overrides):
    data = {
        'title': 'AI Climate Reading',
        'difficulty': 'medium',
        'passages': [
            {
                'order': 1,
                'title': 'Rising Seas',
                'subtitle': 'Coastal change',
                'text': 'A long academic passage about coastal flooding and barriers. ' * 8,
            },
            {
                'order': 2,
                'title': 'Slime Mould',
                'text': 'A First idea.\nB Second idea.\nC Third idea. ' + ('More text. ' * 40),
            },
            {
                'order': 3,
                'title': 'Urban Design',
                'text': 'Passage three about cities and transport planning. ' * 10,
            },
        ],
        'questions': [
            {
                'order': 1,
                'part': 1,
                'group_title': 'Questions 1-2',
                'instruction': 'TRUE/FALSE/NOT GIVEN',
                'question_type': 'true_false_not_given',
                'question_text': 'Floods increased after 1950.',
                'correct_answer': 'TRUE',
            },
            {
                'order': 2,
                'part': 1,
                'group_title': 'Questions 1-2',
                'question_type': 'true_false_not_given',
                'question_text': 'Barriers are useless.',
                'correct_answer': 'FALSE',
            },
            {
                'order': 14,
                'part': 2,
                'group_title': 'Questions 14-16',
                'question_type': 'matching_headings',
                'question_text': 'Match headings',
                'items': [
                    {'id': '14', 'text': 'Paragraph A'},
                    {'id': '15', 'text': 'Paragraph B'},
                    {'id': '16', 'text': 'Paragraph C'},
                ],
                'headings': [
                    {'id': 'i', 'text': 'One'},
                    {'id': 'ii', 'text': 'Two'},
                    {'id': 'iii', 'text': 'Three'},
                ],
                'matching_correct': {'14': 'i', '15': 'ii', '16': 'iii'},
            },
            {
                'order': 27,
                'part': 3,
                'group_title': 'Questions 27',
                'question_type': 'mcq',
                'question_text': 'Main idea?',
                'options': ['A) Alpha', 'B) Beta', 'C) Gamma'],
                'correct_answer': 'b',
            },
        ],
    }
    data.update(overrides)
    return data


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
        mock_call.return_value = _sample_openai_payload()
        out = generate_one_reading_test_dict(
            difficulty='easy',
            question_types=['mcq', 'true_false_not_given'],
            topic_hint='oceans',
        )
        self.assertEqual(out['title'], 'AI Climate Reading')
        self.assertTrue(mock_call.called)
        kwargs = mock_call.call_args.kwargs
        self.assertIn('mcq', kwargs['user'])
        self.assertIn('oceans', kwargs['user'])

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_generate_persists_inactive_reading(self, mock_call):
        mock_call.return_value = _sample_openai_payload()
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
        self.assertGreaterEqual(Question.objects.filter(test=t).count(), 3)
        q14 = Question.objects.get(test=t, order=14)
        self.assertEqual(q14.question_type, 'matching_headings')
        self.assertEqual(q14.options_json['items'][0]['num'], 14)
        self.assertIsInstance(q14.correct_answer_json, dict)

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_generate_two_tests_two_calls(self, mock_call):
        mock_call.side_effect = [
            _sample_openai_payload(title='T1'),
            _sample_openai_payload(title='T2'),
        ]
        cat = Category.objects.create(name='AI Two', slug='ai-two')
        created = generate_reading_tests_with_openai(
            category=cat,
            test_count=2,
            question_types=['mcq'],
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(mock_call.call_count, 2)

    def test_generate_rejects_empty_types(self):
        with self.assertRaises(ValueError):
            generate_one_reading_test_dict(question_types=[])

    def test_generate_filters_invalid_types_keeps_valid(self):
        with patch('core.services.reading_openai_generate._call_openai_json') as mock_call:
            mock_call.return_value = _sample_openai_payload()
            generate_one_reading_test_dict(question_types=['essay', 'mcq', 'notes_completion', 'bogus'])
            user_prompt = mock_call.call_args.kwargs['user']
            allowed = next(
                line for line in user_prompt.splitlines()
                if line.startswith('Allowed question_type')
            )
            self.assertIn('mcq', allowed)
            self.assertIn('notes_completion', allowed)
            self.assertNotIn('essay', allowed)
            self.assertNotIn('bogus', allowed)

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

    @patch.dict('os.environ', {'OPENAI_READING_MODEL': 'gpt-reading', 'OPENAI_MODEL': 'gpt-base'}, clear=False)
    def test_openai_model_prefers_reading_env(self):
        self.assertEqual(_openai_model(), 'gpt-reading')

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
        mock_call.return_value = _sample_openai_payload()
        cat = Category.objects.create(name='Clamp', slug='clamp-ai')
        created = generate_reading_tests_with_openai(
            category=cat,
            difficulty='weird',
            test_count=99,
            question_types=['mcq'],
        )
        self.assertEqual(len(created), 5)  # max 5
        self.assertEqual(mock_call.call_count, 5)
        self.assertEqual(created[0].difficulty, 'medium')

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_second_call_failure_keeps_first_test(self, mock_call):
        mock_call.side_effect = [
            _sample_openai_payload(title='First OK'),
            ValueError('OpenAI timeout'),
        ]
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
        mock_call.return_value = {
            'title': 'Empty',
            'passages': [{'order': 1, 'text': '   '}],
            'questions': [{'order': 1, 'question_type': 'mcq', 'question_text': 'Q', 'options': ['a']}],
        }
        cat = Category.objects.create(name='EmptyP', slug='empty-p-ai')
        with self.assertRaises(ValueError):
            generate_reading_tests_with_openai(category=cat, question_types=['mcq'])


class ReadingOpenAIGenerateDeepTests(TestCase):
    """Take UI + summary fill + matching — OpenAI payload → persist → student page."""

    @patch('core.services.reading_openai_generate._call_openai_json')
    def test_pipeline_to_take_page(self, mock_call):
        mock_call.return_value = {
            'title': 'Deep OpenAI Reading',
            'difficulty': 'medium',
            'passages': [
                {
                    'order': 1,
                    'title': 'North Sea',
                    'subtitle': 'Dutch barriers',
                    'text': 'Holding back the sea with engineering. ' * 20,
                },
                {
                    'order': 2,
                    'title': 'Slime',
                    'text': 'A First.\nB Second.\nC Third. ' + ('Body. ' * 30),
                },
                {'order': 3, 'title': 'Cities', 'text': 'Urban planning passage content. ' * 20},
            ],
            'questions': [
                {
                    'order': 1, 'part': 1, 'group_title': 'Questions 1-2',
                    'instruction': 'Do the following statements agree…',
                    'question_type': 'true_false_not_given',
                    'question_text': 'The flood was in 1953.',
                    'correct_answer': 'TRUE',
                },
                {
                    'order': 2, 'part': 1, 'group_title': 'Questions 1-2',
                    'question_type': 'true_false_not_given',
                    'question_text': 'Barriers failed.',
                    'correct_answer': 'FALSE',
                },
                {
                    'order': 7, 'part': 1, 'group_title': 'Questions 7',
                    'instruction': 'ONE WORD ONLY',
                    'question_type': 'summary_completion',
                    'question_text': 'Walls of ___ steel.',
                    'correct_answers': ['62'],
                },
                {
                    'order': 14, 'part': 2, 'group_title': 'Questions 14-16',
                    'question_type': 'matching_headings',
                    'question_text': 'Match',
                    'items': [
                        {'id': '14', 'text': 'Paragraph A'},
                        {'id': '15', 'text': 'Paragraph B'},
                        {'id': '16', 'text': 'Paragraph C'},
                    ],
                    'headings': [
                        {'id': 'i', 'text': 'History'},
                        {'id': 'ii', 'text': 'Science'},
                        {'id': 'iii', 'text': 'Future'},
                    ],
                    'matching_correct': {'14': 'i', '15': 'ii', '16': 'iii'},
                },
                {
                    'order': 27, 'part': 3, 'group_title': 'Questions 27',
                    'question_type': 'mcq',
                    'question_text': 'Best title?',
                    'options': ['A) One', 'B) Two'],
                    'correct_answer': 'a',
                },
            ],
        }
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
        self.assertIn('[1]', q7.question_text)
        q14 = Question.objects.get(test=t, order=14)
        self.assertTrue(q14.check_user_answer('{"14":"i","15":"ii","16":"iii"}'))

        t.is_active = True
        t.save(update_fields=['is_active'])
        client = Client()
        client.force_login(user)
        resp = client.get(reverse('core:test_take', args=[t.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'exam-container--tonacademy-reading')
        self.assertContains(resp, 'READING PASSAGE 1')
        self.assertContains(resp, 'Dutch barriers')
        self.assertContains(resp, 'Questions 1-2')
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

    def test_requires_question_types(self):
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
        self.assertFalse(form.is_valid())
        self.assertIn('question_types', form.errors)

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
