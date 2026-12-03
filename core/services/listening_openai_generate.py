"""Admin: OpenAI Listening — script + savollar + multi-voice TTS audio."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils.text import slugify

from core.models import Category, Question, Test
from core.services.reading_openai_generate import _call_openai_json
from core.services.reading_pdf_import import _usable_questions

OPENAI_TTS_VOICES = ('alloy', 'echo', 'fable', 'onyx', 'nova', 'shimmer')
TTS_CHUNK_CHARS = 3800  # OpenAI TTS limit 4096

# ffmpeg yo‘q bo‘lganda pauza uchun minimal yaroqli MP3 (sukutga yaqin, ~0.1s)
_MINIMAL_SILENCE_MP3 = (
    b'\xff\xf3\x14\xc4\x00\x00\x00\x03\x48\x01\x40\x00\x00\x04\x0c'
    b'\x01\x00\x00' + b'\x00' * 64
)

# essay / summary_box Reading-yozma UI; qolganlari Listening AI da tanlanadi (DB da ham uchraydi)
LISTENING_GENERATE_TYPES: list[tuple[str, str]] = [
    (code, label)
    for code, label in Question.QUESTION_TYPES
    if code not in ('essay', 'summary_box')
]
LISTENING_GENERATE_TYPE_CODES = {c for c, _ in LISTENING_GENERATE_TYPES}

# Tonacademyuz Full Listening blueprint (form + MCQ + map + choose-two + matching + notes)
DEFAULT_LISTENING_TYPES = (
    'notes_completion',
    'mcq',
    'matching_info',
    'matching_features',
    'list_selection',
)


def _tts_model() -> str:
    return (
        os.environ.get('OPENAI_TTS_MODEL', '').strip()
        or 'tts-1-hd'
    )


def _estimate_seconds(text: str, *, speed: float = 1.0) -> float:
    """TTS taxminiy davomiylik (so‘z / ~155 wpm)."""
    words = len(re.findall(r"[A-Za-z0-9']+", text or ''))
    if words <= 0:
        return 0.4
    wpm = 155.0 * max(0.5, min(1.5, speed))
    return max(0.5, (words / wpm) * 60.0)


def _normalize_voice(raw: str, *, fallback: str = 'alloy') -> str:
    v = (raw or '').strip().lower()
    return v if v in OPENAI_TTS_VOICES else fallback


def _call_openai_tts(
    text: str,
    *,
    voice: str = 'alloy',
    speed: float = 1.0,
    timeout: int = 120,
) -> bytes:
    api_key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not api_key:
        raise ValueError('OPENAI_API_KEY topilmadi. .env ga kalit qo‘ying.')
    endpoint = os.environ.get(
        'OPENAI_TTS_API_URL',
        'https://api.openai.com/v1/audio/speech',
    ).strip()
    body = {
        'model': _tts_model(),
        'input': text[:4096],
        'voice': _normalize_voice(voice),
        'response_format': 'mp3',
        'speed': max(0.75, min(1.15, float(speed or 1.0))),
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
            data = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', errors='ignore')
        raise ValueError(f'OpenAI TTS xatosi: {detail or exc.reason}') from exc
    except urllib.error.URLError as exc:
        raise ValueError(f'OpenAI TTS aloqa xatosi: {exc.reason}') from exc
    if not data or len(data) < 64:
        raise ValueError('OpenAI TTS bo‘sh audio qaytardi')
    return data


def _chunk_text(text: str, limit: int = TTS_CHUNK_CHARS) -> list[str]:
    text = (text or '').strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind('. ', 0, limit)
        if cut < limit // 3:
            cut = rest.rfind(' ', 0, limit)
        if cut < limit // 3:
            cut = limit
        else:
            cut = cut + 1
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return [c for c in chunks if c]


def _ffprobe_duration(path: Path) -> float | None:
    ffmpeg = shutil.which('ffprobe') or shutil.which('ffmpeg')
    if not ffmpeg:
        return None
    # Prefer ffprobe
    probe = shutil.which('ffprobe') or ffmpeg
    try:
        if Path(probe).name.startswith('ffprobe') or 'ffprobe' in probe:
            out = subprocess.check_output(
                [
                    probe, '-v', 'error', '-show_entries', 'format=duration',
                    '-of', 'default=noprint_wrappers=1:nokey=1', str(path),
                ],
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        else:
            # ffmpeg -i fallback parse
            proc = subprocess.run(
                [probe, '-i', str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', proc.stderr or '')
            if not m:
                return None
            h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return h * 3600 + mi * 60 + s
        return float(out.decode('utf-8').strip())
    except Exception:
        return None


def _make_silence_mp3(seconds: float, work: Path, *, idx: int = 0) -> Path | None:
    """ffmpeg bilan sukut; yo‘q bo‘lsa minimal MP3 fallback (timestamp drift kamayadi)."""
    seconds = float(seconds or 0)
    if seconds <= 0.05:
        return None
    out = work / f'silence_{idx:04d}_{seconds:.2f}.mp3'
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        try:
            subprocess.check_call(
                [
                    ffmpeg, '-y', '-f', 'lavfi',
                    '-i', 'anullsrc=r=24000:cl=mono',
                    '-t', f'{max(0.2, seconds):.2f}',
                    '-q:a', '9',
                    str(out),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
            )
            if out.exists() and out.stat().st_size > 0:
                return out
        except Exception:
            pass
    # Fallback: qisqa “sukut” fayl (haqiqiy sekundga teng emas, lekin concat uzilmaydi)
    out.write_bytes(_MINIMAL_SILENCE_MP3)
    return out


def _concat_mp3_files(paths: list[Path], dest: Path) -> None:
    """ffmpeg concat; fallback — oddiy binary join."""
    if not paths:
        raise ValueError('Audio segmentlar bo‘sh')
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg and len(paths) >= 1:
        lst = dest.parent / 'concat_list.txt'
        with lst.open('w', encoding='utf-8') as f:
            for p in paths:
                # Single quotes escape for concat demuxer
                safe = str(p).replace("'", "'\\''")
                f.write(f"file '{safe}'\n")
        try:
            subprocess.check_call(
                [
                    ffmpeg, '-y', '-f', 'concat', '-safe', '0',
                    '-i', str(lst), '-c', 'copy', str(dest),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=180,
            )
            if dest.exists() and dest.stat().st_size > 100:
                return
        except Exception:
            pass
        # Re-encode fallback (sturdy)
        try:
            subprocess.check_call(
                [
                    ffmpeg, '-y', '-f', 'concat', '-safe', '0',
                    '-i', str(lst), '-c:a', 'libmp3lame', '-q:a', '4', str(dest),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=240,
            )
            if dest.exists() and dest.stat().st_size > 100:
                return
        except Exception:
            pass
    # Binary join last resort
    with dest.open('wb') as out:
        for p in paths:
            out.write(p.read_bytes())


def _build_listening_prompt(
    *,
    difficulty: str,
    question_types: list[str],
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> tuple[str, str]:
    types_csv = ', '.join(question_types)
    topic_line = (topic_hint or '').strip() or (
        'Part1 community course booking; Part2 community farm volunteers; '
        'Part3 student research discussion; Part4 academic lecture (history/science)'
    )
    system = (
        'You write ORIGINAL IELTS Academic Listening tests for Tonacademyuz computer-delivered practice. '
        'Clone the PAPER LAYOUT of Cambridge CD Listening / Tonacademyuz Full Listening Test '
        '(4 parts, 40 marks, form + MCQ + map labels + choose-two + matching + lecture notes). '
        'Return ONLY valid JSON. Natural spoken English; answers clearly stated in the script; no stage directions.'
    )
    user = f"""Create ONE complete original IELTS Academic Listening test (test {index} of {total}).

