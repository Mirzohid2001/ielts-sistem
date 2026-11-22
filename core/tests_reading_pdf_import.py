"""Reading PDF import: extract/normalize/persist/admin (Gemini mocked)."""
from io import BytesIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from core.admin.test_admins import ReadingPdfImportForm
from core.models import Category, Question, ReadingPassage, Test, UserModuleAccess
from core.services.reading_pdf_import import (
    IMPORT_PROMPT,
    _build_question_fields,
    _normalize_question_type,
    _split_into_segments,
    extract_pdf_text,
    import_reading_tests_from_pdf,
    parse_reading_pdf_text,
    persist_imported_tests,
)

User = get_user_model()


class ReadingPdfImportUnitTests(TestCase):
    def test_prompt_uses_single_json_braces(self):
        self.assertIn('\n{\n  "tests"', IMPORT_PROMPT)
        self.assertNotIn('{{\n', IMPORT_PROMPT)

    def test_normalize_question_types(self):
        self.assertEqual(_normalize_question_type('TFNG'), 'true_false_not_given')
        self.assertEqual(_normalize_question_type('YNNG'), 'yes_no_not_given')
        self.assertEqual(_normalize_question_type('multiple_choice'), 'mcq')
        self.assertEqual(_normalize_question_type('Matching Headings'), 'matching_headings')
        self.assertEqual(_normalize_question_type('unknown_xyz'), 'short_answer')
        self.assertEqual(_normalize_question_type('essay'), 'short_answer')

    def test_split_segments_by_test_number(self):
        pad = ' word' * 30
        text = f'Intro\nTEST 1\nPassage A{pad}\n\nTEST 2\nPassage B{pad}'
        segs = _split_into_segments(text)
        self.assertGreaterEqual(len(segs), 2)
        self.assertTrue(segs[0].upper().startswith('TEST 1'))

    def test_split_no_markers_returns_whole(self):
        text = 'Just one continuous reading booklet without numbered tests. ' * 5
        self.assertEqual(_split_into_segments(text), [text])

    def test_build_tfng_question(self):
        fields = _build_question_fields(
            {
                'order': 5,
                'part': 1,
                'question_type': 'true_false_not_given',
                'question_text': 'The sky is blue.',
                'correct_answer': 'TRUE',
            },
            fallback_order=5,
        )
        self.assertEqual(fields['question_type'], 'true_false_not_given')
        self.assertEqual(fields['correct_answer'], 'a')
        self.assertEqual(fields['options_json']['part'], 1)
        self.assertEqual(fields['option_a'], 'TRUE')

    def test_build_ynng_and_part_inference(self):
        fields = _build_question_fields(
            {
                'order': 20,
                'question_type': 'yes_no_not_given',
                'question_text': 'Do they agree?',
                'correct_answer': 'NOT GIVEN',
            },
            fallback_order=20,
        )
        self.assertEqual(fields['options_json']['part'], 2)
        self.assertEqual(fields['correct_answer'], 'c')

    def test_build_mcq_with_prefixed_options(self):
        fields = _build_question_fields(
            {
                'order': 2,
                'part': 1,
                'question_type': 'mcq',
                'question_text': 'Pick one',
                'options': ['A) Alpha', 'B) Beta', 'C) Gamma', 'D) Delta'],
                'correct_answer': 'c',
            },
            fallback_order=2,
        )
        self.assertEqual(fields['option_a'], 'Alpha')
        self.assertEqual(fields['option_c'], 'Gamma')
        self.assertEqual(fields['correct_answer'], 'c')
        self.assertEqual(len(fields['options_json']['options']), 4)

    def test_build_fill_blank_answers(self):
        fields = _build_question_fields(
            {
                'order': 8,
                'question_type': 'summary_completion',
                'question_text': 'Summary ___ ___',
                'instruction': 'ONE WORD ONLY',
                'correct_answers': ['jackals', 'diseases'],
            },
            fallback_order=8,
        )
        self.assertEqual(fields['correct_answer_json'], ['jackals', 'diseases'])
        self.assertEqual(fields['options_json']['blanks_count'], 2)
        self.assertEqual(fields['options_json']['instruction'], 'ONE WORD ONLY')

    def test_build_matching_headings(self):
        fields = _build_question_fields(
            {
                'order': 14,
                'part': 2,
                'question_type': 'matching_headings',
                'question_text': 'Match headings',
                'items': [{'id': '14', 'text': 'Paragraph A'}, {'id': '15', 'text': 'Paragraph B'}],
                'headings': [{'id': 'i', 'text': 'History'}, {'id': 'ii', 'text': 'Science'}],
                'matching_correct': {'14': 'ii', '15': 'i'},
            },
            fallback_order=14,
        )
        self.assertEqual(fields['options_json']['items'][0]['id'], '14')
        self.assertEqual(fields['options_json']['headings'][1]['id'], 'ii')
        self.assertEqual(fields['correct_answer_json'][0], {'item': '14', 'answer': 'ii'})

    def test_persist_creates_inactive_tests(self):
        cat = Category.objects.create(name='Reading PDF', slug='reading-pdf-import')
        raw = [
            {
                'title': 'Sample Reading 1',
                'difficulty': 'medium',
                'passages': [
                    {'order': 1, 'title': 'P1', 'text': 'Hello passage one content.'},
                    {'order': 2, 'title': 'P2', 'text': 'Hello passage two content.'},
                ],
                'questions': [
                    {
                        'order': 1,
                        'part': 1,
                        'question_type': 'short_answer',
                        'question_text': 'What?',
                        'correct_answers': ['cats'],
                    },
                    {
                        'order': 14,
                        'part': 2,
                        'question_type': 'mcq',
                        'question_text': 'Choose',
                        'options': ['Red', 'Blue'],
                        'correct_answer': 'b',
                    },
                ],
            },
            {
                'title': 'Sample Reading 2',
                'passages': [{'order': 1, 'title': 'Only', 'text': 'Second test passage.'}],
                'questions': [
                    {
                        'order': 1,
                        'question_type': 'fill_blank',
                        'question_text': 'Fill ___',
                        'correct_answers': ['water'],
                    },
                ],
            },
        ]
        created = persist_imported_tests(raw, category=cat, title_prefix='IMP — ')
        self.assertEqual(len(created), 2)
        self.assertTrue(all(not t.is_active for t in created))
        self.assertTrue(all(t.test_type == 'reading' for t in created))
        self.assertTrue(created[0].title.startswith('IMP — '))
        self.assertEqual(ReadingPassage.objects.filter(test=created[0]).count(), 2)
        self.assertEqual(Question.objects.filter(test=created[0]).count(), 2)
        self.assertEqual(Question.objects.filter(test=created[1]).count(), 1)
        q14 = Question.objects.get(test=created[0], order=14)
        self.assertEqual(q14.options_json.get('part'), 2)

    def test_persist_skips_empty_and_invalid_difficulty(self):
        cat = Category.objects.create(name='Skip Empty', slug='skip-empty-pdf')
        raw = [
            {'title': 'Empty', 'passages': [], 'questions': []},
            {'title': 'No text', 'passages': [{'order': 1, 'text': '   '}], 'questions': []},
            {
                'title': 'Questions only',
                'passages': [],
                'questions': [{'order': 1, 'question_type': 'mcq', 'question_text': 'Q', 'options': ['a', 'b']}],
            },
            {
                'title': 'Ok',
                'difficulty': 'insane',
                'passages': [{'order': 1, 'text': 'Real content here.'}],
                'questions': [
                    {'order': 1, 'question_type': 'mcq', 'question_text': 'Q', 'options': ['a', 'b'], 'correct_answer': 'a'},
                    {'order': 2, 'question_type': 'mcq'},  # empty shell — skipped
                ],
            },
            'not-a-dict',
        ]
        created = persist_imported_tests(raw, category=cat, default_difficulty='hard')
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].difficulty, 'hard')
        self.assertEqual(created[0].title, 'Ok')
        self.assertEqual(Question.objects.filter(test=created[0]).count(), 1)

    def test_build_part3_inference_and_true_false(self):
        fields = _build_question_fields(
            {
                'order': 30,
                'question_type': 'true_false',
                'question_text': 'Claim',
                'correct_answer': 'FALSE',
            },
            fallback_order=30,
        )
        self.assertEqual(fields['options_json']['part'], 3)
        self.assertEqual(fields['correct_answer'], 'b')
        self.assertEqual(fields['option_b'], 'FALSE')

    def test_build_matching_list_correct(self):
        fields = _build_question_fields(
            {
                'order': 27,
                'question_type': 'matching_features',
                'question_text': 'Match features',
                'items': ['Person A', 'Person B'],
                'headings': ['Teacher', 'Doctor'],
                'matching_correct': [{'item': '1', 'answer': 'a'}, {'item': '2', 'answer': 'b'}],
            },
            fallback_order=27,
        )
        self.assertEqual(fields['options_json']['items'][0]['id'], '1')
        self.assertIn('options', fields['options_json'])
        self.assertEqual(fields['correct_answer_json'][1]['answer'], 'b')

    def test_split_by_reading_passage_markers(self):
        pad = ' paragraph' * 25
        text = f'Reading Passage 1{pad}\n\nReading Passage 1{pad}'
        segs = _split_into_segments(text)
        self.assertEqual(len(segs), 2)

    def test_extract_skips_broken_page(self):
        with patch('pypdf.PdfReader') as reader_cls:
            bad = MagicMock()
            bad.extract_text.side_effect = RuntimeError('corrupt')
            good = MagicMock()
            good.extract_text.return_value = 'Enough text content here ' + ('z' * 60)
            reader_cls.return_value.pages = [bad, good]
            text = extract_pdf_text(BytesIO(b'%PDF'))
            self.assertIn('PAGE 2', text)
            self.assertNotIn('PAGE 1', text)

    @patch('core.services.ai_practice._call_gemini_json')
    @patch('core.services.ai_practice._gemini_model_chain')
    @patch('core.services.ai_practice._model_name')
    def test_call_parse_retries_then_fails(self, mock_model, mock_chain, mock_gemini):
        from core.services.reading_pdf_import import _call_parse

        mock_model.return_value = 'm'
        mock_chain.return_value = ['m1', 'm2']
        mock_gemini.side_effect = [RuntimeError('timeout'), {'foo': 'bar'}]
        with self.assertRaises(ValueError) as ctx:
            _call_parse('seg')
        self.assertIn('muvaffaqiyatsiz', str(ctx.exception))

    @patch('core.services.ai_practice._gemini_model_chain')
    @patch('core.services.ai_practice._model_name')
    def test_call_parse_no_models(self, mock_model, mock_chain):
        from core.services.reading_pdf_import import _call_parse

        mock_model.return_value = 'm'
        mock_chain.return_value = []
        with self.assertRaises(ValueError) as ctx:
            _call_parse('seg')
        self.assertIn('model topilmadi', str(ctx.exception))

    @patch('core.services.reading_pdf_import._call_parse')
    def test_parse_collapses_many_segments(self, mock_parse):
        mock_parse.return_value = [{'title': 'One', 'passages': [{'text': 'body'}]}]
        # 7+ "Test N" markers → collapse to one Gemini call on full text
        chunks = [f'TEST {i}\n' + ('content ' * 20) for i in range(1, 9)]
        full = '\n\n'.join(chunks)
        out = parse_reading_pdf_text(full)
        self.assertEqual(len(out), 1)
        mock_parse.assert_called_once()
        self.assertEqual(mock_parse.call_args[0][0], full)

    def test_extract_pdf_text_rejects_empty(self):
        with patch('pypdf.PdfReader') as reader_cls:
            page = MagicMock()
            page.extract_text.return_value = 'short'
            reader_cls.return_value.pages = [page]
            with self.assertRaises(ValueError) as ctx:
                extract_pdf_text(BytesIO(b'%PDF'))
            self.assertIn('matn olinmadi', str(ctx.exception))

    def test_extract_pdf_text_joins_pages(self):
        with patch('pypdf.PdfReader') as reader_cls:
            p1 = MagicMock()
            p1.extract_text.return_value = 'Alpha page content ' + ('x' * 40)
            p2 = MagicMock()
            p2.extract_text.return_value = 'Beta page content ' + ('y' * 40)
            reader_cls.return_value.pages = [p1, p2]
            text = extract_pdf_text(BytesIO(b'%PDF'))
            self.assertIn('PAGE 1', text)
            self.assertIn('PAGE 2', text)
            self.assertIn('Alpha page content', text)

    @patch('core.services.reading_pdf_import._call_parse')
    def test_parse_dedupes_and_requires_tests(self, mock_parse):
        mock_parse.return_value = [
            {'title': 'Same', 'passages': [{'text': 'Hello world passage'}], 'questions': []},
            {'title': 'Same', 'passages': [{'text': 'Hello world passage'}], 'questions': []},
            {'title': 'Other', 'passages': [{'text': 'Different body'}], 'questions': []},
        ]
        out = parse_reading_pdf_text('TEST 1\n' + ('body ' * 40))
        self.assertEqual(len(out), 2)

        mock_parse.return_value = []
        with self.assertRaises(ValueError):
            parse_reading_pdf_text('solo text ' * 20)

    @patch('core.services.ai_practice._call_gemini_json')
    @patch('core.services.ai_practice._gemini_model_chain')
    @patch('core.services.ai_practice._model_name')
    def test_call_parse_single_test_shape_fallback(self, mock_model, mock_chain, mock_gemini):
        from core.services.reading_pdf_import import _call_parse

        mock_model.return_value = 'gemini-test'
        mock_chain.return_value = ['gemini-test']
        mock_gemini.return_value = {
            'title': 'Lone',
            'passages': [{'text': 'Only one'}],
            'questions': [],
        }
        out = _call_parse('segment text')
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['title'], 'Lone')

    def test_form_accepts_pdf_by_content_type(self):
        cat = Category.objects.create(name='CT Cat', slug='ct-cat', is_active=True)
        f = SimpleUploadedFile('upload.bin', b'%PDF-1.4', content_type='application/pdf')
        form = ReadingPdfImportForm(
            data={'category': cat.pk, 'difficulty': 'easy', 'title_prefix': ''},
            files={'pdf_file': f},
        )
        self.assertTrue(form.is_valid(), form.errors)

    @patch('core.services.reading_pdf_import.parse_reading_pdf_text')
    @patch('core.services.reading_pdf_import.extract_pdf_text')
    def test_full_pipeline(self, mock_extract, mock_parse):
        cat = Category.objects.create(name='Pipe', slug='pipe-pdf')
        mock_extract.return_value = 'x' * 100
        mock_parse.return_value = [
            {
                'title': 'Pipe Test',
                'passages': [{'order': 1, 'text': 'Passage text'}],
                'questions': [{'order': 1, 'question_type': 'short_answer', 'question_text': 'Q1'}],
            }
        ]
        created = import_reading_tests_from_pdf(BytesIO(b'pdf'), category=cat, title_prefix='P-')
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].title, 'P-Pipe Test')
        mock_extract.assert_called_once()
        mock_parse.assert_called_once()


