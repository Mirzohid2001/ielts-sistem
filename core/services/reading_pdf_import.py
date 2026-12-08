"""Reading PDF → Gemini → Test / ReadingPassage / Question import."""
from __future__ import annotations

import re
from typing import Any

from django.db import transaction

from core.models import Category, Question, ReadingPassage, Test
from core.services import ai_practice as ap

VALID_QUESTION_TYPES = {t[0] for t in Question.QUESTION_TYPES}
# Reading UI/import: Listening-only notes_completion ni odatda ishlatmaymiz (lekin normalize qabul qiladi)
READING_TYPES = VALID_QUESTION_TYPES - {'essay', 'notes_completion'}
# Normalize default: Writing essay dan boshqa hammasi (Listening notes_completion ham)
NORMALIZE_TYPES = VALID_QUESTION_TYPES - {'essay'}

SPLIT_RE = re.compile(
    r'^(?:\s*)(?:academic\s+)?(?:ielts\s+)?(?:reading\s+)?test\s+(\d+)\b'
    r'|^(?:\s*)reading\s+passage\s+1\b',
    re.IGNORECASE | re.MULTILINE,
)

IMPORT_PROMPT = """You are an IELTS Academic Reading test parser for a computer-delivered exam UI
(like Cambridge / Tonacademy: left passage, right questions, Part 1–3).

Extract EVERY complete Reading test from the PDF text below.

Return ONLY valid JSON with this shape:
{
  "tests": [
    {
      "title": "short title for the whole test (e.g. Academic Reading Practice Test 1)",
      "difficulty": "easy|medium|hard",
      "passages": [
        {
          "order": 1,
          "title": "Holding Back the North Sea",
          "subtitle": "optional italic subtitle under the title",
          "text": "full passage body; for Passage 2/3 with paragraphs A–G start paragraphs with A / B / …"
        }
      ],
      "questions": [
        {
          "order": 1,
          "part": 1,
          "group_title": "Questions 1-6",
          "question_type": "mcq|true_false_not_given|yes_no_not_given|fill_blank|summary_completion|sentence_completion|table_completion|short_answer|matching_headings|matching_sentences|matching_features|matching_info|classification|list_selection|summary_box|true_false",
          "question_text": "statement or stem shown to the student (or notes/summary body with ___ blanks)",
          "instruction": "e.g. Do the following statements agree… / Choose ONE WORD ONLY",
          "options": ["A text", "B text"],
          "correct_answer": "a or TRUE or short string",
          "correct_answers": ["list", "for", "blanks"],
          "items": [{"id": "14", "text": "Paragraph A"}],
          "headings": [{"id": "i", "text": "heading text"}],
          "matching_correct": {"14": "ii"},
          "box_title": "optional box title for notes/summary"
        }
      ]
    }
  ]
}

Rules (strict):
- Each test SHOULD have 3 passages (order 1–3) and questions ~1–40.
- part 1 = orders 1–13, part 2 = 14–26, part 3 = 27–40 (set part explicitly).
- group_title: shared block label e.g. "Questions 1-6", "Questions 7-13" — same for all Qs in that block.
- instruction: full IELTS instruction for that block (repeat on each Q in the block).
- If the PDF has multiple full tests (Test 1, Test 2…), return multiple objects in "tests".
- Preserve passage text faithfully; do not invent answers — leave correct_answer / correct_answers empty if unknown.
- question_type must be from the allowed list.
- TFNG/YNNG: correct_answer as TRUE/FALSE/NOT GIVEN or YES/NO/NOT GIVEN (or a/b/c).
- MCQ: letter correct_answer (a/b/c/d…).
- Notes / summary / sentence / table completion: put the notes/summary text in question_text with ___ for each blank; correct_answers in blank order. Prefer ONE question row per blank (order = blank number) OR one multi-blank row with correct_answers.
- matching_headings: items = paragraphs/sections to label; headings = list of headings (i, ii, iii…); matching_correct map item id → heading id.
- matching_features / classification / matching_info / matching_sentences: items + headings (or options) + matching_correct.
- list_selection (Choose TWO/THREE letters): options A–H + correct_answers as letter list e.g. ["a","c"] — NOT matching_correct.
- summary_box: question_text with [36]/[37] slots + options A–H + matching_correct map slot label → letter (keys remapped to 1..n on import).
- MCQ Choose TWO/THREE: set correct_answers to the letters (or correct_answer "a,c"); max_choices is inferred.
- Paragraph letters A–G: keep them at the start of each paragraph in passage text.

PDF TEXT:
"""