Difficulty: {difficulty}
Allowed question_type values ONLY: {types_csv}
Topic focus (invent fresh content, do NOT copy a published Cambridge paper): {topic_line}

FIXED BLUEPRINT — produce exactly this paper structure (40 marks total). Prefer FEWER DB rows with multi-blank / multi-item blocks (like Tonacademyuz HTML), not 40 tiny rows:

PART 1 (conversation, 2 voices) — marks 1–10
- ONE notes_completion row, order=1, part=1, group_title="Questions 1-10"
- instruction: "Complete the form below. Write ONE WORD AND/OR A NUMBER for each answer."
- question_text = realistic form with title + sections (Personal details / Course details / Additional information) and exactly 10 ___ blanks
- Include an Example line (filled, not a blank) like real IELTS forms
- correct_answers: 10 strings; use alternatives with | when needed (e.g. "harbour|harbor", "14|14th|fourteenth")

PART 2 (monologue) — marks 11–20
A) FOUR mcq rows, orders 11–14, part=2, group_title="Questions 11-14"
   - instruction: "Choose the correct letter, A, B or C."
   - EACH must have options:[{{letter,text}}×3] with FULL option wording
   - correct_answer: "a"|"b"|"c"
B) ONE matching_info row, order=15, part=2, group_title="Questions 15-20"
   - instruction: "Label the map below. Choose the correct letter, A-H, for each answer."
   - question_text: short map context (place names / what A–H mark); no need for real SVG
   - items: 6 places with id "15".."20"
   - headings: A–H location labels (8 choices)
   - matching_correct: {{"15":"d","16":"g",...}}

