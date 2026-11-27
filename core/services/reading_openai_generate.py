"""Admin: OpenAI orqali Reading test yaratish (PDF/Gemini oqimiga tegmaydi)."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

from core.models import Category, Question, Test
from core.services.reading_pdf_import import persist_imported_tests

_JSON_FENCE_RE = re.compile(
    r'^```(?:json)?\s*\n?(.*?)\n?```\s*$',
    re.IGNORECASE | re.DOTALL,
)

# Listening/Writing uchun emas — faqat Academic Reading
READING_GENERATE_TYPES: list[tuple[str, str]] = [
    (code, label)
    for code, label in Question.QUESTION_TYPES
    if code not in ('essay', 'notes_completion')
]
READING_GENERATE_TYPE_CODES = {c for c, _ in READING_GENERATE_TYPES}

DEFAULT_SELECTED_TYPES = (
    'true_false_not_given',
    'yes_no_not_given',
    'matching_headings',
    'matching_info',
    'summary_completion',
    'mcq',
    'short_answer',
)


def _openai_model() -> str:
    return (
        os.environ.get('OPENAI_READING_MODEL', '').strip()
        or os.environ.get('OPENAI_MODEL', '').strip()
        or 'gpt-4o-mini'
    )


def _call_openai_json(
    *,
    system: str,
    user: str,
    model: str = '',
    temperature: float = 0.45,
    timeout: int = 150,
) -> dict:
    """OpenAI Chat Completions → JSON object (writing feedback parseriga bog‘lanmaydi)."""
    api_key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not api_key:
        raise ValueError('OPENAI_API_KEY topilmadi. .env ga kalit qo‘ying.')
    endpoint = os.environ.get('OPENAI_API_URL', 'https://api.openai.com/v1/chat/completions').strip()
    model_name = (model or _openai_model()).strip()
    body = {
        'model': model_name,
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': user},
        ],
        'temperature': temperature,
        'max_tokens': 16384,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {api_key}',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', errors='ignore')
        raise ValueError(f"OpenAI xatosi: {detail or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"OpenAI bilan aloqa bo‘lmadi: {exc.reason}") from exc

    try:
        content = raw['choices'][0]['message']['content']
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError('OpenAI javob formati noto‘g‘ri') from exc

    if isinstance(content, dict):
        return content
    text = (content or '').strip()
    if not text:
        raise ValueError('OpenAI bo‘sh javob qaytardi')
    fence = _JSON_FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError('OpenAI JSON qaytarmadi') from exc
    if not isinstance(data, dict):
        raise ValueError('OpenAI JSON object emas')
    return data


def _build_prompt(
    *,
    difficulty: str,
    question_types: list[str],
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> tuple[str, str]:
    types_csv = ', '.join(question_types)
    topic_line = (topic_hint or '').strip() or 'varied Academic IELTS topics (science, history, environment, society)'
    system = (
        'You are an expert IELTS Academic Reading test writer for a computer-delivered exam UI '
        '(left passage, right questions, Part 1–3). Return ONLY valid JSON.'
    )
    user = f"""Create ONE complete IELTS Academic Reading practice test (test {index} of {total}).

Difficulty: {difficulty}
Allowed question_type values ONLY: {types_csv}
Topic focus: {topic_line}

Return JSON with this exact shape:
{{
  "title": "short Academic Reading title",
  "difficulty": "{difficulty}",
  "passages": [
    {{
      "order": 1,
      "title": "Passage title",
      "subtitle": "optional italic subtitle",
      "text": "full passage 700–900 words; Passage 2/3 with lettered paragraphs start lines with A / B / C…"
    }}
  ],
  "questions": [
    {{
      "order": 1,
      "part": 1,
      "group_title": "Questions 1-6",
      "question_type": "one of the allowed types",
      "question_text": "stem or summary/notes body with ___ blanks",
      "instruction": "full IELTS block instruction",
      "options": ["A text", "B text"],
      "correct_answer": "a or TRUE or short string",
      "correct_answers": ["blank", "answers"],
      "items": [{{"id": "14", "text": "Paragraph A"}}],
      "headings": [{{"id": "i", "text": "heading"}}],
      "matching_correct": {{"14": "ii"}},
      "box_title": "optional"
    }}
  ]
}}