class ReadingPdfImportFormTests(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name='Form Cat', slug='form-cat', is_active=True)
        Category.objects.create(name='Inactive', slug='inactive-cat', is_active=False)

    def test_only_active_categories(self):
        form = ReadingPdfImportForm()
        ids = set(form.fields['category'].queryset.values_list('id', flat=True))
        self.assertIn(self.cat.id, ids)
        self.assertEqual(form.fields['category'].queryset.filter(is_active=False).count(), 0)

    def test_rejects_non_pdf(self):
        f = SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')
        form = ReadingPdfImportForm(
            data={'category': self.cat.pk, 'difficulty': 'medium', 'title_prefix': ''},
            files={'pdf_file': f},
        )
        self.assertFalse(form.is_valid())
        self.assertIn('pdf_file', form.errors)

    def test_rejects_oversized_pdf(self):
        big = SimpleUploadedFile(
            'huge.pdf',
            b'%PDF' + b'x' * 100,
            content_type='application/pdf',
        )
        big.size = 41 * 1024 * 1024
        form = ReadingPdfImportForm(
            data={'category': self.cat.pk, 'difficulty': 'medium', 'title_prefix': ''},
            files={'pdf_file': big},
        )
        self.assertFalse(form.is_valid())
        self.assertIn('pdf_file', form.errors)


class ReadingPdfImportAdminTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('pdf-admin', 'a@b.c', 'Pass12345!')
        access, _ = UserModuleAccess.objects.get_or_create(user=self.user)
        access.can_access_ielts = True
        access.save(update_fields=['can_access_ielts'])
        self.cat = Category.objects.create(name='IELTS Reading', slug='ielts-reading-pdf')
        self.client = Client()
        self.client.force_login(self.user)

    def test_import_page_loads(self):
        url = reverse('admin:core_test_import_reading_pdf')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Reading PDF import')
        self.assertContains(resp, 'Eski qo‘lda qo‘shish')
        self.assertContains(resp, 'Faylni shu yerga tashlang')

    def test_changelist_has_import_link(self):
        resp = self.client.get(reverse('admin:core_test_changelist'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'PDF yuklash')
        self.assertContains(resp, reverse('admin:core_test_import_reading_pdf'))

    @patch('core.admin.test_admins.import_reading_tests_from_pdf')
    def test_import_post_calls_pipeline(self, mock_import):
        mock_import.return_value = [
            Test.objects.create(
                title='From PDF',
                category=self.cat,
                test_type='reading',
                is_active=False,
            )
        ]
        pdf = SimpleUploadedFile('reading.pdf', b'%PDF-1.4 fake', content_type='application/pdf')
        resp = self.client.post(
            reverse('admin:core_test_import_reading_pdf'),
            {
                'pdf_file': pdf,
                'category': self.cat.pk,
                'difficulty': 'medium',
                'title_prefix': '',
            },
        )
        self.assertEqual(resp.status_code, 302)
        mock_import.assert_called_once()

    @patch('core.admin.test_admins.import_reading_tests_from_pdf')
    def test_import_post_shows_error(self, mock_import):
        mock_import.side_effect = ValueError('PDF dan matn olinmadi')
        pdf = SimpleUploadedFile('reading.pdf', b'%PDF-1.4 fake', content_type='application/pdf')
        resp = self.client.post(
            reverse('admin:core_test_import_reading_pdf'),
            {
                'pdf_file': pdf,
                'category': self.cat.pk,
                'difficulty': 'easy',
                'title_prefix': '',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'PDF dan matn olinmadi')

    @patch('core.admin.test_admins.import_reading_tests_from_pdf')
    def test_import_post_empty_warns(self, mock_import):
        mock_import.return_value = []
        pdf = SimpleUploadedFile('reading.pdf', b'%PDF-1.4 fake', content_type='application/pdf')
        resp = self.client.post(
            reverse('admin:core_test_import_reading_pdf'),
            {
                'pdf_file': pdf,
                'category': self.cat.pk,
                'difficulty': 'medium',
                'title_prefix': '',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Hech qanday test yaratilmadi')

    @patch('core.admin.test_admins.import_reading_tests_from_pdf')
    def test_import_passes_prefix_and_difficulty(self, mock_import):
        mock_import.return_value = [
            Test.objects.create(title='T', category=self.cat, test_type='reading', is_active=False)
        ]
        pdf = SimpleUploadedFile('reading.pdf', b'%PDF-1.4', content_type='application/pdf')
        resp = self.client.post(
            reverse('admin:core_test_import_reading_pdf'),
            {
                'pdf_file': pdf,
                'category': self.cat.pk,
                'difficulty': 'hard',
                'title_prefix': 'C18 — ',
            },
        )
        self.assertEqual(resp.status_code, 302)
        kwargs = mock_import.call_args.kwargs
        self.assertEqual(kwargs['default_difficulty'], 'hard')
        self.assertEqual(kwargs['title_prefix'], 'C18 — ')
        self.assertEqual(kwargs['category'], self.cat)

    def test_anonymous_redirects_to_login(self):
        client = Client()
        resp = client.get(reverse('admin:core_test_import_reading_pdf'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/admin/login', resp.url)

    def test_staff_without_add_perm_redirects(self):
        staff = User.objects.create_user('staff-only', password='Pass12345!', is_staff=True)
        # view_test only, no add_test
        perm = Permission.objects.get(codename='view_test')
        staff.user_permissions.add(perm)
        client = Client()
        client.force_login(staff)
        resp = client.get(reverse('admin:core_test_import_reading_pdf'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse('admin:core_test_changelist'))