PART 3 (2–3 speakers) — marks 21–30
A) ONE mcq row, order=21, part=3, group_title="Questions 21-22", max_choices=2
   - instruction: "Choose TWO letters, A-E. ..."
   - options A–E with full texts; correct_answers: ["b","c"] (two letters)
B) FOUR mcq rows, orders 23–26, part=3, group_title="Questions 23-26"
   - standard A/B/C MCQ with full options
C) ONE matching_features row, order=27, part=3, group_title="Questions 27-30"
   - instruction like: "What comment… Choose FOUR answers from the box… A-F"
   - items ids "27".."30"; headings A–F comments; matching_correct map

PART 4 (lecture) — marks 31–40
- ONE notes_completion row, order=31, part=4, group_title="Questions 31-40"
- instruction: "Complete the notes below. Write ONE WORD ONLY for each answer."
- question_text = lecture notes with headings + bullets and exactly 10 ___ blanks
- correct_answers: 10 one-word answers (alternatives with | OK)

AUDIO parts[] — exactly 4 parts with rich speakable segments (not stubs):
- Part1 dialogue; Part2 monologue + short narrator; Part3 discussion; Part4 lecture
- voice ∈ alloy,echo,fable,onyx,nova,shimmer; different speakers ⇒ different voices
- segments ≤350 chars; pause_after 0.25–2.5; ~2–3s between parts
- Each part needs enough talk for its 10 marks (~12–25 spoken segments / part)

JSON shape example (shortened — your output must be COMPLETE for all blocks above):
{{
  "title": "Community Course and Farm Volunteers",
  "difficulty": "{difficulty}",
  "parts": [{{"part": 1, "title": "Booking a community course", "segments": [{{"voice":"alloy","role":"narrator","text":"You will hear a conversation…","pause_after":1.2}}]}}],
  "questions": [
    {{
      "order": 1, "part": 1, "group_title": "Questions 1-10",
      "instruction": "Complete the form below. Write ONE WORD AND/OR A NUMBER for each answer.",
      "question_type": "notes_completion",
      "question_text": "Westbrook Community Centre – Course Booking Form\\nExample Course: Beginners' Photography\\nPersonal details\\nSurname: ___\\nContact number: ___\\n… (10 blanks total)",
      "correct_answers": ["Fairley", "07700 900316|07700900316", "library", "Thursday|Thu", "14|14th", "110", "manual", "harbour|harbor", "supermarket", "newsletter"]
    }},
    {{
      "order": 11, "part": 2, "group_title": "Questions 11-14",
      "instruction": "Choose the correct letter, A, B or C.",
      "question_type": "mcq",
      "question_text": "Why was the farm closed last year?",
      "options": [{{"letter":"a","text":"a lack of money"}},{{"letter":"b","text":"damage caused by a storm"}},{{"letter":"c","text":"a problem with a building"}}],
      "correct_answer": "c"
    }},
    {{
      "order": 15, "part": 2, "group_title": "Questions 15-20",
      "instruction": "Label the map below. Choose the correct letter, A-H, for each answer.",
      "question_type": "matching_info",
      "question_text": "Ashcombe Community Farm map. Locations A–H are marked.",
      "items": [{{"id":"15","text":"volunteers' room"}},{{"id":"16","text":"tool store"}},{{"id":"17","text":"pig pens"}},{{"id":"18","text":"beehives"}},{{"id":"19","text":"first aid point"}},{{"id":"20","text":"vegetable garden"}}],
      "headings": [{{"id":"a","text":"A"}},{{"id":"b","text":"B"}},{{"id":"c","text":"C"}},{{"id":"d","text":"D"}},{{"id":"e","text":"E"}},{{"id":"f","text":"F"}},{{"id":"g","text":"G"}},{{"id":"h","text":"H"}}],
      "matching_correct": {{"15":"d","16":"g","17":"b","18":"h","19":"e","20":"c"}}
    }},
    {{
      "order": 21, "part": 3, "group_title": "Questions 21-22",
      "instruction": "Choose TWO letters, A-E.",
      "question_type": "mcq", "max_choices": 2,
      "question_text": "Which TWO reasons do the students give for choosing the topic?",
      "options": [{{"letter":"a","text":"…"}},{{"letter":"b","text":"…"}},{{"letter":"c","text":"…"}},{{"letter":"d","text":"…"}},{{"letter":"e","text":"…"}}],
      "correct_answers": ["b","c"]
    }}
  ]
}}

