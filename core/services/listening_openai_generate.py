"""Admin: OpenAI Listening — script + savollar + multi-voice TTS audio."""
from __future__ import annotations

import copy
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

# Tonacademyuz Full Listening blueprint — admin tip tanlovi strukturani buzmasin
DEFAULT_LISTENING_TYPES = (
    'notes_completion',
    'mcq',
    'matching_info',
    'matching_features',
)
BLUEPRINT_LISTENING_TYPES = DEFAULT_LISTENING_TYPES


def _tts_model() -> str:
    return (
        os.environ.get('OPENAI_TTS_MODEL', '').strip()
        or 'tts-1-hd'
    )


def _listening_chat_model() -> str:
    """Listening paper+script: default gpt-4o (OPENAI_MODEL/mini Writing uchun — bu yerda e’tiborsiz)."""
    return (
        os.environ.get('OPENAI_LISTENING_MODEL', '').strip()
        or 'gpt-4o'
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


def _build_listening_questions_prompt(
    *,
    difficulty: str,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> tuple[str, str]:
    """Bosqich 1: faqat savol qog‘ozi (Tonacademyuz Full Test 1 layout)."""
    topic_line = (topic_hint or '').strip() or (
        'fresh original topics: community booking; local farm/volunteer talk; '
        'campus research discussion; academic lecture (history or science)'
    )
    system = (
        'You are a Cambridge IELTS Academic Listening item writer for Tonacademy CD exams. '
        'Return ONLY valid JSON with keys title, difficulty, questions (no audio parts yet). '
        'Match the PAPER LAYOUT of hand-added Full Listening Mock tests in the admin DB '
        '(e.g. Mock 11): form notes → many Part2 MCQs including Choose TWO → Part3 MCQs → '
        'matching_features → lecture notes. Invent original content — do not copy Cambridge.'
    )
    user = f"""Create the QUESTION PAPER only for Listening test {index} of {total}.

Difficulty: {difficulty}
Topic focus: {topic_line}

Return JSON:
{{
  "title": "short original title",
  "difficulty": "{difficulty}",
  "questions": [ /* blocks below — COMPLETE */ ]
}}

MANDATORY BLOCKS (40 marks) — same ketma-ketlik as hand-added Full Listening mocks
(NOT a separate map/labelling block unless you truly need it; prefer MCQ like Mock 11).
Use IELTS numbers in blanks/items; row order keys below are band starts
(system will store sequential DB orders 1..N like admin mocks).
Put full IELTS instruction text INSIDE question_text (hand-added style). You may also
set instruction/group_title fields — the system strips those on save like manual mocks.


1) Part1 form — ONE notes_completion, order=1, part=1
   question_text MUST look like a real form (hand-added mock style):
   - first lines: "Write NO MORE THAN TWO WORDS AND/OR A NUMBER for each answer."
   - organisation + form title
   - "Example" filled line (NOT a blank)
   - section headings (Personal details / Course details / Additional information)
   - exactly 10 blanks numbered [1]…[10] (absolute IELTS — NOT unlabeled ___)
   correct_answers: 10 values; use | for alternatives (harbour|harbor, 14|14th|fourteenth)

2) Part2 single MCQ — SIX mcq, orders 11,12,13,14,15,16, part=2
   Each: full stem + options a/b/c with full texts; correct_answer "a"|"b"|"c"
   Optional shared talk title on first MCQ only.

3) Part2 Choose TWO — TWO mcq, orders 17 and 19, part=2, max_choices=2 each
   (covers marks 17–18 and 19–20). Stem like "Which TWO …"; options A–E;
   correct_answers: two letters e.g. ["b","c"]. Put "Choose TWO letters, A-E." in question_text.

4) Part3 single MCQ — SIX mcq, orders 21,22,23,24,25,26, part=3
   same A/B/C rules as (2)

5) Part3 matching — ONE matching_features, order=27, part=3
   Full instruction in question_text (Choose FOUR answers from the box A–F, Questions 27–30).
   items ids 27–30; headings A–F with full comment sentences; matching_correct complete

6) Part4 notes — ONE notes_completion, order=31, part=4
   question_text: "Write ONE WORD ONLY for each answer." + lecture title + section headings + bullets;
   exactly 10 blanks numbered [31]…[40] (NEVER local [1]…[10] on Part4)
   correct_answers: 10 ONE-WORD answers (| alternatives OK)

STRICT question_types: notes_completion, mcq, matching_features
(optional matching_info only if you replace some Part2 MCQs with a real map — not required).
Every MCQ must include full option texts. correct_answers length = blank count.
Blank/item numbers MUST match IELTS orders like hand-added Listening mocks.
"""
    return system, user


def _build_listening_script_prompt(
    *,
    difficulty: str,
    paper: dict,
    topic_hint: str = '',
) -> tuple[str, str]:
    """Bosqich 2: javoblar asosida 4 partlik gapiriladigan script."""
    import json as _json
    q_compact = []
    for q in paper.get('questions') or []:
        if not isinstance(q, dict):
            continue
        q_compact.append({
            'order': q.get('order'),
            'part': q.get('part'),
            'question_type': q.get('question_type'),
            'question_text': str(q.get('question_text') or '')[:220],
            'correct_answer': q.get('correct_answer'),
            'correct_answers': q.get('correct_answers'),
            'matching_correct': q.get('matching_correct'),
            'options': q.get('options'),
            'items': q.get('items'),
            'headings': q.get('headings'),
            'max_choices': q.get('max_choices'),
        })
    paper_json = _json.dumps({
        'title': paper.get('title'),
        'difficulty': difficulty,
        'questions': q_compact,
    }, ensure_ascii=False)[:12000]
    topic_line = (topic_hint or '').strip()
    system = (
        'You write IELTS Listening audio scripts for TTS. Return ONLY JSON with key "parts". '
        'Every correct answer from the paper must be clearly spoken (paraphrase distractors for MCQ). '
        'No stage directions — only speakable English.'
    )
    user = f"""Write the 4-part audio script for this Listening question paper.

Topic hint: {topic_line or 'match the paper'}
Difficulty: {difficulty}

QUESTION PAPER JSON:
{paper_json}

Return:
{{
  "parts": [
    {{
      "part": 1,
      "title": "section title",
      "segments": [
        {{"voice":"alloy","role":"narrator","text":"You will hear…","pause_after":1.2}},
        {{"voice":"nova","role":"woman","text":"…","pause_after":0.4}},
        {{"voice":"onyx","role":"man","text":"…","pause_after":0.35}}
      ]
    }}
  ]
}}

Rules:
- Exactly parts 1–4. Part1=2-speaker dialogue; Part2=monologue(+short narrator); Part3=2–3 speakers; Part4=lecture.
- Voices ONLY: alloy, echo, fable, onyx, nova, shimmer. Different speakers ⇒ different voices.
- Each segment.text ≤350 chars; split longer ideas. pause_after 0.25–2.5; ~2–3s gap before new parts.
- EACH part needs rich content for its 10 marks: aim ≥12 spoken segments and ≥900 characters of dialogue per part.
- Narrator intros OK; answers must appear naturally in speech.
- Form/notes answers: speak the exact word/number (or a clear synonym that matches | alternatives).
- MCQ: state the correct choice clearly; include plausible distractors elsewhere so stems are fair.
- Map/matching: name each place/item and the letter/feature that matches matching_correct.
- Do NOT invent answers that contradict the paper JSON.
"""
    return system, user


def _build_listening_prompt(
    *,
    difficulty: str,
    question_types: list[str] | None = None,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
) -> tuple[str, str]:
    """Legacy single-prompt (tests); production uses two-pass helpers above."""
    return _build_listening_questions_prompt(
        difficulty=difficulty,
        topic_hint=topic_hint,
        index=index,
        total=total,
    )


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


def _flatten_nested_listening_questions(questions: list[dict]) -> list[dict]:
    """OpenAI ba’zan 4 ta MCQ ni bitta qator ichidagi `questions` ro‘yxatiga joylaydi.

    Har bir ichki element alohida savolga aylanadi: order = ota order + indeks,
    stem -> question_text; group_title/instruction ota qatordan olinadi.
    """
    out: list[dict] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        subs = q.get('questions')
        if not (isinstance(subs, list) and subs and all(isinstance(s, dict) for s in subs)):
            out.append(q)
            continue
        try:
            base = int(q.get('order') or 0)
        except (TypeError, ValueError):
            base = 0
        parent = {k: v for k, v in q.items() if k != 'questions'}
        for i, sub in enumerate(subs):
            row = dict(parent)
            row.update(sub)
            row.pop('stem', None)
            try:
                row['order'] = int(sub.get('order') or 0) or (base + i)
            except (TypeError, ValueError):
                row['order'] = base + i
            row['question_text'] = str(
                sub.get('question_text') or sub.get('stem') or sub.get('text') or ''
            ).strip()
            out.append(row)
    return out


def _infer_listening_question_type(row: dict, order: int) -> str:
    """question_type yo‘q bo‘lganda savol tuzilmasidan turini aniqlash.

    matching: items + headings/matching_correct; mcq: kamida 2 variant;
    notes: [n] yoki ___ bo‘shliqlar yoki correct_answers ro‘yxati.
    """
    items = row.get('items') if isinstance(row.get('items'), list) else []
    headings = row.get('headings') if isinstance(row.get('headings'), list) else []
    corr_map = row.get('matching_correct') if isinstance(row.get('matching_correct'), dict) else {}
    options = row.get('options') if isinstance(row.get('options'), list) else []
    if items and (headings or corr_map):
        return 'matching_info' if 15 <= order <= 20 else 'matching_features'
    if len([o for o in options if o]) >= 2:
        return 'mcq'
    text = str(row.get('question_text') or '')
    answers = row.get('correct_answers') if isinstance(row.get('correct_answers'), list) else []
    if _blank_count(text) or answers:
        return 'notes_completion'
    return ''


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
        # OpenAI “[1] ________” yozadi: bitta bo‘shliq = bitta [n] belgisi (ikkinchi chiziq emas)
        if isinstance(row.get('question_text'), str) and re.search(r'\[\d+\]\s*_{2,}', row['question_text']):
            row['question_text'] = re.sub(r'\[(\d+)\]\s*_{2,}', r'[\1]', row['question_text'])
        qt = str(row.get('question_type') or '').strip().lower().replace(' ', '_').replace('-', '_')
        # Blueprint: form/notes aliaslari notes_completion ga — short_answer ga tushib qolmasin
        if qt in ('fill_blank', 'table_completion', 'summary_completion'):
            qt = 'notes_completion'
        if not qt:
            # OpenAI ko‘pincha question_type yozmaydi — tuzilmadan aniqlaymiz
            qt = _infer_listening_question_type(row, order)
        row['question_type'] = qt
        # MCQ: stem bo‘sh bo‘lsa, instruction ichidagi savolni olamiz (Choose TWO ...)
        if qt == 'mcq' and not str(row.get('question_text') or '').strip():
            instr = str(row.get('instruction') or '').strip()
            m = re.search(r'\.\s+(?=[A-Z][^.?]*\?)(.+)$', instr)
            if m:
                row['question_text'] = m.group(1).strip()
                row['instruction'] = instr[:m.start() + 1].strip()
        # Matching: OpenAI ba’zan items/headings ni {"27":"…"} dict qilib yuboradi
        if qt in ('matching_info', 'matching_features', 'matching_headings', 'classification') or qt.startswith('matching'):
            for key in ('items', 'headings'):
                raw_map = row.get(key)
                if isinstance(raw_map, dict) and raw_map:
                    row[key] = [
                        {'id': str(k).strip().lower() if key == 'headings' else str(k).strip(),
                         'text': str(v).strip()}
                        for k, v in raw_map.items()
                        if str(v).strip()
                    ]
            corr = row.get('matching_correct')
            if isinstance(corr, dict) and corr:
                row['matching_correct'] = {
                    str(k).strip(): str(v).strip().lower()[:1]
                    for k, v in corr.items()
                    if str(v).strip()
                }
        # MCQ: options majburiy — list yoki {"a":"…"} dict
        if qt == 'mcq':
            opts = row.get('options')
            cleaned = []
            if isinstance(opts, dict) and opts:
                for i, (k, v) in enumerate(opts.items()):
                    letter = str(k).strip().lower()[:1] or chr(97 + i)
                    text = str(v).strip() if not isinstance(v, dict) else str(v.get('text') or '').strip()
                    if text:
                        cleaned.append({'letter': letter, 'text': text})
            elif isinstance(opts, list):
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


def _blank_count(text: str) -> int:
    return len(re.findall(r'_{2,}|\[[^\]]+\]', text or ''))


_LISTENING_BLUEPRINT_BANDS = (
    (1, 10, 'Form 1–10'),
    (11, 16, 'MCQ 11–16'),
    (17, 20, 'Choose TWO 17–20'),
    (21, 26, 'MCQ 21–26'),
    (27, 30, 'Matching 27–30'),
    (31, 40, 'Notes 31–40'),
)


_LISTENING_PLACEHOLDER_MARKERS = (
    'What does the speaker say in question',
    'What is the main point in question',
    'Community Centre — Booking Form',
    'Option A for question',
    'Option B for question',
    'Match comments to findings',
    'The map shows the site. Letters A–H mark locations.',
    'Finding 27',
    'Point A about the study',
    'Point A about the topic',
)


def _listening_scaffold_gap_errors(questions: list[dict]) -> list[str]:
    """Ensure qachon soxta (placeholder) matn qo‘shganini aniqlash.

    OpenAI to‘liq qog‘oz bersa (Mock 11 yoki mapli variant) — o‘zgartirish bo‘lmasa OK.
    Yetishmagan bloklarni scaffold bilan to‘ldirilsa, placeholder matnlar paydo bo‘ladi;
    ularni jim saqlamaymiz (qayta urinish / aniq xato).
    """
    rows = [q for q in questions if isinstance(q, dict)]
    before_blob = ' '.join(
        str(q.get('question_text') or '') for q in _enrich_listening_questions(copy.deepcopy(rows))
    )
    after = _ensure_listening_blueprint(copy.deepcopy(rows))
    after_blob = ' '.join(str(q.get('question_text') or '') for q in after)
    items_blob = ' '.join(
        str(it.get('text') if isinstance(it, dict) else it)
        for q in after
        for it in (q.get('items') if isinstance(q.get('items'), list) else [])
    )
    hay = after_blob + ' ' + items_blob
    introduced = [
        m for m in _LISTENING_PLACEHOLDER_MARKERS
        if m in hay and m not in before_blob
    ]
    if not introduced:
        return []
    gap_orders: set[int] = set()
    for q in after:
        text = str(q.get('question_text') or '')
        if any(m in text for m in introduced):
            try:
                gap_orders.add(int(q.get('order') or 0))
            except (TypeError, ValueError):
                pass
    names = [
        name for lo, hi, name in _LISTENING_BLUEPRINT_BANDS
        if any(lo <= o <= hi for o in gap_orders)
    ]
    detail = ', '.join(names) if names else 'placeholder blocks'
    return ['OpenAI savol bloklarini to‘liq bermadi: ' + detail]


def _ensure_listening_blueprint(questions: list[dict]) -> list[dict]:
    """Yetishmayotgan Tonacademy Listening bloklarini scaffold bilan to‘ldirish (Reading ensure kabi)."""
    qs = _enrich_listening_questions([q for q in questions if isinstance(q, dict)])
    by_order: dict[int, dict] = {}
    for q in qs:
        try:
            by_order[int(q.get('order') or 0)] = q
        except (TypeError, ValueError):
            continue

    notes_types = (
        'notes_completion', 'fill_blank', 'summary_completion', 'table_completion',
    )

    def _band_blank_slots(lo: int, hi: int) -> int:
        total = 0
        for o in range(lo, hi + 1):
            q = by_order.get(o)
            if not q or str(q.get('question_type') or '') not in notes_types:
                continue
            n = max(
                _blank_count(str(q.get('question_text') or '')),
                len(q.get('correct_answers') or []) if isinstance(q.get('correct_answers'), list) else 0,
            )
            if n <= 0 and str(q.get('question_text') or '').strip():
                n = 1
            total += n
        return total

    def _mcq_option_texts(q: dict) -> int:
        opts = q.get('options') if isinstance(q.get('options'), list) else []
        return sum(1 for o in opts if isinstance(o, dict) and str(o.get('text') or '').strip())

    def _fill_mcq_options(q: dict, *, need: int, stem: str) -> None:
        letters = 'abcde' if need >= 5 else 'abc'
        q['options'] = [
            {'letter': L, 'text': f'{stem} option {L.upper()}'}
            for L in letters[:need]
        ]

    # Part1 form 1–10
    if _band_blank_slots(1, 10) < 9:
        for o in range(1, 11):
            q = by_order.get(o)
            if q and str(q.get('question_type') or '') in notes_types:
                by_order.pop(o, None)
        answers = [
            'Parker', 'Helen', 'Bridge', 'AB12', '07700',
            'pottery', '14', 'six', 'vegetarian', 'leaflet',
        ]
        by_order[1] = {
            'order': 1, 'part': 1, 'group_title': 'Questions 1-10',
            'instruction': 'Complete the form below. Write ONE WORD AND/OR A NUMBER for each answer.',
            'question_type': 'notes_completion',
            'question_text': '\n'.join([
                'Community Centre — Booking Form',
                'Example: Day — Saturday',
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
            ]),
            'correct_answers': answers,
        }

    # Part2 map 15–20 (ixtiyoriy — ba’zi OpenAI javoblari / eski blueprint)
    map_ok = False
    for q in by_order.values():
        if str(q.get('question_type') or '') != 'matching_info':
            continue
        items = q.get('items') if isinstance(q.get('items'), list) else []
        corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else {}
        if max(len(items), len(corr)) >= 6:
            map_ok = True
            break

    # Part2 single MCQ: map bo‘lsa 11–14; map yo‘q bo‘lsa 11–16 (Mock 11)
    mcq_hi = 14 if map_ok else 16
    for i in range(11, mcq_hi + 1):
        q = by_order.get(i)
        need_new = (
            q is None
            or str(q.get('question_type') or '') != 'mcq'
            or int(q.get('max_choices') or 1) >= 2
            or _mcq_option_texts(q) < 3
        )
        if need_new:
            by_order[i] = {
                'order': i, 'part': 2, 'group_title': f'Questions 11-{mcq_hi}',
                'instruction': 'Choose the correct letter, A, B or C.',
                'question_type': 'mcq',
                'question_text': f'What does the speaker say in question {i}?',
                'options': [
                    {'letter': L, 'text': f'Option {L.upper()} for question {i}'}
                    for L in 'abc'
                ],
                'correct_answer': 'b',
            }

    def _choose_two_ok() -> bool:
        marks = 0
        for q in by_order.values():
            if str(q.get('question_type') or '') != 'mcq':
                continue
            answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
            letters = [str(a).strip().lower()[:1] for a in answers if str(a).strip()]
            mc = int(q.get('max_choices') or 1)
            if (mc >= 2 or len(set(letters)) >= 2) and _mcq_option_texts(q) >= 5:
                marks += max(mc, len(set(letters)), 2)
        return marks >= 4

    if not map_ok and not _choose_two_ok():
        for order, stem in ((17, 'Which TWO facilities are mentioned?'), (19, 'Which TWO points do the speakers agree on?')):
            by_order[order] = {
                'order': order, 'part': 2, 'group_title': f'Questions {order}-{order + 1}',
                'instruction': 'Choose TWO letters, A-E.',
                'question_type': 'mcq', 'max_choices': 2,
                'question_text': stem,
                'options': [
                    {'letter': L, 'text': f'Point {L.upper()} about the topic'}
                    for L in 'abcde'
                ],
                'correct_answers': ['b', 'd'],
                'correct_answer': 'b,d',
            }

    # Barcha MCQ variantlari
    for order, q in list(by_order.items()):
        if str(q.get('question_type') or '') != 'mcq':
            continue
        try:
            mc = int(q.get('max_choices') or 1)
        except (TypeError, ValueError):
            mc = 1
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        letters = [str(a).strip().lower()[:1] for a in answers if str(a).strip()]
        if mc < 2 and len(set(letters)) >= 2:
            mc = 2
            q['max_choices'] = 2
        need = 5 if mc >= 2 else 3
        if _mcq_option_texts(q) < need:
            _fill_mcq_options(q, need=need, stem=f'Q{order}')

    # Part3 single MCQ 21–26 (eski blueprintda Choose TWO=21 + MCQ 23–26 ham OK)
    def _p3_single_count() -> int:
        n = 0
        for o in range(21, 27):
            q = by_order.get(o)
            if not q or str(q.get('question_type') or '') != 'mcq':
                continue
            if int(q.get('max_choices') or 1) >= 2:
                continue
            if _mcq_option_texts(q) >= 3:
                n += 1
        return n

    for i in range(21, 27):
        q = by_order.get(i)
        # Choose TWO qatori 21 da bo‘lishi mumkin (eski blueprint) — saqlaymiz
        if q and str(q.get('question_type') or '') == 'mcq' and int(q.get('max_choices') or 1) >= 2:
            continue
        need_new = (
            q is None
            or str(q.get('question_type') or '') != 'mcq'
            or int(q.get('max_choices') or 1) >= 2
            or _mcq_option_texts(q) < 3
        )
        if need_new:
            if _p3_single_count() >= 4:
                continue
            by_order[i] = {
                'order': i, 'part': 3, 'group_title': 'Questions 21-26',
                'instruction': 'Choose the correct letter, A, B or C.',
                'question_type': 'mcq',
                'question_text': f'What is the main point in question {i}?',
                'options': [
                    {'letter': L, 'text': f'Option {L.upper()} for question {i}'}
                    for L in 'abc'
                ],
                'correct_answer': 'b',
            }

    # Part3 matching_features 27–30
    feat_ok = False
    for q in by_order.values():
        qt = str(q.get('question_type') or '')
        if qt not in ('matching_features', 'matching_headings', 'classification') and not (
            qt.startswith('matching') and qt != 'matching_info'
        ):
            continue
        if _part_from_order(int(q.get('order') or 0)) != 3:
            continue
        items = q.get('items') if isinstance(q.get('items'), list) else []
        corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else {}
        if max(len(items), len(corr)) >= 3:
            feat_ok = True
            break
    if not feat_ok:
        by_order[27] = {
            'order': 27, 'part': 3, 'group_title': 'Questions 27-30',
            'instruction': (
                'What comment do the speakers make about each finding? '
                'Choose FOUR answers from the box and write the correct letter, A-F.'
            ),
            'question_type': 'matching_features',
            'question_text': 'Match comments to findings.',
            'items': [
                {'id': str(n), 'text': f'Finding {n}'}
                for n in range(27, 31)
            ],
            'headings': [
                {'id': L, 'text': f'Comment {L.upper()} about the research'}
                for L in 'abcdef'
            ],
            'matching_correct': {
                '27': 'a', '28': 'c', '29': 'b', '30': 'e',
            },
        }

    # Part4 notes 31–40
    if _band_blank_slots(31, 40) < 9:
        for o in range(31, 41):
            q = by_order.get(o)
            if q and str(q.get('question_type') or '') in notes_types:
                by_order.pop(o, None)
        answers = [
            'basal', 'moraine', 'glaciers', 'aretes', 'cirques',
            'course', 'fertile', 'management', 'land', 'snowfall',
        ]
        by_order[31] = {
            'order': 31, 'part': 4, 'group_title': 'Questions 31-40',
            'instruction': 'Complete the notes below. Write ONE WORD ONLY for each answer.',
            'question_type': 'notes_completion',
            'question_text': '\n'.join([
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
            ]),
            'correct_answers': answers,
        }

    ordered = [by_order[k] for k in sorted(by_order) if k > 0]
    return _enrich_listening_questions(ordered)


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


def _question_blank_slots(q: dict) -> int:
    answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
    text = str(q.get('question_text') or '')
    n_blank = len(re.findall(r'_{2,}|\[[^\]]+\]', text))
    return max(len(answers), n_blank, 0)


def _question_part_band(q: dict) -> int:
    try:
        order = int(q.get('order') or 0)
    except (TypeError, ValueError):
        order = 0
    if order >= 1:
        return _part_from_order(order)
    try:
        return max(1, min(4, int(q.get('part') or 1)))
    except (TypeError, ValueError):
        return 1


def _answer_alternatives(raw: str) -> list[str]:
    return [p.strip() for p in str(raw or '').split('|') if p.strip()]


def _haystack_has_answer(haystack_cf: str, answer: str) -> bool:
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
        if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", hay):
            return True
    return False


def _parts_script_text(parts: list) -> dict[int, str]:
    by: dict[int, str] = {}
    for p in parts:
        if not isinstance(p, dict):
            continue
        try:
            pn = int(p.get('part') or 0)
        except (TypeError, ValueError):
            pn = 0
        if pn < 1:
            continue
        chunks = []
        for seg in (p.get('segments') or []):
            if isinstance(seg, dict) and str(seg.get('text') or '').strip():
                chunks.append(str(seg.get('text')))
        by[pn] = ' '.join(chunks)
    return by


def _validate_listening_answer_grounding(data: dict) -> list[str]:
    """Form/notes javoblari va map joy nomlari mos part scriptida aytilishi kerak."""
    parts = [p for p in (data.get('parts') or []) if isinstance(p, dict)]
    questions = [q for q in (data.get('questions') or []) if isinstance(q, dict)]
    if len(parts) < 4 or not questions:
        return []
    by_part = _parts_script_text(parts)
    fill_types = (
        'notes_completion', 'fill_blank', 'summary_completion',
        'sentence_completion', 'table_completion', 'short_answer',
    )
    missing: list[str] = []
    for q in questions:
        qt = str(q.get('question_type') or '').lower()
        part = _question_part_band(q)
        hay = by_part.get(part, '')
        try:
            order = int(q.get('order') or 0)
        except (TypeError, ValueError):
            order = 0
        if qt in fill_types:
            answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
            for a in answers:
                if str(a).strip() and not _haystack_has_answer(hay, str(a)):
                    missing.append(f'P{part}/Q{order} «{str(a).split("|")[0].strip()}»')
        elif qt == 'matching_info':
            items = q.get('items') if isinstance(q.get('items'), list) else []
            for it in items:
                if isinstance(it, dict):
                    label = str(it.get('text') or it.get('label') or '').strip()
                else:
                    label = str(it).strip()
                if label and not _haystack_has_answer(hay, label):
                    missing.append(f'P{part}/map «{label}»')
    if not missing:
        return []
    if len(missing) == 1:
        return [f'Grounding ogohlantirish (1): {missing[0]}']
    return [
        'Grounding: scriptda topilmadi (' + str(len(missing)) + '): '
        + '; '.join(missing[:8])
    ]


def _validate_listening_quality(data: dict) -> list[str]:
    """Tonacademyuz Full Test blueprint sifat tekshiruvi (struktura + script)."""
    errors: list[str] = []
    parts = data.get('parts') or []
    questions = [q for q in (data.get('questions') or []) if isinstance(q, dict)]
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
        if chars < 600:
            errors.append(f'Part {pn} script juda qisqa ({chars} belgi) — kamida ~600+')
        if len(segs) < 8:
            errors.append(f'Part {pn} segmentlar kam ({len(segs)}) — kamida 8+')
    mark_slots = _count_listening_mark_slots(questions)
    if mark_slots < 38:
        errors.append(f'Ball slotlari kam: {mark_slots} (ideal 40; kamida 38)')

    notes_types = ('notes_completion', 'table_completion', 'summary_completion', 'fill_blank')
    p1_notes = [
        q for q in questions
        if str(q.get('question_type') or '').lower() in notes_types and _question_part_band(q) == 1
    ]
    p4_notes = [
        q for q in questions
        if str(q.get('question_type') or '').lower() in notes_types and _question_part_band(q) == 4
    ]
    if not p1_notes or max((_question_blank_slots(q) for q in p1_notes), default=0) < 9:
        errors.append('Part1 form/notes 9–10 blank kerak (order 1–10)')
    if not p4_notes or max((_question_blank_slots(q) for q in p4_notes), default=0) < 9:
        errors.append('Part4 lecture notes 9–10 blank kerak (order 31–40)')
    for q in p1_notes + p4_notes:
        answers = q.get('correct_answers') if isinstance(q.get('correct_answers'), list) else []
        n_blank = len(re.findall(r'_{2,}|\[[^\]]+\]', str(q.get('question_text') or '')))
        if n_blank >= 3 and answers and len(answers) != n_blank:
            errors.append(
                f'notes blank/javob soni mos emas (order={q.get("order")}: {n_blank} vs {len(answers)})'
            )
            break

    p2_mcq = [
        q for q in questions
        if str(q.get('question_type') or '').lower() == 'mcq'
        and _question_part_band(q) == 2
        and int(q.get('max_choices') or 1) < 2
    ]
    maps = [q for q in questions if str(q.get('question_type') or '').lower() == 'matching_info']
    map_items = 0
    for q in maps:
        items = q.get('items') if isinstance(q.get('items'), list) else []
        map_items = max(map_items, len(items))
    # Qo‘lda mocklar: Part2 ko‘pincha MCQ (+ Choose TWO); map ixtiyoriy
    if map_items < 6 and len(p2_mcq) < 4:
        errors.append(
            f'Part2 yetarli emas: single MCQ={len(p2_mcq)} (kamida 4) yoki map items={map_items} (kamida 6)'
        )

    choose_two_marks = 0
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
            choose_two_marks += max(mc, len(set(letters)), 2)
    # Map 6 item bo‘lsa Choose TWO shart emas; aks holda kamida 4 ball (ikki Choose TWO)
    if map_items < 6 and choose_two_marks < 4:
        errors.append(
            'Part2/3 Choose TWO yetarli emas (kamida 2 ta max_choices=2 yoki map 15–20)'
        )

    p3_mcq = [
        q for q in questions
        if str(q.get('question_type') or '').lower() == 'mcq'
        and _question_part_band(q) == 3
        and int(q.get('max_choices') or 1) < 2
    ]
    if len(p3_mcq) < 4:
        errors.append(f'Part3 single MCQ kam: {len(p3_mcq)} (kamida 4–6 ta, Questions 21–26)')

    feats = [
        q for q in questions
        if str(q.get('question_type') or '').lower() in ('matching_features', 'matching_headings', 'classification')
        or (
            str(q.get('question_type') or '').lower().startswith('matching')
            and str(q.get('question_type') or '').lower() != 'matching_info'
            and _question_part_band(q) == 3
        )
    ]
    feat_items = 0
    for q in feats:
        items = q.get('items') if isinstance(q.get('items'), list) else []
        feat_items = max(feat_items, len(items))
    if feat_items < 3:
        errors.append('Part3 matching_features yo‘q yoki items < 3 (Questions 27–30)')

    covered = {_question_part_band(q) for q in questions}
    if not {1, 2, 3, 4} <= covered:
        errors.append(f'Savollar 4 partni qoplamagan (bor: {sorted(covered)})')

    mcq_n = 0
    mcq_bad = 0
    for q in questions:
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
        qt = str(q.get('question_type') or '').lower()
        if qt != 'mcq':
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
        ca = str(q.get('correct_answer') or '').strip().lower()
        if mc >= 2:
            if len(set(letters)) < 2 and len([x for x in ca.split(',') if x.strip()[:1].isalpha()]) < 2:
                errors.append(f'MCQ Choose TWO javoblari yo‘q (order={q.get("order")})')
                break
        elif not ((ca and ca[0].isalpha()) or letters):
            errors.append(f'MCQ to‘g‘ri javob yo‘q (order={q.get("order")})')
            break

    for q in questions:
        qt = str(q.get('question_type') or '').lower()
        if not (qt.startswith('matching') or qt == 'classification'):
            continue
        items = q.get('items') if isinstance(q.get('items'), list) else []
        heads = q.get('headings') if isinstance(q.get('headings'), list) else []
        corr = q.get('matching_correct') if isinstance(q.get('matching_correct'), dict) else None
        if len(items) < 2 or len(heads) < 3 or not corr:
            errors.append(f'{qt} uchun items+headings+matching_correct to‘liq emas (order={q.get("order")})')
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
    cleaned_q = _flatten_nested_listening_questions(cleaned_q)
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


def _postprocess_notes_like_mock(questions: list[dict]) -> None:
    """Mock Listening uslubi: instruction matnini notes body boshiga ham qo‘shish."""
    for q in questions:
        if not isinstance(q, dict):
            continue
        qt = str(q.get('question_type') or '')
        if qt not in (
            'notes_completion', 'fill_blank', 'summary_completion',
            'sentence_completion', 'table_completion',
        ):
            continue
        instr = str(q.get('instruction') or '').strip()
        text = str(q.get('question_text') or '').strip()
        if instr and instr.lower() not in text.lower()[:160]:
            q['question_text'] = f'{instr}\n\n{text}'


def _canonicalize_listening_row_orders(questions: list[dict]) -> list[dict]:
    """Qo‘lda mock kabi: DB order = 1,2,3… ketma-ket.

    IELTS raqamlari blank ([1]…[10], [31]…[40]) va matching items da qoladi.
    Blueprint ichida vaqtincha 1/11/15/21/31 ishlatiladi — persist oldidan qator tartibiga o‘tkaziladi.
    """
    rows = [dict(q) for q in questions if isinstance(q, dict)]

    def _sort_key(q: dict) -> tuple[int, int]:
        try:
            order = int(q.get('order') or 0)
        except (TypeError, ValueError):
            order = 0
        try:
            part = int(q.get('part') or _part_from_order(order) or 1)
        except (TypeError, ValueError):
            part = 1
        return (part, order)

    rows.sort(key=_sort_key)
    out: list[dict] = []
    for i, q in enumerate(rows, start=1):
        row = dict(q)
        try:
            old_order = int(row.get('order') or 0)
        except (TypeError, ValueError):
            old_order = 0
        # part: eski IELTS order / explicit part dan saqlab qolish (timestamp uchun)
        try:
            part = int(row.get('part') or 0)
        except (TypeError, ValueError):
            part = 0
        if part < 1 or part > 4:
            part = _part_from_order(old_order if old_order > 0 else i)
        row['part'] = part
        if not str(row.get('group_title') or '').strip():
            lo, hi = (part - 1) * 10 + 1, part * 10
            row['group_title'] = f'Questions {lo}-{hi}'
        row['order'] = i
        out.append(row)
    return out


def _strip_listening_part_like_manual(fields_list: list[dict]) -> None:
    """Ruchnoy Full Listening Mock bilan bir xil options_json.

    Qo‘lda: part/group_title/instruction yo‘q; instruction matni question_text ichida;
    ui_instruction_box_style + ui_prompt_text_style bor. Take UI Part ni display
    slot (1–10/11–20/…) bo‘yicha ajratadi; Listeningda alohida shart bloki
    (shart_text) chiqmasligi kerak — aks holda OpenAI testlari boshqacha joylashadi.
    """
    for f in fields_list:
        text = str(f.get('question_text') or '').strip()
        oj = f.get('options_json')
        if not isinstance(oj, dict):
            oj = {}
            f['options_json'] = oj
        instr = str(oj.get('instruction') or '').strip()
        if instr and instr.lower() not in text.lower()[:200]:
            f['question_text'] = f'{instr}\n\n{text}' if text else instr
        oj.pop('part', None)
        oj.pop('section', None)
        oj.pop('group_title', None)
        oj.pop('instruction', None)
        oj.setdefault('ui_instruction_box_style', 'engnovate-red')
        oj.setdefault('ui_prompt_text_style', 'engnovate')


def generate_one_listening_bundle(
    *,
    difficulty: str = 'medium',
    question_types: list[str] | None = None,
    topic_hint: str = '',
    index: int = 1,
    total: int = 1,
    with_audio: bool = True,
) -> dict:
    # Tip tanlovi blueprintni buzmasin — doim Tonacademy Full Test turlari
    _ = question_types  # admin formdan kelishi mumkin; e'tiborsiz
    if difficulty not in ('easy', 'medium', 'hard'):
        difficulty = 'medium'
    model = _listening_chat_model()

    # ——— Bosqich 1: savol qog‘ozi ———
    sys_q, user_q = _build_listening_questions_prompt(
        difficulty=difficulty,
        topic_hint=topic_hint,
        index=index,
        total=total,
    )
    def _listening_stub_parts() -> list[dict]:
        return [
            {
                'part': i,
                'title': f'Part {i}',
                'segments': [{'voice': 'alloy', 'text': 'Placeholder.', 'pause_after': 0.3}],
            }
            for i in range(1, 5)
        ]

    def _listening_quality_stub_parts() -> list[dict]:
        return [
            {'part': i, 'segments': [{'text': 'x' * 500} for _ in range(12)]}
            for i in range(1, 5)
        ]

    paper = None
    paper_errs: list[str] = []
    paper_gap_errs: list[str] = []
    for attempt in range(3):
        if attempt == 0:
            user_try = user_q
            temp = 0.3
        else:
            err_lines = '\n- '.join(paper_errs[:6] or ['incomplete paper'])
            if attempt == 1:
                user_try = (
                    user_q
                    + '\n\nREJECTED. Fix ALL issues and return COMPLETE 40-mark questions JSON. '
                    'Do NOT return a short sample.\n- '
                    + err_lines
                )
                temp = 0.2
            else:
                user_try = (
                    user_q
                    + '\n\nCRITICAL: previous reply was only a partial paper. START OVER. '
                    'Return ALL blocks like hand-added mocks: form 1–10, MCQ 11–16, '
                    'Choose TWO 17–20, MCQ 21–26, matching 27–30, notes 31–40.\nPrevious errors:\n- '
                    + err_lines
                )
                temp = 0.15
        raw_paper = _call_openai_json(
            system=sys_q, user=user_try, model=model, temperature=temp, timeout=240,
        )
        if not isinstance(raw_paper.get('parts'), list) or not raw_paper.get('parts'):
            raw_paper = dict(raw_paper)
            raw_paper['parts'] = _listening_stub_parts()
        try:
            candidate = _normalize_listening_payload(raw_paper, difficulty=difficulty)
            # OpenAI bermagan bloklar — scaffold bilan to‘ldirilsa ham, xato sifatida qayd etiladi
            gap_errs = _listening_scaffold_gap_errors(candidate.get('questions') or [])
            candidate['questions'] = _ensure_listening_blueprint(candidate.get('questions') or [])
            _postprocess_notes_like_mock(candidate['questions'])
        except ValueError:
            if not paper_errs:
                paper_errs = ['OpenAI savol JSON yaroqsiz']
            continue
        errs = gap_errs + [
            e for e in _validate_listening_quality({**candidate, 'parts': _listening_quality_stub_parts()})
            if not e.startswith('Part ')
        ]
        better = paper is None or len(errs) < len(paper_errs)
        if not better and paper is not None and len(errs) == len(paper_errs):
            better = (
                _count_listening_mark_slots(candidate['questions'])
                > _count_listening_mark_slots(paper['questions'])
            )
        if better:
            paper, paper_errs, paper_gap_errs = candidate, errs, gap_errs
        if not paper_errs:
            break
    # Oxirgi himoya: scaffold yana bir marta — form/map/notes bo‘sh qolmasin
    if paper is not None:
        paper = dict(paper)
        paper['questions'] = _ensure_listening_blueprint(paper.get('questions') or [])
        _postprocess_notes_like_mock(paper['questions'])
        paper_errs = paper_gap_errs + [
            e for e in _validate_listening_quality({**paper, 'parts': _listening_quality_stub_parts()})
            if not e.startswith('Part ')
        ]
    if paper is None or paper_errs:
        detail = '; '.join((paper_errs or ['noma’lum'])[:4])
        raise ValueError(
            'OpenAI to‘liq Listening qog‘ozini (≈40 ball, Tonacademy blueprint) bermadi. '
            'Qayta urinib ko‘ring. Tafsilot: ' + detail
            + ' [rev:listening-blueprint-ensure]'
        )

    # ——— Bosqich 2: script ———
    sys_s, user_s = _build_listening_script_prompt(
        difficulty=difficulty, paper=paper, topic_hint=topic_hint,
    )
    raw_script = _call_openai_json(
        system=sys_s, user=user_s, model=model, temperature=0.4, timeout=240,
    )
    parts = raw_script.get('parts') if isinstance(raw_script, dict) else None
    if not isinstance(parts, list) or len(parts) < 4:
        # bir marta script repair
        raw_script = _call_openai_json(
            system=sys_s,
            user=user_s + '\n\nPrevious script invalid. Return exactly 4 rich parts with many segments.',
            model=model,
            temperature=0.35,
            timeout=240,
        )
        parts = raw_script.get('parts') if isinstance(raw_script, dict) else None
    if not isinstance(parts, list) or len(parts) < 4:
        raise ValueError('Listening script 4 part qaytarmadi')

    data = {
        'title': paper['title'],
        'difficulty': paper['difficulty'],
        'parts': parts,
        'questions': paper['questions'],
    }
    data = _normalize_listening_payload(data, difficulty=difficulty)
    data['questions'] = _ensure_listening_blueprint(data.get('questions') or [])
    # Ensure hali IELTS order (1/11/15/…) — validate shu tartibda; persist oldin canonicalize
    _postprocess_notes_like_mock(data['questions'])
    quality_errs = _validate_listening_quality(data)
    ground_errs = [
        e for e in _validate_listening_answer_grounding(data)
        if not e.startswith('Grounding ogohlantirish')
    ]
    combined = quality_errs + ground_errs
    if combined:
        # Script qisqa yoki grounding — faqat scriptni qayta yozish
        script_fixable = [
            e for e in combined
            if e.startswith('Part ') or e.startswith('Grounding:')
        ]
        other = [e for e in combined if e not in script_fixable]
        if other:
            raise ValueError('Listening sifati past: ' + '; '.join(other[:4]))
        if script_fixable:
            raw_script2 = _call_openai_json(
                system=sys_s,
                user=user_s
                + '\n\nFix scripts. EVERY form/notes answer and map place name must be '
                'spoken clearly in the matching part.\n- '
                + '\n- '.join(script_fixable),
                model=model,
                temperature=0.35,
                timeout=240,
            )
            parts2 = raw_script2.get('parts') if isinstance(raw_script2, dict) else None
            if isinstance(parts2, list) and len(parts2) >= 4:
                data['parts'] = parts2
                data = _normalize_listening_payload(data, difficulty=difficulty)
                quality_errs = _validate_listening_quality(data)
                ground_errs = [
                    e for e in _validate_listening_answer_grounding(data)
                    if not e.startswith('Grounding ogohlantirish')
                ]
                combined = quality_errs + ground_errs
        if combined:
            raise ValueError('Listening sifati past: ' + '; '.join(combined[:4]))

    # Qo‘lda Full Listening Mock kabi: order 1..N ketma-ket (IELTS raqam blank/item da)
    data['questions'] = _canonicalize_listening_row_orders(data.get('questions') or [])
    fields_list = _usable_questions(
        {'questions': data['questions']},
        max_part=4,
        allowed_types=set(BLUEPRINT_LISTENING_TYPES) | {'short_answer', 'list_selection'},
    )
    if not fields_list:
        raise ValueError('Listening savollari saqlash uchun yaroqsiz')
    for f in fields_list:
        if f.get('question_type') != 'mcq':
            continue
        opts = (f.get('options_json') or {}).get('options') or []
        has_abcd = any([f.get('option_a'), f.get('option_b'), f.get('option_c')])
        need = 5 if int(f.get('max_choices') or 1) >= 2 else 3
        if len(opts) < need and not has_abcd:
            raise ValueError(
                f'MCQ order={f.get("order")} da variant matnlari yetarli emas. Qayta generate qiling.'
            )

    audio_bytes = b''
    part_starts: dict[int, float] = {1: 0.0, 2: 90.0, 3: 180.0, 4: 270.0}
    total_dur = 0.0
    if with_audio:
        audio_bytes, part_starts, total_dur = synthesize_listening_audio(data['parts'])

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
    # Timestamp dan keyin part ni olib tashlash — ruchnoy mock UI bilan bir xil
    _strip_listening_part_like_manual(fields_list)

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