Rules (strict):
- Exactly 3 passages (order 1–3). Passage texts must support the questions; invent realistic academic content.
- About 40 questions: orders 1–13 part 1, 14–26 part 2, 27–40 part 3.
- Use ONLY the allowed question_type values; distribute them across parts like a real Cambridge paper.
- Prefer one DB row per question number (order = IELTS number). For matching_headings you may use ONE multi-item row whose items ids are the question numbers (e.g. 14–20).
- group_title + instruction on every question in a block.
- Fill/summary: use ___ in question_text; correct_answers in order.
- TFNG/YNNG: correct_answer TRUE/FALSE/NOT GIVEN or YES/NO/NOT GIVEN.
- MCQ: 3–4 options; correct_answer letter a/b/c/d.
- Every question must have a verifiable correct answer from the passage.
- Do not include Listening or Writing types.
"""
    return system, user


def _unwrap_test_object(data: dict) -> dict:
    """{"tests":[...]} yoki to‘g‘ridan-to‘g‘ri test object."""
    if not isinstance(data, dict):
        raise ValueError('OpenAI test object qaytarmadi')
    tests = data.get('tests')
    if isinstance(tests, list):
        for item in tests:
            if isinstance(item, dict) and (
                isinstance(item.get('passages'), list) or isinstance(item.get('questions'), list)
            ):
                return item
        # tests[] bor lekin ichida mos object yo‘q
        if tests and isinstance(tests[0], dict):
            return tests[0]
    return data


def _normalize_raw_test(data: dict, *, difficulty: str) -> dict:
    """OpenAI javobini persist_imported_tests kutadigan shaklga keltirish."""
    data = _unwrap_test_object(data)
    title = str(data.get('title') or 'OpenAI Reading Practice').strip()[:300] or 'OpenAI Reading Practice'
    diff = str(data.get('difficulty') or difficulty).strip().lower()
    if diff not in ('easy', 'medium', 'hard'):
        diff = difficulty if difficulty in ('easy', 'medium', 'hard') else 'medium'
    raw_passages = data.get('passages') if isinstance(data.get('passages'), list) else []
    raw_questions = data.get('questions') if isinstance(data.get('questions'), list) else []
    passages = [p for p in raw_passages if isinstance(p, dict) and str(p.get('text') or '').strip()]
    questions = []
    for q in raw_questions:
        if not isinstance(q, dict):
            continue
        # Listening/Writing aralashmasin
        qt = str(q.get('question_type') or '').strip().lower().replace(' ', '_').replace('-', '_')
        if qt in ('essay', 'notes_completion'):
            continue
        questions.append(q)
    if not passages:
        raise ValueError('OpenAI passage qaytarmadi')
    if not questions:
        raise ValueError('OpenAI savol qaytarmadi')
    return {
        'title': title,
        'difficulty': diff,
        'passages': passages,
        'questions': questions,
    }


def generate_one_reading_test_dict(
    *,
    difficulty: str = 'medium',
    question_types: list[str] | None = None,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> dict:
    types = [
        t for t in (question_types or list(DEFAULT_SELECTED_TYPES))
        if t in READING_GENERATE_TYPE_CODES
    ]
    if not types:
        raise ValueError('Kamida bitta Reading savol turi tanlang.')
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'
    system, user = _build_prompt(
        difficulty=difficulty,
        question_types=types,
        topic_hint=topic_hint,
        index=index,
        total=total,
    )
    data = _call_openai_json(system=system, user=user)
    return _normalize_raw_test(data, difficulty=difficulty)


def generate_reading_tests_with_openai(
    *,
    category: Category,
    difficulty: str = 'medium',
    test_count: int = 1,
    question_types: list[str] | None = None,
    topic_hint: str = '',
    title_prefix: str = '',
) -> list[Test]:
    """
    OpenAI dan N ta Reading test yasab, inactive holatda DB ga yozadi.
    Har bir test alohida API chaqiruv (sifat + token limitti uchun).
    """
    try:
        n = max(1, min(5, int(test_count)))
    except (TypeError, ValueError):
        n = 1
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'
    types = [
        t for t in (question_types or list(DEFAULT_SELECTED_TYPES))
        if t in READING_GENERATE_TYPE_CODES
    ]
    if not types:
        raise ValueError('Kamida bitta Reading savol turi tanlang.')
    created: list[Test] = []
    for i in range(1, n + 1):
        raw = generate_one_reading_test_dict(
            difficulty=difficulty,
            question_types=types,
            topic_hint=topic_hint,
            index=i,
            total=n,
        )
        batch = persist_imported_tests(
            [raw],
            category=category,
            default_difficulty=difficulty,
            title_prefix=title_prefix,
        )
        if not batch:
            raise ValueError(f'{i}-chi test saqlanmadi (passage/savol bo‘sh).')
        # Tavsif: OpenAI ekanligini belgilash
        t = batch[0]
        t.description = 'OpenAI generate (Reading). Tekshirib faollashtiring.'
        t.save(update_fields=['description'])
        created.append(t)
    return created