STRICT:
- Use ONLY allowed types. No essay, no summary_box.
- Every MCQ MUST include full options texts (never empty).
- correct_answers length must equal number of ___ blanks.
- Invent original topics/names; do not plagiarize real Cambridge scripts.
"""
    return system, user


def _flatten_segments(parts: list) -> tuple[list[dict], dict[int, float]]:
    """
    parts → flat TTS segments + part_start_seconds (estimate before real TTS).
    Returns (segments, part_starts_estimate).
    """
    flat: list[dict] = []
    part_starts: dict[int, float] = {}
    t = 0.0
    for raw_part in parts:
        if not isinstance(raw_part, dict):
            continue
        try:
            pno = int(raw_part.get('part') or 0)
        except (TypeError, ValueError):
            pno = 0
        if pno:
            part_starts[pno] = t
        # Section intro pause
        if flat:
            flat.append({'voice': 'alloy', 'text': '', 'pause_only': 2.0, 'part': pno})
            t += 2.0
        segs = raw_part.get('segments') if isinstance(raw_part.get('segments'), list) else []
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            text = str(seg.get('text') or '').strip()
            voice = _normalize_voice(str(seg.get('voice') or 'alloy'))
            try:
                pause = float(seg.get('pause_after') or 0.35)
            except (TypeError, ValueError):
                pause = 0.35
            pause = max(0.15, min(3.0, pause))
            if not text:
                flat.append({'voice': voice, 'text': '', 'pause_only': pause, 'part': pno})
                t += pause
                continue
            for chunk in _chunk_text(text):
                flat.append({
                    'voice': voice,
                    'text': chunk,
                    'pause_after': 0.15,
                    'part': pno,
                    'role': str(seg.get('role') or ''),
                })
                t += _estimate_seconds(chunk)
            flat.append({'voice': voice, 'text': '', 'pause_only': pause, 'part': pno})
            t += pause
    return flat, part_starts


def synthesize_listening_audio(parts: list) -> tuple[bytes, dict[int, float], float]:
    """
    Multi-voice TTS → bitta MP3.
    Returns (mp3_bytes, part_start_seconds, total_duration).
    """
    flat, _est_starts = _flatten_segments(parts)
    if not flat:
        raise ValueError('Listening script segmentlari bo‘sh')

    with tempfile.TemporaryDirectory(prefix='ielts_tts_') as tmp:
        work = Path(tmp)
        piece_paths: list[Path] = []
        part_starts: dict[int, float] = {}
        cursor = 0.0
        idx = 0
        sil_i = 0

        for seg in flat:
            pno = int(seg.get('part') or 0)
            if pno and pno not in part_starts:
                part_starts[pno] = cursor

            pause_only = seg.get('pause_only')
            if pause_only:
                sil = _make_silence_mp3(float(pause_only), work, idx=sil_i)
                sil_i += 1
                if sil:
                    piece_paths.append(sil)
                    dur = _ffprobe_duration(sil)
                    cursor += dur if dur is not None else float(pause_only)
                else:
                    cursor += float(pause_only)
                continue

            text = (seg.get('text') or '').strip()
            if not text:
                continue
            voice = _normalize_voice(str(seg.get('voice') or 'alloy'))
            mp3 = _call_openai_tts(text, voice=voice, speed=1.0)
            path = work / f'seg_{idx:04d}_{voice}.mp3'
            path.write_bytes(mp3)
            piece_paths.append(path)
            dur = _ffprobe_duration(path) or _estimate_seconds(text)
            cursor += dur
            idx += 1

            pause_after = float(seg.get('pause_after') or 0)
            if pause_after > 0.1:
                sil = _make_silence_mp3(pause_after, work, idx=sil_i)
                sil_i += 1
                if sil:
                    piece_paths.append(sil)
                    sd = _ffprobe_duration(sil)
                    cursor += sd if sd is not None else pause_after
                else:
                    cursor += pause_after

        if not piece_paths:
            raise ValueError('TTS dan audio segment chiqmadi')

        out = work / 'listening_full.mp3'
        _concat_mp3_files(piece_paths, out)
        if not out.exists() or out.stat().st_size < 64:
            raise ValueError('Listening MP3 yaratilmadi (concat xato)')
        audio_bytes = out.read_bytes()
        total = _ffprobe_duration(out) or cursor
        # Ensure part 1 starts at 0
        if 1 not in part_starts:
            part_starts[1] = 0.0
        return audio_bytes, part_starts, float(total)


def _part_from_order(order: int) -> int:
    """Cambridge CD: 1–10 → P1, 11–20 → P2, 21–30 → P3, 31–40 → P4."""
    try:
        o = int(order)
    except (TypeError, ValueError):
        o = 1
    if o <= 10:
        return 1
    if o <= 20:
        return 2
    if o <= 30:
        return 3
    return 4


def _enrich_listening_questions(questions: list[dict]) -> list[dict]:
    """Part/order/MCQ options ni mock Listening formatiga yaqinlashtirish."""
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
        row['question_type'] = qt
        # MCQ: options majburiy — string ro‘yxatni dictga aylantirish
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
            # Choose TWO/THREE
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
            else:
                ca = str(row.get('correct_answer') or '').strip().lower()
                if not ca and letters_from_list:
                    ca = letters_from_list[0]
                if ca and len(ca) == 1 and ca.isalpha():
                    row['correct_answer'] = ca
                if mc >= 2:
                    row['max_choices'] = mc
            if not str(row.get('instruction') or '').strip():
                if int(row.get('max_choices') or 1) >= 2:
                    row['instruction'] = 'Choose TWO letters, A-E.'
                else:
                    row['instruction'] = 'Choose the correct letter, A, B or C.'
        if qt in (
            'notes_completion', 'fill_blank', 'summary_completion',
            'sentence_completion', 'table_completion',
        ) and not str(row.get('instruction') or '').strip():
            row['instruction'] = 'Write ONE WORD AND/OR A NUMBER for each answer.'
        if not str(row.get('group_title') or '').strip():
            p = row['part']
            lo, hi = (p - 1) * 10 + 1, p * 10
            row['group_title'] = f'Questions {lo}-{hi}'
        out.append(row)
    return out


def _count_listening_mark_slots(questions: list) -> int:
    """40 ball = blanks + MCQ (+choose-two) + matching items."""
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


def _validate_listening_quality(data: dict) -> list[str]:
    """Tonacademyuz Full Test blueprint sifat tekshiruvi."""
    errors: list[str] = []
    parts = data.get('parts') or []
    questions = data.get('questions') or []
    part_nos = {int(p.get('part')) for p in parts if isinstance(p, dict) and str(p.get('part') or '').isdigit()}
    if len(part_nos) < 4:
        errors.append(f'4 ta part kerak (bor: {sorted(part_nos)})')
    for p in parts:
        if not isinstance(p, dict):
            continue
        segs = [s for s in (p.get('segments') or []) if isinstance(s, dict) and str(s.get('text') or '').strip()]
        chars = sum(len(str(s.get('text') or '')) for s in segs)
        try:
            pn = int(p.get('part') or 0)
        except (TypeError, ValueError):
            pn = 0
        if chars < 400:
            errors.append(f'Part {pn} script juda qisqa ({chars} belgi) — kamida ~400+')
    mark_slots = _count_listening_mark_slots(questions)
    if mark_slots < 35:
        errors.append(f'Ball slotlari kam: {mark_slots} (ideal 40; kamida 35)')
    # Blueprint blocks
    types = [str(q.get('question_type') or '').lower() for q in questions if isinstance(q, dict)]
    if not any(t in ('notes_completion', 'table_completion') for t in types):
        errors.append('Part1/4 form yoki notes_completion yo‘q')
    if 'mcq' not in types:
        errors.append('MCQ bloki yo‘q')
    if not any(t.startswith('matching') for t in types):
        errors.append('Map/matching bloki yo‘q (matching_info yoki matching_features)')
    mcq_n = 0
    mcq_bad = 0
    for q in questions:
        if not isinstance(q, dict):
            continue
        qt = str(q.get('question_type') or '').lower()
        if qt != 'mcq':
            continue
        mcq_n += 1
        opts = q.get('options') if isinstance(q.get('options'), list) else []
        good = 0
        for opt in opts:
            if isinstance(opt, dict) and str(opt.get('text') or '').strip():
                good += 1
            elif not isinstance(opt, dict) and str(opt).strip():
                good += 1
        need = 5 if int(q.get('max_choices') or 1) >= 2 else 3
        if good < need:
            mcq_bad += 1
    if mcq_n and mcq_bad:
        errors.append(f'{mcq_bad}/{mcq_n} ta MCQ da variant matnlari yetarli emas')
    for q in questions:
        if not isinstance(q, dict):
            continue
        qt = str(q.get('question_type') or '').lower()
        if not (qt.startswith('matching') or qt == 'classification'):
            continue
        items = q.get('items') if isinstance(q.get('items'), list) else []
        heads = q.get('headings') if isinstance(q.get('headings'), list) else []
        if len(items) < 2 or len(heads) < 3 or not isinstance(q.get('matching_correct'), dict):
            errors.append(f'{qt} uchun items+headings+matching_correct to‘liq emas (order={q.get("order")})')
            break
    # form blanks: notes with many answers preferred
    big_notes = False
    for q in questions:
        if not isinstance(q, dict):
            continue
        if str(q.get('question_type') or '').lower() not in ('notes_completion', 'table_completion', 'summary_completion'):
            continue
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        if len(answers) >= 8:
            big_notes = True
            break
    if not big_notes:
        errors.append('Kamida bitta 8–10 blankli form/notes bloki kerak (Tonacademyuz uslubi)')
    return errors


def _normalize_listening_payload(data: dict, *, difficulty: str) -> dict:
    if not isinstance(data, dict):
        raise ValueError('OpenAI Listening object qaytarmadi')
    if isinstance(data.get('tests'), list) and data['tests']:
        for item in data['tests']:
            if isinstance(item, dict):
                data = item
                break
    title = str(data.get('title') or 'OpenAI Listening Practice').strip()[:300] or 'OpenAI Listening Practice'
    diff = str(data.get('difficulty') or difficulty).strip().lower()
    if diff not in ('easy', 'medium', 'hard'):
        diff = difficulty if difficulty in ('easy', 'medium', 'hard') else 'medium'
    parts = [p for p in (data.get('parts') or []) if isinstance(p, dict)]
    # part raqami yo‘q bo‘lsa ketma-ket 1..n
    for i, p in enumerate(parts, start=1):
        try:
            pn = int(p.get('part') or 0)
        except (TypeError, ValueError):
            pn = 0
        if pn < 1 or pn > 4:
            p['part'] = min(4, i)
        else:
            p['part'] = pn
    questions = [q for q in (data.get('questions') or []) if isinstance(q, dict)]
    # Drop reading-only / writing
    cleaned_q = []
    for q in questions:
        qt = str(q.get('question_type') or '').strip().lower().replace(' ', '_').replace('-', '_')
        if qt in ('essay', 'summary_box'):
            continue
        cleaned_q.append(q)
    cleaned_q = _enrich_listening_questions(cleaned_q)
    if len(parts) < 1:
        raise ValueError('OpenAI Listening parts/script qaytarmadi')
    # Kamida bitta gapiradigan segment
    speakable = 0
    for p in parts:
        for seg in (p.get('segments') or []):
            if isinstance(seg, dict) and str(seg.get('text') or '').strip():
                speakable += 1
    if speakable < 1:
        raise ValueError('OpenAI Listening scriptida gap matni yo‘q')
    if not cleaned_q:
        raise ValueError('OpenAI Listening savol qaytarmadi')
    return {
        'title': title,
        'difficulty': diff,
        'parts': parts,
        'questions': cleaned_q,
    }


def _assign_timestamps(
    questions: list[dict],
    part_starts: dict[int, float],
    *,
    total_duration: float | None = None,
    force_from_parts: bool = False,
) -> None:
    """audio_timestamp: part start + offset. TTS bo‘lsa OpenAI absolute vaqtiga ishonmaymiz."""
    counters: dict[int, int] = {}
    for q in questions:
        try:
            part = int((q.get('options_json') or {}).get('part') or q.get('part') or 1)
        except (TypeError, ValueError):
            part = 1
        part = max(1, min(4, part))
        counters[part] = counters.get(part, 0) + 1
        existing = q.get('audio_timestamp')
        try:
            ts = float(existing) if existing is not None else None
        except (TypeError, ValueError):
            ts = None
        base = float(part_starts.get(part, (part - 1) * 90.0))
        generated = base + 5.0 + (counters[part] - 1) * 7.5
        if force_from_parts or ts is None or ts < 0 or ts < base - 0.5:
            ts = generated
        # Keyingi part boshlanishidan oshib ketmasin
        next_starts = [v for k, v in part_starts.items() if k > part]
        if next_starts:
            ts = min(ts, min(next_starts) - 0.5)
        if total_duration and total_duration > 1:
            ts = min(ts, max(0.0, float(total_duration) - 0.5))
        q['audio_timestamp'] = round(max(0.0, ts), 1)


def generate_one_listening_bundle(
    *,
    difficulty: str = 'medium',
    question_types: list[str] | None = None,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
    with_audio: bool = True,
) -> dict:
    types = [
        t for t in (question_types or list(DEFAULT_LISTENING_TYPES))
        if t in LISTENING_GENERATE_TYPE_CODES
    ]
    if not types:
        raise ValueError('Kamida bitta Listening savol turi tanlang.')
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'

    system, user = _build_listening_prompt(
        difficulty=difficulty,
        question_types=types,
        topic_hint=topic_hint,
        index=index,
        total=total,
    )
    raw = _call_openai_json(system=system, user=user, temperature=0.35, timeout=240)
    data = _normalize_listening_payload(raw, difficulty=difficulty)
    quality_errs = _validate_listening_quality(data)
    if quality_errs:
        # Bir marta qayta so‘rash — MCQ options / 40 savol / boy script uchun
        repair_user = (
            user
            + '\n\nPREVIOUS DRAFT WAS REJECTED. Fix ALL of these issues and return a FULL new JSON:\n- '
            + '\n- '.join(quality_errs)
            + '\nRemember: every MCQ needs options[{letter,text}×3+]; aim for 40 questions; rich 4-part scripts.'
        )
        try:
            raw2 = _call_openai_json(system=system, user=repair_user, temperature=0.25, timeout=240)
            data2 = _normalize_listening_payload(raw2, difficulty=difficulty)
            errs2 = _validate_listening_quality(data2)
            # Ikkinchi urinish yaxshiroq bo‘lsa — uni olamiz; aks holda birinchisini soft-accept
            if len(errs2) < len(quality_errs) or not errs2:
                data = data2
                quality_errs = errs2
        except Exception:
            # Repair muvaffaqiyatsiz — birinchi draft bilan davom (MCQ tekshiruvi pastda)
            pass
        if quality_errs and any('MCQ' in e for e in quality_errs):
            raise ValueError(
                'OpenAI Listening sifati past (MCQ variantlari yo‘q). Qayta urinib ko‘ring. '
                + '; '.join(quality_errs[:3])
            )

    fields_list = _usable_questions(
        {'questions': data['questions']},
        max_part=4,
        allowed_types=LISTENING_GENERATE_TYPE_CODES | {'short_answer'},
    )
    if not fields_list:
        raise ValueError('Listening savollari saqlash uchun yaroqsiz')
    # Built MCQ still without options → chiqarib tashlash o‘rniga xato
    for f in fields_list:
        if f.get('question_type') != 'mcq':
            continue
        opts = (f.get('options_json') or {}).get('options') or []
        has_abcd = any([f.get('option_a'), f.get('option_b'), f.get('option_c')])
        if len(opts) < 3 and not has_abcd:
            raise ValueError(
                f'MCQ order={f.get("order")} da A–C variantlari yo‘q. '
                'OpenAI qayta generatsiya qiling — options majburiy.'
            )

    audio_bytes = b''
    part_starts: dict[int, float] = {1: 0.0, 2: 90.0, 3: 180.0, 4: 270.0}
    total_dur = 0.0
    if with_audio:
        audio_bytes, part_starts, total_dur = synthesize_listening_audio(data['parts'])

    # OpenAI timestamp’lari (audio yo‘q holda); TTS bo‘lsa real part_starts asosida
    if not with_audio:
        by_order = {}
        for q in data['questions']:
            try:
                o = int(q.get('order') or 0)
            except (TypeError, ValueError):
                o = 0
            if o:
                by_order[o] = q
        for f in fields_list:
            src = by_order.get(f['order']) or {}
            if src.get('audio_timestamp') is not None:
                f['audio_timestamp'] = src.get('audio_timestamp')
    _assign_timestamps(
        fields_list,
        part_starts,
        total_duration=total_dur if with_audio else None,
        force_from_parts=bool(with_audio),
    )

    return {
        'title': data['title'],
        'difficulty': data['difficulty'],
        'parts': data['parts'],
        'question_fields': fields_list,
        'audio_bytes': audio_bytes,
        'part_starts': part_starts,
        'audio_duration': total_dur,
    }


def persist_listening_test(
    bundle: dict,
    *,
    category: Category,
    title_prefix: str = '',
) -> Test:
    title = str(bundle.get('title') or 'OpenAI Listening').strip()[:300]
    if title_prefix:
        title = f'{title_prefix}{title}'[:300]
    difficulty = str(bundle.get('difficulty') or 'medium').lower()
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'

    with transaction.atomic():
        test = Test.objects.create(
            title=title,
            category=category,
            test_type='listening',
            difficulty=difficulty,
            description='OpenAI generate (Listening + TTS). Tekshirib faollashtiring.',
            duration_minutes=30,
            passing_score=60,
            allow_retake=True,
            variants_to_select=1,
            is_active=False,
        )
        audio = bundle.get('audio_bytes') or b''
        if audio:
            slug = slugify(title)[:40] or 'listening'
            fname = f'openai_{slug}_{test.pk}.mp3'
            test.audio_file.save(fname, ContentFile(audio), save=True)

        for fields in bundle.get('question_fields') or []:
            row = dict(fields)
            ts = row.pop('audio_timestamp', None)
            create_kwargs = {
                k: v for k, v in row.items()
                if k in {
                    'order', 'question_type', 'question_text',
                    'option_a', 'option_b', 'option_c', 'option_d',
                    'correct_answer', 'correct_answer_json', 'options_json',
                    'max_choices', 'points',
                }
            }
            q = Question(test=test, **create_kwargs)
            if ts is not None:
                try:
                    q.audio_timestamp = float(ts)
                except (TypeError, ValueError):
                    pass
            q.save()
    return test


def generate_listening_tests_with_openai(
    *,
    category: Category,
    difficulty: str = 'medium',
    test_count: int = 1,
    question_types: list[str] | None = None,
    topic_hint: str = '',
    title_prefix: str = '',
    with_audio: bool = True,
) -> list[Test]:
    try:
        n = max(1, min(3, int(test_count)))  # TTS qimmat/sekin — max 3
    except (TypeError, ValueError):
        n = 1
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'
    types = [
        t for t in (question_types or list(DEFAULT_LISTENING_TYPES))
        if t in LISTENING_GENERATE_TYPE_CODES
    ]
    if not types:
        raise ValueError('Kamida bitta Listening savol turi tanlang.')

    created: list[Test] = []
    for i in range(1, n + 1):
        bundle = generate_one_listening_bundle(
            difficulty=difficulty,
            question_types=types,
            topic_hint=topic_hint,
            index=i,
            total=n,
            with_audio=with_audio,
        )
        test = persist_listening_test(bundle, category=category, title_prefix=title_prefix)
        created.append(test)
    return created