def extract_pdf_text(file_obj) -> str:
    """Extract plain text from an uploaded PDF file-like object."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError('pypdf o‘rnatilmagan. requirements.txt ni yangilab pip install qiling.') from exc

    reader = PdfReader(file_obj)
    chunks: list[str] = []
    for i, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ''
        except Exception:
            text = ''
        text = text.strip()
        if text:
            chunks.append(f'--- PAGE {i + 1} ---\n{text}')
    joined = '\n\n'.join(chunks).strip()
    if len(joined) < 80:
        raise ValueError('PDF dan matn olinmadi (skaner/OCR kerak yoki fayl bo‘sh).')
    return joined


def _split_into_segments(full_text: str) -> list[str]:
    """Heuristic split so each Gemini call stays focused on one test when possible."""
    matches = list(SPLIT_RE.finditer(full_text))
    if len(matches) < 2:
        return [full_text]
    # Prefer splits that look like "Test N" (group 1 present)
    test_starts = [m for m in matches if m.group(1)]
    if len(test_starts) >= 2:
        starts = test_starts
    else:
        starts = matches
    segments = []
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(full_text)
        part = full_text[m.start():end].strip()
        if len(part) > 80:
            segments.append(part)
    return segments or [full_text]


def _normalize_question_type(raw: str, *, allowed: set[str] | None = None) -> str:
    t = (raw or '').strip().lower().replace(' ', '_').replace('-', '_')
    aliases = {
        'tfng': 'true_false_not_given',
        'true_false_ng': 'true_false_not_given',
        't_f_ng': 'true_false_not_given',
        'ynng': 'yes_no_not_given',
        'yes_no_ng': 'yes_no_not_given',
        'multiple_choice': 'mcq',
        'multiplechoice': 'mcq',
        'gap_fill': 'fill_blank',
        'gapfill': 'fill_blank',
        'form_completion': 'notes_completion',
        'form_fill': 'notes_completion',
        'completion': 'summary_completion',
        'matching_heading': 'matching_headings',
        'heading_matching': 'matching_headings',
        'matching_paragraph': 'matching_info',
        'matching_information': 'matching_info',
        'sentence_ending': 'matching_sentences',
        'matching_sentence_endings': 'matching_sentences',
    }
    t = aliases.get(t, t)
    allowed_set = allowed if allowed is not None else NORMALIZE_TYPES
    if t not in allowed_set:
        return 'short_answer'
    return t


def _call_parse(segment: str) -> list[dict]:
    prompt = IMPORT_PROMPT + segment[:120000]
    models = list(ap._gemini_model_chain(ap._model_name()) or [])[:3]
    if not models:
        raise ValueError('PDF parse muvaffaqiyatsiz: Gemini model topilmadi')
    last_err: Exception | None = None
    for model in models:
        try:
            data = ap._call_gemini_json(
                prompt,
                model=model,
                timeout=120,
                temperature=0.2,
                max_output_tokens=16384,
                disable_thinking=True,
            )
            tests = data.get('tests')
            if isinstance(tests, list) and tests:
                return [t for t in tests if isinstance(t, dict)]
            # Single-test shape fallback
            if isinstance(data.get('passages'), list) or isinstance(data.get('questions'), list):
                return [data]
            last_err = ValueError('Gemini tests[] qaytarmadi')
        except Exception as exc:
            last_err = exc
            continue
    raise ValueError(f'PDF parse muvaffaqiyatsiz: {last_err}')


def parse_reading_pdf_text(full_text: str) -> list[dict]:
    """Parse PDF text into a list of raw test dicts from Gemini."""
    segments = _split_into_segments(full_text)
    collected: list[dict] = []
    # If many tiny segments, just send whole text once
    if len(segments) > 6:
        segments = [full_text]
    for seg in segments:
        collected.extend(_call_parse(seg))
    # Deduplicate by title+first passage snippet
    seen = set()
    unique = []
    for t in collected:
        title = (t.get('title') or '').strip().lower()
        passages = t.get('passages') if isinstance(t.get('passages'), list) else []
        snip = ''
        if passages and isinstance(passages[0], dict):
            snip = (passages[0].get('text') or '')[:80].strip().lower()
        key = (title, snip)
        if key in seen:
            continue
        seen.add(key)
        unique.append(t)
    if not unique:
        raise ValueError('PDF dan Reading test topilmadi.')
    return unique


def _letter_for_index(i: int) -> str:
    return chr(ord('a') + i) if 0 <= i < 26 else str(i)


def _infer_part_from_order(order: int, *, max_part: int = 3) -> int:
    """Reading 1–13/14–26/27–40; Listening 1–10/11–20/21–30/31–40."""
    if max_part >= 4:
        if order <= 10:
            return 1
        if order <= 20:
            return 2
        if order <= 30:
            return 3
        return 4
    if order <= 13:
        return 1
    if order <= 26:
        return 2
    return 3


def _blank_start_from_group_title(group_title: str, *, order: int = 1) -> int:
    """IELTS blank start: Questions 7-13 + order in range → order; Listening qator order tashqarida → group lo."""
    try:
        order_n = max(1, int(order or 1))
    except (TypeError, ValueError):
        order_n = 1
    m = re.search(
        r'Questions?\s+(\d+)\s*[-–—]\s*(\d+)',
        str(group_title or ''),
        flags=re.IGNORECASE,
    )
    if m:
        try:
            lo, hi = int(m.group(1)), int(m.group(2))
        except (TypeError, ValueError):
            return order_n
        if lo <= order_n <= hi:
            return order_n
        return max(1, lo)
    m2 = re.search(r'Questions?\s+(\d+)\b', str(group_title or ''), flags=re.IGNORECASE)
    if m2:
        try:
            return max(1, int(m2.group(1)))
        except (TypeError, ValueError):
            pass
    return order_n


def _build_question_fields(
    raw: dict,
    *,
    fallback_order: int,
    max_part: int = 3,
    allowed_types: set[str] | None = None,
) -> dict[str, Any]:
    q_type = _normalize_question_type(
        str(raw.get('question_type') or 'short_answer'),
        allowed=allowed_types,
    )
    try:
        order = int(raw.get('order') or fallback_order)
    except (TypeError, ValueError):
        order = fallback_order
    try:
        part = int(raw.get('part') or _infer_part_from_order(order, max_part=max_part))
    except (TypeError, ValueError):
        part = 1
    part = max(1, min(max_part, part))

    question_text = str(raw.get('question_text') or '').strip()
    instruction = str(raw.get('instruction') or '').strip()
    group_title = str(raw.get('group_title') or '').strip()
    box_title = str(raw.get('box_title') or '').strip()
    options_json: dict[str, Any] = {'part': part}
    if instruction:
        options_json['instruction'] = instruction
    if group_title:
        options_json['group_title'] = group_title[:120]
    if box_title:
        options_json['box_title'] = box_title[:200]
    # Default Engnovate-style instruction box for reading CD UI
    options_json.setdefault('ui_instruction_box_style', 'engnovate-red')

    option_a = option_b = option_c = option_d = ''
    correct_answer = str(raw.get('correct_answer') or '').strip()
    correct_answer_json: list = []
    try:
        max_choices = max(1, int(raw.get('max_choices') or 1))
    except (TypeError, ValueError):
        max_choices = 1

    raw_options = raw.get('options')
    if isinstance(raw_options, list) and raw_options:
        cleaned_opts = []
        for i, opt in enumerate(raw_options):
            if isinstance(opt, dict):
                letter = str(opt.get('letter') or _letter_for_index(i)).strip().lower()[:1]
                text = str(opt.get('text') or '').strip()
            else:
                letter = _letter_for_index(i)
                text = str(opt).strip()
                # strip leading "A) " / "A. "
                text = re.sub(r'^[A-Ha-h][\)\.\:]\s*', '', text)
            if text:
                cleaned_opts.append({'letter': letter or _letter_for_index(i), 'text': text})
        if cleaned_opts:
            options_json['options'] = cleaned_opts
            if len(cleaned_opts) >= 1:
                option_a = cleaned_opts[0]['text'][:500]
            if len(cleaned_opts) >= 2:
                option_b = cleaned_opts[1]['text'][:500]
            if len(cleaned_opts) >= 3:
                option_c = cleaned_opts[2]['text'][:500]
            if len(cleaned_opts) >= 4:
                option_d = cleaned_opts[3]['text'][:500]

    if q_type in ('true_false_not_given', 'yes_no_not_given', 'true_false'):
        if q_type == 'yes_no_not_given':
            defaults = [('a', 'YES'), ('b', 'NO'), ('c', 'NOT GIVEN')]
        elif q_type == 'true_false':
            defaults = [('a', 'TRUE'), ('b', 'FALSE')]
        else:
            defaults = [('a', 'TRUE'), ('b', 'FALSE'), ('c', 'NOT GIVEN')]
        if not options_json.get('options'):
            options_json['options'] = [{'letter': a, 'text': b} for a, b in defaults]
            option_a, option_b = defaults[0][1], defaults[1][1]
            option_c = defaults[2][1] if len(defaults) > 2 else ''
        # normalize correct to letter if word given
        ca_up = correct_answer.upper().replace('_', ' ')
        for opt in options_json.get('options') or []:
            if ca_up == str(opt.get('text', '')).upper() or ca_up == str(opt.get('letter', '')).upper():
                correct_answer = str(opt.get('letter') or 'a').lower()
                break

    answers = raw.get('correct_answers')
    if isinstance(answers, list) and answers and q_type not in (
        'mcq', 'true_false', 'true_false_not_given', 'yes_no_not_given',
    ):
        correct_answer_json = [str(a).strip() for a in answers if str(a).strip()]
        if q_type != 'list_selection':
            options_json['blanks_count'] = len(correct_answer_json)
        if not correct_answer and len(correct_answer_json) == 1:
            correct_answer = correct_answer_json[0][:10]
    elif isinstance(answers, list) and answers and q_type == 'mcq' and not correct_answer:
        # MCQ: correct_answers ["b"] yoki ["b","d"] — fill blanks emas
        letterish = [
            str(a).strip().lower()[:1]
            for a in answers
            if str(a).strip() and str(a).strip().lower()[:1].isalpha()
        ]
        if letterish:
            correct_answer = letterish[0] if len(letterish) == 1 else ','.join(letterish)

    # Notes/summary/summary_box: ___ → absolute IELTS blanks.
    # Listening qo‘lda: order=17 (qator) lekin group_title Questions 31-40 → [31]…
    # Reading: order=7 yoki Questions 7-13 → [7]…
    blank_start = _blank_start_from_group_title(group_title, order=order)
    if q_type in (
        'fill_blank', 'summary_completion', 'notes_completion', 'sentence_completion',
        'table_completion', 'short_answer', 'summary_box',
    ) and question_text and '___' in question_text and '[' not in question_text:
        blank_i = 0
        start_num = max(1, blank_start)

        def _blank_repl(_m: re.Match) -> str:
            nonlocal blank_i
            blank_i += 1
            return f'[{start_num + blank_i - 1}]'

        question_text = re.sub(r'_{2,}', _blank_repl, question_text)
        if q_type != 'summary_box':
            if blank_i and not options_json.get('blanks_count'):
                options_json['blanks_count'] = blank_i
            elif blank_i:
                options_json['blanks_count'] = max(int(options_json.get('blanks_count') or 0), blank_i)
    # Local [1]…[n] → absolute (group_title yoki order start)
    elif q_type in (
        'fill_blank', 'summary_completion', 'notes_completion', 'sentence_completion',
        'table_completion', 'short_answer', 'summary_box',
    ) and question_text and re.search(r'\[\d+\]', question_text):
        nums = [int(n) for n in re.findall(r'\[(\d+)\]', question_text)]
        start_num = max(1, blank_start)
        if nums and min(nums) == 1 and start_num >= 2 and max(nums) <= len(nums):
            question_text = re.sub(
                r'\[(\d+)\]',
                lambda m: f'[{start_num + int(m.group(1)) - 1}]',
                question_text,
            )

    items = raw.get('items')
    headings = raw.get('headings')
    matching_correct = raw.get('matching_correct')
    if q_type.startswith('matching') or q_type == 'classification':
        # Admin/take formati: items num+label, headings/options letter+text, correct = dict
        if isinstance(items, list):
            norm_items = []
            for i, it in enumerate(items):
                if isinstance(it, dict):
                    raw_num = it.get('num', it.get('id', i + 1))
                    label = str(it.get('label') or it.get('text') or '').strip()
                else:
                    raw_num = i + 1
                    label = str(it).strip()
                try:
                    num = int(raw_num) if str(raw_num).isdigit() else raw_num
                except (TypeError, ValueError):
                    num = i + 1
                norm_items.append({'num': num, 'label': label or f'Item {num}'})
            options_json['items'] = norm_items
        if isinstance(headings, list):
            key = 'headings' if q_type == 'matching_headings' else 'options'
            norm_heads = []
            for i, h in enumerate(headings):
                if isinstance(h, dict):
                    letter = str(h.get('letter') or h.get('id') or _letter_for_index(i)).strip().lower()
                    text = str(h.get('text') or '').strip()
                else:
                    letter = _letter_for_index(i)
                    text = str(h).strip()
                norm_heads.append({'letter': letter or _letter_for_index(i), 'text': text})
            options_json[key] = norm_heads
        corr_map: dict[str, str] = {}
        if isinstance(matching_correct, dict):
            for k, v in matching_correct.items():
                if str(k).strip() and str(v).strip():
                    corr_map[str(k).strip()] = str(v).strip().lower()
        elif isinstance(matching_correct, list):
            for entry in matching_correct:
                if isinstance(entry, dict):
                    ik = str(entry.get('item') or entry.get('num') or '').strip()
                    av = str(entry.get('answer') or entry.get('value') or '').strip().lower()
                    if ik and av:
                        corr_map[ik] = av
        if corr_map:
            correct_answer_json = corr_map

    # list_selection: harflar ro'yxati — matching dict bo'lmasin
    if q_type == 'list_selection':
        letters: list[str] = []
        if isinstance(correct_answer_json, list) and correct_answer_json:
            letters = [
                str(x).strip().lower()[:1]
                for x in correct_answer_json
                if str(x).strip() and str(x).strip().lower()[:1].isalpha()
            ]
        if not letters and isinstance(matching_correct, dict) and matching_correct:
            # AI ba'zan matching_correct → letter values qaytaradi
            letters = [
                str(v).strip().lower()[:1]
                for v in matching_correct.values()
                if str(v).strip() and str(v).strip().lower()[:1].isalpha()
            ]
        if not letters and correct_answer:
            parts = re.split(r'[\s,;/]+', correct_answer.lower())
            letters = [p[:1] for p in parts if p and p[:1].isalpha()]
        # dedupe, tartibni saqlab
        seen = set()
        uniq = []
        for lt in letters:
            if lt not in seen:
                seen.add(lt)
                uniq.append(lt)
        letters = uniq
        if letters:
            correct_answer_json = letters
            correct_answer = ','.join(letters)[:10]
            max_choices = max(1, len(letters))
        options_json.pop('blanks_count', None)
        options_json.pop('items', None)
        if isinstance(headings, list) and not options_json.get('options'):
            options_json['options'] = [
                {
                    'letter': str(h.get('letter') or h.get('id') or _letter_for_index(i)).strip().lower()[:1]
                    if isinstance(h, dict) else _letter_for_index(i),
                    'text': str(h.get('text') if isinstance(h, dict) else h).strip(),
                }
                for i, h in enumerate(headings)
            ]

    # summary_box: take UI slotlari 1..n — matching_correct kalitlarini bracket tartibida remap
    if q_type == 'summary_box':
        corr_map = {}
        if isinstance(matching_correct, dict):
            for k, v in matching_correct.items():
                if str(k).strip() and str(v).strip():
                    corr_map[str(k).strip()] = str(v).strip().lower()
        elif isinstance(matching_correct, list):
            for i, entry in enumerate(matching_correct, start=1):
                if isinstance(entry, dict):
                    ik = str(entry.get('item') or entry.get('num') or i).strip()
                    av = str(entry.get('answer') or entry.get('value') or '').strip().lower()
                    if ik and av:
                        corr_map[ik] = av
                elif str(entry).strip():
                    corr_map[str(i)] = str(entry).strip().lower()
        if corr_map:
            labels = [m.group(1).strip() for m in re.finditer(r'\[([^\]]+)\]', question_text or '')]
            if labels:
                remapped: dict[str, str] = {}
                for i, label in enumerate(labels, start=1):
                    val = corr_map.get(label) or corr_map.get(str(i)) or corr_map.get(label.lower())
                    if val is None and label.isdigit():
                        val = corr_map.get(str(int(label)))
                    if val:
                        remapped[str(i)] = str(val).strip().lower()
                correct_answer_json = remapped if remapped else {
                    str(i): str(v).strip().lower()
                    for i, (k, v) in enumerate(corr_map.items(), start=1)
                    if str(v).strip()
                }
            else:
                correct_answer_json = {
                    str(i): str(v).strip().lower()
                    for i, (k, v) in enumerate(corr_map.items(), start=1)
                    if str(v).strip()
                }
        if isinstance(headings, list) and not options_json.get('options'):
            options_json['options'] = [
                {
                    'letter': str(h.get('letter') or h.get('id') or _letter_for_index(i)).strip().lower()
                    if isinstance(h, dict) else _letter_for_index(i),
                    'text': str(h.get('text') if isinstance(h, dict) else h).strip(),
                }
                for i, h in enumerate(headings)
            ]

    # MCQ Choose TWO/THREE: max_choices ni correct_answers / instruction dan chiqarish
    if q_type == 'mcq':
        letter_list: list[str] = []
        if isinstance(answers, list) and answers:
            letter_list = [
                str(a).strip().lower()[:1]
                for a in answers
                if str(a).strip() and str(a).strip().lower()[:1].isalpha()
            ]
        if len(letter_list) < 2 and correct_answer:
            parts = re.split(r'[\s,;/]+', correct_answer.lower())
            maybe = [p[:1] for p in parts if p and p[:1].isalpha() and len(p) <= 2]
            if len(maybe) >= 2:
                letter_list = maybe
        instr = f'{instruction} {question_text}'.lower()
        choose_n = 1
        m_choose = re.search(r'choose\s+(two|three|2|3)\b', instr)
        if m_choose:
            tok = m_choose.group(1)
            choose_n = 3 if tok in ('three', '3') else 2
        if len(letter_list) >= 2:
            max_choices = len(letter_list)
            correct_answer_json = letter_list
            correct_answer = ','.join(letter_list)[:10]
        elif choose_n >= 2:
            max_choices = choose_n

    return {
        'order': order,
        'question_type': q_type,
        'question_text': question_text,
        'option_a': option_a,
        'option_b': option_b,
        'option_c': option_c,
        'option_d': option_d,
        'correct_answer': correct_answer[:10] if correct_answer else '',
        'correct_answer_json': correct_answer_json,
        'options_json': options_json,
        'max_choices': max_choices,
        'points': 1,
    }


def _usable_passages(raw: dict) -> list[dict]:
    passages = raw.get('passages') if isinstance(raw.get('passages'), list) else []
    usable = []
    for pi, p in enumerate(passages, start=1):
        if not isinstance(p, dict):
            continue
        text = str(p.get('text') or '').strip()
        if not text:
            continue
        try:
            order = int(p.get('order') or pi)
        except (TypeError, ValueError):
            order = pi
        title = str(p.get('title') or f'Passage {order}').strip()[:255]
        subtitle = str(p.get('subtitle') or '').strip()
        # Prefix marker so take.html can render italic subtitle (Tonacademyuz)
        if subtitle and '<<<SUBTITLE>>>' not in text:
            text = f'<<<SUBTITLE>>>{subtitle}<<<ENDSUB>>>\n\n{text}'
        # Normalize paragraph letters "A " / "A." at line starts for matching_headings passages
        text = re.sub(r'(?m)^([A-G])[\.\)\:]\s+', r'\1 ', text)
        usable.append({
            'order': max(1, order),
            'title': title or f'Passage {order}',
            'text': text,
        })
    return usable


def _usable_questions(
    raw: dict,
    *,
    max_part: int = 3,
    allowed_types: set[str] | None = None,
) -> list[dict]:
    questions = raw.get('questions') if isinstance(raw.get('questions'), list) else []
    out = []
    for qi, q in enumerate(questions, start=1):
        if not isinstance(q, dict):
            continue
        q_text = str(q.get('question_text') or '').strip()
        has_payload = bool(
            q_text
            or str(q.get('correct_answer') or '').strip()
            or (isinstance(q.get('options'), list) and q.get('options'))
            or (isinstance(q.get('items'), list) and q.get('items'))
            or (isinstance(q.get('correct_answers'), list) and q.get('correct_answers'))
            or q.get('matching_correct')
        )
        if not has_payload:
            continue
        out.append(
            _build_question_fields(
                q,
                fallback_order=qi,
                max_part=max_part,
                allowed_types=allowed_types,
            )
        )
    # group_title / instruction yo‘q bo‘lsa — bir xil tip + part + ketma-ket order blokida meros
    i = 0
    while i < len(out):
        j = i + 1
        qtype = out[i]['question_type']
        part_i = out[i]['options_json'].get('part')
        gt_i = (out[i]['options_json'].get('group_title') or '').strip()
        while j < len(out):
            if out[j]['question_type'] != qtype:
                break
            if out[j]['options_json'].get('part') != part_i:
                break
            # order bo‘shlig‘i — yangi qblock (masalan 1–6 keyin 14–20)
            if out[j]['order'] > out[j - 1]['order'] + 1:
                break
            gt_j = (out[j]['options_json'].get('group_title') or '').strip()
            # Turli explicit group_title — alohida qblock
            if gt_i and gt_j and gt_i != gt_j:
                break
            if not gt_i and gt_j:
                gt_i = gt_j
            j += 1
        lo = out[i]['order']
        hi = out[j - 1]['order']
        fallback = f'Questions {lo}-{hi}' if lo != hi else f'Questions {lo}'
        explicit_gt = next(
            (
                (out[k]['options_json'].get('group_title') or '').strip()
                for k in range(i, j)
                if (out[k]['options_json'].get('group_title') or '').strip()
            ),
            '',
        )
        explicit_inst = next(
            (
                (out[k]['options_json'].get('instruction') or '').strip()
                for k in range(i, j)
                if (out[k]['options_json'].get('instruction') or '').strip()
            ),
            '',
        )
        label = explicit_gt or fallback
        for k in range(i, j):
            oj = out[k]['options_json']
            if not (oj.get('group_title') or '').strip():
                oj['group_title'] = label
            if explicit_inst and not (oj.get('instruction') or '').strip():
                oj['instruction'] = explicit_inst
        i = j
    # Qo‘lda/admin kabi: savollar order bo‘yicha ketma-ket
    out.sort(key=lambda row: int(row.get('order') or 0))
    return out


def persist_imported_tests(
    raw_tests: list[dict],
    *,
    category: Category,
    default_difficulty: str = 'medium',
    title_prefix: str = '',
) -> list[Test]:
    """Create inactive Reading tests with passages and questions.

    Reading import requires at least one usable passage; empty shells are skipped.
    """
    created: list[Test] = []
    with transaction.atomic():
        for idx, raw in enumerate(raw_tests, start=1):
            if not isinstance(raw, dict):
                continue
            passages = _usable_passages(raw)
            questions = _usable_questions(raw)
            if not passages:
                continue

            title = str(raw.get('title') or f'Reading import {idx}').strip()[:300]
            if title_prefix:
                title = f'{title_prefix}{title}'[:300]
            difficulty = str(raw.get('difficulty') or default_difficulty).strip().lower()
            if difficulty not in ('easy', 'medium', 'hard'):
                difficulty = default_difficulty

            test = Test.objects.create(
                title=title,
                category=category,
                test_type='reading',
                difficulty=difficulty,
                description='PDF import (AI). Tekshirib faollashtiring.',
                duration_minutes=60,
                passing_score=60,
                allow_retake=True,
                variants_to_select=1,
                is_active=False,
            )
            for p in passages:
                ReadingPassage.objects.create(test=test, **p)
            for fields in questions:
                Question.objects.create(test=test, **fields)
            created.append(test)
    return created


def import_reading_tests_from_pdf(
    file_obj,
    *,
    category: Category,
    default_difficulty: str = 'medium',
    title_prefix: str = '',
) -> list[Test]:
    """Full pipeline: PDF bytes → text → Gemini → DB."""
    text = extract_pdf_text(file_obj)
    raw_tests = parse_reading_pdf_text(text)
    return persist_imported_tests(
        raw_tests,
        category=category,
        default_difficulty=default_difficulty,
        title_prefix=title_prefix,
    )
