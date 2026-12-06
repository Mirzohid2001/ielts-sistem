"""Test, savol, passage admin (Reading / Listening / Writing — barcha turlar)."""
from django.contrib import admin
from django import forms
from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils.html import format_html, mark_safe
from django.core.management import call_command
from import_export.admin import ImportExportModelAdmin

from .forms import QuestionAdminForm, QuestionResource, TestResource, question_type_rules_json
from ..models import Category, Question, ReadingPassage, Test
from core.services.reading_pdf_import import import_reading_tests_from_pdf
from core.services.reading_openai_generate import (
    DEFAULT_SELECTED_TYPES,
    READING_GENERATE_TYPES,
    generate_reading_tests_with_openai,
)
from core.services.listening_openai_generate import (
    DEFAULT_LISTENING_TYPES,
    LISTENING_GENERATE_TYPES,
    generate_listening_tests_with_openai,
)


class ReadingPdfImportForm(forms.Form):
    """Yangi turn: PDF yuklash orqali Reading test(lar) yaratish."""
    pdf_file = forms.FileField(
        label='Reading PDF',
        help_text='Bir PDF ichida bir nechta to‘liq Reading test bo‘lishi mumkin.',
        widget=forms.ClearableFileInput(attrs={'accept': '.pdf,application/pdf'}),
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        label='Kategoriya',
        help_text='Import qilingan testlar shu kategoriyaga tushadi.',
        empty_label='Kategoriyani tanlang',
        widget=forms.Select(attrs={'class': 'rpi-select'}),
    )
    difficulty = forms.ChoiceField(
        choices=Test.DIFFICULTY_LEVELS,
        initial='medium',
        label='Qiyinlik',
        widget=forms.Select(attrs={'class': 'rpi-select'}),
    )
    title_prefix = forms.CharField(
        required=False,
        max_length=80,
        strip=False,
        label='Sarlavha prefiksi',
        help_text='Masalan: «C18 — » — har bir test nomiga qo‘shiladi.',
        widget=forms.TextInput(attrs={'placeholder': 'C18 — ', 'autocomplete': 'off'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = Category.objects.filter(is_active=True).order_by('order', 'name')

    def clean_pdf_file(self):
        f = self.cleaned_data['pdf_file']
        name = (getattr(f, 'name', '') or '').lower()
        content_type = (getattr(f, 'content_type', '') or '').lower()
        if not (name.endswith('.pdf') or content_type in ('application/pdf', 'application/x-pdf')):
            raise forms.ValidationError('Faqat PDF fayl yuklang.')
        size = getattr(f, 'size', None)
        if size is not None and size > 40 * 1024 * 1024:
            raise forms.ValidationError('PDF 40 MB dan katta bo‘lmasin.')
        return f


class ReadingOpenAIGenerateForm(forms.Form):
    """Admin: OpenAI orqali faqat Reading test(lar) yaratish."""
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        label='Kategoriya',
        empty_label='Kategoriyani tanlang',
        widget=forms.Select(attrs={'class': 'rpi-select'}),
    )
    difficulty = forms.ChoiceField(
        choices=Test.DIFFICULTY_LEVELS,
        initial='medium',
        label='Qiyinlik',
        widget=forms.Select(attrs={'class': 'rpi-select'}),
    )
    test_count = forms.IntegerField(
        min_value=1,
        max_value=5,
        initial=1,
        label='Testlar soni',
        help_text=(
            '1–5 ta. Har biri alohida OpenAI so‘rovi (~3–6 daqiqa). '
            'Avval 1 ta bilan sinang; 5 ta test nginx timeout (10 daq) ga urilishi mumkin.'
        ),
        widget=forms.NumberInput(attrs={'class': 'rpi-select', 'min': 1, 'max': 5}),
    )
    question_types = forms.MultipleChoiceField(
        choices=READING_GENERATE_TYPES,
        initial=list(DEFAULT_SELECTED_TYPES),
        required=False,
        label='Savol turlari (ixtiyoriy)',
        help_text=(
            'E’tibor: generatsiya doim Tonacademyuz Full Reading blueprint '
            '(TFNG+notes 1–13, headings+Choose TWO+sentences 14–26, MCQ+YNNG+summary_box 27–40) bo‘yicha. '
            'Bu maydon strukturani o‘zgartirmaydi.'
        ),
        widget=forms.CheckboxSelectMultiple,
    )
    topic_hint = forms.CharField(
        required=False,
        max_length=200,
        label='Mavzu (ixtiyoriy)',
        help_text='Masalan: climate change, urban planning, ancient history.',
        widget=forms.TextInput(attrs={
            'placeholder': 'climate / history / technology…',
            'autocomplete': 'off',
        }),
    )
    title_prefix = forms.CharField(
        required=False,
        max_length=80,
        strip=False,
        label='Sarlavha prefiksi',
        help_text='Masalan: «AI — »',
        widget=forms.TextInput(attrs={'placeholder': 'AI — ', 'autocomplete': 'off'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = Category.objects.filter(is_active=True).order_by('order', 'name')

    def clean_question_types(self):
        # Blueprint fixed — bo‘sh bo‘lsa default
        types = self.cleaned_data.get('question_types') or list(DEFAULT_SELECTED_TYPES)
        return types


class ListeningOpenAIGenerateForm(forms.Form):
    """Admin: OpenAI Listening — script + savollar + TTS audio."""
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        label='Kategoriya',
        empty_label='Kategoriyani tanlang',
        widget=forms.Select(attrs={'class': 'rpi-select'}),
    )
    difficulty = forms.ChoiceField(
        choices=Test.DIFFICULTY_LEVELS,
        initial='medium',
        label='Qiyinlik',
        widget=forms.Select(attrs={'class': 'rpi-select'}),
    )
    test_count = forms.IntegerField(
        min_value=1,
        max_value=3,
        initial=1,
        label='Testlar soni',
        help_text='1–3 ta. Har biri: GPT script/savol + TTS audio (sekinroq, qimmatroq).',
        widget=forms.NumberInput(attrs={'class': 'rpi-select', 'min': 1, 'max': 3}),
    )
    question_types = forms.MultipleChoiceField(
        choices=LISTENING_GENERATE_TYPES,
        initial=list(DEFAULT_LISTENING_TYPES),
        required=False,
        label='Savol turlari (ixtiyoriy)',
        help_text=(
            'E’tibor: generatsiya doim Tonacademyuz Full Listening blueprint '
            '(form 1–10, MCQ+map 11–20, Choose TWO+MCQ+matching 21–30, notes 31–40) bo‘yicha. '
            'Bu maydon strukturani o‘zgartirmaydi.'
        ),
        widget=forms.CheckboxSelectMultiple,
    )
    topic_hint = forms.CharField(
        required=False,
        max_length=200,
        label='Mavzu (ixtiyoriy)',
        help_text='Masalan: hotel booking, campus tour, climate lecture.',
        widget=forms.TextInput(attrs={
            'placeholder': 'hotel / campus / lecture…',
            'autocomplete': 'off',
        }),
    )
    title_prefix = forms.CharField(
        required=False,
        max_length=80,
        strip=False,
        label='Sarlavha prefiksi',
        help_text='Masalan: «AI-L — »',
        widget=forms.TextInput(attrs={'placeholder': 'AI-L — ', 'autocomplete': 'off'}),
    )
    with_audio = forms.BooleanField(
        required=False,
        initial=True,
        label='TTS audio yaratish',
        help_text='O‘chirilsa faqat script+savollar (audio yo‘q). Sinov uchun tezroq.',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = Category.objects.filter(is_active=True).order_by('order', 'name')

    def clean_question_types(self):
        # Blueprint fixed — bo‘sh bo‘lsa default
        types = self.cleaned_data.get('question_types') or list(DEFAULT_LISTENING_TYPES)
        return types


# Question Inline - StackedInline - savol qo'shish qulayroq
# extra=0: yangi test qo'shanda bo'sh savol qatori bo'lmaydi — avval testni saqlang, keyin savollar qo'shing
class QuestionInline(admin.StackedInline):
    model = Question
    form = QuestionAdminForm
    extra = 0
    min_num = 0
    ordering = ['order', 'pk']
    classes = []  # ochiq — savollar yopiq bo'lmasin
    verbose_name = "Savol"
    verbose_name_plural = (
        "📝 2-QADAM: Savollar — «Yana bir Savol qo'shish» dan qo'shing. "
        "Reading: order 1–13 (Part 1), 14–26 (Part 2), 27–40 (Part 3). Listening: order 1–10, 11–20, 21–30, 31–40 (Part 1–4). Writing: order 1 = Task 1, 2 = Task 2. Har bir savolda Part raqami maydonini to'ldiring."
    )
    show_change_link = True

    def get_fieldsets(self, request, obj=None):
        """MCQ va To'ldirish/Matching maydonlarini alohida fieldsetga — JS ularni savol turi bo'yicha yashiradi."""
        return [
            (None, {
                'fields': [
                    'order',
                    'variant',
                    'question_type',
                    'question_text',
                    'question_image',
                    # Admin ixtiyoriy ajratib turadigan UI presetlar (instruction/banner + prompt)
                    'instruction_box_style',
                    'prompt_text_style',
                ],
            }),
            ('Variantlar — faqat savol turi MCQ / True–False / T-F NG / Y-N NG bo\'lganda ko\'rinadi', {
                'fields': [
                    'max_choices', 'mcq_options_advanced',
                    ('option_a', 'option_b', 'option_c', 'option_d'),
                    ('option_e', 'option_f', 'option_g', 'option_h'),
                    'correct_answer',
                ],
                'classes': ['question-mcq-fields'],
                'description': (
                    '<strong>MCQ:</strong> Oddiy 4 variant: A–D. <strong>5–8 ta variant</strong> kerak bo‘lsa E–H ni ham to‘ldiring '
                    '(saytda a–h sifatida chiqadi). 9+ yoki maxsus harflar uchun «MCQ variantlar (ro‘yxat)» matn maydoni. '
                    '«Tanlash soni» 1 = bitta tanlov; 2 yoki 3 = bir nechta harf (MCQ). «To‘g‘ri javob» da vergul bilan 2 yoki 3 harf (masalan a,c,f). 3 ta faqat MCQ uchun.'
                ),
            }),
            ("To'ldirish / Matching (Summary, Qisqa javob, Matching va b.)", {
                'fields': [
                    'part_number', 'instruction_text', 'fill_answers', 'writing_task_images', 'sa_prompt_lines',
                    'matching_items', 'matching_options', 'matching_correct',
                    'list_options_simple', 'list_correct_simple',
                ],
                'classes': ['question-fill-fields'],
                'description': (
                    "Part raqami: Reading 1–3, Listening 1–4, <strong>Writing 1 yoki 2</strong>. "
                    "<strong>Matching:</strong> 1) Savol matnini to'ldiring (draft bo'lmasin). 2) «Matching itemlar»: har qator <code>14|Paragraph A</code> yoki <code>14 The fact that...</code>. "
                    "3) «Matching variantlar»: <code>A|</code> yoki <code>a|Matn</code> (Information/Features). "
                    "<strong>Matching Headings</strong> uchun: <code>i|Sarlavha</code>, <code>ii|Boshqa</code> (rom raqam|matn). "
                    "4) «To'g'ri javob»: <code>14:ii</code> yoki <code>14: ii</code> (savol raqami:kichik harf/rom). "
                    "Barcha uchta blok to'ldirilguncha saqlash rad etilishi mumkin — xatolik matnini o'qing."
                ),
            }),
            (None, {
                'fields': ['points', 'explanation', 'audio_timestamp'],
            }),
        ]


class ReadingPassageForm(forms.ModelForm):
    """Passage matni uchun katta textarea."""
    class Meta:
        model = ReadingPassage
        fields = '__all__'
        widgets = {
            'title': forms.TextInput(attrs={'placeholder': "Masalan: Passage 1 yoki Part 1"}),
            'text': forms.Textarea(attrs={'rows': 22, 'placeholder': "Bu yerga passage to'liq matnini yozing yoki PDF dan nusxalang..."}),
        }


class ReadingPassageInline(admin.StackedInline):
    model = ReadingPassage
    form = ReadingPassageForm
    extra = 0
    min_num = 0
    ordering = ['order']
    verbose_name = "Passage (o'qish matni)"
    verbose_name_plural = "📖 1-QADAM: Passage'lar — faqat Reading test uchun. 3 ta qo'shing (Order 1 = Part 1, 2 = Part 2, 3 = Part 3). 2 yoki 3 variantli testda har passage uchun Variant 1, 2 yoki 3 tanlang. Listening/Writing da bo'sh qoldiring."
    fields = ['order', 'variant', 'title', 'text']
    classes = []  # ochiq turishi uchun collapse yo'q


# Test Admin - ideal: partlar, savollar, testlar qo'shish oson
@admin.register(Test)
class TestAdmin(ImportExportModelAdmin):
    """Administrator test yaratadi/tahrirlaydi; saytda ko'rish uchun obyekt ustidagi «Saytda ko'rish»."""
    view_on_site = True  # Test.get_absolute_url → test tafsiloti
    change_list_template = 'admin/core/test/change_list.html'

    list_display = [
        'title', 'category', 'test_type', 'variants_to_select', 'difficulty',
        'content_summary_display',
        'duration_minutes', 'passing_score', 'is_active', 'created_at'
    ]
    list_filter = ['category', 'test_type', 'difficulty', 'allow_retake', 'is_active', 'created_at']
    search_fields = ['title', 'description']
    ordering = ['-created_at']
    list_editable = ['is_active']
    list_per_page = 25
    inlines = [ReadingPassageInline, QuestionInline]
    autocomplete_fields = ['category']
    list_select_related = ['category']
    save_as = True
    save_on_top = True
    date_hierarchy = 'created_at'
    resource_class = TestResource

    actions = ['duplicate_tests', 'activate_tests', 'deactivate_tests', 'seed_ideal_tests']

    class Media:
        js = ('core/js/question_admin.js',)
        css = {'all': ('core/css/question_admin.css',)}

    fieldsets = (
        ('Asosiy ma\'lumotlar', {
            'fields': ('title', 'category', 'test_type', 'difficulty', 'variants_to_select', 'description', 'is_active'),
            'description': (
                "✅ <strong>1-qadam:</strong> maydonlarni to'ldirib <strong>Saqlash</strong> — keyin pastda Passage va Savollar paydo bo'ladi. "
                "<strong>Reading:</strong> 📖 Passage'lar (2–3 ta mumkin; har biri uchun Order 1,2,3) + 📝 savollar. "
                "Ko'p passage bo'lsa savolda <strong>Part raqami</strong> (1/2/3) yozing yoki tartibni saqlang — sayt passage soniga qarab partlarni bo'lib beradi. "
                "<strong>Listening:</strong> Audio fayl + savollar; Part 1–4 odatda 10+10+10+10. "
                "<strong>Writing:</strong> 2 ta savol (Task 1, 2) — har birida Part = 1 yoki 2; Task 1 rasmlari: «Rasm» yoki qo'shimcha URL ro'yxati. "
                "<strong>Savol matni bo'sh</strong> qoldirish mumkin (draft), keyin to'ldirib saqlang. "
                "<strong>2 yoki 3 variant:</strong> har savol va passage uchun <strong>Variant 1, 2 yoki 3</strong> tanlang. "
                "Foydalanuvchi test boshlashda <strong>bitta</strong> imtihon qog‘ozini tanlaydi (80 ta savol emas). "
                "Variant maydoni bo‘sh qoldirilgan savollar barcha qog‘ozlarda chiqadi."
            )
        }),
        ('Parametrlar', {
            'fields': ('duration_minutes', 'passing_score', 'allow_retake', 'max_attempts'),
            'description': 'Davomiylik (daqiqa), o\'tish balli (%), qayta ishlash ruxsati.'
        }),
        ('Audio / Eski matn (ixtiyoriy)', {
            'fields': ('audio_file', 'reading_text'),
            'description': (
                "<strong>Listening:</strong> shu yerdan audio fayl (MP3) yuklang. "
                "<strong>Reading:</strong> afzal — pastdagi Passage inline; bu yerda faqat bitta zaxira matn (passage bo'lmasa ishlatiladi). Writing uchun kerak emas."
            )
        }),
        ('Tizim', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    def get_readonly_fields(self, request, obj=None):
        # Har doim (add + change): auto_now / auto_now_add — formada faqat o'qiladi, aks holda add_view FieldError
        ro = list(super().get_readonly_fields(request, obj))
        ro.extend(['created_at', 'updated_at'])
        return ro

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra_context = extra_context or {}
        extra_context['question_type_rules_json'] = question_type_rules_json()
        return super().change_view(request, object_id, form_url, extra_context=extra_context)

    def add_view(self, request, form_url='', extra_context=None):
        extra_context = extra_context or {}
        extra_context['question_type_rules_json'] = question_type_rules_json()
        return super().add_view(request, form_url, extra_context=extra_context)

    def content_summary_display(self, obj):
        """Ro'yxatda: 3 passage, 40 savol ko'rinishi."""
        p_count = obj.reading_passages.count() if hasattr(obj, 'reading_passages') else 0
        q_count = obj.questions.count() if hasattr(obj, 'questions') else 0
        if obj.test_type == 'reading' and p_count > 0:
            return format_html('<span title="Passage / Savol">{} p / {} s</span>', p_count, q_count)
        return format_html('<strong>{}</strong> savol', q_count)
    content_summary_display.short_description = "Passage / Savol"

    def total_questions_display(self, obj):
        slots = obj.total_questions
        qn = obj.question_count
        if not slots and not qn:
            return format_html('<strong>0</strong>')
        if slots == qn:
            return format_html('<strong>{}</strong>', slots)
        return format_html('<strong>{}</strong> ball <span class="quiet">/ {} yozuv</span>', slots, qn)
    total_questions_display.short_description = "Ball (slot)"

    def passages_display(self, obj):
        if obj.test_type != 'reading':
            return '—'
        n = obj.reading_passages.count()
        return format_html('<span title="Passage\'lar soni">{}</span>', n)
    passages_display.short_description = "Passage"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('reading_passages', 'questions')

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                'import-reading-pdf/',
                self.admin_site.admin_view(self.import_reading_pdf_view),
                name='core_test_import_reading_pdf',
            ),
            path(
                'generate-reading-openai/',
                self.admin_site.admin_view(self.generate_reading_openai_view),
                name='core_test_generate_reading_openai',
            ),
            path(
                'generate-listening-openai/',
                self.admin_site.admin_view(self.generate_listening_openai_view),
                name='core_test_generate_listening_openai',
            ),
        ]
        return custom + urls

    def import_reading_pdf_view(self, request):
        """Yangi admin turni: PDF → AI → bir nechta Reading Test (eski qo‘lda qo‘shish saqlanadi)."""
        if not request.user.has_perm('core.add_test'):
            messages.error(request, 'Test qo‘shish huquqi yo‘q.')
            return redirect('admin:core_test_changelist')

        form = ReadingPdfImportForm(request.POST or None, request.FILES or None)
        if request.method == 'POST' and form.is_valid():
            try:
                prefix = form.cleaned_data.get('title_prefix') or ''
                # Trailing space saqlanadi («C18 — »); faqat bo‘sh prefiks tozalanadi
                title_prefix = '' if not prefix.strip() else prefix.lstrip()
                created = import_reading_tests_from_pdf(
                    form.cleaned_data['pdf_file'],
                    category=form.cleaned_data['category'],
                    default_difficulty=form.cleaned_data['difficulty'],
                    title_prefix=title_prefix,
                )
            except ValueError as exc:
                messages.error(request, str(exc))
            except Exception as exc:
                messages.error(request, f'Import xatosi: {exc}')
            else:
                if not created:
                    messages.warning(request, 'Hech qanday test yaratilmadi.')
                else:
                    parts = [
                        format_html('<a href="{}">{}</a>', reverse('admin:core_test_change', args=[t.pk]), t.title)
                        for t in created
                    ]
                    messages.success(
                        request,
                        mark_safe(
                            f'{len(created)} ta Reading test yaratildi (faol emas — tekshirib yoqing): '
                            + ', '.join(str(p) for p in parts)
                        ),
                    )
                    return redirect('admin:core_test_changelist')

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': 'PDF dan Reading import',
            'form': form,
            'has_view_permission': self.has_view_permission(request),
        }
        return render(request, 'admin/core/test/import_reading_pdf.html', context)

    def generate_reading_openai_view(self, request):
        """OpenAI: Reading test(lar) yaratish. PDF/Gemini oqimi o‘zgarmaydi."""
        if not request.user.has_perm('core.add_test'):
            messages.error(request, 'Test qo‘shish huquqi yo‘q.')
            return redirect('admin:core_test_changelist')

        form = ReadingOpenAIGenerateForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            try:
                prefix = form.cleaned_data.get('title_prefix') or ''
                title_prefix = '' if not prefix.strip() else prefix.lstrip()
                created = generate_reading_tests_with_openai(
                    category=form.cleaned_data['category'],
                    difficulty=form.cleaned_data['difficulty'],
                    test_count=form.cleaned_data['test_count'],
                    question_types=form.cleaned_data['question_types'],
                    topic_hint=form.cleaned_data.get('topic_hint') or '',
                    title_prefix=title_prefix,
                )
            except ValueError as exc:
                messages.error(request, str(exc))
            except Exception as exc:
                messages.error(request, f'OpenAI generate xatosi: {exc}')
            else:
                if not created:
                    messages.warning(request, 'Hech qanday test yaratilmadi.')
                else:
                    parts = [
                        format_html(
                            '<a href="{}">{}</a>',
                            reverse('admin:core_test_change', args=[t.pk]),
                            t.title,
                        )
                        for t in created
                    ]
                    messages.success(
                        request,
                        mark_safe(
                            f'{len(created)} ta Reading test OpenAI bilan yaratildi '
                            f'(faol emas — tekshirib yoqing): '
                            + ', '.join(str(p) for p in parts)
                        ),
                    )
                    return redirect('admin:core_test_changelist')

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': 'OpenAI dan Reading yaratish',
            'form': form,
            'has_view_permission': self.has_view_permission(request),
        }
        return render(request, 'admin/core/test/generate_reading_openai.html', context)

    def generate_listening_openai_view(self, request):
        """OpenAI: Listening script + savollar + TTS audio."""
        if not request.user.has_perm('core.add_test'):
            messages.error(request, 'Test qo‘shish huquqi yo‘q.')
            return redirect('admin:core_test_changelist')

        form = ListeningOpenAIGenerateForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            try:
                prefix = form.cleaned_data.get('title_prefix') or ''
                title_prefix = '' if not prefix.strip() else prefix.lstrip()
                created = generate_listening_tests_with_openai(
                    category=form.cleaned_data['category'],
                    difficulty=form.cleaned_data['difficulty'],
                    test_count=form.cleaned_data['test_count'],
                    question_types=form.cleaned_data['question_types'],
                    topic_hint=form.cleaned_data.get('topic_hint') or '',
                    title_prefix=title_prefix,
                    with_audio=bool(form.cleaned_data.get('with_audio')),
                )
            except ValueError as exc:
                messages.error(request, str(exc))
            except Exception as exc:
                messages.error(request, f'OpenAI Listening xatosi: {exc}')
            else:
                if not created:
                    messages.warning(request, 'Hech qanday Listening test yaratilmadi.')
                else:
                    parts = [
                        format_html(
                            '<a href="{}">{}</a>',
                            reverse('admin:core_test_change', args=[t.pk]),
                            t.title,
                        )
                        for t in created
                    ]
                    messages.success(
                        request,
                        mark_safe(
                            f'{len(created)} ta Listening test OpenAI bilan yaratildi '
                            f'(faol emas — audio/javoblarni tekshirib yoqing): '
                            + ', '.join(str(p) for p in parts)
                        ),
                    )
                    return redirect('admin:core_test_changelist')

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': 'OpenAI dan Listening yaratish',
            'form': form,
            'has_view_permission': self.has_view_permission(request),
        }
        return render(request, 'admin/core/test/generate_listening_openai.html', context)

    @admin.action(description="Testni nusxalash (passage + savollar bilan)")
    def duplicate_tests(self, request, queryset):
        n = 0
        for old in list(queryset):
            questions = list(old.questions.all().order_by('order', 'pk'))
            passages = list(old.reading_passages.all().order_by('order', 'pk'))
            with transaction.atomic():
                old.pk = None
                old._state.adding = True
                old.title = f"{old.title} (nusxa)"
                old.save()
                for p in passages:
                    p.pk = None
                    p.test = old
                    p._state.adding = True
                    p.save()
                for q in questions:
                    q.pk = None
                    q.test = old
                    q._state.adding = True
                    q.save()
            n += 1
        self.message_user(request, f"{n} ta test nusxalandi (har biri passage va savollar bilan).", messages.SUCCESS)

    @admin.action(description="Faollashtirish")
    def activate_tests(self, request, queryset):
        n = queryset.update(is_active=True)
        self.message_user(request, f"{n} ta test faollashtirildi.")

    @admin.action(description="O'chirish (faol emas)")
    def deactivate_tests(self, request, queryset):
        n = queryset.update(is_active=False)
        self.message_user(request, f"{n} ta test o'chirildi.")

    @admin.action(description="⚠️ DB ni tozalab ideal testlar (faqat superuser)")
    def seed_ideal_tests(self, request, queryset):
        if not request.user.is_superuser:
            self.message_user(
                request,
                "Bu harakat faqat superuser uchun. `python manage.py reset_and_seed` ni serverda ishlating.",
                level=messages.ERROR,
            )
            return
        try:
            call_command('reset_and_seed', verbosity=0)
            self.message_user(
                request,
                "reset_and_seed bajarildi: ideal testlar + namuna savollar.",
                level=messages.WARNING,
            )
        except Exception as e:
            self.message_user(request, f"Seeding xatolik: {e}", level=messages.ERROR)


# Question Admin - savol qo'shish qulay (yangi format: part/task ko'rsatish)
@admin.register(Question)
class QuestionAdmin(ImportExportModelAdmin):
    form = QuestionAdminForm
    list_display = ['test', 'order', 'part_or_task_display', 'question_type', 'question_text_short', 'correct_answer', 'points', 'created_at']
    list_filter = ['test__category', 'test__test_type', 'test__is_active', 'question_type', 'created_at']
    search_fields = ['question_text', 'option_a', 'option_b', 'option_c', 'option_d', 'test__title']
    ordering = ['test', 'order']
    list_per_page = 30
    autocomplete_fields = ['test']
    list_select_related = ['test', 'test__category']
    save_as = True
    save_on_top = True
    resource_class = QuestionResource

    def part_or_task_display(self, obj):
        opts = obj.options_json or {}
        part = opts.get('part')
        if part is not None:
            if obj.test and obj.test.test_type == 'writing':
                return f"Task {part}"
            return f"Part {part}"
        return '—'
    part_or_task_display.short_description = "Part / Task"

    fieldsets = (
        ('Asosiy', {
            'fields': (
                'test',
                'order',
                'question_type',
                'question_text',
                'question_image',
                'points',
                # Admin ixtiyoriy ajratib turadigan UI presetlar (instruction/banner + prompt)
                'instruction_box_style',
                'prompt_text_style',
            ),
            'description': (
                "Oddiy foydalanuvchi: JSON yozishingiz shart emas. Quyidagi oddiy maydonlarni to'ldiring — "
                "sistema avtomatik tarzda kerakli JSON ni yaratadi."
            )
        }),
        ('MCQ / True-False / Yes-No-Not Given', {
            'fields': (
                'max_choices', 'mcq_options_advanced',
                'option_a', 'option_b', 'option_c', 'option_d', 'correct_answer',
            ),
            'classes': ('question-mcq-fields',),
            'description': (
                "<strong>MCQ moslashuvchan:</strong> «MCQ variantlar (ro'yxat)» — har satr harf|matn (3 ta, 5 ta variant). "
                "Bo'sh bo'lsa A–D. Tanlash 1 = bitta; 2 = ikki harf (a,e). "
                "True/False va boshqalar — avvalgidek."
            )
        }),
        ('Fill-in / Matching / List Selection — oddiy maydonlar (JSON emas)', {
            'fields': (
                'part_number',
                'instruction_text',
                'fill_answers',
                'writing_task_images',
                'matching_items',
                'matching_options',
                'matching_correct',
                'list_options_simple',
                'list_correct_simple',
            ),
            'classes': ('question-fill-fields',),
            'description': (
                "Bu maydonlarni to'ldirsangiz, JSON avtomatik yoziladi. Notes/Summary: savol matnida [1], [2], [3] yozing; "
                "To'g'ri javoblar: vergul bilan. "
                "<strong>Reading 2–3 ta passage</strong> bo'lsa, har bir savol uchun «Part raqami» ni 1, 2 yoki 3 qilib belgilang — "
                "aks holda tizim savollarni passage tartibiga bo'lib beradi. "
                "Matching uchun yuqoridagi inline yo'riqnomani o'qing."
            )
        }),
        ('Advanced JSON (faqat mutaxassis — odatda kerak emas)', {
            'fields': ('correct_answer_json', 'options_json'),
            'classes': ('collapse',),
            'description': (
                "Oddiy foydalanuvchi bu blokni ochmasin. Yuqoridagi oddiy maydonlar yetarli. "
                "Faqat maxsus holatlar (masalan, Writing da bir nechta rasm) uchun ishlatiladi."
            )
        }),
        ('Tushuntirish va Listening', {
            'fields': ('explanation', 'audio_timestamp')
        }),
    )

    class Media:
        js = ('core/js/question_admin.js',)
        css = {'all': ('core/css/question_admin.css',)}

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra_context = extra_context or {}
        extra_context['question_type_rules_json'] = question_type_rules_json()
        return super().change_view(request, object_id, form_url, extra_context=extra_context)

    def add_view(self, request, form_url='', extra_context=None):
        extra_context = extra_context or {}
        extra_context['question_type_rules_json'] = question_type_rules_json()
        return super().add_view(request, form_url, extra_context=extra_context)

    def question_text_short(self, obj):
        t = obj.question_text or ''
        return (t[:80] + '...') if len(t) > 80 else t
    question_text_short.short_description = "Savol"
