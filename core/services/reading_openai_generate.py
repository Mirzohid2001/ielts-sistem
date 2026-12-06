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

# Writing essay dan tashqari — Reading (notes_completion ham DB/AI da uchraydi)
READING_GENERATE_TYPES: list[tuple[str, str]] = [
    (code, label)
    for code, label in Question.QUESTION_TYPES
    if code not in ('essay',)
]
READING_GENERATE_TYPE_CODES = {c for c, _ in READING_GENERATE_TYPES}

# Tonacademyuz Full Reading blueprint — tip checkbox strukturani buzmasin
DEFAULT_SELECTED_TYPES = (
    'true_false_not_given',
    'notes_completion',
    'matching_headings',
    'mcq',
    'sentence_completion',
    'yes_no_not_given',
    'summary_box',
)
BLUEPRINT_READING_TYPES = DEFAULT_SELECTED_TYPES


def _openai_model() -> str:
    """Reading paper+passages: default gpt-4o (OPENAI_MODEL/mini Writing uchun — bu yerda e’tiborsiz)."""
    return (
        os.environ.get('OPENAI_READING_MODEL', '').strip()
        or 'gpt-4o'
    )


def _call_openai_json(
    *,
    system: str,
    user: str,
    model: str = '',
    temperature: float = 0.45,
    timeout: int = 180,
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
        choice0 = raw['choices'][0]
        content = choice0['message']['content']
        finish = str(choice0.get('finish_reason') or '')
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError('OpenAI javob formati noto‘g‘ri') from exc

    if isinstance(content, dict):
        data = content
    else:
        text = (content or '').strip()
        if not text:
            raise ValueError('OpenAI bo‘sh javob qaytardi')
        fence = _JSON_FENCE_RE.match(text)
        if fence:
            text = fence.group(1).strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            hint = ' (javob kesilgan — max_tokens)' if finish == 'length' else ''
            raise ValueError(f'OpenAI JSON qaytarmadi{hint}') from exc
        if not isinstance(data, dict):
            raise ValueError('OpenAI JSON object emas')
    if finish == 'length':
        # Caller repair qilishi mumkin; flag saqlaymiz
        data = dict(data)
        data['_truncated'] = True
    return data


def _build_reading_questions_prompt(
    *,
    difficulty: str,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> tuple[str, str]:
    """Bosqich 1: faqat savol qog‘ozi (Tonacademyuz Reading Full Test layout)."""
    topic_line = (topic_hint or '').strip() or (
        'fresh original Academic topics: coastal engineering; biology/organism behaviour; '
        'science publishing / research methods'
    )
    system = (
        'You are a Cambridge IELTS Academic Reading item writer for Tonacademyuz CD exams. '
        'Return ONLY valid JSON with keys title, difficulty, questions (no passages yet). '
        'Clone the PAPER LAYOUT of IELTS_Reading_Practice_Test_Tonacademyuz.html in structure. '
        'Invent original content — do not copy published Cambridge or Tonacademy passages.'
    )
    user = f"""Create the QUESTION PAPER only for Academic Reading test {index} of {total}.

Difficulty: {difficulty}
Topic focus: {topic_line}

Return JSON:
{{
  "title": "short original title",
  "difficulty": "{difficulty}",
  "questions": [ /* blocks below — COMPLETE */ ]
}}

MANDATORY BLOCKS (~40 marks). Prefer multi-item / multi-blank rows where natural:

1) Part1 TFNG — SIX true_false_not_given, orders 1–6, part=1, group_title="Questions 1-6"
   instruction: "Do the following statements agree with the information given in Reading Passage 1?"
   Each: full statement stem; correct_answer: TRUE|FALSE|NOT GIVEN (or a/b/c)

2) Part1 notes — ONE notes_completion, order=7, part=1, group_title="Questions 7-13"
   instruction: "Complete the notes below. Choose ONE WORD AND/OR A NUMBER from the passage for each answer."
   question_text: titled notes with section headings + bullets; exactly 7 ___ blanks
   correct_answers: 7 values (| alternatives OK)

3) Part2 headings — ONE matching_headings, order=14, part=2, group_title="Questions 14-20"
   instruction: "Reading Passage 2 has seven paragraphs, A–G. Choose the correct heading…"
   items: seven {{"id":"14".."20","text":"Paragraph A"}} … G
   headings: ≥9 roman ids i,ii,… with full heading texts (include unused distractors)
   matching_correct: complete for all seven

4) Part2 Choose TWO — ONE mcq, order=21, part=2, group_title="Questions 21-22", max_choices=2
   instruction: "Choose TWO letters, A-E."
   options A–E full texts; correct_answers: two letters

5) Part2 sentences — ONE sentence_completion (or summary_completion), order=23, part=2,
   group_title="Questions 23-26"
   instruction: "Complete the sentences below. Choose NO MORE THAN TWO WORDS from the passage…"
   question_text: 4 sentences each with one ___; correct_answers: 4 answers

6) Part3 MCQ — FIVE mcq, orders 27–31, part=3, group_title="Questions 27-31"
   instruction: "Choose the correct letter, A, B, C or D."
   Each: stem + 4 options with full texts; correct_answer letter

7) Part3 YNNG — FIVE yes_no_not_given, orders 32–36, part=3, group_title="Questions 32-36"
   instruction: YES/NO/NOT GIVEN claims-of-writer table
   correct_answer: YES|NO|NOT GIVEN

8) Part3 summary box — ONE summary_box, order=37, part=3, group_title="Questions 37-40"
   instruction: "Complete the summary using the list of words, A-I, below."
   question_text: short titled summary with [37] [38] [39] [40] slots (or ___)
   options/headings: nine {{"letter"/"id":"a".."i","text":"word"}}
   matching_correct: map "37"→letter … "40"→letter (or 1..4 — import remaps)

STRICT types only: true_false_not_given, notes_completion, matching_headings, mcq,
sentence_completion, summary_completion, yes_no_not_given, summary_box.
Every MCQ must include full option texts. Answers must be determinable from a future passage.
"""
    return system, user


def _build_reading_part_questions_prompt(
    *,
    part: int,
    difficulty: str,
    topic_hint: str = '',
    title_hint: str = '',
) -> tuple[str, str]:
    """Bitta Reading part (1/2/3) savollari — kichik JSON, truncatsiya kam."""
    topic_line = (topic_hint or '').strip() or 'original Academic IELTS topic'
    title_line = (title_hint or '').strip() or 'match the topic'
    system = (
        'You are a Cambridge IELTS Academic Reading item writer. '
        'Return ONLY valid JSON with key "questions". No passages.'
    )
    if part == 1:
        blocks = """
Return questions for Part 1 ONLY (orders 1–13):
1) SIX true_false_not_given, orders 1–6, part=1, group_title="Questions 1-6"
   correct_answer: TRUE|FALSE|NOT GIVEN
2) ONE notes_completion, order=7, part=1, group_title="Questions 7-13"
   question_text with exactly 7 ___ blanks; correct_answers length 7
"""
    elif part == 2:
        blocks = """
Return questions for Part 2 ONLY (orders 14–26):
1) ONE matching_headings, order=14, part=2, group_title="Questions 14-20"
   items: seven {"id":"14".."20","text":"Paragraph A"} … G
   headings: ≥9 roman i–ix with full texts; matching_correct for all seven
2) ONE mcq, order=21, part=2, group_title="Questions 21-22", max_choices=2
   options A–E; correct_answers: two letters
3) ONE sentence_completion, order=23, part=2, group_title="Questions 23-26"
   four sentences with ___; correct_answers length 4
"""
    else:
        blocks = """
Return questions for Part 3 ONLY (orders 27–40):
1) FIVE mcq, orders 27–31, part=3, group_title="Questions 27-31"
   each: 4 options A–D with full texts; correct_answer letter
2) FIVE yes_no_not_given, orders 32–36, part=3, group_title="Questions 32-36"
   correct_answer: YES|NO|NOT GIVEN
3) ONE summary_box, order=37, part=3, group_title="Questions 37-40"
   question_text with [37][38][39][40]; options A–I words;
   matching_correct for 37–40
"""
    user = f"""Create Part {part} questions only.

Difficulty: {difficulty}
Topic: {topic_line}
Paper title hint: {title_line}

Return JSON: {{ "questions": [ ... ] }}
{blocks}
Every question needs instruction + group_title. No other parts.
"""
    return system, user


def _generate_reading_paper_chunked(
    *,
    difficulty: str,
    topic_hint: str = '',
    model: str = '',
) -> dict:
    """Part1+Part2+Part3 alohida API — to‘liq 40 ball ishonchliroq."""
    model = (model or _openai_model()).strip()
    title = 'OpenAI Reading Practice'
    all_q: list[dict] = []
    for part in (1, 2, 3):
        sys_p, user_p = _build_reading_part_questions_prompt(
            part=part,
            difficulty=difficulty,
            topic_hint=topic_hint,
            title_hint=title,
        )
        raw = _call_openai_json(
            system=sys_p, user=user_p, model=model, temperature=0.25, timeout=240,
        )
        qs = raw.get('questions') if isinstance(raw, dict) else None
        if not isinstance(qs, list) or not qs:
            # bir marta part repair
            raw = _call_openai_json(
                system=sys_p,
                user=user_p + f'\n\nPrevious Part {part} empty/invalid. Return FULL Part {part} questions only.',
                model=model,
                temperature=0.15,
                timeout=240,
            )
            qs = raw.get('questions') if isinstance(raw, dict) else None
        if not isinstance(qs, list) or not qs:
            raise ValueError(f'OpenAI Part {part} savollarini bermadi')
        if part == 1 and isinstance(raw, dict) and str(raw.get('title') or '').strip():
            title = str(raw.get('title')).strip()[:300]
        all_q.extend([q for q in qs if isinstance(q, dict)])
    return {
        'title': title,
        'difficulty': difficulty,
        'passages': _stub_passages(),
        'questions': all_q,
    }


def _build_reading_passages_prompt(
    *,
    difficulty: str,
    paper: dict,
    topic_hint: str = '',
) -> tuple[str, str]:
    """Bosqich 2: savollarga mos 3 ta Academic passage."""
    q_compact = []
    for q in paper.get('questions') or []:
        if not isinstance(q, dict):
            continue
        q_compact.append({
            'order': q.get('order'),
            'part': q.get('part'),
            'question_type': q.get('question_type'),
            'question_text': str(q.get('question_text') or '')[:260],
            'correct_answer': q.get('correct_answer'),
            'correct_answers': q.get('correct_answers'),
            'matching_correct': q.get('matching_correct'),
            'options': q.get('options'),
            'items': q.get('items'),
            'headings': q.get('headings'),
            'max_choices': q.get('max_choices'),
        })
    paper_json = json.dumps({
        'title': paper.get('title'),
        'difficulty': difficulty,
        'questions': q_compact,
    }, ensure_ascii=False)[:14000]
    topic_line = (topic_hint or '').strip()
    system = (
        'You write IELTS Academic Reading passages that exactly support a given question paper. '
        'Return ONLY JSON with key "passages". Original academic English; no stage directions.'
    )
    user = f"""Write exactly 3 Reading passages for this question paper.

Topic hint: {topic_line or 'match the paper'}
Difficulty: {difficulty}

QUESTION PAPER JSON:
{paper_json}

Return:
{{
  "passages": [
    {{"order": 1, "title": "...", "subtitle": "optional", "text": "700–950 words"}},
    {{"order": 2, "title": "...", "subtitle": "optional", "text": "lettered A–G paragraphs; 700–950 words"}},
    {{"order": 3, "title": "...", "subtitle": "optional", "text": "700–950 words"}}
  ]
}}

Rules:
- Passage 1 supports Q1–13; Passage 2 supports Q14–26; Passage 3 supports Q27–40.
- Passage 2 MUST start paragraphs with letter labels on their own lines: "A …", "B …", … "G …"
  (matching_headings items map to these letters).
- Every correct answer must appear naturally (or be clearly inferable) in the matching passage.
- TFNG/YNNG: include True/Yes facts, False/No contradictions, and Not Given gaps.
- Aim ≥700 words per passage (≥4500 characters). Formal Academic register.
- Do NOT invent answers that contradict the paper JSON.
"""
    return system, user


def _build_prompt(
    *,
    difficulty: str,
    question_types: list[str] | None = None,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> tuple[str, str]:
    """Legacy single-prompt (tests); production uses two-pass helpers."""
    _ = question_types
    return _build_reading_questions_prompt(
        difficulty=difficulty,
        topic_hint=topic_hint,
        index=index,
        total=total,
    )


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
        if tests and isinstance(tests[0], dict):
            return tests[0]
    return data


def _part_from_order(order: int) -> int:
    try:
        o = int(order)
    except (TypeError, ValueError):
        o = 1
    if o <= 13:
        return 1
    if o <= 26:
        return 2
    return 3


def _enrich_reading_questions(questions: list[dict]) -> list[dict]:
    out: list[dict] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        row = dict(q)
        try:
            order = int(row.get('order') or 0)
        except (TypeError, ValueError):
            order = 0
        if order < 1:
            order = len(out) + 1
            row['order'] = order
        row['part'] = _part_from_order(order)
        qt = str(row.get('question_type') or '').strip().lower().replace(' ', '_').replace('-', '_')
        # aliases
        aliases = {
            'tfng': 'true_false_not_given',
            'true_false_ng': 'true_false_not_given',
            'ynng': 'yes_no_not_given',
            'notes': 'notes_completion',
            'headings': 'matching_headings',
            'summary_with_box': 'summary_box',
        }
        row['question_type'] = aliases.get(qt, qt)
        qt = row['question_type']
        if qt == 'mcq':
            opts = row.get('options')
            cleaned = []
            if isinstance(opts, list):
                for i, opt in enumerate(opts):
                    if isinstance(opt, dict):
                        letter = str(opt.get('letter') or opt.get('id') or chr(97 + i)).strip().lower()[:1]
                        text = str(opt.get('text') or '').strip()
                    else:
                        letter = chr(97 + i)
                        text = str(opt).strip()
                        text = re.sub(r'^[A-Ha-h][\)\.\:]\s*', '', text)
                    if text:
                        cleaned.append({'letter': letter or chr(97 + i), 'text': text})
            if cleaned:
                row['options'] = cleaned
            try:
                mc = int(row.get('max_choices') or 1)
            except (TypeError, ValueError):
                mc = 1
            letters_from_list = []
            if isinstance(row.get('correct_answers'), list):
                letters_from_list = [
                    str(a).strip().lower()[:1]
                    for a in row['correct_answers']
                    if str(a).strip() and str(a).strip().lower()[:1].isalpha()
                ]
            if len(letters_from_list) >= 2:
                row['max_choices'] = max(mc, len(letters_from_list))
                row['correct_answers'] = letters_from_list
                row['correct_answer'] = ','.join(letters_from_list)
            if not str(row.get('instruction') or '').strip():
                if int(row.get('max_choices') or 1) >= 2:
                    row['instruction'] = 'Choose TWO letters, A-E.'
                else:
                    row['instruction'] = 'Choose the correct letter, A, B, C or D.'
        if qt in (
            'notes_completion', 'fill_blank', 'summary_completion',
            'sentence_completion', 'table_completion',
        ) and not str(row.get('instruction') or '').strip():
            row['instruction'] = 'Choose ONE WORD AND/OR A NUMBER from the passage for each answer.'
        if not str(row.get('group_title') or '').strip():
            p = row['part']
            bands = {1: 'Questions 1-13', 2: 'Questions 14-26', 3: 'Questions 27-40'}
            row['group_title'] = bands.get(p, f'Questions {order}')
        out.append(row)
    return out


def _count_reading_mark_slots(questions: list) -> int:
    slots = 0
    for q in questions:
        if not isinstance(q, dict):
            continue
        qt = str(q.get('question_type') or '').lower()
        if qt in (
            'notes_completion', 'fill_blank', 'summary_completion',
            'sentence_completion', 'table_completion', 'short_answer',
        ):
            answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
            text = str(q.get('question_text') or '')
            n_blank = len(re.findall(r'_{2,}|\[[^\]]+\]', text))
            slots += max(len(answers), n_blank, 1)
        elif qt == 'summary_box':
            answers_map = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else {}
            text = str(q.get('question_text') or '')
            n_slot = len(re.findall(r'\[[^\]]+\]|_{2,}', text))
            slots += max(len(answers_map), n_slot, 1)
        elif qt == 'mcq':
            try:
                mc = int(q.get('max_choices') or 1)
            except (TypeError, ValueError):
                mc = 1
            if mc < 2 and isinstance(q.get('correct_answers'), list) and len(q['correct_answers']) >= 2:
                mc = len(q['correct_answers'])
            slots += max(1, mc)
        elif qt == 'list_selection':
            answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
            slots += max(len(answers), 2)
        elif qt.startswith('matching') or qt == 'classification':
            items = q.get('items') if isinstance(q.get('items'), list) else []
            corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else {}
            slots += max(len(items), len(corr), 1)
        else:
            slots += 1
    return slots


def _passage_word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9']+", text or ''))


def _answer_alternatives(raw: str) -> list[str]:
    return [p.strip() for p in str(raw or '').split('|') if p.strip()]


def _haystack_has_answer(haystack_cf: str, answer: str) -> bool:
    """Literal (yoki | alternative) passage/script ichida borligini tekshiradi."""
    hay = (haystack_cf or '').casefold()
    hay_compact = hay.replace(',', '').replace(' ', '')
    for alt in _answer_alternatives(answer):
        a = alt.casefold().strip()
        if not a:
            continue
        if a in hay:
            return True
        a2 = a.replace(',', '').replace(' ', '')
        if len(a2) >= 2 and a2 in hay_compact:
            return True
        # butun so‘z (qisqa raqamlar uchun)
        if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", hay):
            return True
    return False


def _option_bank(q: dict) -> dict[str, str]:
    """letter → text (summary_box / MCQ)."""
    bank: dict[str, str] = {}
    for key in ('options', 'headings'):
        rows = q.get(key) if isinstance(q.get(key), list) else []
        for i, opt in enumerate(rows):
            if isinstance(opt, dict):
                letter = str(opt.get('letter') or opt.get('id') or chr(97 + i)).strip().lower()[:1]
                text = str(opt.get('text') or '').strip()
            else:
                letter = chr(97 + i)
                text = str(opt).strip()
                text = re.sub(r'^[A-Ia-i][\)\.\:]\s*', '', text)
            if letter and text:
                bank[letter] = text
    return bank


def _validate_reading_answer_grounding(data: dict) -> list[str]:
    """Fill/notes/sentence/summary_box javoblari mos passage matnida bo‘lishi kerak."""
    passages = [p for p in (data.get('passages') or []) if isinstance(p, dict)]
    questions = [q for q in (data.get('questions') or []) if isinstance(q, dict)]
    if len(passages) < 3 or not questions:
        return []
    by_part: dict[int, str] = {}
    for i, p in enumerate(passages, start=1):
        try:
            order = int(p.get('order') or i)
        except (TypeError, ValueError):
            order = i
        by_part[max(1, min(3, order))] = str(p.get('text') or '')

    fill_types = (
        'notes_completion', 'fill_blank', 'summary_completion',
        'sentence_completion', 'table_completion', 'short_answer',
    )
    missing: list[str] = []
    for q in questions:
        qt = str(q.get('question_type') or '').lower()
        try:
            order = int(q.get('order') or 0)
        except (TypeError, ValueError):
            order = 0
        part = _part_from_order(order) if order else max(1, min(3, int(q.get('part') or 1)))
        hay = by_part.get(part, '')
        if qt in fill_types:
            answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
            for a in answers:
                if str(a).strip() and not _haystack_has_answer(hay, str(a)):
                    missing.append(f'P{part}/Q{order} «{str(a).split("|")[0].strip()}»')
        elif qt == 'summary_box':
            corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else {}
            bank = _option_bank(q)
            for _slot, letter in corr.items():
                L = str(letter).strip().lower()[:1]
                word = bank.get(L) or ''
                if word and not _haystack_has_answer(hay, word):
                    missing.append(f'P{part}/summary «{word}»')
    if not missing:
        return []
    # 1 ta miss — soft (paraphrase); 2+ — hard
    if len(missing) == 1:
        return [f'Grounding ogohlantirish (1): {missing[0]}']
    return [
        'Grounding: passageda topilmadi (' + str(len(missing)) + '): '
        + '; '.join(missing[:8])
    ]


def _validate_reading_quality(data: dict) -> list[str]:
    """Tonacademyuz Full Reading blueprint sifat tekshiruvi."""
    errors: list[str] = []
    passages = [p for p in (data.get('passages') or []) if isinstance(p, dict)]
    questions = [q for q in (data.get('questions') or []) if isinstance(q, dict)]

    if len(passages) < 3:
        errors.append(f'3 ta passage kerak (bor: {len(passages)})')
    for i, p in enumerate(passages[:3], start=1):
        text = str(p.get('text') or '')
        words = _passage_word_count(text)
        if words < 450:
            errors.append(f'Passage {i} juda qisqa ({words} so‘z) — kamida ~450+')
        if i == 2:
            letters = set(re.findall(r'(?m)^([A-G])\b', text))
            if len(letters) < 5:
                errors.append('Passage 2 da A–G harfli paragraf kam (matching_headings uchun)')

    mark_slots = _count_reading_mark_slots(questions)
    if mark_slots < 38:
        errors.append(f'Ball slotlari kam: {mark_slots} (ideal 40; kamida 38)')

    def _band(q: dict) -> int:
        try:
            return _part_from_order(int(q.get('order') or 0))
        except (TypeError, ValueError):
            return 1

    tfng = [
        q for q in questions
        if str(q.get('question_type') or '').lower() in ('true_false_not_given', 'true_false')
        and _band(q) == 1
    ]
    if len(tfng) < 5:
        errors.append(f'Part1 TFNG kam: {len(tfng)} (kamida 5–6, Questions 1–6)')
    for q in tfng:
        if not str(q.get('correct_answer') or '').strip():
            errors.append(f'TFNG to‘g‘ri javob yo‘q (order={q.get("order")})')
            break

    notes = [
        q for q in questions
        if str(q.get('question_type') or '').lower() in (
            'notes_completion', 'fill_blank', 'summary_completion', 'table_completion',
        )
        and _band(q) == 1
    ]
    notes_slots = 0
    for q in notes:
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        text = str(q.get('question_text') or '')
        n_blank = len(re.findall(r'_{2,}|\[[^\]]+\]', text))
        if n_blank >= 3 and answers and len(answers) != n_blank:
            errors.append(
                f'notes blank/javob soni mos emas (order={q.get("order")}: {n_blank} vs {len(answers)})'
            )
        notes_slots = max(notes_slots, len(answers), n_blank)
    if notes_slots < 6:
        errors.append('Part1 notes/fill 6–7 blank kerak (Questions 7–13)')

    headings = [
        q for q in questions
        if str(q.get('question_type') or '').lower() == 'matching_headings'
    ]
    head_items = 0
    for q in headings:
        items = q.get('items') if isinstance(q.get('items'), list) else []
        head_items = max(head_items, len(items))
    if head_items < 6:
        errors.append('Part2 matching_headings yo‘q yoki items < 6 (Questions 14–20)')

    choose_two = False
    for q in questions:
        if str(q.get('question_type') or '').lower() != 'mcq':
            continue
        try:
            mc = int(q.get('max_choices') or 1)
        except (TypeError, ValueError):
            mc = 1
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        letters = [
            str(a).strip().lower()[:1]
            for a in answers
            if str(a).strip() and str(a).strip().lower()[:1].isalpha()
        ]
        ca = str(q.get('correct_answer') or '')
        if len(letters) < 2 and ',' in ca:
            letters = [x.strip()[:1] for x in ca.split(',') if x.strip()[:1].isalpha()]
        if (mc >= 2 or len(set(letters)) >= 2) and len(set(letters)) >= 2:
            choose_two = True
            break
    if not choose_two:
        errors.append('Part2 Choose TWO MCQ yo‘q (2 ta to‘g‘ri harf, Questions 21–22)')

    sent = [
        q for q in questions
        if str(q.get('question_type') or '').lower() in (
            'sentence_completion', 'summary_completion', 'fill_blank',
        )
        and _band(q) == 2
    ]
    sent_slots = 0
    for q in sent:
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        text = str(q.get('question_text') or '')
        n_blank = len(re.findall(r'_{2,}|\[[^\]]+\]', text))
        if n_blank >= 3 and answers and len(answers) != n_blank:
            errors.append(
                f'sentence blank/javob soni mos emas (order={q.get("order")}: {n_blank} vs {len(answers)})'
            )
        sent_slots = max(sent_slots, len(answers), n_blank)
    if sent_slots < 3:
        errors.append('Part2 sentence/summary completion 3–4 blank kerak (Questions 23–26)')

    p3_mcq = [
        q for q in questions
        if str(q.get('question_type') or '').lower() == 'mcq'
        and _band(q) == 3
        and int(q.get('max_choices') or 1) < 2
    ]
    if len(p3_mcq) < 4:
        errors.append(f'Part3 MCQ kam: {len(p3_mcq)} (kamida 4–5, Questions 27–31)')

    ynng = [
        q for q in questions
        if str(q.get('question_type') or '').lower() == 'yes_no_not_given'
        and _band(q) == 3
    ]
    if len(ynng) < 4:
        errors.append(f'Part3 YNNG kam: {len(ynng)} (kamida 4–5, Questions 32–36)')
    for q in ynng:
        if not str(q.get('correct_answer') or '').strip():
            errors.append(f'YNNG to‘g‘ri javob yo‘q (order={q.get("order")})')
            break

    boxes = [q for q in questions if str(q.get('question_type') or '').lower() == 'summary_box']
    box_ok = False
    for q in boxes:
        text = str(q.get('question_text') or '')
        n_slot = len(re.findall(r'\[[^\]]+\]|_{2,}', text))
        corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else {}
        opts = q.get('options') if isinstance(q.get('options'), list) else []
        heads = q.get('headings') if isinstance(q.get('headings'), list) else []
        if n_slot >= 4 and len(corr) >= 4 and (len(opts) >= 8 or len(heads) >= 8):
            box_ok = True
            break
    if not box_ok:
        errors.append('Part3 summary_box 4 slot + matching_correct + A–I bank kerak (Questions 37–40)')

    covered = {_band(q) for q in questions}
    if not {1, 2, 3} <= covered:
        errors.append(f'Savollar 3 partni qoplamagan (bor: {sorted(covered)})')

    mcq_n = mcq_bad = 0
    for q in questions:
        if str(q.get('question_type') or '').lower() != 'mcq':
            continue
        mcq_n += 1
        opts = q.get('options') if isinstance(q.get('options'), list) else []
        good = 0
        for opt in opts:
            if isinstance(opt, dict) and str(opt.get('text') or '').strip():
                good += 1
            elif not isinstance(opt, dict) and str(opt).strip():
                good += 1
        need = 5 if int(q.get('max_choices') or 1) >= 2 else 4
        if good < need:
            mcq_bad += 1
        try:
            mc = int(q.get('max_choices') or 1)
        except (TypeError, ValueError):
            mc = 1
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        letters = [
            str(a).strip().lower()[:1]
            for a in answers
            if str(a).strip() and str(a).strip().lower()[:1].isalpha()
        ]
        ca = str(q.get('correct_answer') or '').strip().lower()
        if mc >= 2:
            if len(set(letters)) < 2 and len([x for x in ca.split(',') if x.strip()[:1].isalpha()]) < 2:
                errors.append(f'MCQ Choose TWO javoblari yo‘q (order={q.get("order")})')
        elif not ((ca and ca[0].isalpha()) or letters):
            errors.append(f'MCQ to‘g‘ri javob yo‘q (order={q.get("order")})')
    if mcq_n and mcq_bad:
        errors.append(f'{mcq_bad}/{mcq_n} ta MCQ da variant matnlari yetarli emas (A–D/A–E)')

    for q in questions:
        qt = str(q.get('question_type') or '').lower()
        if not (qt.startswith('matching') or qt in ('classification', 'summary_box')):
            continue
        if qt == 'summary_box':
            continue  # yuqorida tekshirildi
        items = q.get('items') if isinstance(q.get('items'), list) else []
        heads = q.get('headings') if isinstance(q.get('headings'), list) else []
        corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else None
        if len(items) < 2 or len(heads) < 3 or not corr:
            errors.append(f'{qt} items+headings+matching_correct to‘liq emas (order={q.get("order")})')
            break
        missing = 0
        for it in items:
            if isinstance(it, dict):
                key = str(it.get('id') if it.get('id') is not None else it.get('num') or '').strip()
            else:
                key = str(it).strip()
            if key and key not in corr and key.lower() not in {str(k).lower() for k in corr}:
                missing += 1
        if missing:
            errors.append(f'{qt} matching_correct to‘liq emas ({missing} item) order={q.get("order")}')
            break
    return errors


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
        qt = str(q.get('question_type') or '').strip().lower().replace(' ', '_').replace('-', '_')
        if qt == 'essay':
            continue
        questions.append(q)
    questions = _enrich_reading_questions(questions)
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


def _stub_passages() -> list[dict]:
    filler = ('Academic research explores patterns across societies and environments. ' * 60)
    p2 = '\n'.join(
        f'{L} {filler}' for L in 'ABCDEFG'
    )
    return [
        {'order': 1, 'title': 'Passage 1', 'text': filler},
        {'order': 2, 'title': 'Passage 2', 'text': p2},
        {'order': 3, 'title': 'Passage 3', 'text': filler},
    ]


def generate_one_reading_test_dict(
    *,
    difficulty: str = 'medium',
    question_types: list[str] | None = None,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> dict:
    # Tip tanlovi blueprintni buzmasin
    _ = question_types
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'
    model = _openai_model()

    # ——— Bosqich 1: savol qog‘ozi ———
    # Avval bitta to‘liq JSON; muvaffaqiyatsiz bo‘lsa Part1/2/3 alohida (ishonchliroq)
    sys_q, user_q = _build_reading_questions_prompt(
        difficulty=difficulty,
        topic_hint=topic_hint,
        index=index,
        total=total,
    )
    paper = None
    paper_errs: list[str] = []

    def _try_normalize_paper(raw: dict) -> tuple[dict | None, list[str]]:
        raw = dict(raw)
        if not isinstance(raw.get('passages'), list) or not raw.get('passages'):
            raw['passages'] = _stub_passages()
        try:
            candidate = _normalize_raw_test(raw, difficulty=difficulty)
        except ValueError as exc:
            return None, [str(exc)]
        errs = [
            e for e in _validate_reading_quality({**candidate, 'passages': _stub_passages()})
            if not e.startswith('Passage ')
        ]
        return candidate, errs

    # Full-paper: 1 asosiy + 1 repair
    for attempt in range(2):
        user_try = user_q if attempt == 0 else (
            user_q
            + '\n\nREJECTED. Return COMPLETE 40-mark questions JSON (all 8 blocks).\n- '
            + '\n- '.join(paper_errs[:6] or ['incomplete'])
        )
        raw_paper = _call_openai_json(
            system=sys_q,
            user=user_try,
            model=model,
            temperature=0.3 if attempt == 0 else 0.15,
            timeout=240,
        )
        candidate, errs = _try_normalize_paper(raw_paper)
        if candidate is None:
            paper_errs = errs or ['OpenAI savol JSON yaroqsiz']
            continue
        if paper is None or len(errs) < len(paper_errs):
            paper, paper_errs = candidate, errs
        elif paper is not None and len(errs) == len(paper_errs):
            if _count_reading_mark_slots(candidate['questions']) > _count_reading_mark_slots(paper['questions']):
                paper, paper_errs = candidate, errs
        if not paper_errs:
            break

    # Chunked fallback: Part 1 → 2 → 3
    if paper_errs:
        try:
            raw_chunked = _generate_reading_paper_chunked(
                difficulty=difficulty,
                topic_hint=topic_hint,
                model=model,
            )
            candidate, errs = _try_normalize_paper(raw_chunked)
            if candidate is not None and (paper is None or len(errs) <= len(paper_errs)):
                paper, paper_errs = candidate, errs
        except ValueError as exc:
            if not paper_errs:
                paper_errs = [str(exc)]

    if paper is None or paper_errs:
        detail = '; '.join((paper_errs or ['noma’lum'])[:4])
        raise ValueError(
            'OpenAI to‘liq Reading qog‘ozini (≈40 ball, Tonacademy blueprint) bermadi. '
            'Qayta urinib ko‘ring. Tafsilot: ' + detail
        )

    # ——— Bosqich 2: passages ———
    sys_p, user_p = _build_reading_passages_prompt(
        difficulty=difficulty, paper=paper, topic_hint=topic_hint,
    )
    raw_pass = _call_openai_json(
        system=sys_p, user=user_p, model=model, temperature=0.4, timeout=240,
    )
    passages = raw_pass.get('passages') if isinstance(raw_pass, dict) else None
    if not isinstance(passages, list) or len(passages) < 3:
        raw_pass = _call_openai_json(
            system=sys_p,
            user=user_p + '\n\nPrevious passages invalid. Return exactly 3 rich Academic passages.',
            model=model,
            temperature=0.35,
            timeout=240,
        )
        passages = raw_pass.get('passages') if isinstance(raw_pass, dict) else None
    if not isinstance(passages, list) or len(passages) < 3:
        raise ValueError('Reading 3 ta passage qaytarmadi')

    data = {
        'title': paper['title'],
        'difficulty': paper['difficulty'],
        'passages': passages,
        'questions': paper['questions'],
    }
    data = _normalize_raw_test(data, difficulty=difficulty)
    quality_errs = _validate_reading_quality(data)
    ground_errs = [
        e for e in _validate_reading_answer_grounding(data)
        if not e.startswith('Grounding ogohlantirish')
    ]
    combined = quality_errs + ground_errs
    if combined:
        passage_fixable = [
            e for e in combined
            if e.startswith('Passage ') or e.startswith('Grounding:')
        ]
        other = [e for e in combined if e not in passage_fixable]
        if other:
            raise ValueError('Reading sifati past: ' + '; '.join(other[:4]))
        if passage_fixable:
            raw_pass2 = _call_openai_json(
                system=sys_p,
                user=user_p
                + '\n\nFix passages. EVERY fill/notes/summary answer word must appear '
                'literally in the matching passage (Passage1←Q1–13, P2←Q14–26, P3←Q27–40).\n- '
                + '\n- '.join(passage_fixable),
                model=model,
                temperature=0.35,
                timeout=240,
            )
            passages2 = raw_pass2.get('passages') if isinstance(raw_pass2, dict) else None
            if isinstance(passages2, list) and len(passages2) >= 3:
                data['passages'] = passages2
                data = _normalize_raw_test(data, difficulty=difficulty)
                quality_errs = _validate_reading_quality(data)
                ground_errs = [
                    e for e in _validate_reading_answer_grounding(data)
                    if not e.startswith('Grounding ogohlantirish')
                ]
                combined = quality_errs + ground_errs
        if combined:
            raise ValueError('Reading sifati past: ' + '; '.join(combined[:4]))
    return data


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
    Two-pass: question paper → grounded passages (Tonacademy blueprint).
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
        types = list(DEFAULT_SELECTED_TYPES)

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
        t = batch[0]
        t.description = 'OpenAI generate (Reading · Tonacademy blueprint). Tekshirib faollashtiring.'
        t.save(update_fields=['description'])
        created.append(t)
    return created
