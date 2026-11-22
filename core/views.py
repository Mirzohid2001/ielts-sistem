from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.models import User
from django.contrib import messages
from django.http import JsonResponse, HttpResponse, FileResponse
from django.db.models import Count, Avg, Q, Sum, Max, Min, Case, When, IntegerField, F
from django.db.models.functions import Coalesce
from django.db.models import Value
from django.core.paginator import Paginator
from django.utils import timezone
from django.utils.translation import gettext
from django.urls import reverse
from django.db import transaction, connection
from django.views.decorators.http import require_POST
from datetime import timedelta, datetime
from calendar import monthrange
import json
import re
import threading
import time
from .models import (
    Category, VideoLesson, Test, Question,
    UserTestResult, UserTestAnswer, UserVideoProgress, UserActivity,
    Bookmark, StudyStreak, VideoNote, VideoRating,
    VideoComment, VideoPlaylist, PlaylistVideo, FlashcardSet, Flashcard,
    SATResource, SATResourceProgress, SATResourceBookmark, SATResourceNote,
    AIWritingFeedback, AIAnswerExplanation, AITestInsight,
    PracticeLabRecord,
)
from .access import get_user_module_access
from .media_streaming import get_direct_media_url, serve_protected_media
from .services.ai_writing_feedback import (
    ensure_writing_feedback_for_result,
    prepare_writing_feedback_placeholders,
    schedule_writing_feedback_generation,
    load_writing_feedback_for_result,
    writing_feedback_is_stale_pending,
)
from .services.ai_rl_explanation import (
    collect_wrong_review_items,
    ensure_answer_explanations_for_result,
    ensure_insight_placeholder,
    explanation_slot_key,
    explanations_by_slot_key,
    explanations_is_stale_pending,
    explanations_pending,
    generate_test_insight,
    load_answer_explanations,
    load_test_insight,
    prepare_answer_explanation_placeholders,
    render_explanation_fragments,
    render_insight_html,
    schedule_answer_explanations,
    schedule_single_explanation,
    supports_answer_explanations,
)
from .services.ai_language import (
    attach_ai_lang_cookie,
    get_ai_language,
    language_for_result,
    persist_ai_language,
)
from .services.writing_progress import build_writing_progress_summary
from .services.writing_chat_coach import coach_chat_remaining
from .writing_result_context import (
    build_writing_comparison_maps,
    render_writing_feedback_fragments,
    sync_essay_answers_from_json,
    feedback_regenerate_remaining,
    record_feedback_regenerate,
)
from .context_processors import build_notification_items
from .test_session_helpers import (
    build_type_stats,
    collect_answers_from_post,
    compute_session_scores,
    merge_answers_json,
    filter_questions_by_exam_variant,
    get_exam_variant,
    set_exam_variant,
    clear_exam_variant,
    needs_scoring_refresh,
    total_gradable_slots_for_questions,
    exam_variant_from_answers,
    build_review_items,
)

FILL_TYPES = ('fill_blank', 'summary_completion', 'notes_completion', 'sentence_completion', 
              'table_completion', 'short_answer')
MATCHING_TYPES = ('matching_headings', 'matching_features', 'matching_info', 
                  'matching_sentences', 'classification')
# Matching bilan bir xil JSON (slot → harf), lekin UI matn ichida inline select
SUMMARY_BOX_TYPE = 'summary_box'
MATCHING_SCORE_TYPES = MATCHING_TYPES + (SUMMARY_BOX_TYPE,)
QUESTION_TYPE_LABELS = dict(Question.QUESTION_TYPES)


def question_type_display_label(question_type_code):
    """Admin/DB dagi «Notes Completion (Listening)» → foydalanuvchida «Notes Completion»."""
    raw = QUESTION_TYPE_LABELS.get(
        question_type_code,
        str(question_type_code).replace('_', ' ').title(),
    )
    return re.sub(r'\s*\([^)]*\)', '', raw).strip()


@login_required
def sat_home(request):
    """SAT yo'nalishi bosh sahifasi (Math / English)."""
    resources = SATResource.objects.filter(is_active=True)
    progress_qs = SATResourceProgress.objects.filter(user=request.user)
    recent_notes = SATResourceNote.objects.filter(user=request.user).select_related('resource').order_by('-created_at')[:5]
    bookmarks_qs = SATResourceBookmark.objects.filter(user=request.user)
    last_progress = progress_qs.select_related('resource').order_by('-last_accessed_at').first()
    recent_progress_items = progress_qs.filter(watch_percentage__gt=0).select_related('resource').order_by('-last_accessed_at')[:5]
    started_resource_ids = set(progress_qs.filter(watch_percentage__gt=0).values_list('resource_id', flat=True))

    recommendation_qs = resources
    if last_progress and last_progress.resource_id:
        recommendation_qs = recommendation_qs.filter(subject=last_progress.resource.subject)
    recommendations = list(
        recommendation_qs.exclude(pk__in=started_resource_ids).order_by('order', '-created_at')[:3]
    )
    if not recommendations:
        recommendations = list(resources.exclude(pk__in=started_resource_ids).order_by('order', '-created_at')[:3])
    if not recommendations:
        recommendations = list(resources.order_by('order', '-created_at')[:3])
    sat_summary = progress_qs.aggregate(
        avg_progress=Avg('watch_percentage'),
        completed=Count('id', filter=Q(watched=True)),
    )
    progress_by_subject = {
        row['resource__subject']: row
        for row in progress_qs.values('resource__subject').annotate(avg=Avg('watch_percentage'))
    }
    context = {
        'math_count': resources.filter(subject=SATResource.SUBJECT_MATH).count(),
        'english_count': resources.filter(subject=SATResource.SUBJECT_ENGLISH).count(),
        'total_resources': resources.count(),
        'bookmarks_count': bookmarks_qs.count(),
        'video_bookmarks_count': bookmarks_qs.filter(bookmark_type=SATResourceBookmark.TYPE_VIDEO).count(),
        'pdf_bookmarks_count': bookmarks_qs.filter(bookmark_type=SATResourceBookmark.TYPE_PDF).count(),
        'notes_count': SATResourceNote.objects.filter(user=request.user).count(),
        'avg_progress': round(sat_summary['avg_progress'] or 0, 1),
        'completed_count': sat_summary['completed'] or 0,
        'math_avg_progress': round((progress_by_subject.get(SATResource.SUBJECT_MATH) or {}).get('avg') or 0, 1),
        'english_avg_progress': round((progress_by_subject.get(SATResource.SUBJECT_ENGLISH) or {}).get('avg') or 0, 1),
        'recent_notes': recent_notes,
        'last_progress': last_progress,
        'recent_progress_items': recent_progress_items,
        'recommended_resources': recommendations,
    }
    return render(request, 'core/sat/home.html', context)


@login_required
def sat_subject(request, subject):
    """SAT bo'limi: matematika yoki ingliz tili."""
    valid_subjects = {SATResource.SUBJECT_MATH, SATResource.SUBJECT_ENGLISH}
    if subject not in valid_subjects:
        return redirect('sat:sat_home')
    search_query = (request.GET.get('q') or '').strip()
    bookmarked_only = request.GET.get('bookmarked') == '1'
    content_type = (request.GET.get('content_type') or 'all').strip().lower()
    progress_status = (request.GET.get('progress_status') or 'all').strip().lower()

    base_qs = SATResource.objects.filter(is_active=True, subject=subject)
    if search_query:
        base_qs = base_qs.filter(Q(title__icontains=search_query) | Q(description__icontains=search_query))
    if bookmarked_only:
        base_qs = base_qs.filter(bookmarks__user=request.user).distinct()
    if content_type == 'video':
        base_qs = base_qs.filter(
            (Q(video_file__isnull=False) & ~Q(video_file=''))
            | Q(youtube_id__gt='')
            | Q(youtube_url__gt='')
        ).distinct()
    elif content_type == 'pdf':
        base_qs = base_qs.filter(Q(pdf_file__isnull=False) & ~Q(pdf_file='')).distinct()

    if progress_status == 'completed':
        base_qs = base_qs.filter(progress__user=request.user, progress__watched=True).distinct()
    elif progress_status == 'in_progress':
        base_qs = base_qs.filter(
            progress__user=request.user,
            progress__watch_percentage__gt=0,
            progress__watch_percentage__lt=90,
        ).distinct()
    elif progress_status == 'not_started':
        started_ids = SATResourceProgress.objects.filter(
            user=request.user,
            watch_percentage__gt=0,
        ).values_list('resource_id', flat=True)
        base_qs = base_qs.exclude(pk__in=started_ids)

    items = list(base_qs.order_by('order', '-created_at'))
    resource_ids = [x.pk for x in items]
    progress_map = {
        x.resource_id: x
        for x in SATResourceProgress.objects.filter(user=request.user, resource_id__in=resource_ids)
    }
    bookmark_map = {
        (x.resource_id, x.bookmark_type): x
        for x in SATResourceBookmark.objects.filter(user=request.user, resource_id__in=resource_ids)
    }
    notes_map = {}
    for n in SATResourceNote.objects.filter(user=request.user, resource_id__in=resource_ids).order_by('-created_at'):
        notes_map.setdefault(n.resource_id, []).append(n)

    enriched_items = []
    for x in items:
        playback_url = ''
        if x.video_file:
            try:
                playback_url = get_direct_media_url(x.video_file)
            except Exception:
                playback_url = ''
        enriched_items.append({
            'obj': x,
            'playback_url': playback_url,
            'progress': progress_map.get(x.pk),
            'bookmark_video': bookmark_map.get((x.pk, SATResourceBookmark.TYPE_VIDEO)),
            'bookmark_pdf': bookmark_map.get((x.pk, SATResourceBookmark.TYPE_PDF)),
            'bookmark_general': bookmark_map.get((x.pk, SATResourceBookmark.TYPE_GENERAL)),
            'notes': notes_map.get(x.pk, []),
        })

    paginator = Paginator(enriched_items, 6)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    subject_label = dict(SATResource.SUBJECT_CHOICES).get(subject, subject)
    return render(
        request,
        'core/sat/subject.html',
        {
            'subject': subject,
            'subject_label': subject_label,
            'items': page_obj.object_list,
            'page_obj': page_obj,
            'search_query': search_query,
            'bookmarked_only': bookmarked_only,
            'content_type': content_type,
            'progress_status': progress_status,
            'results_count': paginator.count,
        },
    )


@login_required
def sat_pdf_viewer(request, pk):
    """SAT PDF ni inline viewer sahifasida ko'rsatish."""
    resource = get_object_or_404(SATResource, pk=pk, is_active=True)
    if not resource.pdf_file:
        return redirect('sat:sat_subject', subject=resource.subject)
    return render(request, 'core/sat/pdf_viewer.html', {'resource': resource})


@login_required
def sat_pdf_stream(request, pk):
    """SAT PDF oqimi (inline). Download tugmasini standart browser toolbar orqali cheklash uchun inline beriladi."""
    resource = get_object_or_404(SATResource, pk=pk, is_active=True)
    if not resource.pdf_file:
        return HttpResponse("PDF topilmadi.", status=404)
    resource.pdf_file.open('rb')
    filename = f"{resource.title}.pdf".replace('"', '')
    response = FileResponse(resource.pdf_file, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required
def video_stream(request, pk):
    """Video dars oqimi — faqat login qilgan foydalanuvchi, yuklab olishsiz."""
    video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
    if not video.video_file:
        return HttpResponse("Video topilmadi.", status=404)
    return serve_protected_media(request, video.video_file)


@login_required
def sat_video_stream(request, pk):
    """SAT video oqimi — faqat login qilgan foydalanuvchi, yuklab olishsiz."""
    resource = get_object_or_404(SATResource, pk=pk, is_active=True)
    if not resource.video_file:
        return HttpResponse("Video topilmadi.", status=404)
    return serve_protected_media(request, resource.video_file)


@login_required
def sat_dashboard(request):
    resources = SATResource.objects.filter(is_active=True)
    progress_qs = SATResourceProgress.objects.filter(user=request.user)
    by_subject = resources.values('subject').annotate(total=Count('id'))
    prog_subject = progress_qs.values('resource__subject').annotate(
        avg=Avg('watch_percentage'),
        completed=Count('id', filter=Q(watched=True)),
    )
    prog_map = {x['resource__subject']: x for x in prog_subject}
    cards = []
    for row in by_subject:
        s = row['subject']
        cards.append({
            'subject': s,
            'label': dict(SATResource.SUBJECT_CHOICES).get(s, s),
            'total': row['total'],
            'avg_progress': round((prog_map.get(s) or {}).get('avg') or 0, 1),
            'completed': (prog_map.get(s) or {}).get('completed') or 0,
        })
    context = {
        'subject_cards': cards,
        'bookmarks_count': SATResourceBookmark.objects.filter(user=request.user).count(),
        'notes_count': SATResourceNote.objects.filter(user=request.user).count(),
    }
    return render(request, 'core/sat/dashboard.html', context)


@login_required
def sat_statistics(request):
    progress_qs = SATResourceProgress.objects.filter(user=request.user)
    context = {
        'total_resources': SATResource.objects.filter(is_active=True).count(),
        'tracked_resources': progress_qs.count(),
        'completed_resources': progress_qs.filter(watched=True).count(),
        'avg_progress': round(progress_qs.aggregate(v=Avg('watch_percentage'))['v'] or 0, 1),
        'bookmarks_count': SATResourceBookmark.objects.filter(user=request.user).count(),
        'notes_count': SATResourceNote.objects.filter(user=request.user).count(),
    }
    return render(request, 'core/sat/statistics.html', context)


@login_required
@require_POST
def sat_update_progress(request, pk):
    resource = get_object_or_404(SATResource, pk=pk, is_active=True)
    try:
        progress = int(request.POST.get('progress', 0))
    except (TypeError, ValueError):
        progress = 0
    try:
        position_seconds = int(float(request.POST.get('position_seconds', 0)))
    except (TypeError, ValueError):
        position_seconds = 0
    obj, _ = SATResourceProgress.objects.get_or_create(user=request.user, resource=resource)
    obj.update_progress(progress, position_seconds=position_seconds)
    return JsonResponse({
        'success': True,
        'progress': obj.watch_percentage,
        'watched': obj.watched,
        'position_seconds': obj.last_position_seconds,
    })


@login_required
@require_POST
def sat_toggle_bookmark(request, pk):
    resource = get_object_or_404(SATResource, pk=pk, is_active=True)
    bookmark_type = (request.POST.get('bookmark_type') or SATResourceBookmark.TYPE_GENERAL).strip().lower()
    valid_types = {
        SATResourceBookmark.TYPE_GENERAL,
        SATResourceBookmark.TYPE_VIDEO,
        SATResourceBookmark.TYPE_PDF,
    }
    if bookmark_type not in valid_types:
        bookmark_type = SATResourceBookmark.TYPE_GENERAL

    try:
        ts = int(request.POST.get('timestamp', 0))
    except (TypeError, ValueError):
        ts = 0
    obj, created = SATResourceBookmark.objects.get_or_create(
        user=request.user,
        resource=resource,
        bookmark_type=bookmark_type,
        defaults={'timestamp': max(0, ts)},
    )
    if not created:
        obj.delete()
        return JsonResponse({'success': True, 'bookmarked': False, 'bookmark_type': bookmark_type})
    return JsonResponse({'success': True, 'bookmarked': True, 'bookmark_type': bookmark_type})


@login_required
def sat_bookmarks(request):
    """SAT bo'limi uchun barcha saqlangan bookmarklar."""
    bookmark_type = (request.GET.get('type') or 'all').strip().lower()
    qs = SATResourceBookmark.objects.filter(user=request.user).select_related('resource').order_by('-created_at')
    if bookmark_type in {SATResourceBookmark.TYPE_VIDEO, SATResourceBookmark.TYPE_PDF, SATResourceBookmark.TYPE_GENERAL}:
        qs = qs.filter(bookmark_type=bookmark_type)
    return render(
        request,
        'core/sat/bookmarks.html',
        {
            'bookmarks': qs,
            'active_type': bookmark_type,
            'counts': {
                'all': SATResourceBookmark.objects.filter(user=request.user).count(),
                'video': SATResourceBookmark.objects.filter(user=request.user, bookmark_type=SATResourceBookmark.TYPE_VIDEO).count(),
                'pdf': SATResourceBookmark.objects.filter(user=request.user, bookmark_type=SATResourceBookmark.TYPE_PDF).count(),
                'general': SATResourceBookmark.objects.filter(user=request.user, bookmark_type=SATResourceBookmark.TYPE_GENERAL).count(),
            },
        },
    )


@login_required
@require_POST
def sat_clear_bookmarks(request):
    """SAT bookmarklarni type bo'yicha bulk tozalash."""
    clear_type = (request.POST.get('type') or 'all').strip().lower()
    qs = SATResourceBookmark.objects.filter(user=request.user)

    if clear_type in {
        SATResourceBookmark.TYPE_VIDEO,
        SATResourceBookmark.TYPE_PDF,
        SATResourceBookmark.TYPE_GENERAL,
    }:
        deleted_count, _ = qs.filter(bookmark_type=clear_type).delete()
    else:
        deleted_count, _ = qs.delete()

    messages.success(request, gettext("%(n)d ta izbranniy o'chirildi.") % {'n': deleted_count})
    return redirect('sat:sat_bookmarks')


@login_required
@require_POST
def sat_add_note(request, pk):
    resource = get_object_or_404(SATResource, pk=pk, is_active=True)
    note_text = (request.POST.get('note_text') or '').strip()
    try:
        ts = int(request.POST.get('timestamp', 0))
    except (TypeError, ValueError):
        ts = 0
    if not note_text:
        return JsonResponse({'success': False, 'error': gettext("Eslatma matni bo'sh.")}, status=400)
    note = SATResourceNote.objects.create(
        user=request.user, resource=resource, note_text=note_text, timestamp=max(0, ts)
    )
    return JsonResponse({
        'success': True,
        'note': {
            'id': note.pk,
            'text': note.note_text,
            'timestamp': note.timestamp,
            'created_at': note.created_at.strftime('%d.%m.%Y %H:%M'),
        },
    })


@login_required
@require_POST
def sat_delete_note(request, note_id):
    note = get_object_or_404(SATResourceNote, pk=note_id, user=request.user)
    note.delete()
    return JsonResponse({'success': True})


def _reading_passage_count(test):
    """Reading: DB dagi passage soni (2 variantli testda birinchi variantdagi passage lar)."""
    if not hasattr(test, 'get_reading_passages'):
        return 0
    pl = test.get_reading_passages() or []
    if not pl:
        return 0
    # 2 variant: [[{passage},...], [{passage},...]]
    if isinstance(pl[0], list):
        return len(pl[0])
    return len(pl)


def _reading_uniform_variant(test, questions):
    """
    «2+ variant» reading testda barcha savollar bir xil exam variantida bo'lsa (masalan hammasi 1).
    Bu holda part_indexes faqat q.variant dan olinmasin — aks holda 14-savol ham «Variant 1»da qoladi,
    IELTS passage bo'linishi (1–13 | 14–26) ishlamaydi.
    """
    if getattr(test, 'variants_to_select', 1) < 2 or getattr(test, 'test_type', None) != 'reading':
        return False
    if not questions:
        return False
    vl = [getattr(q, 'variant', None) or 1 for q in questions]
    return len(set(vl)) == 1


def _reading_part_ranges(total_questions):
    """
    Reading: har partda ko'pi bilan 13 ta savol (IELTS uslubi).
    40 savol → 13 + 13 + 14; qolganlari → ketma-ket 13 lik qatorlar, oxirgi partda qolganlar (1–13).
    """
    n = total_questions or 0
    if n <= 0:
        return []
    if n <= 13:
        return [(0, n)]
    if n == 40:
        return [(0, 13), (13, 26), (26, 40)]
    ranges = []
    i = 0
    while i < n:
        left = n - i
        if left <= 13:
            ranges.append((i, n))
            break
        ranges.append((i, i + 13))
        i += 13
    return ranges


def _listening_ielts_part_from_global_num(num):
    """Listening: Part 1 = 1–10, Part 2 = 11–20, Part 3 = 21–30, Part 4 = 31–40 (global savol raqami)."""
    try:
        n = int(num)
    except (TypeError, ValueError):
        return 1
    if n < 1:
        return 1
    return min(4, (n - 1) // 10 + 1)


def _listening_flat_dock_buttons(question_cards):
    """
    Barcha kartalar uchun bitta ro'yxat — har bir ko'rsatiladigan raqam alohida.
    MCQ juft (20+21) ikkita tugma: ularni keyin har partga global raqam bo'yicha ajratish mumkin.
    """
    out = []
    for card in question_cards:
        q = card['question']
        do = card.get('display_order', q.order)
        if card.get('fill_multi_slots') and card.get('fill_global_nums'):
            first = card['fill_global_nums'][0]
            for gn in card['fill_global_nums']:
                out.append({
                    'num': gn,
                    'question_id': f'question-{first}',
                    # Har bir global raqam alohida — dockda faqat joriy slot active bo'lishi uchun
                    'card_anchor': str(gn),
                    'is_blank': False,
                })
        elif card.get('matching_multi_slots') and card.get('matching_global_nums'):
            first = card['matching_global_nums'][0]
            for gn in card['matching_global_nums']:
                out.append({
                    'num': gn,
                    'question_id': f'question-{first}',
                    'card_anchor': str(gn),
                    'is_blank': False,
                })
        elif card.get('mcq_dual_slots'):
            end = card.get('mcq_slot_end') or card.get('display_order_2') or (do + 1)
            for num in range(do, int(end) + 1):
                out.append({
                    'num': num,
                    'question_id': f'question-{do}',
                    'card_anchor': str(num),
                    'is_blank': False,
                })
        else:
            out.append({
                'num': do,
                'question_id': f'question-{do}',
                'card_anchor': str(do),
                'is_blank': False,
            })
    return out


def _passage_dict_for_reading_part(passage_items, part_number):
    """
    Part N → ReadingPassage tartibi (order) bilan mos: order==N bo'lgan matn.
    Bunday yozuv bo'lmasa, 'order' bo'yicha saralangan ro'yxatdan N-o'rindagi (1-based).
    """
    if not passage_items:
        return None
    items = [d for d in passage_items if isinstance(d, dict)]
    if not items:
        return None
    try:
        pn = int(part_number)
    except (TypeError, ValueError):
        pn = 1

    def _same_part(d, n):
        try:
            return int(d.get('order')) == int(n)
        except (TypeError, ValueError):
            return False

    exact = next((d for d in items if _same_part(d, pn)), None)
    if exact is not None:
        return _enrich_reading_passage_dict(exact)
    # order==N yo'q (masalan hammasi 1): get_reading_passages tartibi = DB (order, pk) — N-chi yozuv
    idx = pn - 1
    if 0 <= idx < len(items):
        return _enrich_reading_passage_dict(items[idx])
    return None


_PASSAGE_SUBTITLE_RE = re.compile(
    r'^<<<SUBTITLE>>>(.*?)<<<ENDSUB>>>\s*',
    re.DOTALL,
)


def _enrich_reading_passage_dict(d):
    """Split PDF-import subtitle marker for Tonacademy-style passage header."""
    out = dict(d)
    text = str(out.get('text') or '')
    m = _PASSAGE_SUBTITLE_RE.match(text)
    if m:
        out['subtitle'] = m.group(1).strip()
        out['text'] = text[m.end():].lstrip()
    else:
        out.setdefault('subtitle', '')
    return out


def _all_reading_passage_dicts_ordered(test):
    """
    DB dagi barcha passage lar order bo'yicha.
    «2 variant» testda ham savollar hammasi bir xil exam variantida bo'lsa, admin bitta passage ni
    noto'g'ri «Variant 2» qo'ygan bo'lsa, get_reading_passages() dagi faqat v1 ro'yxatida order=2 yo'qolib,
    Part 2 ga Passage 3 tushib qolardi — shuning uchun uniform holda shu ro'yxat ishlatiladi.
    """
    if not hasattr(test, 'reading_passages'):
        return []
    objs = list(test.reading_passages.all().order_by('order', 'pk'))
    out = []
    for i, p in enumerate(objs):
        o = p.order
        if o is None:
            o = i + 1
        try:
            o = int(o)
        except (TypeError, ValueError):
            o = i + 1
        title = (p.title or '').strip() or f'Passage {o}'
        out.append({'title': title, 'text': p.text or '', 'order': o})
    return out


def _get_fill_blank_count(question):
    """Bo'sh joylar soni — model bilan bir xil (qisqa javob jadvalsiz qatorlar ham)."""
    return question.fill_blanks_count()


def _build_inline_fill_parts(question, ans_fields):
    """question_text ichidagi [1], [2], [3 4]... ni inline input. [3 4] — bitta yacheyka, label [3 4] ko'rsatiladi."""
    if not ans_fields:
        return None
    text = question.question_text or ''
    parts = []
    last = 0
    placed_nums = set()
    # Qavs ichidagi ixtiyoriy matn: [1], [2], [3 4] (2 ta so'z uchun bitta yacheyka)
    for idx, m in enumerate(re.finditer(r'\[([^\]]+)\]', text)):
        num = idx + 1
        if num > len(ans_fields):
            break
        label_raw = m.group(1).strip()
        if m.start() > last:
            parts.append({'type': 'text', 'content': text[last:m.start()]})
        field = next((f for f in ans_fields if f['num'] == num), None)
        if field:
            parts.append({'type': 'input', 'num': num, 'value': field.get('value', ''), 'label': label_raw})
            placed_nums.add(num)
        last = m.end()
    if last < len(text):
        parts.append({'type': 'text', 'content': text[last:]})
    for f in ans_fields:
        num = f.get('num')
        if num and num not in placed_nums:
            parts.append({'type': 'input', 'num': num, 'value': f.get('value', ''), 'label': str(num)})
    return parts if parts else None


def _build_summary_box_inline_parts(question, cur_dict):
    """summary_box: matn ichidagi [36], [1] qavslar uchun inline <select> (A–H ro'yxati)."""
    text = question.question_text or ''
    opts = question.options_json or {}
    raw_options = opts.get('options') or opts.get('headings') or []
    opts_list = []
    for o in raw_options:
        if isinstance(o, dict):
            lt = str(o.get('letter', '')).strip().lower()
            opts_list.append({'letter': lt, 'text': (o.get('text') or '').strip()})
        elif o:
            s = str(o).strip()
            opts_list.append({'letter': s[:1].lower() if s else '', 'text': s})
    opts_list = [x for x in opts_list if x.get('letter')]
    if not opts_list:
        return None
    cur_dict = cur_dict if isinstance(cur_dict, dict) else {}
    parts = []
    last = 0
    slot = 0
    for m in re.finditer(r'\[([^\]]+)\]', text):
        slot += 1
        if m.start() > last:
            parts.append({'type': 'text', 'content': text[last:m.start()]})
        raw_val = cur_dict.get(str(slot), '')
        parts.append({
            'type': 'select',
            'num': slot,
            'label': m.group(1).strip(),
            'value': str(raw_val).strip().lower() if raw_val is not None else '',
            'options': opts_list,
        })
        last = m.end()
    if last < len(text):
        parts.append({'type': 'text', 'content': text[last:]})
    if not parts or not any(p.get('type') == 'select' for p in parts):
        return None
    return parts


def _summary_box_slot_count(question):
    n = len(re.findall(r'\[[^\]]+\]', question.question_text or ''))
    if n:
        return n
    c = question.correct_answer_json if isinstance(question.correct_answer_json, dict) else {}
    return len(c) if c else 0


FILL_MULTI_DISPLAY_TYPES = (
    'sentence_completion', 'table_completion', 'summary_completion',
    'notes_completion', 'fill_blank', 'short_answer',
)


def _card_fill_input_count(card):
    """Bitta savol kartochkasida nechta matn bo'sh joyi."""
    if card.get('inline_fill_parts'):
        return sum(1 for p in card['inline_fill_parts'] if p.get('type') == 'input')
    af = card.get('answer_fields') or []
    return len(af) if af else 1


def _get_question_context_extra(question, current_answer):
    """Savol turiga qarab answer_fields, matching_fields, list_options, box_inline_parts qaytarish"""
    ans_fields, matching_fields, list_options = [], [], []
    box_inline_parts = None
    opts = question.options_json or {}
    correct = question.correct_answer_json or {}
    
    if question.question_type in FILL_TYPES:
        opts_fill = question.options_json or {}
        sa_rows = (
            opts_fill.get('short_answer_items') or []
            if question.question_type == 'short_answer'
            else []
        )
        if question.question_type == 'short_answer' and isinstance(sa_rows, list) and sa_rows:
            n_blanks = len(sa_rows)
            cl = question.get_correct_answers_list()
            if len(cl) < n_blanks:
                cl = list(cl) + [''] * (n_blanks - len(cl))
            ca_blanks = []
            if current_answer:
                try:
                    d = json.loads(current_answer)
                    ca_blanks = d if isinstance(d, list) else [str(d.get(str(i + 1), '')) for i in range(len(cl))]
                except (json.JSONDecodeError, TypeError):
                    ca_blanks = [x.strip() for x in str(current_answer).split(',')]
            while len(ca_blanks) < n_blanks:
                ca_blanks.append('')
            ans_fields = []
            for i, row in enumerate(sa_rows):
                if not isinstance(row, dict):
                    row = {}
                pr = (row.get('prompt') or row.get('text') or '').strip()
                try:
                    smw = int(row['max_words']) if row.get('max_words') not in (None, '') else None
                except (TypeError, ValueError):
                    smw = None
                if smw not in (1, 2, 3):
                    smw = question.get_max_words_per_blank()
                ans_fields.append({
                    'num': i + 1,
                    'value': ca_blanks[i] if i < len(ca_blanks) else '',
                    'prompt': pr,
                    'slot_max_words': smw,
                })
        else:
            n_blanks = _get_fill_blank_count(question)
            cl = question.get_correct_answers_list()
            if len(cl) < n_blanks:
                cl = list(cl) + [''] * (n_blanks - len(cl))
            ca_blanks = []
            if current_answer:
                if len(cl) > 1:
                    try:
                        d = json.loads(current_answer)
                        ca_blanks = d if isinstance(d, list) else [str(d.get(str(i+1), '')) for i in range(len(cl))]
                    except (json.JSONDecodeError, TypeError):
                        ca_blanks = [x.strip() for x in str(current_answer).split(',')]
                else:
                    ca_blanks = [current_answer]
            while len(ca_blanks) < len(cl):
                ca_blanks.append('')
            ans_fields = [{'num': i + 1, 'value': ca_blanks[i] if i < len(ca_blanks) else ''} for i in range(len(cl))]
    
    elif question.question_type in MATCHING_TYPES:
        items = opts.get('items', opts.get('paragraphs', []))
        if not items and isinstance(correct, dict):
            items = [{'num': k, 'label': f'Element {k}'} for k in sorted(correct.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)]
        if question.question_type == 'matching_headings':
            options = opts.get('headings', []) or opts.get('options', [])
        else:
            options = opts.get('options', []) or opts.get('headings', [])
        if not options and isinstance(correct, dict):
            all_letters = sorted(set(str(v) for v in correct.values()))
            options = [{'letter': l, 'text': l} for l in all_letters]
        if isinstance(items, list) and (items or correct):
            cur_dict = {}
            if current_answer:
                try:
                    cur_dict = json.loads(current_answer) if isinstance(current_answer, str) and current_answer.startswith('{') else {}
                except json.JSONDecodeError:
                    pass
            opts_list = options if isinstance(options, list) else []
            for i, it in enumerate(items):
                if isinstance(it, dict):
                    raw_num = it.get('num', it.get('id', i + 1))
                    try:
                        num = int(raw_num) if str(raw_num).isdigit() else raw_num
                    except (TypeError, ValueError):
                        num = i + 1
                    label = str(it.get('label') or it.get('text') or '').strip() or f'Item {num}'
                else:
                    num = i + 1
                    label = str(it)
                val = cur_dict.get(str(num), '') if isinstance(cur_dict, dict) else ''
                mf_opts = []
                for o in opts_list:
                    if isinstance(o, dict):
                        letter = str(o.get('letter') or o.get('id') or '').strip().lower()
                        text = str(o.get('text') or '').strip()
                    else:
                        letter = str(o).strip().lower()
                        text = str(o)
                    if letter:
                        mf_opts.append({'letter': letter, 'text': text})
                matching_fields.append({
                    'num': num, 'label': label, 'value': val,
                    'options': mf_opts,
                })
    
    elif question.question_type == SUMMARY_BOX_TYPE:
        cur_dict = {}
        if current_answer:
            try:
                if isinstance(current_answer, str) and current_answer.strip().startswith('{'):
                    cur_dict = json.loads(current_answer)
            except json.JSONDecodeError:
                cur_dict = {}
        box_inline_parts = _build_summary_box_inline_parts(question, cur_dict)
    
    elif question.question_type == 'list_selection':
        options = opts.get('options', [])
        if not options:
            options = [{'letter': c, 'text': c} for c in (correct if isinstance(correct, list) else [])]
        cur_list = []
        if current_answer:
            try:
                cur_list = json.loads(current_answer) if isinstance(current_answer, str) and current_answer.startswith('[') else []
            except json.JSONDecodeError:
                cur_list = [current_answer]
        cur_set = set(str(x).lower() for x in cur_list)
        for o in options:
            letter = o.get('letter', o) if isinstance(o, dict) else o
            text = o.get('text', o) if isinstance(o, dict) else str(o)
            list_options.append({'letter': letter, 'text': text, 'checked': str(letter).lower() in cur_set})
    
    return ans_fields, matching_fields, list_options, box_inline_parts


@login_required
def module_selector(request):
    """Foydalanuvchi uchun bo'lim tanlash sahifasi."""
    access = get_user_module_access(request.user)
    module_flags = {
        'ielts': access.can_access_ielts,
        'sat': access.can_access_sat,
        'jobs': access.can_access_jobs,
    }
    available_count = sum(1 for v in module_flags.values() if v)
    locked_count = len(module_flags) - available_count
    return render(
        request,
        'core/module_selector.html',
        {
            'can_access_ielts': module_flags['ielts'],
            'can_access_sat': module_flags['sat'],
            'can_access_jobs': module_flags['jobs'],
            'has_any_access': access.has_any_access(),
            'available_count': available_count,
            'locked_count': locked_count,
        },
    )


@login_required
def dashboard(request):
    """Asosiy sahifa"""
    # Testlar uchun faqat yuqori darajadagi kategoriyalar (videodagi subkategoriyalar aralashmasin)
    categories = Category.objects.filter(is_active=True, show_on_site=True, parent__isnull=True).order_by('order', 'name')
    
    # Statistika (faqat interfeysda ko'rinadigan kategoriyalardagi testlar)
    total_videos = VideoLesson.objects.filter(is_active=True, category__show_on_site=True).count()
    total_tests = Test.objects.filter(is_active=True, category__show_on_site=True).count()
    
    # Foydalanuvchi statistikasi
    user_test_results = UserTestResult.objects.filter(user=request.user)
    user_video_progress = UserVideoProgress.objects.filter(user=request.user, watched=True)
    current_streak = StudyStreak.get_current_streak(request.user)
    
    user_stats = {
        'tests_completed': user_test_results.count(),
        'videos_watched': user_video_progress.count(),
        'average_score': user_test_results.aggregate(Avg('percentage'))['percentage__avg'] or 0,
        'current_streak': current_streak,
        'total_bookmarks': Bookmark.objects.filter(user=request.user).count(),
    }

    avg_score = user_stats['average_score'] or 0
    tests_progress_pct = min(100, int(user_stats['tests_completed'] / total_tests * 100)) if total_tests else 0
    videos_progress_pct = min(100, int(user_stats['videos_watched'] / total_videos * 100)) if total_videos else 0

    context = {
        'categories': categories,
        'total_videos': total_videos,
        'total_tests': total_tests,
        'user_stats': user_stats,
        'score_deg': round(avg_score * 3.6, 1),
        'tests_progress_pct': tests_progress_pct,
        'videos_progress_pct': videos_progress_pct,
    }
    return render(request, 'core/dashboard.html', context)


@login_required
def video_list(request):
    """Video darslar ro'yxati"""
    category_slug = request.GET.get('category')
    subcategory_slug = request.GET.get('sub')
    search_query = request.GET.get('search', '')
    sort_by = request.GET.get('sort', 'order')
    
    videos = VideoLesson.objects.filter(is_active=True, category__show_on_site=True)
    
    selected_category = None
    selected_subcategory = None
    if category_slug:
        selected_category = Category.objects.filter(slug=category_slug, is_active=True).first()
        if subcategory_slug and selected_category:
            # Faqat shu otaning bolalaridan birini tanlash
            selected_subcategory = Category.objects.filter(
                slug=subcategory_slug, is_active=True, parent=selected_category
            ).first()
            if selected_subcategory:
                videos = videos.filter(category=selected_subcategory)
        elif selected_category:
            # Ota kategoriyadagi videolar ham, bolalar (subkategoriya) dagi videolar ham
            child_ids = list(
                Category.objects.filter(parent=selected_category, is_active=True).values_list('id', flat=True)
            )
            category_ids = [selected_category.id] + child_ids
            videos = videos.filter(category_id__in=category_ids)
    
    if search_query:
        videos = videos.filter(
            Q(title__icontains=search_query) | 
            Q(description__icontains=search_query) |
            Q(category__name__icontains=search_query)
        )
    
    # Sort
    if sort_by == 'newest':
        videos = videos.order_by('-created_at')
    elif sort_by == 'oldest':
        videos = videos.order_by('created_at')
    elif sort_by == 'title_asc':
        videos = videos.order_by('title')
    elif sort_by == 'title_desc':
        videos = videos.order_by('-title')
    elif sort_by == 'views':
        videos = videos.order_by('-views_count')
    else:  # order (default)
        videos = videos.order_by('order', 'created_at')
    
    videos = videos.select_related('category')
    
    # Foydalanuvchi progress va bookmarks
    user_progress = {}
    bookmarked_videos = set()
    if request.user.is_authenticated:
        progress_qs = UserVideoProgress.objects.filter(
            user=request.user,
            video__in=videos
        )
        for progress in progress_qs:
            user_progress[progress.video_id] = progress
        
        # Bookmarked videos
        bookmarks = Bookmark.objects.filter(user=request.user, video__in=videos)
        bookmarked_videos = {b.video_id for b in bookmarks}
    
    # Kategoriyalarga bo'lib ko'rsatish
    videos_by_category = {}
    page_obj = None
    # Yuqori darajadagi kategoriyalar (masalan: Grammar, Reading, Listening, Writing)
    top_categories = Category.objects.filter(
        is_active=True,
        show_on_site=True,
        parent__isnull=True,
    ).order_by('order', 'name')

    if not category_slug and not search_query:
        # Agar ota kategoriya tanlanmagan va qidiruv bo'lmasa, har bir top-level kategoriya uchun blok (ota + bolalar)
        for category in top_categories:
            child_ids = list(
                Category.objects.filter(parent=category, is_active=True).values_list('id', flat=True)
            )
            category_ids = [category.id] + child_ids
            qs = videos.filter(category_id__in=category_ids)
            if qs.exists():
                videos_by_category[category] = qs
    else:
        # Agar kategoriya tanlangan yoki qidiruv bo'lsa, oddiy ro'yxat
        paginator = Paginator(videos, 12)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)
        videos_by_category = None
    
    context = {
        'videos': page_obj if (category_slug or search_query) else None,
        'videos_by_category': videos_by_category,
        'categories': top_categories,
        'selected_category': category_slug,
        'selected_subcategory': subcategory_slug,
        'search_query': search_query,
        'sort_by': sort_by,
        'user_progress': user_progress,
        'bookmarked_videos': bookmarked_videos,
        'total_videos_count': VideoLesson.objects.filter(
            is_active=True, category__show_on_site=True
        ).count(),
        'user_watched_count': (
            UserVideoProgress.objects.filter(user=request.user, watched=True).count()
            if request.user.is_authenticated else 0
        ),
    }
    
    # HTMX request bo'lsa faqat video list qaytarish
    if request.headers.get('HX-Request'):
        return render(request, 'core/videos/partial_list.html', context)
    
    return render(request, 'core/videos/list.html', context)


@login_required
def video_detail(request, pk):
    """Video dars detallari"""
    video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
    
    # YouTube ID ni ta'minlash - agar bo'lmasa, URL dan extract qilish
    if not video.youtube_id or len(video.youtube_id) != 11:
        if video.youtube_url:
            extracted_id = video.extract_youtube_id(video.youtube_url)
            if extracted_id and len(extracted_id) == 11:
                video.youtube_id = extracted_id
                video.save(update_fields=['youtube_id'])
    
    # Progress yaratish yoki olish
    progress, created = UserVideoProgress.objects.get_or_create(
        user=request.user,
        video=video
    )
    
    # Video boshlanganda watched=True
    if not progress.watched:
        progress.mark_as_watched()
        # Faollik yozish
        UserActivity.objects.create(
            user=request.user,
            activity_type='video_watch',
            related_object_id=video.pk,
            related_object_type='VideoLesson',
            metadata={'video_title': video.title}
        )
        # Study streak yangilash
        StudyStreak.update_streak(request.user)
    
    # Related videos
    related_videos = VideoLesson.objects.filter(
        category=video.category,
        is_active=True
    ).exclude(pk=video.pk)[:6]
    
    # Video notes
    video_notes = VideoNote.objects.filter(
        user=request.user,
        video=video
    ).order_by('timestamp')
    
    # User rating
    user_rating = VideoRating.objects.filter(
        user=request.user,
        video=video
    ).first()
    
    # Bookmark holati
    is_bookmarked = Bookmark.objects.filter(
        user=request.user,
        video=video
    ).exists()
    
    # Video comments (parent comments - javobsiz izohlar)
    video_comments = VideoComment.objects.filter(
        video=video,
        parent__isnull=True
    ).select_related('user').prefetch_related('replies__user').order_by('-created_at')[:20]
    
    # User playlists
    user_playlists = VideoPlaylist.objects.filter(user=request.user).order_by('-created_at')
    
    # Video qaysi playlistlarda bor?
    video_in_playlists = VideoPlaylist.objects.filter(
        user=request.user,
        videos=video
    ).values_list('id', flat=True)
    
    video_playback_url = ''
    if video.video_file:
        try:
            video_playback_url = get_direct_media_url(video.video_file)
        except Exception:
            video_playback_url = ''

    context = {
        'video': video,
        'video_playback_url': video_playback_url,
        'progress': progress,
        'related_videos': related_videos,
        'video_notes': video_notes,
        'user_rating': user_rating,
        'is_bookmarked': is_bookmarked,
        'video_comments': video_comments,
        'user_playlists': user_playlists,
        'video_in_playlists': list(video_in_playlists),
    }
    return render(request, 'core/videos/detail.html', context)


@login_required
def test_list(request):
    """Testlar ro'yxati"""
    category_slug = request.GET.get('category')
    test_type = request.GET.get('type')
    difficulty = request.GET.get('difficulty')
    search_query = request.GET.get('search', '')
    sort_by = request.GET.get('sort', 'newest')
    
    tests = Test.objects.filter(is_active=True, category__show_on_site=True)
    
    if category_slug:
        tests = tests.filter(category__slug=category_slug)
    
    if test_type:
        tests = tests.filter(test_type=test_type)
    
    if difficulty:
        tests = tests.filter(difficulty=difficulty)
    
    if search_query:
        tests = tests.filter(
            Q(title__icontains=search_query) | 
            Q(description__icontains=search_query) |
            Q(category__name__icontains=search_query)
        )
    
    # Sort
    if sort_by == 'oldest':
        tests = tests.order_by('created_at')
    elif sort_by == 'title_asc':
        tests = tests.order_by('title')
    elif sort_by == 'title_desc':
        tests = tests.order_by('-title')
    elif sort_by == 'questions_asc':
        tests = tests.annotate(questions_count=Count('questions')).order_by('questions_count')
    elif sort_by == 'questions_desc':
        tests = tests.annotate(questions_count=Count('questions')).order_by('-questions_count')
    else:  # newest (default)
        tests = tests.order_by('-created_at')
    
    tests = tests.select_related('category').prefetch_related('questions')
    
    # Foydalanuvchi natijalari va bookmarks
    user_results = {}
    bookmarked_tests = set()
    completed_test_ids = set()
    if request.user.is_authenticated:
        results_qs = UserTestResult.objects.filter(
            user=request.user,
            test__in=tests
        ).select_related('test')
        for result in results_qs:
            user_results[result.test_id] = result

        completed_test_ids = set(
            UserTestResult.objects.filter(
                user=request.user,
                completed_at__isnull=False,
            ).values_list('test_id', flat=True)
        )

        # Bookmarked tests
        bookmarks = Bookmark.objects.filter(user=request.user, test__in=tests)
        bookmarked_tests = {b.test_id for b in bookmarks}
    
    # Testlar uchun faqat top-level kategoriyalar (videodagi subkategoriyalar aralashmasin)
    categories = Category.objects.filter(is_active=True, show_on_site=True, parent__isnull=True).order_by('order', 'name')
    test_types = Test.TEST_TYPES
    difficulty_levels = Test.DIFFICULTY_LEVELS
    
    # Adaptive Testing - yaxshilangan tavsiyalar
    recommended_tests = []
    weak_areas = []
    if request.user.is_authenticated:
        # Foydalanuvchining o'rtacha natijasini hisoblash
        user_avg_score = UserTestResult.objects.filter(
            user=request.user,
            completed_at__isnull=False
        ).aggregate(Avg('percentage'))['percentage__avg'] or 0
        
        # Kategoriya bo'yicha natijalar
        category_scores = UserTestResult.objects.filter(
            user=request.user,
            completed_at__isnull=False
        ).values('test__category__name', 'test__category__id').annotate(
            avg_score=Avg('percentage'),
            count=Count('id')
        ).order_by('avg_score')
        
        # Zaif tomonlarni aniqlash (50% dan past kategoriyalar)
        weak_category_ids = [item['test__category__id'] for item in category_scores if item['avg_score'] < 50 and item['count'] >= 2]
        weak_categories = Category.objects.filter(id__in=weak_category_ids).values('id', 'name', 'slug')
        weak_categories_dict = {cat['id']: cat for cat in weak_categories}
        
        weak_areas = [
            {
                'category_id': item['test__category__id'],
                'category_slug': weak_categories_dict.get(item['test__category__id'], {}).get('slug', ''),
                'category_name': item['test__category__name'],
                'avg_score': round(item['avg_score'], 1),
                'count': item['count']
            }
            for item in category_scores if item['avg_score'] < 50 and item['count'] >= 2
        ]
        
        # Foydalanuvchi darajasiga mos testlar
        if user_avg_score < 50:
            recommended_difficulty = 'easy'
        elif user_avg_score < 70:
            recommended_difficulty = 'medium'
        else:
            recommended_difficulty = 'hard'
        
        # Tavsiya qilingan testlar - zaif tomonlar bo'yicha
        recommended_query = Test.objects.filter(is_active=True, category__show_on_site=True)
        
        # Agar zaif tomonlar bo'lsa, ularni ustuvor qilish
        if weak_areas:
            weak_category_ids = [area['category_id'] for area in weak_areas]
            recommended_query = recommended_query.filter(
                Q(category_id__in=weak_category_ids, difficulty=recommended_difficulty) |
                Q(difficulty=recommended_difficulty)
            ).annotate(
                priority=Case(
                    When(category_id__in=weak_category_ids, then=1),
                    default=2,
                    output_field=IntegerField()
                )
            ).order_by('priority', 'created_at')
        else:
            recommended_query = recommended_query.filter(difficulty=recommended_difficulty).order_by('-created_at')
        
        # Foydalanuvchi ishlagan testlarni olib tashlash
        completed_for_recommended = UserTestResult.objects.filter(
            user=request.user,
            completed_at__isnull=False
        ).values_list('test_id', flat=True).distinct()
        
        recommended_tests = recommended_query.exclude(
            id__in=completed_for_recommended
        ).exclude(
            id__in=tests.values_list('id', flat=True)
        ).select_related('category')[:6]
    
    context = {
        'tests': tests,
        'categories': categories,
        'test_types': test_types,
        'difficulty_levels': difficulty_levels,
        'selected_category': category_slug,
        'selected_type': test_type,
        'selected_difficulty': difficulty,
        'search_query': search_query,
        'sort_by': sort_by,
        'user_results': user_results,
        'completed_test_ids': completed_test_ids,
        'bookmarked_tests': bookmarked_tests,
        'recommended_tests': recommended_tests,
        'weak_areas': weak_areas,
        'user_avg_score': round(user_avg_score, 1) if request.user.is_authenticated else 0,
    }
    
    # HTMX request bo'lsa faqat test list qaytarish
    if request.headers.get('HX-Request'):
        return render(request, 'core/tests/partial_list.html', context)
    
    return render(request, 'core/tests/list.html', context)


@login_required
def test_collection_by_type(request, test_type):
    """Engnovate uslubida test collection sahifasi (reading/listening/writing)."""
    valid_types = {code for code, _ in Test.TEST_TYPES}
    if test_type not in valid_types:
        return redirect('core:test_list')

    search_query = request.GET.get('search', '').strip()
    question_type = request.GET.get('qtype', '').strip()
    length_filter = request.GET.get('length', '').strip()  # full | parts
    module_filter = request.GET.get('module', '').strip()  # academic | general
    difficulty_filter = request.GET.get('difficulty', '').strip()  # easy | medium | hard

    tests = (
        Test.objects.filter(is_active=True, test_type=test_type, category__show_on_site=True)
        .select_related('category')
        .prefetch_related('questions')
        .annotate(questions_count=Count('questions', distinct=True))
    )

    if search_query:
        tests = tests.filter(
            Q(title__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(category__name__icontains=search_query)
        )

    if question_type:
        tests = tests.filter(questions__question_type=question_type).distinct()

    if difficulty_filter in {code for code, _ in Test.DIFFICULTY_LEVELS}:
        tests = tests.filter(difficulty=difficulty_filter)

    if length_filter == 'full':
        tests = tests.filter(questions_count__gte=30)
    elif length_filter == 'parts':
        tests = tests.filter(questions_count__lt=30)

    if module_filter == 'academic':
        tests = tests.filter(
            Q(title__icontains='academic') | Q(category__name__icontains='academic')
        )
    elif module_filter == 'general':
        tests = tests.filter(
            Q(title__icontains='general') | Q(category__name__icontains='general')
        )

    tests = tests.order_by('-created_at')

    available_types_qs = (
        Question.objects.filter(test__is_active=True, test__test_type=test_type)
        .values_list('question_type', flat=True)
        .distinct()
    )
    available_question_types = [
        (q_code, QUESTION_TYPE_LABELS.get(q_code, q_code.replace('_', ' ').title()))
        for q_code in available_types_qs
    ]
    available_question_types.sort(key=lambda item: item[1])

    paginator = Paginator(tests, 12)
    page_obj = paginator.get_page(request.GET.get('page'))

    for test in page_obj:
        title_lower = (test.title or '').lower()
        test.is_part_test = ('questions' in title_lower) or (getattr(test, 'questions_count', 0) < 30)
        first_question = test.questions.all().order_by('order').first()
        if first_question:
            test.primary_question_type = first_question.question_type
            test.primary_question_type_label = QUESTION_TYPE_LABELS.get(
                first_question.question_type,
                first_question.question_type.replace('_', ' ').title()
            )
        else:
            test.primary_question_type = ''
            test.primary_question_type_label = 'General'

    query_params = request.GET.copy()
    query_params.pop('page', None)

    context = {
        'collection_test_type': test_type,
        'collection_test_type_display': dict(Test.TEST_TYPES).get(test_type, test_type.title()),
        'tests': page_obj,
        'available_question_types': available_question_types,
        'difficulty_levels': Test.DIFFICULTY_LEVELS,
        'selected_question_type': question_type,
        'selected_difficulty': difficulty_filter,
        'selected_length': length_filter,
        'selected_module': module_filter,
        'search_query': search_query,
        'query_string': query_params.urlencode(),
    }
    return render(request, 'core/tests/type_collection.html', context)


@login_required
def test_detail(request, pk):
    """Test detallari va boshlash"""
    test = get_object_or_404(Test.objects.select_related('category'), pk=pk, is_active=True)
    if not getattr(test.category, 'show_on_site', True):
        return redirect('core:test_list')
    
    # Savollar ro'yxati (ko'rsatish uchun)
    questions = test.questions.all().order_by('order')
    exam_variant = get_exam_variant(request, test)
    session_questions = filter_questions_by_exam_variant(test, exam_variant)
    variants_count = int(getattr(test, 'variants_to_select', 1) or 1)
    
    # Foydalanuvchi oldingi natijalari
    previous_results = UserTestResult.objects.filter(
        user=request.user,
        test=test,
        completed_at__isnull=False
    ).order_by('-completed_at')
    
    previous_result = previous_results.first() if previous_results.exists() else None
    
    # Urinishlar soni
    attempts_count = previous_results.count()
    
    # Qayta ishlash mumkinmi?
    can_retake = test.allow_retake
    if test.max_attempts and attempts_count >= test.max_attempts:
        can_retake = False
    
    # Joriy test ishlanmoqdami?
    active_test = UserTestResult.objects.filter(
        user=request.user,
        test=test,
        completed_at__isnull=True
    ).order_by('-started_at').first()
    
    context = {
        'test': test,
        'questions': questions,
        'session_question_count': len(session_questions),
        'exam_variant': exam_variant,
        'variants_count': variants_count,
        'previous_result': previous_result,
        'previous_results': previous_results[:5],  # Oxirgi 5 ta natija
        'attempts_count': attempts_count,
        'can_retake': can_retake,
        'active_test': active_test,
    }
    return render(request, 'core/tests/detail.html', context)


@login_required
def test_take(request, pk):
    """Test ishlash"""
    test = get_object_or_404(Test.objects.select_related('category'), pk=pk, is_active=True)
    if not getattr(test.category, 'show_on_site', True):
        return redirect('core:test_list')
    
    # Test natijasi yaratish
    test_result, created = UserTestResult.objects.get_or_create(
        user=request.user,
        test=test,
        completed_at__isnull=True
    )
    
    if request.GET.get('exam_variant') is not None:
        set_exam_variant(request, test, request.GET.get('exam_variant'))

    exam_variant = get_exam_variant(request, test)
    questions = filter_questions_by_exam_variant(test, exam_variant)

    if created:
        test_result.total_questions = total_gradable_slots_for_questions(questions) or len(questions)
        # Urinish raqamini aniqlash
        previous_attempts = UserTestResult.objects.filter(
            user=request.user,
            test=test,
            completed_at__isnull=False
        ).count()
        test_result.attempt_number = previous_attempts + 1
        # Timer boshlash
        if test.duration_minutes:
            test_result.timer_started_at = timezone.now()
            test_result.timer_seconds_left = test.duration_minutes * 60
        test_result.save()
        
        # Faollik yozish
        UserActivity.objects.create(
            user=request.user,
            activity_type='test_start',
            related_object_id=test.pk,
            related_object_type='Test',
            metadata={'test_title': test.title}
        )
        # Study streak yangilash
        StudyStreak.update_streak(request.user)
    else:
        # Agar test to'xtatilgan bo'lsa, davom ettirish
        if test_result.is_paused:
            test_result.resume_test()

    persist_ai_language(request, test_result)
    
    # Javoblar
    answers = {}
    if test_result.answers_json:
        answers = test_result.answers_json
    
    total_questions = len(questions)
    total_answer_slots = total_gradable_slots_for_questions(questions)

    if total_questions == 0:
        messages.warning(request, gettext("Bu testda hali savollar qo'shilmagan. Admin orqali savollar qo'shing."))
        return redirect('core:test_detail', pk=test.pk)

    # Barcha javoblarni bir POST bilan saqlash (merge — avvalgi javoblar saqlanadi)
    if request.method == 'POST':
        posted = collect_answers_from_post(request, questions)
        active_pks = [q.pk for q in questions]
        answers = merge_answers_json(
            test_result.answers_json, posted, active_pks, exam_variant=exam_variant
        )
        test_result.answers_json = answers
        test_result.save(update_fields=['answers_json'])
        persist_ai_language(request, test_result)

        is_autosave = request.POST.get('autosave') == '1'
        if is_autosave:
            return JsonResponse({
                'ok': True,
                'saved_keys': len([k for k, v in posted.items() if v]),
            })

        if request.POST.get('finish_test') == '1':
            with transaction.atomic():
                total_slots_target = total_gradable_slots_for_questions(questions)
                correct_count = 0
                for q in questions:
                    user_answer = (answers.get(str(q.pk), '') or '').strip()
                    if q.question_type == 'essay':
                        if user_answer:
                            UserTestAnswer.objects.update_or_create(
                                test_result=test_result,
                                question=q,
                                defaults={'user_answer': user_answer, 'is_correct': False},
                            )
                        continue
                    if q.uses_choose_two_letter_scoring():
                        pts, tot = q.score_mcq_choose_two_dual(user_answer)
                        correct_count += pts
                        UserTestAnswer.objects.update_or_create(
                            test_result=test_result,
                            question=q,
                            defaults={
                                'user_answer': user_answer,
                                'is_correct': bool(tot) and pts >= tot,
                            },
                        )
                        continue
                    if user_answer:
                        if q.question_type in MATCHING_SCORE_TYPES:
                            slots_ok, slots_tot = q.score_matching_answer(user_answer)
                            correct_count += slots_ok
                            is_correct = bool(slots_tot and slots_ok >= slots_tot)
                        elif q.question_type in FILL_TYPES:
                            slots_ok, slots_tot = q.score_fill_answer(user_answer)
                            correct_count += slots_ok
                            is_correct = bool(slots_tot and slots_ok >= slots_tot)
                        elif q.question_type == 'list_selection':
                            slots_ok, slots_tot = q.score_list_selection(user_answer)
                            correct_count += slots_ok
                            is_correct = bool(slots_tot and slots_ok >= slots_tot)
                        else:
                            is_correct = q.check_user_answer(user_answer)
                            if is_correct:
                                correct_count += 1
                        UserTestAnswer.objects.update_or_create(
                            test_result=test_result,
                            question=q,
                            defaults={'user_answer': user_answer, 'is_correct': is_correct},
                        )

                session_scores = compute_session_scores(questions, answers)
                if session_scores['writing_only']:
                    test_result.total_questions = session_scores['essay_total'] or 1
                    test_result.correct_answers = session_scores['essays_submitted']
                    test_result.completed_at = timezone.now()
                    test_result.attempt_number = test_result.attempt_number or 1
                    test_result.time_taken = test_result.get_elapsed_time()
                    test_result.calculate_score(writing_manual=True)
                else:
                    test_result.total_questions = total_slots_target or total_questions
                    test_result.correct_answers = correct_count
                    test_result.wrong_answers = max(0, test_result.total_questions - correct_count)
                    test_result.completed_at = timezone.now()
                    test_result.attempt_number = test_result.attempt_number or 1
                    test_result.time_taken = test_result.get_elapsed_time()
                    test_result.calculate_score(writing_manual=False)
                test_result.refresh_from_db()

                UserActivity.objects.create(
                    user=request.user,
                    activity_type='test_complete',
                    related_object_id=test.pk,
                    related_object_type='Test',
                    metadata={'test_title': test.title, 'score': correct_count, 'total': total_questions}
                )
                StudyStreak.update_streak(request.user)

            if session_scores.get('essay_total', 0) > 0:
                prepare_writing_feedback_placeholders(test_result)
                schedule_writing_feedback_generation(test_result.pk)
            if supports_answer_explanations(test):
                prepare_answer_explanation_placeholders(test_result)
                schedule_answer_explanations(test_result.pk)

            if request.POST.get('time_expired') == '1':
                messages.warning(request, gettext('Vaqt tugadi. Test avtomatik yakunlandi.'))

            return redirect('core:test_result', pk=test_result.pk)
        else:
            messages.success(request, gettext("Javoblar saqlandi."))
            return redirect(request.path)

    answered_questions = [int(q_id) for q_id in answers.keys() if str(q_id).isdigit()]

    total_answer_slots = total_gradable_slots_for_questions(questions)
    answered_answer_slots = 0
    for q in questions:
        if q.question_type == 'essay':
            continue
        raw = answers.get(str(q.pk), '')
        if not raw or not str(raw).strip():
            continue
        if q.uses_choose_two_letter_scoring():
            try:
                arr = json.loads(raw) if str(raw).strip().startswith('[') else []
                arr = arr if isinstance(arr, list) else []
                mc = int(getattr(q, 'max_choices', 2) or 2)
                answered_answer_slots += min(len([x for x in arr if str(x).strip()]), mc)
            except (json.JSONDecodeError, TypeError):
                pass
        elif q.question_type in FILL_TYPES:
            try:
                vals = json.loads(raw) if str(raw).strip().startswith('[') else [raw]
                if isinstance(vals, list):
                    slots = q.gradable_answer_slots()
                    filled = sum(1 for v in vals if str(v).strip())
                    if slots > 1:
                        answered_answer_slots += min(filled, slots)
                    else:
                        answered_answer_slots += 1 if filled else 0
                elif str(raw).strip():
                    answered_answer_slots += 1
            except (json.JSONDecodeError, TypeError):
                answered_answer_slots += 1
        elif q.question_type in MATCHING_TYPES or q.question_type == SUMMARY_BOX_TYPE:
            try:
                d = json.loads(raw) if str(raw).strip().startswith('{') else {}
                if isinstance(d, dict):
                    slots = q.gradable_answer_slots()
                    filled = sum(1 for v in d.values() if str(v).strip())
                    if slots > 1:
                        answered_answer_slots += min(filled, slots)
                    else:
                        answered_answer_slots += 1 if filled else 0
                elif str(raw).strip():
                    answered_answer_slots += 1
            except (json.JSONDecodeError, TypeError):
                answered_answer_slots += 1 if str(raw).strip() else 0
        elif q.question_type == 'list_selection':
            try:
                arr = json.loads(raw) if str(raw).strip().startswith('[') else []
                if isinstance(arr, list) and len(arr) > 0:
                    slots = q.gradable_answer_slots()
                    answered_answer_slots += min(len([x for x in arr if str(x).strip()]), slots if slots else 1)
            except (json.JSONDecodeError, TypeError):
                pass
        else:
            answered_answer_slots += 1

    mcq_dual_question_pks = [q.pk for q in questions if q.mcq_dual_question_slots_enabled()]

    # Timer va vaqt ma'lumotlari
    timer_seconds_left = None
    timer_minutes = None
    timer_seconds = None
    if test.duration_minutes:
        timer_seconds_left = test_result.get_timer_seconds_left()
        # Timer ma'lumotlarini yangilash
        if timer_seconds_left is not None:
            test_result.timer_seconds_left = timer_seconds_left
            test_result.save(update_fields=['timer_seconds_left'])
            # Minutes va seconds ga ajratish
            timer_minutes = int(timer_seconds_left // 60)
            timer_seconds = int(timer_seconds_left % 60)
    
    elapsed_time = test_result.get_elapsed_time()
    answered_count = len(answered_questions)
    progress_percentage = (
        int((answered_answer_slots / max(total_answer_slots, 1)) * 100)
        if total_answer_slots > 0
        else 0
    )

    question_cards = []
    single_choice = ('mcq', 'true_false', 'true_false_not_given', 'yes_no_not_given')
    for q in questions:
        current_answer_val = answers.get(str(q.pk), '')
        ans_fields, match_flds, list_opts, box_inline_parts = _get_question_context_extra(q, current_answer_val)
        mcq_opts = []
        mcq_single_banner = ''
        mcq_choose_two_banner = ''
        fill_banner_text = ''
        if q.question_type in single_choice:
            # True/False va Yes/No/Not Given da har doim standart variantlar (admin qanday yozganidan qat'iy nazar)
            if q.question_type == 'true_false':
                mcq_opts = [{'letter': 'a', 'text': 'TRUE'}, {'letter': 'b', 'text': 'FALSE'}]
            elif q.question_type == 'true_false_not_given':
                mcq_opts = [{'letter': 'a', 'text': 'TRUE'}, {'letter': 'b', 'text': 'FALSE'}, {'letter': 'c', 'text': 'NOT GIVEN'}]
            elif q.question_type == 'yes_no_not_given':
                mcq_opts = [{'letter': 'a', 'text': 'YES'}, {'letter': 'b', 'text': 'NO'}, {'letter': 'c', 'text': 'NOT GIVEN'}]
            else:
                opts_json = q.options_json or {}
                mcq_opts = opts_json.get('options') or []
                if not mcq_opts and any([q.option_a, q.option_b, q.option_c, q.option_d]):
                    mcq_opts = []
                    for letter, txt in [('a', q.option_a), ('b', q.option_b), ('c', q.option_c), ('d', q.option_d)]:
                        if txt:
                            mcq_opts.append({'letter': letter, 'text': txt})
        inline_parts = None
        if q.question_type in FILL_TYPES and ans_fields and re.search(r'\[\d+\]', q.question_text or ''):
            inline_parts = _build_inline_fill_parts(q, ans_fields)
        task_images = []
        if test.test_type == 'writing' and hasattr(q, 'get_task_images'):
            task_images = q.get_task_images(request)
        mcq_choose_two = (
            q.question_type in single_choice and int(getattr(q, 'max_choices', 1) or 1) >= 2
        )
        if mcq_choose_two and q.question_type == 'mcq':
            # max_choices 2 yoki 3 (Choose TWO / THREE...) banner
            letters = [
                str(o.get('letter', '')).strip().upper()
                for o in (mcq_opts or [])
                if isinstance(o, dict) and o.get('letter')
            ]
            # fallback: option_a/b/c/d bor bo'lsa
            if not letters and any([q.option_a, q.option_b, q.option_c, q.option_d]):
                letters = [x for x in ['A', 'B', 'C', 'D'] if (x == 'A' and q.option_a) or (x == 'B' and q.option_b) or (x == 'C' and q.option_c) or (x == 'D' and q.option_d)]

            letters = [x for x in letters if x]
            uniq = []
            for l in letters:
                if l not in uniq:
                    uniq.append(l)
            letters = uniq
            # A-E kabi ketma-ket bo'lsa diapazon, aks holda ro'yxat.
            if len(letters) >= 2:
                # sort by alphabet order
                letters_sorted = sorted(letters, key=lambda x: ord(x[0]) if x else 0)
                first = letters_sorted[0][0]
                last = letters_sorted[-1][0]
                is_consecutive = all(
                    (ord(letters_sorted[i][0]) - ord(first)) == i + (ord(letters_sorted[i][0]) - ord(first) - i)
                    for i in range(len(letters_sorted))
                )
                if first.isalpha() and last.isalpha():
                    # oddiy consecutive check: A..E
                    ords = [ord(x[0]) for x in letters_sorted if x and x[0].isalpha()]
                    is_consecutive = bool(ords) and ords == list(range(min(ords), max(ords) + 1))
                    if is_consecutive:
                        letters_label = f"{first}–{last}"
                    else:
                        letters_label = ', '.join(letters_sorted)
                else:
                    letters_label = ', '.join(letters_sorted)

                nch = int(getattr(q, 'max_choices', 2) or 2)
                if nch >= 3:
                    mcq_choose_two_banner = (
                        f"Choose THREE letters, {letters_label}. Write the correct letters in boxes on your answer sheet."
                    )
                else:
                    mcq_choose_two_banner = (
                        f"Choose TWO letters, {letters_label}. Write the correct letters in boxes on your answer sheet."
                    )
        if q.question_type == 'mcq' and not mcq_choose_two and mcq_opts:
            lets = [
                str(o.get('letter', '')).strip().upper()
                for o in mcq_opts
                if isinstance(o, dict) and o.get('letter')
            ]
            lets = [x for x in lets if x]
            if len(lets) >= 2:
                mcq_single_banner = (
                    'Choose the correct letter, '
                    + ', '.join(lets[:-1])
                    + ' or '
                    + lets[-1]
                    + '. Write the correct letter in boxes on your answer sheet.'
                )
            elif len(lets) == 1:
                mcq_single_banner = (
                    f'Choose the correct letter, {lets[0]}. Write the answer in the box on your answer sheet.'
                )
        current_answer_list = []
        if mcq_choose_two and current_answer_val:
            try:
                raw = current_answer_val.strip()
                if raw.startswith('['):
                    current_answer_list = [str(x).strip().lower() for x in json.loads(raw) if x]
                else:
                    current_answer_list = [raw.lower()] if raw else []
            except (TypeError, json.JSONDecodeError):
                current_answer_list = [current_answer_val.lower()] if current_answer_val else []
        max_w = q.get_max_words_per_blank()
        # IELTS uslubidagi banner matni (Engnovate’ga yaqin)
        if q.question_type in FILL_TYPES:
            inst = ''
            try:
                inst = (q.options_json or {}).get('instruction') or ''
            except Exception:
                inst = ''
            qt = q.question_text or ''
            u = (inst + "\n" + qt).upper()
            if 'ONE WORD AND/OR A NUMBER' in u or 'ONE WORD AND/OR A NUMBER' in inst.upper():
                fill_banner_text = 'Write ONE WORD AND/OR A NUMBER for each answer.'
            elif 'ONE WORD ONLY' in u or 'ONE WORD ONLY' in inst.upper():
                fill_banner_text = 'Write ONE WORD ONLY for each answer.'
            elif 'NO MORE THAN TWO WORDS' in u or 'TWO WORDS' in u:
                fill_banner_text = 'Choose NO MORE THAN TWO WORDS from the passage for each answer.'
            elif 'NO MORE THAN THREE WORDS' in u or 'THREE WORDS' in u:
                fill_banner_text = 'Choose NO MORE THAN THREE WORDS from the passage for each answer.'
            else:
                # fallback (max_w bo‘yicha)
                if max_w == 1:
                    fill_banner_text = 'Choose ONE WORD from the passage for each answer.'
                elif max_w == 2:
                    fill_banner_text = 'Choose NO MORE THAN TWO WORDS from the passage for each answer.'
                elif max_w == 3:
                    fill_banner_text = 'Choose NO MORE THAN THREE WORDS from the passage for each answer.'
        matching_ref_opts = []
        if match_flds and match_flds[0].get('options'):
            matching_ref_opts = list(match_flds[0]['options'])
        sa_list = (q.options_json or {}).get('short_answer_items') or []
        sa_standalone = (
            q.question_type == 'short_answer'
            and isinstance(sa_list, list)
            and len(sa_list) > 0
        )
        slot_mws = [f.get('slot_max_words') for f in ans_fields if isinstance(f, dict) and f.get('slot_max_words')]
        fill_slots_same = sa_standalone and slot_mws and len(set(slot_mws)) == 1
        question_cards.append({
            'question': q,
            'current_answer': current_answer_val,
            'current_answer_list': current_answer_list,
            'mcq_choose_two': mcq_choose_two,
            'answer_fields': ans_fields,
            'matching_fields': match_flds,
            'matching_ref_options': matching_ref_opts,
            'list_options': list_opts,
            'mcq_options': mcq_opts,
            'inline_fill_parts': inline_parts,
            'question_images': task_images,
            'fill_max_words': max_w if not fill_slots_same else slot_mws[0],
            'sa_standalone_rows': sa_standalone,
            'fill_mixed_word_limits': sa_standalone and slot_mws and len(set(slot_mws)) > 1,
            'mcq_single_banner': mcq_single_banner,
            'fill_banner_text': fill_banner_text,
            'short_answer_banner_text': fill_banner_text,
            'mcq_choose_two_banner': mcq_choose_two_banner,
            'box_inline_parts': box_inline_parts,
            'box_ref_options': next(
                (p.get('options') for p in (box_inline_parts or []) if p.get('type') == 'select' and p.get('options')),
                None,
            ),
        })

    # Savol raqamlari: MCQ 2 tanlov → 21,22; bir nechta bo'sh joy → 23–26; boshqa → bittadan
    running_display = 1
    for card in question_cards:
        q = card['question']
        card['fill_multi_slots'] = False
        card['matching_multi_slots'] = False
        if q.mcq_dual_question_slots_enabled():
            n_mc = int(getattr(q, 'max_choices', 2) or 2)
            nums = list(range(running_display, running_display + n_mc))
            card['display_order'] = nums[0]
            card['display_order_2'] = nums[1] if n_mc >= 2 else None
            card['display_order_3'] = nums[2] if n_mc >= 3 else None
            card['mcq_slot_end'] = nums[-1]
            card['display_order_end'] = nums[-1]
            card['mcq_dual_slots'] = True
            running_display += n_mc
        elif q.question_type in FILL_MULTI_DISPLAY_TYPES and _card_fill_input_count(card) > 1:
            k = _card_fill_input_count(card)
            nums = list(range(running_display, running_display + k))
            running_display += k
            card['display_order'] = nums[0]
            card['display_order_2'] = None
            card['display_order_end'] = nums[-1]
            card['mcq_dual_slots'] = False
            card['fill_multi_slots'] = True
            card['fill_global_nums'] = nums
            gi = 0
            if card.get('inline_fill_parts'):
                for p in card['inline_fill_parts']:
                    if p.get('type') == 'input':
                        p['global_num'] = nums[gi] if gi < len(nums) else nums[-1]
                        gi += 1
            for i, f in enumerate(card.get('answer_fields') or []):
                f['global_num'] = nums[i] if i < len(nums) else nums[-1]
        elif q.question_type == SUMMARY_BOX_TYPE and card.get('box_inline_parts'):
            selects = [p for p in card['box_inline_parts'] if p.get('type') == 'select']
            k = len(selects)
            if k > 1:
                nums = list(range(running_display, running_display + k))
                running_display += k
                card['display_order'] = nums[0]
                card['display_order_2'] = None
                card['display_order_end'] = nums[-1]
                card['mcq_dual_slots'] = False
                card['summary_box_multi_slots'] = True
                card['summary_box_global_nums'] = nums
                si = 0
                for p in card['box_inline_parts']:
                    if p.get('type') == 'select':
                        p['global_num'] = nums[si] if si < len(nums) else nums[-1]
                        si += 1
            elif k == 1:
                d = running_display
                running_display += 1
                card['display_order'] = d
                card['display_order_2'] = None
                card['mcq_dual_slots'] = False
                for p in card['box_inline_parts']:
                    if p.get('type') == 'select':
                        p['global_num'] = d
        elif q.question_type in MATCHING_TYPES and len(card.get('matching_fields') or []) > 1:
            mfs = card['matching_fields']
            k = len(mfs)
            nums = list(range(running_display, running_display + k))
            running_display += k
            card['display_order'] = nums[0]
            card['display_order_2'] = None
            card['display_order_end'] = nums[-1]
            card['mcq_dual_slots'] = False
            card['matching_multi_slots'] = True
            card['matching_global_nums'] = nums
            for i, mf in enumerate(mfs):
                mf['global_num'] = nums[i]
        elif q.question_type in MATCHING_TYPES and len(card.get('matching_fields') or []) == 1:
            d = running_display
            running_display += 1
            card['display_order'] = d
            card['display_order_2'] = None
            card['mcq_dual_slots'] = False
            card['matching_fields'][0]['global_num'] = d
        else:
            d = running_display
            running_display += 1
            card['display_order'] = d
            card['display_order_2'] = None
            card['mcq_dual_slots'] = False
            if card.get('inline_fill_parts'):
                for p in card['inline_fill_parts']:
                    if p.get('type') == 'input':
                        p['global_num'] = d
            for f in card.get('answer_fields') or []:
                f['global_num'] = d

    # Ko'rsatiladigan savol raqamlari soni (DB yozuvlari emas — bitta TFNG 9 ta raqam berishi mumkin)
    total_display_slots = max(0, running_display - 1)

    # Reading + PDF/admin part belgilangan: IELTS order (1–40) saqlansin — ketma-ket 1,2,3… emas
    if test.test_type == 'reading' and question_cards:
        all_have_part = True
        for card in question_cards:
            opts = (card['question'].options_json or {})
            if opts.get('part') is None and opts.get('section') is None:
                all_have_part = False
                break
        if all_have_part:
            for card in question_cards:
                q = card['question']
                try:
                    base = max(1, int(q.order or 1))
                except (TypeError, ValueError):
                    base = 1
                if card.get('matching_multi_slots') and card.get('matching_global_nums'):
                    k = len(card['matching_global_nums'])
                    nums = list(range(base, base + k))
                    card['display_order'] = nums[0]
                    card['display_order_end'] = nums[-1]
                    card['matching_global_nums'] = nums
                    for i, mf in enumerate(card.get('matching_fields') or []):
                        mf['global_num'] = nums[i] if i < len(nums) else nums[-1]
                elif card.get('fill_multi_slots') and card.get('fill_global_nums'):
                    k = len(card['fill_global_nums'])
                    nums = list(range(base, base + k))
                    card['display_order'] = nums[0]
                    card['display_order_end'] = nums[-1]
                    card['fill_global_nums'] = nums
                    gi = 0
                    if card.get('inline_fill_parts'):
                        for p in card['inline_fill_parts']:
                            if p.get('type') == 'input':
                                p['global_num'] = nums[gi] if gi < len(nums) else nums[-1]
                                gi += 1
                    for i, f in enumerate(card.get('answer_fields') or []):
                        f['global_num'] = nums[i] if i < len(nums) else nums[-1]
                elif card.get('summary_box_multi_slots') and card.get('summary_box_global_nums'):
                    k = len(card['summary_box_global_nums'])
                    nums = list(range(base, base + k))
                    card['display_order'] = nums[0]
                    card['display_order_end'] = nums[-1]
                    card['summary_box_global_nums'] = nums
                elif card.get('mcq_dual_slots'):
                    n_mc = int(getattr(q, 'max_choices', 2) or 2)
                    nums = list(range(base, base + n_mc))
                    card['display_order'] = nums[0]
                    card['display_order_2'] = nums[1] if n_mc >= 2 else None
                    card['display_order_3'] = nums[2] if n_mc >= 3 else None
                    card['mcq_slot_end'] = nums[-1]
                    card['display_order_end'] = nums[-1]
                else:
                    card['display_order'] = base
                    card['display_order_end'] = base
            # Slot sonini yangilash (footer progress)
            max_slot = 0
            for card in question_cards:
                for key in ('display_order_end', 'mcq_slot_end', 'display_order'):
                    v = card.get(key)
                    if v is not None:
                        try:
                            max_slot = max(max_slot, int(v))
                        except (TypeError, ValueError):
                            pass
                for nums in (
                    card.get('matching_global_nums'),
                    card.get('fill_global_nums'),
                    card.get('summary_box_global_nums'),
                ):
                    if nums:
                        max_slot = max(max_slot, max(int(x) for x in nums))
            if max_slot > 0:
                total_display_slots = max_slot

    # Part bloklari: 2+ variantli testda odatda part = exam variant (1, 2, 3…).
    # Reading + barcha savollar bir xil variant: passage bo'linishi (13/14) uchun quyidagi tarmoq ishlaydi.
    part_indexes = []
    explicit_parts = []
    # Listening: Part 1–4 alohida (10+10+10+10 yoki options_json.part). Ko'p variant faqat qaysi
    # imtihon qog‘ozini tanlash uchun; variantni «listening part» deb ishlatmaslik kerak.
    if getattr(test, 'variants_to_select', 1) >= 2 and test.test_type != 'listening':
        if _reading_uniform_variant(test, questions):
            part_indexes = []
        else:
            part_indexes = [getattr(q, 'variant', None) or 1 for q in questions]
    else:
        for idx, q in enumerate(questions):
            opts = q.options_json or {}
            raw_part = opts.get('part', opts.get('section'))
            if raw_part is None:
                explicit_parts = []
                break
            try:
                explicit_parts.append(int(raw_part))
            except (TypeError, ValueError):
                explicit_parts = []
                break

    if not part_indexes and explicit_parts and len(explicit_parts) == len(questions):
        min_part = min(explicit_parts) if explicit_parts else 1
        part_indexes = [max(1, p - min_part + 1) for p in explicit_parts]
    elif not part_indexes:
        # Part raqami belgilanmagan: Reading da passage + savollar soniga qarab (13 ta = 1 part)
        default_parts = 1
        if test.test_type == 'reading':
            passage_count = _reading_passage_count(test)
            # Savollar soni bo'yicha (passage yo'q bo'lsa): 1–13 → 1 part, 14–26 → 2, 27+ → 3
            if total_questions <= 13:
                parts_by_questions = 1
            elif total_questions <= 26:
                parts_by_questions = 2
            else:
                parts_by_questions = 3
            # 2+ ta passage — partlar soni passage ga mos. 0 yoki 1 passage bo'lsa ham 14+ savolda
            # IELTS bo'linishi (1–13 | 14–26 | 27–40) saqlanadi; aks holda 14-savol ham "Part 1"da qolib,
            # chapda faqat birinchi matn ko'rinadi (server yangilanganda ham xuddi shu muammo bo'lardi).
            if passage_count >= 2:
                default_parts = min(passage_count, 3)
            else:
                default_parts = max(1, min(3, parts_by_questions))
        elif test.test_type == 'listening':
            # IELTS: har partda 10 ta raqamli savol (1–10, 11–20, …) — DB yozuvlari emas, slotlar bo'yicha
            default_parts = min(4, max(1, ((total_display_slots or 0) + 9) // 10))
        elif test.test_type == 'writing':
            default_parts = 2
        if test.test_type != 'listening':
            default_parts = max(1, min(default_parts, total_questions or 1))
        #mmm

        if test.test_type == 'reading':
            # Bo'linish savol yozuvlari emas, ko'rsatiladigan raqamlar bo'yicha (14 ta slot → 13+1 part)
            ranges = _reading_part_ranges(total_display_slots)
        elif test.test_type == 'listening':
            # 0-based slot indeksi = ko'rsatiladigan savol raqami - 1 (har partda 10 slot)
            t = total_display_slots or 0
            ranges = []
            if t > 0:
                ranges.append((0, min(10, t)))
            if t > 10:
                ranges.append((10, min(20, t)))
            if t > 20:
                ranges.append((20, min(30, t)))
            if t > 30:
                ranges.append((30, t))
        else:
            base_size = total_questions // default_parts if default_parts else total_questions
            extra = total_questions % default_parts if default_parts else 0
            ranges = []
            start = 0
            for p in range(default_parts):
                size = base_size + (1 if p < extra else 0)
                end = start + size
                ranges.append((start, end))
                start = end

        if test.test_type == 'reading':
            # Har bir savol kartasi: birinchi ko'rsatiladigan raqam qaysi part oralig'ida (0-based slot)
            for card in question_cards:
                d0 = card.get('display_order')
                try:
                    slot_idx = max(0, int(d0) - 1) if d0 is not None else 0
                except (TypeError, ValueError):
                    slot_idx = 0
                assigned = 1
                for p_idx, (s, e) in enumerate(ranges, start=1):
                    if s <= slot_idx < e:
                        assigned = p_idx
                        break
                part_indexes.append(assigned)
        elif test.test_type == 'listening':
            # Reading bilan bir xil: kartaning birinchi savol raqami qaysi 10 lik blokka kirsa
            for card in question_cards:
                d0 = card.get('display_order')
                try:
                    slot_idx = max(0, int(d0) - 1) if d0 is not None else 0
                except (TypeError, ValueError):
                    slot_idx = 0
                assigned = 1
                for p_idx, (s, e) in enumerate(ranges, start=1):
                    if s <= slot_idx < e:
                        assigned = p_idx
                        break
                part_indexes.append(assigned)
        else:
            for idx in range(total_questions):
                assigned = 1
                for p_idx, (s, e) in enumerate(ranges, start=1):
                    if s <= idx < e:
                        assigned = p_idx
                        break
                part_indexes.append(assigned)

    part_groups = []
    for idx, card in enumerate(question_cards):
        part_no = part_indexes[idx] if idx < len(part_indexes) else 1
        if not part_groups or part_groups[-1]['part_number'] != part_no:
            part_groups.append({
                'part_number': part_no,
                'title': f'Part {part_no}',
                'cards': [],
                'start_order': card['question'].order,
                'end_order': card['question'].order,
            })
        part_groups[-1]['cards'].append(card)
        part_groups[-1]['end_order'] = card['question'].order

    # Reading: partlar doim raqam bo'yicha (passage N ↔ part N).
    if test.test_type == 'reading' and part_groups:
        part_groups.sort(key=lambda x: x['part_number'])
    # Listening: alohida — slot 10+10+10+10 bo'linishi; reading kodiga aralashmaydi.
    elif test.test_type == 'listening' and part_groups:
        part_groups.sort(key=lambda x: x['part_number'])

    # Listening: dockda har bir raqam o'z IELTS partiga (1–10, 11–20, …). Juft MCQ (masalan 20+21)
    # bitta kartada bo'lsa ham 21 → Part 3 tugmasi alohida (avvalgi xato: hammasi Part 2 qatorida).
    listening_flat_dock = _listening_flat_dock_buttons(question_cards) if test.test_type == 'listening' else None

    # QuestionTypeRule.shart_text — faqat admin (savol qo'shish) uchun; test oluvchiga ko'rsatilmaydi
    for pg in part_groups:
        # Dockda ko'rinadigan raqamlar soni != DB dagi savol yozuvlari (bir savol 2+ raqam: TFNG guruh, MCQ juft, matching)
        pg['question_count'] = len(pg['cards'])
        pg['slug'] = f"part-{pg['part_number']}"
        if getattr(test, 'variants_to_select', 1) >= 2 and test.test_type != 'listening':
            if _reading_uniform_variant(test, questions):
                vnum = getattr(questions[0], 'variant', None) or 1 if questions else 1
                pg['title'] = f"Variant {vnum} · Part {pg['part_number']}"
            else:
                pg['title'] = f"Variant {pg['part_number']}"
        elif test.test_type == 'writing':
            pg['title'] = f"Task {pg['part_number']}"
        blank_buttons = []
        if listening_flat_dock is not None:
            pnum = pg['part_number']
            blank_buttons = sorted(
                (
                    b for b in listening_flat_dock
                    if _listening_ielts_part_from_global_num(b['num']) == pnum
                ),
                key=lambda b: int(b['num']) if b.get('num') is not None else 0,
            )
        else:
            # Reading: dock kartalar bo'yicha; Listening yuqoridagi ro'yxat bilan (global raqam → part)
            use_question_buttons_only = (test.test_type in ('reading', 'listening'))
            for card in pg['cards']:
                q = card['question']
                if not use_question_buttons_only and pg['part_number'] == 1 and (card.get('inline_fill_parts') or (card.get('answer_fields') and len(card['answer_fields']) > 1)):
                    if card.get('inline_fill_parts'):
                        for p in card['inline_fill_parts']:
                            if p.get('type') == 'input':
                                blank_buttons.append({
                                    'num': p['num'],
                                    'blank_id': f"blank-{q.pk}-{p['num']}",
                                    'card_anchor': str(p['num']),
                                    'is_blank': True,
                                })
                    else:
                        for f in card['answer_fields']:
                            blank_buttons.append({
                                'num': f['num'],
                                'blank_id': f"blank-{q.pk}-{f['num']}",
                                'card_anchor': str(f['num']),
                                'is_blank': True,
                            })
                else:
                    do = card.get('display_order', q.order)
                    if card.get('fill_multi_slots') and card.get('fill_global_nums'):
                        first = card['fill_global_nums'][0]
                        for gn in card['fill_global_nums']:
                            blank_buttons.append({
                                'num': gn,
                                'question_id': f'question-{first}',
                                'card_anchor': str(gn),
                                'is_blank': False,
                            })
                    elif card.get('matching_multi_slots') and card.get('matching_global_nums'):
                        first = card['matching_global_nums'][0]
                        for gn in card['matching_global_nums']:
                            blank_buttons.append({
                                'num': gn,
                                'question_id': f'question-{first}',
                                'card_anchor': str(gn),
                                'is_blank': False,
                            })
                    elif card.get('mcq_dual_slots'):
                        end = card.get('mcq_slot_end') or card.get('display_order_2') or (do + 1)
                        for num in range(do, int(end) + 1):
                            blank_buttons.append({
                                'num': num,
                                'question_id': f'question-{do}',
                                'card_anchor': str(num),
                                'is_blank': False,
                            })
                    else:
                        blank_buttons.append({
                            'num': do,
                            'question_id': f'question-{do}',
                            'card_anchor': str(do),
                            'is_blank': False,
                        })
        # Reading: partda savollar bor lekin tugmalar bo'sh qolsa (eski ma'lumot), har savol uchun tugma yaratamiz
        if test.test_type == 'reading' and not blank_buttons and pg['cards']:
            for card in pg['cards']:
                q = card['question']
                do = card.get('display_order', q.order)
                if card.get('fill_multi_slots') and card.get('fill_global_nums'):
                    first = card['fill_global_nums'][0]
                    for gn in card['fill_global_nums']:
                        blank_buttons.append({'num': gn, 'question_id': f'question-{first}', 'card_anchor': str(gn), 'is_blank': False})
                elif card.get('matching_multi_slots') and card.get('matching_global_nums'):
                    first = card['matching_global_nums'][0]
                    for gn in card['matching_global_nums']:
                        blank_buttons.append({'num': gn, 'question_id': f'question-{first}', 'card_anchor': str(gn), 'is_blank': False})
                elif card.get('summary_box_multi_slots') and card.get('summary_box_global_nums'):
                    first = card['summary_box_global_nums'][0]
                    for gn in card['summary_box_global_nums']:
                        blank_buttons.append({'num': gn, 'question_id': f'question-{first}', 'card_anchor': str(gn), 'is_blank': False})
                elif card.get('mcq_dual_slots'):
                    end = card.get('mcq_slot_end') or card.get('display_order_2') or (do + 1)
                    for num in range(do, int(end) + 1):
                        blank_buttons.append({'num': num, 'question_id': f'question-{do}', 'card_anchor': str(num), 'is_blank': False})
                else:
                    blank_buttons.append({'num': do, 'question_id': f'question-{do}', 'card_anchor': str(do), 'is_blank': False})
        pg['blank_buttons'] = blank_buttons
        # Reading/Listening: footer va tablarda "N questions" — dock tugmalari soni bilan mos (9 ta raqam → 9, 5 ta yozuv emas)
        if test.test_type in ('reading', 'listening') and blank_buttons:
            pg['question_count'] = len(blank_buttons)
        # range_label: har bir part o'z oralig'ini ko'rsatadi (Part 1: 1-13, Part 2: 14-26, Part 3: 27-40)
        if blank_buttons and all(b.get('is_blank') for b in blank_buttons):
            nums = [b['num'] for b in blank_buttons]
            pg['range_label'] = f"{min(nums)}-{max(nums)}" if len(nums) > 1 else str(nums[0])
        else:
            dock_nums = [b['num'] for b in blank_buttons if b.get('question_id')]
            if dock_nums:
                lo, hi = min(dock_nums), max(dock_nums)
                pg['range_label'] = f'{lo}-{hi}' if lo != hi else str(lo)
            else:
                pg['range_label'] = f"{pg['start_order']}-{pg['end_order']}" if pg['start_order'] != pg['end_order'] else str(pg['start_order'])

        # Savol turi (+ group_title) bo'yicha guruhlash — PDF import / Tonacademy qblocklar
        type_blocks = []
        for card in pg['cards']:
            q = card['question']
            q_type = q.question_type
            opts = q.options_json or {}
            group_title = (opts.get('group_title') or '').strip()
            d0 = card['display_order']
            d1 = card.get('display_order_end', d0)
            same_block = (
                type_blocks
                and type_blocks[-1]['question_type'] == q_type
                and type_blocks[-1].get('group_title', '') == group_title
            )
            if same_block:
                type_blocks[-1]['cards'].append(card)
                type_blocks[-1]['end_order'] = max(type_blocks[-1]['end_order'], d1)
            else:
                default_label = (
                    f"Questions {d0}-{d1}" if d0 != d1 else f"Questions {d0}"
                )
                type_blocks.append({
                    'question_type': q_type,
                    'shart_text': (opts.get('instruction') or '').strip(),
                    'group_title': group_title,
                    'range_title': group_title or default_label,
                    'cards': [card],
                    'start_order': d0,
                    'end_order': d1,
                })
        for tb in type_blocks:
            lo, hi = tb['start_order'], tb['end_order']
            if not tb.get('group_title'):
                tb['range_title'] = f"Questions {lo}-{hi}" if lo != hi else f"Questions {lo}"
            if not tb.get('shart_text') and tb.get('cards'):
                for c in tb['cards']:
                    inst = ((c['question'].options_json or {}).get('instruction') or '').strip()
                    if inst:
                        tb['shart_text'] = inst
                        break
        if not type_blocks and pg['cards']:
            c0, c1 = pg['cards'][0], pg['cards'][-1]
            type_blocks = [{
                'question_type': '', 'shart_text': '', 'group_title': '',
                'range_title': '', 'cards': pg['cards'],
                'start_order': c0['display_order'],
                'end_order': c1.get('display_order_end', c1['display_order']),
            }]
        pg['type_blocks'] = type_blocks

    # Reading: passage tayinlash — flat ro'yxat yoki 2-variant [[v1...], [v2...]]
    if test.test_type == 'reading':
        passages_list = test.get_reading_passages() or []
        uniform_v = _reading_uniform_variant(test, questions)
        if passages_list and isinstance(passages_list[0], list):
            # [[variant1 passage'lari], [variant2 passage'lari]]
            if uniform_v:
                # Savollar hammasi bir xil variant: passage larni variant bo'yicha ajratmasdan, order bo'yicha
                sub_all = _all_reading_passage_dicts_ordered(test)
                for pg in part_groups:
                    pg['passage'] = _passage_dict_for_reading_part(sub_all, pg['part_number'])
            else:
                for pg in part_groups:
                    q0 = pg['cards'][0]['question'] if pg.get('cards') else None
                    var = getattr(q0, 'variant', None) or 1 if q0 else 1
                    sub = passages_list[var - 1] if 0 <= var - 1 < len(passages_list) else []
                    if not isinstance(sub, list):
                        sub = []
                    pg['passage'] = _enrich_reading_passage_dict(sub[0]) if sub and isinstance(sub[0], dict) else None
        else:
            for pg in part_groups:
                pg['passage'] = _passage_dict_for_reading_part(passages_list, pg['part_number'])

    # Listening: har bir part uchun "Listen From Here" da boshlash vaqti (birinchi savolning audio_timestamp)
    if test.test_type == 'listening':
        for pg in part_groups:
            first_ts = None
            if pg.get('cards'):
                q = pg['cards'][0].get('question')
                if q and getattr(q, 'audio_timestamp', None) is not None:
                    first_ts = float(q.audio_timestamp)
            pg['audio_start_time'] = first_ts if first_ts is not None else 0

    listening_parts_overview = []
    if test.test_type == 'listening' and part_groups:
        for pg in part_groups:
            listening_parts_overview.append({
                'part_number': pg['part_number'],
                'title': pg.get('title') or f"Part {pg['part_number']}",
                'range_label': pg.get('range_label') or '',
                'question_count': pg.get('question_count') or 0,
            })

    current_question = questions[0] if questions else None
    # "Questions 1-10" yoki "Questions 1-7" ko'rsatish uchun
    first_pg = part_groups[0] if part_groups else {}
    first_blanks = first_pg.get('blank_buttons', [])
    if test.test_type == 'reading' and total_display_slots > 0:
        questions_range_display = f"1-{total_display_slots}" if total_display_slots > 1 else "1"
    elif test.test_type == 'listening' and total_display_slots > 0:
        questions_range_display = f"1-{total_display_slots}" if total_display_slots > 1 else "1"
    elif first_blanks and all(b.get('is_blank') for b in first_blanks):
        nums = [b['num'] for b in first_blanks]
        questions_range_display = f"{min(nums)}-{max(nums)}" if len(nums) > 1 else str(nums[0])
    else:
        questions_range_display = f"1-{total_questions}" if total_questions > 1 else "1"

    # Blank-based answered count (notes/summary: 3/10)
    total_blanks = len(first_blanks) if first_blanks and all(b.get('is_blank') for b in first_blanks) else 0
    answered_blanks = 0
    if total_blanks:
        for card in first_pg.get('cards', []):
            q = card.get('question')
            if not q:
                continue
            raw = answers.get(str(q.pk), '')
            if not raw:
                continue
            try:
                vals = json.loads(raw) if isinstance(raw, str) and raw.startswith('[') else [raw]
                answered_blanks += sum(1 for v in vals if str(v).strip())
            except (json.JSONDecodeError, TypeError):
                if str(raw).strip():
                    answered_blanks += 1

    reading_cd_part_meta = {}
    if test.test_type == 'reading':
        for pg in part_groups:
            reading_cd_part_meta[str(pg['part_number'])] = {
                'title': f"Part {pg['part_number']}",
                'range': pg.get('range_label') or (
                    f"{pg['start_order']}-{pg['end_order']}"
                    if pg.get('start_order') != pg.get('end_order')
                    else str(pg.get('start_order') or '')
                ),
            }

    context = {
        'test': test,
        'questions_range_display': questions_range_display,
        'total_blanks': total_blanks,
        'answered_blanks': answered_blanks,
        'test_result': test_result,
        'current_question': current_question,
        'current_answer': answers.get(str(current_question.pk), '') if current_question else '',
        'question_number': answered_count,
        'total_questions': total_questions,
        'total_answer_slots': total_answer_slots,
        'answered_answer_slots': answered_answer_slots,
        'mcq_dual_question_pks': mcq_dual_question_pks,
        'mcq_dual_question_pks_json': json.dumps(mcq_dual_question_pks),
        'progress_percentage': progress_percentage,
        'answered_questions': answered_questions,
        'question_cards': question_cards,
        'part_groups': part_groups,
        'reading_cd_part_meta': reading_cd_part_meta,
        'timer_seconds_left': timer_seconds_left,
        'timer_minutes': timer_minutes,
        'timer_seconds': timer_seconds,
        'elapsed_time': elapsed_time,
        'is_paused': test_result.is_paused,
        'exam_variant': exam_variant,
        'variants_count': int(getattr(test, 'variants_to_select', 1) or 1),
        'flashcard_sets': FlashcardSet.objects.filter(user=request.user).order_by('name'),
        'ai_lang': get_ai_language(request, test_result),
        'show_ai_lang_toggle': test.test_type in ('writing', 'reading', 'listening'),
    }
    if test.test_type == 'listening':
        context['listening_parts_overview'] = listening_parts_overview

    response = render(request, 'core/tests/take.html', context)
    attach_ai_lang_cookie(response, context['ai_lang'])
    return response


@login_required
@require_POST
def add_test_flashcard(request, pk):
    """Test sahifasidan flashcard qo'shish."""
    test = get_object_or_404(Test.objects.select_related('category'), pk=pk, is_active=True)
    if not getattr(test.category, 'show_on_site', True):
        return JsonResponse({'success': False, 'error': gettext('Test mavjud emas.')}, status=404)

    term = (request.POST.get('term') or '').strip()
    definition = (request.POST.get('definition') or '').strip()
    set_id = (request.POST.get('set_id') or '').strip()
    new_set_name = (request.POST.get('new_set_name') or '').strip()
    question_id = (request.POST.get('question_id') or '').strip()

    if not term:
        return JsonResponse({'success': False, 'error': gettext("Term bo'sh bo'lishi mumkin emas.")}, status=400)

    flashcard_set = None
    if new_set_name:
        flashcard_set, _ = FlashcardSet.objects.get_or_create(
            user=request.user,
            name=new_set_name[:120],
        )
    elif set_id:
        flashcard_set = FlashcardSet.objects.filter(pk=set_id, user=request.user).first()
    if not flashcard_set:
        return JsonResponse({'success': False, 'error': gettext("Set tanlang yoki yangi set nomini kiriting.")}, status=400)

    source_question = None
    if question_id.isdigit():
        source_question = Question.objects.filter(pk=int(question_id), test=test).first()

    card = Flashcard.objects.create(
        user=request.user,
        flashcard_set=flashcard_set,
        term=term[:255],
        definition=definition[:2000],
        source_test=test,
        source_question=source_question,
    )
    return JsonResponse({
        'success': True,
        'id': card.pk,
        'set_id': flashcard_set.pk,
        'set_name': flashcard_set.name,
    })


@login_required
def test_retake(request, pk):
    """Testni qayta ishlash"""
    test = get_object_or_404(Test.objects.select_related('category'), pk=pk, is_active=True)
    if not getattr(test.category, 'show_on_site', True):
        return redirect('core:test_list')
    
    # Qayta ishlashga ruxsat bormi?
    if not test.allow_retake:
        messages.error(request, gettext('Bu testni qayta ishlashga ruxsat berilmagan.'))
        if request.headers.get('HX-Request'):
            return redirect('core:test_detail', pk=test.pk)
        return redirect('core:test_detail', pk=test.pk)
    
    # Urinishlar sonini tekshirish
    attempts_count = UserTestResult.objects.filter(
        user=request.user,
        test=test,
        completed_at__isnull=False
    ).count()
    
    if test.max_attempts and attempts_count >= test.max_attempts:
        messages.error(request, gettext('Siz maksimal %(n)d marta urinish qildingiz.') % {'n': test.max_attempts})
        if request.headers.get('HX-Request'):
            return redirect('core:test_detail', pk=test.pk)
        return redirect('core:test_detail', pk=test.pk)
    
    # Faol testni o'chirish (agar bo'lsa)
    UserTestResult.objects.filter(
        user=request.user,
        test=test,
        completed_at__isnull=True
    ).delete()
    clear_exam_variant(request, test)
    
    # Yangi test boshlash
    if request.headers.get('HX-Request'):
        # HTMX request - test_take sahifasini yuklash
        return redirect('core:test_take', pk=test.pk)
    return redirect('core:test_take', pk=test.pk)


@login_required
def writing_feedback_status(request, pk):
    """AI writing feedback holati — natija sahifasida fon generatsiyasi uchun."""
    test_result = get_object_or_404(UserTestResult, pk=pk, user=request.user)
    if test_result.test.test_type != 'writing':
        return JsonResponse({'pending': False, 'completed': True, 'failed': False})

    items = load_writing_feedback_for_result(test_result)
    any_failed = any(item.status == AIWritingFeedback.STATUS_FAILED for item in items)
    any_pending = any(item.status == AIWritingFeedback.STATUS_PENDING for item in items)
    stale = writing_feedback_is_stale_pending(test_result)

    # Failed yoki stale pending — avtomatik qayta urinish.
    # force=False: faqat failed/pending yangilanadi, tayyor feedbacklar saqlanadi.
    should_retry = (
        stale
        or (any_failed and not any_pending)
        or (any_pending and request.GET.get('retry') == '1')
    )
    if should_retry:
        schedule_writing_feedback_generation(test_result.pk, force=False)
        items = load_writing_feedback_for_result(test_result)
    elif not items:
        ensure_writing_feedback_for_result(test_result)
        items = load_writing_feedback_for_result(test_result)

    statuses = [item.status for item in items]
    any_failed = AIWritingFeedback.STATUS_FAILED in statuses
    any_pending = AIWritingFeedback.STATUS_PENDING in statuses
    any_completed = AIWritingFeedback.STATUS_COMPLETED in statuses
    all_completed = bool(items) and all(
        s == AIWritingFeedback.STATUS_COMPLETED for s in statuses
    )
    # Faqat hammasi failed bo'lsa terminal; bitta fail + bitta ready → partial, davom etamiz.
    terminal_failed = bool(items) and all(
        s == AIWritingFeedback.STATUS_FAILED for s in statuses
    )

    payload = {
        'pending': any_pending or (any_failed and not all_completed and not terminal_failed),
        'completed': all_completed,
        'failed': terminal_failed,
        'partial': any_completed and not all_completed,
        'stale': writing_feedback_is_stale_pending(test_result) if any_pending else False,
    }

    # Qisman tayyor feedbacklarni ham UI ga beramiz.
    if request.GET.get('fragments') == '1' and any_completed:
        from core.test_session_helpers import build_review_items, filter_questions_by_exam_variant, exam_variant_from_answers

        writing_feedback_by_answer_id = {
            item.test_answer_id: item
            for item in items
            if item.test_answer_id
        }
        user_answers = {answer.question_id: answer for answer in test_result.answers.all()}
        result_exam_variant = exam_variant_from_answers(test_result.answers_json)
        insight_questions = filter_questions_by_exam_variant(test_result.test, result_exam_variant)
        review_items = build_review_items(insight_questions, user_answers)
        comparison_by_answer_id, _ = build_writing_comparison_maps(test_result, request.user, items)
        payload['fragments'] = render_writing_feedback_fragments(
            review_items,
            writing_feedback_by_answer_id,
            comparison_by_answer_id,
            test_result=test_result,
            user=request.user,
        )

    return JsonResponse(payload)


@login_required
@require_POST
def regenerate_writing_feedback(request, pk):
    """AI writing feedbackni qayta generatsiya qilish (kunlik limit bilan)."""
    test_result = get_object_or_404(UserTestResult, pk=pk, user=request.user)
    if test_result.test.test_type != 'writing':
        return JsonResponse({'ok': False, 'error': gettext('Faqat writing testlari uchun.')}, status=400)

    sync_essay_answers_from_json(test_result)
    items = load_writing_feedback_for_result(test_result)
    is_recovery = (
        not items
        or any(item.status in (AIWritingFeedback.STATUS_PENDING, AIWritingFeedback.STATUS_FAILED) for item in items)
        or writing_feedback_is_stale_pending(test_result)
    )

    remaining = feedback_regenerate_remaining(request.user)
    if not is_recovery:
        if remaining <= 0:
            return JsonResponse(
                {'ok': False, 'error': gettext("Kunlik limit tugadi (3 marta). Ertaga qayta urinib ko'ring.")},
                status=429,
            )
        record_feedback_regenerate(request.user)
        remaining = remaining - 1

    schedule_writing_feedback_generation(test_result.pk, force=True)
    return JsonResponse({'ok': True, 'pending': True, 'remaining': remaining, 'recovery': is_recovery})


@login_required
def answer_explanation_status(request, pk):
    """Reading/Listening AI tushuntirish holati."""
    test_result = get_object_or_404(UserTestResult, pk=pk, user=request.user)
    if not supports_answer_explanations(test_result.test):
        return JsonResponse({'pending': False, 'completed': True, 'failed': False, 'fragments': {}})

    items = load_answer_explanations(test_result)
    insight = load_test_insight(test_result)
    if insight is None:
        insight = ensure_insight_placeholder(test_result)

    any_failed = any(i.status == AIAnswerExplanation.STATUS_FAILED for i in items)
    any_pending = any(i.status == AIAnswerExplanation.STATUS_PENDING for i in items)
    insight_needs = insight.status in (
        AITestInsight.STATUS_PENDING,
        AITestInsight.STATUS_FAILED,
    ) or not (insight.summary or '').strip()
    stale = explanations_is_stale_pending(test_result)

    # Insight/card ishlamay qolgan bo'lsa — qayta ishga tushirish
    if (
        stale
        or (any_failed and not any_pending)
        or insight_needs
        or request.GET.get('retry') == '1'
        or not items
    ):
        ensure_answer_explanations_for_result(test_result)
        items = load_answer_explanations(test_result)
        insight = load_test_insight(test_result) or ensure_insight_placeholder(test_result)

    # Faqat "active" completed (orphanlar ham completed bo'ladi)
    statuses = [i.status for i in items]
    any_failed = AIAnswerExplanation.STATUS_FAILED in statuses
    any_pending = AIAnswerExplanation.STATUS_PENDING in statuses
    any_completed = AIAnswerExplanation.STATUS_COMPLETED in statuses
    all_cards_done = bool(items) and not any_pending and not any_failed
    # items yo'q + wrong yo'q → cards done
    if not items and not collect_wrong_review_items(test_result):
        all_cards_done = True
    terminal_failed = bool(items) and all(s == AIAnswerExplanation.STATUS_FAILED for s in statuses)

    insight_pending = insight.status in (
        AITestInsight.STATUS_PENDING,
        AITestInsight.STATUS_FAILED,
    ) or not (insight.summary or '').strip()
    insight_done = (
        insight.status == AITestInsight.STATUS_COMPLETED
        and bool((insight.summary or '').strip())
    )

    payload = {
        'pending': any_pending or insight_pending or (any_failed and not all_cards_done),
        # Insight None hech qachon completed emas
        'completed': all_cards_done and insight_done,
        'failed': terminal_failed and not insight_pending and not any_pending,
        'partial': (any_completed and any_pending) or (insight_done and any_pending),
        'stale': stale,
    }
    if request.GET.get('fragments') == '1':
        if items:
            payload['fragments'] = render_explanation_fragments(items, request=request)
        payload['insight_html'] = render_insight_html(insight, request=request)
    return JsonResponse(payload)


@login_required
@require_POST
def regenerate_answer_explanation(request, pk):
    """Bitta AI tushuntirishni qayta yaratish (faqat shu slot)."""
    obj = get_object_or_404(
        AIAnswerExplanation.objects.select_related('test_result', 'test_result__test', 'question'),
        pk=pk,
        test_result__user=request.user,
    )
    if not supports_answer_explanations(obj.test_result.test):
        return JsonResponse({'ok': False, 'error': gettext('Faqat reading/listening.')}, status=400)

    obj.status = AIAnswerExplanation.STATUS_PENDING
    obj.save(update_fields=['status', 'updated_at'])
    schedule_single_explanation(obj.pk)
    return JsonResponse({'ok': True, 'pending': True, 'slot_key': obj.slot_key})


@login_required
@require_POST
def regenerate_rl_insight(request, pk):
    """Reading/Listening umumiy AI xulosani fonida qayta yaratish."""
    test_result = get_object_or_404(UserTestResult, pk=pk, user=request.user)
    if not supports_answer_explanations(test_result.test):
        return JsonResponse({'ok': False, 'error': gettext('Faqat reading/listening.')}, status=400)

    insight = ensure_insight_placeholder(test_result)
    insight.status = AITestInsight.STATUS_PENDING
    insight.summary = ''
    insight.save(update_fields=['status', 'summary', 'updated_at'])

    def _run():
        try:
            generate_test_insight(test_result, force=True)
        finally:
            connection.close()

    try:
        transaction.on_commit(lambda: threading.Thread(target=_run, daemon=True).start())
    except Exception:
        threading.Thread(target=_run, daemon=True).start()

    return JsonResponse({
        'ok': True,
        'pending': True,
        'status': insight.status,
        'insight_html': render_insight_html(insight, request=request),
    })


def _mark_ai_outputs_pending(test_result):
    """Til almashtirishda reload pending shell ko'rsin, polling ishga tushsin."""
    if test_result.test.test_type == 'writing':
        AIWritingFeedback.objects.filter(test_result=test_result).update(
            status=AIWritingFeedback.STATUS_PENDING,
            error_message='',
        )
    if supports_answer_explanations(test_result.test):
        AIAnswerExplanation.objects.filter(test_result=test_result).exclude(
            error_message='orphan-skipped',
        ).update(status=AIAnswerExplanation.STATUS_PENDING)
        AITestInsight.objects.filter(test_result=test_result).update(
            status=AITestInsight.STATUS_PENDING,
            summary='',
        )


def _sync_result_language_with_site(request, test_result):
    """Sayt tili o'zgarsa, natija AI matni ham shu tilda qayta yoziladi."""
    site_lang = get_ai_language(request)
    if language_for_result(test_result) == site_lang:
        persist_ai_language(request, test_result, lang=site_lang)
        return
    persist_ai_language(request, test_result, lang=site_lang)
    _mark_ai_outputs_pending(test_result)
    if test_result.test.test_type == 'writing':
        schedule_writing_feedback_generation(test_result.pk, force=True)
    if supports_answer_explanations(test_result.test):
        schedule_answer_explanations(test_result.pk, force=True)


@login_required
@require_POST
def set_ai_feedback_language(request, pk):
    """Natija sahifasida AI tili: o'zbekcha yoki ruscha."""
    test_result = get_object_or_404(UserTestResult, pk=pk, user=request.user)
    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    previous = language_for_result(test_result)
    lang = persist_ai_language(
        request,
        test_result,
        lang=body.get('ai_lang') or request.POST.get('ai_lang'),
    )
    changed = previous != lang
    if changed:
        _mark_ai_outputs_pending(test_result)
        if test_result.test.test_type == 'writing':
            schedule_writing_feedback_generation(test_result.pk, force=True)
        if supports_answer_explanations(test_result.test):
            schedule_answer_explanations(test_result.pk, force=True)

    response = JsonResponse({
        'ok': True,
        'lang': lang,
        'changed': changed,
        'pending': changed,
    })
    attach_ai_lang_cookie(response, lang)
    return response


@login_required
@require_POST
def save_feedback_flashcards(request, pk):
    """AI vocabulary_upgrades dan flashcard yaratish."""
    feedback = get_object_or_404(
        AIWritingFeedback.objects.select_related('test_result', 'test_result__test', 'question'),
        pk=pk,
        test_result__user=request.user,
    )
    if feedback.status != AIWritingFeedback.STATUS_COMPLETED:
        return JsonResponse({'ok': False, 'error': gettext('Feedback hali tayyor emas.')}, status=400)

    from core.services.writing_flashcards import create_flashcards_from_feedback

    result = create_flashcards_from_feedback(request.user, feedback)
    if not result['created'] and not (feedback.vocabulary_upgrades or []):
        return JsonResponse({'ok': False, 'error': gettext("Saqlash uchun so'z topilmadi.")}, status=400)

    return JsonResponse({
        'ok': True,
        'created': result['created'],
        'skipped': result['skipped'],
        'set_id': result['set_id'],
        'set_name': result['set_name'],
        'message': (
            gettext("%(n)d ta so'z «%(name)s» to'plamiga saqlandi.") % {
                'n': result['created'],
                'name': result['set_name'],
            }
            if result['created']
            else gettext("Yangi so'z qo'shilmadi (barchasi allaqachon saqlangan).")
        ),
    })


@login_required
@require_POST
def writing_coach_chat(request, pk):
    """AI chat coach — essay va feedback bo'yicha savolga javob."""
    feedback = get_object_or_404(
        AIWritingFeedback.objects.select_related(
            'test_result', 'test_result__test', 'question', 'test_answer',
        ),
        pk=pk,
        test_result__user=request.user,
    )
    if feedback.status != AIWritingFeedback.STATUS_COMPLETED:
        return JsonResponse({'ok': False, 'error': gettext("Feedback tayyor bo'lgach chat ishlaydi.")}, status=400)

    from core.services.writing_chat_coach import (
        answer_writing_coach_question,
        coach_chat_remaining,
        record_coach_chat,
    )

    remaining = coach_chat_remaining(request.user)
    if remaining <= 0:
        return JsonResponse(
            {
                'ok': False,
                'error': gettext("Kunlik chat limiti tugadi (25 ta). Ertaga qayta urinib ko'ring."),
                'remaining': 0,
            },
            status=429,
        )

    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    message = (body.get('message') or request.POST.get('message') or '').strip()
    history = body.get('history') if isinstance(body.get('history'), list) else []

    essay_text = ''
    if feedback.test_answer_id:
        essay_text = (feedback.test_answer.user_answer or '').strip()
    if not essay_text:
        essay_text = (feedback.test_result.answers_json or {}).get(str(feedback.question_id), '') or ''

    try:
        result = answer_writing_coach_question(
            feedback=feedback,
            essay_text=essay_text,
            message=message,
            history=history,
            lang=language_for_result(feedback.test_result),
        )
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    record_coach_chat(request.user)
    return JsonResponse({
        'ok': True,
        'reply': result['reply'],
        'provider': result.get('provider', ''),
        'remaining': remaining - 1,
    })


@login_required
def test_result(request, pk):
    """Test natijasi"""
    test_result = get_object_or_404(
        UserTestResult.objects.select_related('test', 'user').prefetch_related('test__questions', 'answers'),
        pk=pk, 
        user=request.user
    )
    
    # Qayta ishlash mumkinmi?
    can_retake = test_result.test.allow_retake
    if test_result.test.max_attempts:
        attempts_count = UserTestResult.objects.filter(
            user=request.user,
            test=test_result.test,
            completed_at__isnull=False
        ).count()
        if attempts_count >= test_result.test.max_attempts:
            can_retake = False
    
    # Agar test yakunlanmagan bo'lsa, yakunlash
    if not test_result.completed_at:
        # Transaction ichida barcha operatsiyalarni bajarish
        try:
            with transaction.atomic():
                # Javoblarni tekshirish va natijani hisoblash
                answers = test_result.answers_json
                correct = 0

                exam_variant = get_exam_variant(request, test_result.test)
                questions = filter_questions_by_exam_variant(test_result.test, exam_variant)
                total_slots_target = total_gradable_slots_for_questions(questions)
                for question in questions:
                    user_answer = (answers.get(str(question.pk), '') or '').strip()
                    if question.question_type == 'essay':
                        if user_answer:
                            UserTestAnswer.objects.update_or_create(
                                test_result=test_result,
                                question=question,
                                defaults={'user_answer': user_answer, 'is_correct': False},
                            )
                        continue
                    if question.uses_choose_two_letter_scoring():
                        pts, tot = question.score_mcq_choose_two_dual(user_answer)
                        correct += pts
                        UserTestAnswer.objects.update_or_create(
                            test_result=test_result,
                            question=question,
                            defaults={
                                'user_answer': user_answer,
                                'is_correct': bool(tot) and pts >= tot,
                            },
                        )
                        continue
                    if user_answer:
                        if question.question_type in MATCHING_SCORE_TYPES:
                            slots_ok, slots_tot = question.score_matching_answer(user_answer)
                            correct += slots_ok
                            is_correct = bool(slots_tot and slots_ok >= slots_tot)
                        elif question.question_type in FILL_TYPES:
                            slots_ok, slots_tot = question.score_fill_answer(user_answer)
                            correct += slots_ok
                            is_correct = bool(slots_tot and slots_ok >= slots_tot)
                        elif question.question_type == 'list_selection':
                            slots_ok, slots_tot = question.score_list_selection(user_answer)
                            correct += slots_ok
                            is_correct = bool(slots_tot and slots_ok >= slots_tot)
                        else:
                            is_correct = question.check_user_answer(user_answer)
                            if is_correct:
                                correct += 1
                        UserTestAnswer.objects.update_or_create(
                            test_result=test_result,
                            question=question,
                            defaults={
                                'user_answer': user_answer,
                                'is_correct': is_correct,
                            },
                        )

                session_scores = compute_session_scores(questions, answers)
                if session_scores['writing_only']:
                    test_result.total_questions = session_scores['essay_total'] or 1
                    test_result.correct_answers = session_scores['essays_submitted']
                    test_result.completed_at = timezone.now()
                    test_result.attempt_number = test_result.attempt_number or 1
                    test_result.time_taken = test_result.get_elapsed_time()
                    test_result.calculate_score(writing_manual=True)
                else:
                    test_result.total_questions = total_slots_target or len(questions)
                    test_result.correct_answers = correct
                    test_result.wrong_answers = max(0, test_result.total_questions - correct)
                    test_result.completed_at = timezone.now()
                    test_result.attempt_number = test_result.attempt_number or 1
                    test_result.time_taken = test_result.get_elapsed_time()
                    test_result.calculate_score(writing_manual=False)
                test_result.save()
                
                # Faollik yozish
                UserActivity.objects.create(
                    user=request.user,
                    activity_type='test_complete',
                    related_object_id=test_result.test.pk,
                    related_object_type='Test',
                    metadata={
                        'test_title': test_result.test.title,
                        'score': test_result.score,
                        'percentage': test_result.percentage
                    }
                )
                # Study streak yangilash
                StudyStreak.update_streak(request.user)
                persist_ai_language(request, test_result)
                if session_scores.get('essay_total', 0) > 0:
                    prepare_writing_feedback_placeholders(test_result)
                    schedule_writing_feedback_generation(test_result.pk)
                if supports_answer_explanations(test_result.test):
                    prepare_answer_explanation_placeholders(test_result)
                    schedule_answer_explanations(test_result.pk)
        except Exception as e:
            messages.error(request, gettext('Xatolik yuz berdi: %(err)s') % {'err': str(e)})
            return redirect('core:test_detail', pk=test_result.test.pk)

    if test_result.completed_at and needs_scoring_refresh(test_result):
        test_result.recalculate_from_answers()
        test_result.refresh_from_db()

    if test_result.completed_at:
        _sync_result_language_with_site(request, test_result)

    if test_result.test.test_type == 'writing':
        sync_essay_answers_from_json(test_result)
    
    # Javoblar ro'yxati
    user_answers = {}
    for answer in test_result.answers.all():
        user_answers[answer.question_id] = answer

    writing_feedback_items = (
        ensure_writing_feedback_for_result(test_result)
        if test_result.test.test_type == 'writing'
        else []
    )
    writing_feedback_by_answer_id = {
        item.test_answer_id: item
        for item in writing_feedback_items
        if item.test_answer_id
    }
    writing_feedback_pending = any(
        item.status in (
            AIWritingFeedback.STATUS_PENDING,
            AIWritingFeedback.STATUS_FAILED,
        )
        for item in writing_feedback_items
    )

    writing_comparison_by_answer_id, writing_overall_comparison = build_writing_comparison_maps(
        test_result,
        request.user,
        writing_feedback_items,
    )

    ai_explain_items = []
    ai_explain_by_key = {}
    ai_explain_pending = False
    ai_test_insight = None
    if supports_answer_explanations(test_result.test):
        ai_explain_items = ensure_answer_explanations_for_result(test_result)
        ai_explain_by_key = explanations_by_slot_key(ai_explain_items)
        ai_test_insight = load_test_insight(test_result) or ensure_insight_placeholder(test_result)
        ai_explain_pending = explanations_pending(ai_explain_items, ai_test_insight)
    
    # Vaqtni formatlash
    time_taken_hours = None
    time_taken_minutes = None
    time_taken_seconds = None
    if test_result.time_taken:
        if test_result.time_taken >= 3600:
            time_taken_hours = test_result.time_taken // 3600
            remaining_seconds = test_result.time_taken % 3600
            time_taken_minutes = remaining_seconds // 60
        elif test_result.time_taken >= 60:
            time_taken_minutes = test_result.time_taken // 60
            time_taken_seconds = test_result.time_taken % 60
        else:
            time_taken_seconds = test_result.time_taken
    
    # Oldingi natijalar bilan solishtirish (Test Results Comparison)
    previous_results = UserTestResult.objects.filter(
        user=request.user,
        test=test_result.test,
        completed_at__isnull=False
    ).exclude(pk=test_result.pk).order_by('-completed_at')[:5]
    
    # Comparison statistikasi
    comparison_data = []
    for prev_result in previous_results:
        time_diff = None
        time_diff_abs = None
        if test_result.time_taken and prev_result.time_taken:
            time_diff = test_result.time_taken - prev_result.time_taken
            time_diff_abs = abs(time_diff)
        
        comparison_data.append({
            'result': prev_result,
            'score_diff': test_result.score - prev_result.score,
            'percentage_diff': round(test_result.percentage - prev_result.percentage, 1),
            'time_diff': time_diff,
            'time_diff_abs': time_diff_abs,
        })
    
    test = test_result.test
    result_exam_variant = exam_variant_from_answers(test_result.answers_json)
    insight_questions = filter_questions_by_exam_variant(test, result_exam_variant)

    type_stats = build_type_stats(
        insight_questions,
        test_result.answers_json,
        user_answers,
        question_type_display_label,
    )

    weak_areas = [s for s in type_stats if s['max_points'] > 0 and s['accuracy'] < 60][:3]
    top_strengths = sorted(type_stats, key=lambda x: x['accuracy'], reverse=True)[:3]

    seconds_per_question = 0
    if test_result.time_taken and test_result.total_questions:
        seconds_per_question = round(test_result.time_taken / max(test_result.total_questions, 1), 1)

    # Qisqa tavsiya generator
    tip_map = {
        'matching_headings': "Paragraphlarning asosiy g'oyasini 5-7 so'z bilan belgilash mashqini qiling.",
        'matching_features': "Ism/joy/obyektlarni alohida belgilab, keyin mapping qiling.",
        'matching_info': "Kalit so'zlarni sinonim bilan qidiring, to'g'ridan-to'g'ri so'zga bog'lanmang.",
        'true_false_not_given': "Gap ma'nosini 'True/False/Not Given'ga qat'iy ajratib tahlil qiling.",
        'yes_no_not_given': "Muallif fikri va faktni alohida baholang.",
        'fill_blank': "Word limitga qat'iy rioya qilib, imlo ustida ishlang.",
        'notes_completion': "Audio'da raqamlar, ism-sharif va joy nomlarini tez yozishga odatlaning.",
        'summary_completion': "Matnning mantiqiy oqimini (before/after) ushlashga e'tibor bering.",
        'summary_box': "Har bir qavs uchun ro'yxatdan bitta harf tanlang; kalit so'zlarni variant matnida qidiring.",
        'sentence_completion': "Grammar mosligini (singular/plural, tense) tekshirib yozing.",
        'table_completion': "Jadval kategoriyalarini oldindan skanerlab oling.",
        'short_answer': "Qisqa va aniq javob yozing; keraksiz so'z qo'shmang.",
        'mcq': "Noto'g'ri variantlarni eliminatsiya usuli bilan qisqartiring.",
        'list_selection': "Kamida 2 marta qayta tekshirib, ortiqcha variantlarni olib tashlang.",
        'classification': "Har bir variantning xos belgisini bitta keyword bilan eslab boring.",
    }
    improvement_tips = [tip_map.get(w['question_type'], "Ushbu savol turida ko'proq amaliy test ishlang.") for w in weak_areas]

    ordered_questions = insight_questions
    question_display_num = {q.pk: i + 1 for i, q in enumerate(ordered_questions)}
    review_items = build_review_items(insight_questions, user_answers)
    for ri in review_items:
        ri['explanation_key'] = explanation_slot_key(ri)

    review_counts = {'correct': 0, 'wrong': 0, 'partial': 0, 'empty': 0, 'pending': 0}
    for ri in review_items:
        st = ri.get('state', '')
        if st in review_counts:
            review_counts[st] += 1

    total_review = max(len(review_items), 1)

    def _donut_deg(n):
        return round(n / total_review * 360, 2)

    donut_d1 = _donut_deg(review_counts['correct'])
    donut_d2 = donut_d1 + _donut_deg(review_counts['wrong'])
    donut_d3 = donut_d2 + _donut_deg(review_counts['partial'])
    donut_d4 = donut_d3 + _donut_deg(review_counts['empty'])

    session_scores = compute_session_scores(
        insight_questions,
        test_result.answers_json,
        user_answers,
    )
    writing_score_pending = session_scores['writing_only']

    context = {
        'test_result': test_result,
        'user_answers': user_answers,
        'ordered_questions': ordered_questions,
        'review_items': review_items,
        'review_counts': review_counts,
        'donut_d1': donut_d1,
        'donut_d2': donut_d2,
        'donut_d3': donut_d3,
        'donut_d4': donut_d4,
        'question_display_num': question_display_num,
        'is_writing_test': test.test_type == 'writing',
        'writing_score_pending': writing_score_pending,
        'essays_submitted': session_scores['essays_submitted'],
        'essay_total': session_scores['essay_total'],
        'can_retake': can_retake,
        'previous_results': previous_results,
        'comparison_data': comparison_data,
        'time_taken_hours': time_taken_hours,
        'time_taken_minutes': time_taken_minutes,
        'time_taken_seconds': time_taken_seconds,
        'type_stats': type_stats,
        'weak_areas': weak_areas,
        'top_strengths': top_strengths,
        'seconds_per_question': seconds_per_question,
        'improvement_tips': improvement_tips,
        'writing_feedback_by_answer_id': writing_feedback_by_answer_id,
        'writing_feedback_pending': writing_feedback_pending,
        'writing_comparison_by_answer_id': writing_comparison_by_answer_id,
        'writing_overall_comparison': writing_overall_comparison,
        'ai_explain_by_key': ai_explain_by_key,
        'ai_explain_pending': ai_explain_pending,
        'ai_test_insight': ai_test_insight,
        'is_rl_test': supports_answer_explanations(test_result.test),
        'feedback_regenerate_remaining': (
            feedback_regenerate_remaining(request.user)
            if test_result.test.test_type == 'writing'
            else 0
        ),
        'coach_chat_remaining': (
            coach_chat_remaining(request.user)
            if test_result.test.test_type == 'writing'
            else 0
        ),
        'ai_lang': get_ai_language(request, test_result),
    }
    return render(request, 'core/tests/result.html', context)


@login_required
def profile(request, section=None):
    """Foydalanuvchi profili"""
    active_section = (section or request.GET.get('section') or 'overall').strip().lower()
    if active_section not in {'overall', 'ielts', 'sat', 'jobs'}:
        active_section = 'overall'
    # Test natijalari (faqat tugallanganlar — jadval va hisobotlar uchun)
    test_results = UserTestResult.objects.filter(
        user=request.user,
        completed_at__isnull=False
    ).select_related('test', 'test__category').order_by('-completed_at')
    
    # Video progress
    video_progress = UserVideoProgress.objects.filter(
        user=request.user,
        watched=True
    ).select_related('video', 'video__category').order_by('-completed_at', '-last_watched_at')
    
    # Bookmarks
    bookmarks = Bookmark.objects.filter(user=request.user).select_related('video', 'test', 'test__category', 'video__category')[:10]
    
    # Study streak
    current_streak = StudyStreak.get_current_streak(request.user)
    recent_streaks = StudyStreak.objects.filter(user=request.user).order_by('-date')[:7]
    
    completed_results = test_results
    
    # Statistika (o'tgan testlar — har testning o'z passing_score bo'yicha)
    completed_list = list(completed_results.select_related('test'))
    stats = {
        'total_tests': len(completed_list),
        'total_videos': video_progress.count(),
        'average_score': completed_results.aggregate(Avg('percentage'))['percentage__avg'] or 0,
        'passed_tests': sum(1 for r in completed_list if r.is_passed()),
        'current_streak': current_streak,
        'total_bookmarks': Bookmark.objects.filter(user=request.user).count(),
    }
    
    # Hisobotlar kartochkalari uchun qisqa statistikalar
    now = timezone.now()
    week_start = now - timedelta(days=now.weekday())
    week_start = week_start.replace(hour=0, minute=0, second=0, microsecond=0)
    week_end = week_start + timedelta(days=6, hours=23, minutes=59, seconds=59)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_day = monthrange(now.year, now.month)[1]
    month_end = now.replace(day=last_day, hour=23, minute=59, second=59, microsecond=0)
    
    weekly_tests = completed_results.filter(completed_at__gte=week_start, completed_at__lte=week_end)
    weekly_videos = video_progress.filter(completed_at__gte=week_start, completed_at__lte=week_end)
    monthly_tests = completed_results.filter(completed_at__gte=month_start, completed_at__lte=month_end)
    monthly_videos = video_progress.filter(completed_at__gte=month_start, completed_at__lte=month_end)
    
    analytics_summary = {
        'total_tests': stats['total_tests'],
        'avg_score': round(stats['average_score'], 1),
        'total_videos': stats['total_videos'],
    }
    weekly_summary_stats = {
        'total_tests': weekly_tests.count(),
        'avg_score': round(weekly_tests.aggregate(Avg('percentage'))['percentage__avg'] or 0, 1),
        'total_videos': weekly_videos.count(),
        'study_days': StudyStreak.objects.filter(user=request.user, date__gte=week_start.date(), date__lte=week_end.date()).count(),
    }
    monthly_summary_stats = {
        'total_tests': monthly_tests.count(),
        'avg_score': round(monthly_tests.aggregate(Avg('percentage'))['percentage__avg'] or 0, 1),
        'total_videos': monthly_videos.count(),
        'study_days': StudyStreak.objects.filter(user=request.user, date__gte=month_start.date(), date__lte=month_end.date()).count(),
    }

    # SAT statistikasi (umumiy profil uchun)
    sat_progress_qs = SATResourceProgress.objects.filter(user=request.user).select_related('resource')
    sat_stats = {
        'total_resources': SATResource.objects.filter(is_active=True).count(),
        'tracked_resources': sat_progress_qs.count(),
        'completed_resources': sat_progress_qs.filter(watched=True).count(),
        'avg_progress': round(sat_progress_qs.aggregate(v=Avg('watch_percentage'))['v'] or 0, 1),
        'bookmarks_total': SATResourceBookmark.objects.filter(user=request.user).count(),
        'bookmarks_video': SATResourceBookmark.objects.filter(user=request.user, bookmark_type=SATResourceBookmark.TYPE_VIDEO).count(),
        'bookmarks_pdf': SATResourceBookmark.objects.filter(user=request.user, bookmark_type=SATResourceBookmark.TYPE_PDF).count(),
        'notes_total': SATResourceNote.objects.filter(user=request.user).count(),
    }
    sat_recent_progress = sat_progress_qs.filter(watch_percentage__gt=0).order_by('-last_accessed_at')[:5]

    # Jobs hali yo'q — kelajak uchun placeholder
    jobs_stats = {
        'available': False,
        'label': gettext("Tez orada"),
    }

    writing_progress = build_writing_progress_summary(request.user) if active_section == 'ielts' else None

    practice_done_qs = PracticeLabRecord.objects.filter(
        user=request.user,
        kind=PracticeLabRecord.KIND_DONE,
    )
    practice_skill_rows = list(
        practice_done_qs.values('skill').annotate(
            count=Count('id'),
            sum_correct=Sum('correct'),
            sum_total=Sum('total'),
        ).order_by('skill')
    )
    practice_by_skill = []
    for row in practice_skill_rows:
        skill_key = (row.get('skill') or '').lower()
        sum_total = float(row.get('sum_total') or 0)
        sum_correct = float(row.get('sum_correct') or 0)
        avg_pct = round(100.0 * sum_correct / sum_total, 1) if sum_total else 0.0
        practice_by_skill.append({
            'skill': skill_key,
            'label': {
                'reading': 'Reading',
                'writing': 'Writing',
                'grammar': 'Grammar',
                'listening': 'Listening',
            }.get(skill_key, skill_key.title() or '—'),
            'count': row.get('count') or 0,
            'avg_percentage': avg_pct,
        })
    practice_stats = {
        'total': practice_done_qs.count(),
        'avg_percentage': 0.0,
        'by_skill': practice_by_skill,
    }
    if practice_stats['total']:
        totals = practice_done_qs.aggregate(c=Sum('correct'), t=Sum('total'))
        t = float(totals.get('t') or 0)
        c = float(totals.get('c') or 0)
        practice_stats['avg_percentage'] = round(100.0 * c / t, 1) if t else 0.0
    practice_results = list(practice_done_qs.order_by('-created_at')[:20]) if active_section == 'ielts' else []

    test_results_page = None
    if active_section == 'ielts':
        page_number = request.GET.get('page', 1)
        test_results_paginator = Paginator(test_results, 10)
        test_results_page = test_results_paginator.get_page(page_number)
    
    context = {
        'active_section': active_section,
        'test_results': test_results,
        'test_results_page': test_results_page,
        'video_progress': video_progress,
        'bookmarks': bookmarks,
        'recent_streaks': recent_streaks,
        'stats': stats,
        'analytics_summary': analytics_summary,
        'weekly_summary_stats': weekly_summary_stats,
        'monthly_summary_stats': monthly_summary_stats,
        'sat_stats': sat_stats,
        'sat_recent_progress': sat_recent_progress,
        'jobs_stats': jobs_stats,
        'writing_progress': writing_progress,
        'practice_stats': practice_stats,
        'practice_results': practice_results,
    }
    return render(request, 'core/profile.html', context)


@login_required
def notifications(request):
    """Barcha bildirishnoma va e'lonlar sahifasi."""
    items = build_notification_items(request.user, limit=50)
    return render(request, 'core/notifications.html', {'notification_items': items})


@login_required
def toggle_bookmark(request):
    """Bookmark qo'shish/olib tashlash"""
    if request.method == 'POST':
        video_id = request.POST.get('video_id')
        test_id = request.POST.get('test_id')
        
        if video_id:
            video = get_object_or_404(VideoLesson, pk=video_id)
            bookmark, created = Bookmark.objects.get_or_create(
                user=request.user,
                video=video
            )
            if not created:
                bookmark.delete()
                return JsonResponse({'bookmarked': False})
            return JsonResponse({'bookmarked': True})
        
        elif test_id:
            test = get_object_or_404(Test.objects.select_related('category'), pk=test_id)
            if not getattr(test.category, 'show_on_site', True):
                return JsonResponse({'error': gettext('Test mavjud emas.')}, status=404)
            bookmark, created = Bookmark.objects.get_or_create(
                user=request.user,
                test=test
            )
            if not created:
                bookmark.delete()
                return JsonResponse({'bookmarked': False})
            return JsonResponse({'bookmarked': True})
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def leaderboard(request):
    """Eng yaxshi natijalar ro'yxati"""
    # Eng yaxshi natijalar (o'rtacha ball bo'yicha)
    top_users = UserTestResult.objects.values('user').annotate(
        avg_score=Avg('percentage'),
        total_tests=Count('id')
    ).filter(total_tests__gte=3).order_by('-avg_score')[:10]
    
    # User ID lar ro'yxati
    user_ids = [item['user'] for item in top_users]
    users = User.objects.filter(id__in=user_ids)
    user_dict = {user.id: user for user in users}
    
    # Leaderboard ma'lumotlari
    leaderboard_data = []
    for item in top_users:
        user = user_dict.get(item['user'])
        if user:
            leaderboard_data.append({
                'user': user,
                'avg_score': round(item['avg_score'], 1),
                'total_tests': item['total_tests']
            })
    
    # Foydalanuvchining o'z pozitsiyasi
    user_position = None
    user_avg = UserTestResult.objects.filter(user=request.user).aggregate(Avg('percentage'))['percentage__avg']
    if user_avg:
        all_users = UserTestResult.objects.values('user').annotate(
            avg_score=Avg('percentage'),
            total_tests=Count('id')
        ).filter(total_tests__gte=3).order_by('-avg_score')
        position = 1
        for item in all_users:
            if item['user'] == request.user.id:
                user_position = position
                break
            position += 1
    
    context = {
        'leaderboard': leaderboard_data,
        'user_position': user_position,
        'user_avg': round(user_avg, 1) if user_avg else 0,
    }
    return render(request, 'core/leaderboard.html', context)


@login_required
def statistics(request):
    """Batafsil statistika"""
    # Test natijalari statistikasi
    test_results = UserTestResult.objects.filter(user=request.user)
    
    # Kategoriya bo'yicha statistika
    category_stats = test_results.values('test__category__name').annotate(
        count=Count('id'),
        avg_score=Avg('percentage')
    ).order_by('-avg_score')
    
    # Test turi bo'yicha statistika
    type_stats = test_results.values('test__test_type').annotate(
        count=Count('id'),
        avg_score=Avg('percentage')
    )
    
    # Oylik statistika (oxirgi 6 oy)
    from datetime import timedelta
    from django.db.models.functions import TruncMonth
    monthly_stats = test_results.annotate(
        month=TruncMonth('completed_at')
    ).values('month').annotate(
        count=Count('id'),
        avg_score=Avg('percentage')
    ).order_by('-month')[:6]
    
    # Video statistika
    video_stats = UserVideoProgress.objects.filter(
        user=request.user,
        watched=True
    ).values('video__category__name').annotate(
        count=Count('id')
    )
    
    context = {
        'category_stats': category_stats,
        'type_stats': type_stats,
        'monthly_stats': monthly_stats,
        'video_stats': video_stats,
    }
    return render(request, 'core/statistics.html', context)


@login_required
def export_results(request):
    """Test natijalarini CSV'ga export qilish (faqat tugallangan natijalar)"""
    from django.http import HttpResponse
    import csv
    
    test_results = UserTestResult.objects.filter(
        user=request.user,
        completed_at__isnull=False
    ).select_related('test', 'test__category').order_by('-completed_at')
    
    filename = f"test_natijalari_{request.user.username}_{timezone.now().strftime('%Y%m%d')}.csv"
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    
    # BOM qo'shish (Excel uchun)
    response.write('\ufeff')
    
    writer = csv.writer(response)
    writer.writerow(['Sana', 'Test', 'Kategoriya', 'Ball', 'Foiz', 'To\'g\'ri javoblar', 'Noto\'g\'ri javoblar', 'Holat'])
    
    for result in test_results:
        status = "O'tdi" if result.is_passed() else "O'tmadi"
        writer.writerow([
            result.completed_at.strftime('%d.%m.%Y %H:%M') if result.completed_at else '',
            result.test.title,
            result.test.category.name,
            f"{result.score}/{result.total_questions}",
            f"{result.percentage:.1f}%",
            result.correct_answers,
            result.wrong_answers,
            status
        ])
    
    return response


@login_required
def update_video_progress(request, pk):
    """Video progress yangilash"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        progress_percentage = int(request.POST.get('progress', 0))
        
        progress, created = UserVideoProgress.objects.get_or_create(
            user=request.user,
            video=video
        )
        
        progress.update_progress(progress_percentage)
        
        return JsonResponse({
            'success': True,
            'progress': progress.watch_percentage
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def add_video_note(request, pk):
    """Video eslatma qo'shish"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        note_text = request.POST.get('note_text', '').strip()
        timestamp = int(request.POST.get('timestamp', 0))
        
        if note_text:
            note = VideoNote.objects.create(
                user=request.user,
                video=video,
                note_text=note_text,
                timestamp=timestamp
            )
            
            return JsonResponse({
                'success': True,
                'note': {
                    'id': note.pk,
                    'text': note.note_text,
                    'timestamp': note.timestamp,
                    'timestamp_display': note.get_timestamp_display(),
                    'created_at': note.created_at.strftime('%d.%m.%Y %H:%M')
                }
            })
        
        return JsonResponse({'error': gettext("Eslatma matni bo'sh bo'lishi mumkin emas")}, status=400)
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def delete_video_note(request, note_id):
    """Video eslatma o'chirish"""
    if request.method == 'POST':
        note = get_object_or_404(VideoNote, pk=note_id, user=request.user)
        note.delete()
        
        return JsonResponse({'success': True})
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def test_pause(request, pk):
    """Testni to'xtatish"""
    test = get_object_or_404(Test, pk=pk, is_active=True)
    test_result = get_object_or_404(
        UserTestResult,
        user=request.user,
        test=test,
        completed_at__isnull=True
    )
    
    test_result.pause_test()
    
    return JsonResponse({
        'success': True,
        'is_paused': True,
        'message': gettext("Test to'xtatildi")
    })


@login_required
def test_resume(request, pk):
    """Testni davom ettirish"""
    test = get_object_or_404(Test, pk=pk, is_active=True)
    test_result = get_object_or_404(
        UserTestResult,
        user=request.user,
        test=test,
        completed_at__isnull=True
    )
    
    test_result.resume_test()
    
    return JsonResponse({
        'success': True,
        'is_paused': False,
        'message': gettext('Test davom etmoqda')
    })


@login_required
def test_update_time(request, pk):
    """Test vaqtini yangilash (AJAX)"""
    test = get_object_or_404(Test, pk=pk, is_active=True)
    test_result = get_object_or_404(
        UserTestResult,
        user=request.user,
        test=test,
        completed_at__isnull=True
    )
    
    if request.method == 'POST':
        elapsed_time = int(request.POST.get('elapsed_time', 0))
        timer_seconds_left = request.POST.get('timer_seconds_left')
        
        # Time tracking yangilash
        test_result.time_taken = elapsed_time
        if timer_seconds_left is not None:
            test_result.timer_seconds_left = int(timer_seconds_left)
        test_result.save(update_fields=['time_taken', 'timer_seconds_left'])
        
        return JsonResponse({
            'success': True,
            'elapsed_time': elapsed_time,
            'timer_seconds_left': test_result.timer_seconds_left,
            'is_paused': test_result.is_paused
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def rate_video(request, pk):
    """Video reyting qo'yish"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        
        try:
            rating_value = int(request.POST.get('rating', 0))
        except (ValueError, TypeError):
            return JsonResponse({'error': gettext("Noto'g'ri reyting qiymati")}, status=400)
        
        if rating_value < 1 or rating_value > 5:
            return JsonResponse({'error': gettext("Reyting 1 dan 5 gacha bo'lishi kerak")}, status=400)
        
        rating, created = VideoRating.objects.update_or_create(
            user=request.user,
            video=video,
            defaults={'rating': rating_value}
        )
        
        # Video obyektini refresh qilish - yangi reytinglarni olish uchun
        video.refresh_from_db()
        
        # O'rtacha reyting va jami reytinglarni hisoblash
        from django.db.models import Avg, Count
        rating_stats = VideoRating.objects.filter(video=video).aggregate(
            avg_rating=Avg('rating'),
            total=Count('id')
        )
        
        average_rating = round(rating_stats['avg_rating'], 1) if rating_stats['avg_rating'] else 0
        total_ratings = rating_stats['total'] or 0
        
        return JsonResponse({
            'success': True,
            'rating': rating.rating,
            'average_rating': average_rating,
            'total_ratings': total_ratings
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def add_video_comment(request, pk):
    """Video izoh qo'shish"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        comment_text = request.POST.get('comment_text', '').strip()
        parent_id = request.POST.get('parent_id')
        
        if not comment_text:
            return JsonResponse({'error': gettext("Izoh matni bo'sh bo'lishi mumkin emas")}, status=400)
        
        parent = None
        if parent_id:
            try:
                parent = VideoComment.objects.get(pk=parent_id, video=video)
            except VideoComment.DoesNotExist:
                return JsonResponse({'error': gettext("Noto'g'ri parent izoh")}, status=400)
        
        comment = VideoComment.objects.create(
            user=request.user,
            video=video,
            comment_text=comment_text,
            parent=parent
        )
        
        return JsonResponse({
            'success': True,
            'comment': {
                'id': comment.pk,
                'text': comment.comment_text,
                'user': comment.user.username,
                'user_first_name': comment.user.first_name or comment.user.username,
                'created_at': comment.created_at.strftime('%d.%m.%Y %H:%M'),
                'replies_count': 0,
                'parent_id': parent.pk if parent else None,
            }
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def delete_video_comment(request, comment_id):
    """Video izoh o'chirish"""
    if request.method == 'POST':
        comment = get_object_or_404(VideoComment, pk=comment_id, user=request.user)
        comment.delete()
        
        return JsonResponse({'success': True})
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def create_playlist(request):
    """Playlist yaratish"""
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        description = request.POST.get('description', '').strip()
        is_public = request.POST.get('is_public') == 'true'
        
        if not name:
            return JsonResponse({'error': gettext("Playlist nomi bo'sh bo'lishi mumkin emas")}, status=400)
        
        playlist = VideoPlaylist.objects.create(
            user=request.user,
            name=name,
            description=description,
            is_public=is_public
        )
        
        return JsonResponse({
            'success': True,
            'playlist': {
                'id': playlist.pk,
                'name': playlist.name,
                'description': playlist.description,
                'is_public': playlist.is_public,
            }
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def add_video_to_playlist(request, pk):
    """Videoni playlistga qo'shish"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        playlist_id = request.POST.get('playlist_id')
        
        if not playlist_id:
            return JsonResponse({'error': gettext('Playlist tanlanmagan')}, status=400)
        
        try:
            playlist = VideoPlaylist.objects.get(pk=playlist_id, user=request.user)
        except VideoPlaylist.DoesNotExist:
            return JsonResponse({'error': gettext('Playlist topilmadi')}, status=404)
        
        # Videoni playlistga qo'shish
        playlist_video, created = PlaylistVideo.objects.get_or_create(
            playlist=playlist,
            video=video,
            defaults={'order': playlist.videos_count + 1}
        )
        
        if not created:
            return JsonResponse({'error': gettext('Video allaqachon playlistda')}, status=400)
        
        return JsonResponse({
            'success': True,
            'message': gettext("Video playlistga qo'shildi")
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def remove_video_from_playlist(request, pk):
    """Videoni playlistdan olib tashlash"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        playlist_id = request.POST.get('playlist_id')
        
        if not playlist_id:
            return JsonResponse({'error': gettext('Playlist tanlanmagan')}, status=400)
        
        try:
            playlist = VideoPlaylist.objects.get(pk=playlist_id, user=request.user)
        except VideoPlaylist.DoesNotExist:
            return JsonResponse({'error': gettext('Playlist topilmadi')}, status=404)
        
        PlaylistVideo.objects.filter(playlist=playlist, video=video).delete()
        
        return JsonResponse({
            'success': True,
            'message': gettext('Video playlistdan olib tashlandi')
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def add_video_bookmark(request, pk):
    """Video ichida bookmark qo'yish (vaqt bilan)"""
    if request.method == 'POST':
        video = get_object_or_404(VideoLesson, pk=pk, is_active=True)
        timestamp = int(request.POST.get('timestamp', 0))
        
        # VideoNote ni bookmark sifatida ishlatish (timestamp bilan, lekin note_text bo'sh bo'lishi mumkin)
        # Yoki alohida VideoBookmark model yaratish mumkin, lekin VideoNote allaqachon timestamp bilan
        # Shuning uchun VideoNote ni bookmark sifatida ishlatamiz
        
        note, created = VideoNote.objects.get_or_create(
            user=request.user,
            video=video,
            timestamp=timestamp,
            defaults={'note_text': f'Bookmark at {timestamp}s'}
        )
        
        if not created:
            # Agar allaqachon mavjud bo'lsa, o'chirish (toggle)
            note.delete()
            return JsonResponse({
                'success': True,
                'bookmarked': False,
                'message': gettext('Bookmark olib tashlandi')
            })
        
        return JsonResponse({
            'success': True,
            'bookmarked': True,
            'bookmark': {
                'id': note.pk,
                'timestamp': note.timestamp,
                'timestamp_display': note.get_timestamp_display(),
            },
            'message': gettext("Bookmark qo'shildi")
        })
    
    return JsonResponse({'error': gettext("Noto'g'ri so'rov")}, status=400)


@login_required
def analytics(request):
    """Batafsil tahlillar"""
    # Vaqt oralig'i
    period = request.GET.get('period', 'all')  # all, week, month, year
    
    # Vaqt oralig'ini aniqlash
    now = timezone.now()
    if period == 'week':
        start_date = now - timedelta(days=7)
    elif period == 'month':
        start_date = now - timedelta(days=30)
    elif period == 'year':
        start_date = now - timedelta(days=365)
    else:
        start_date = None
    
    # Test natijalari
    test_results_query = UserTestResult.objects.filter(
        user=request.user,
        completed_at__isnull=False
    )
    if start_date:
        test_results_query = test_results_query.filter(completed_at__gte=start_date)
    
    test_results = test_results_query.select_related('test', 'test__category')
    
    # Asosiy statistika (o'tdi — har testning passing_score bo'yicha)
    test_results_list = list(test_results.select_related('test'))
    total_tests = len(test_results_list)
    avg_score = test_results.aggregate(Avg('percentage'))['percentage__avg'] or 0
    passed_tests = sum(1 for r in test_results_list if r.is_passed())
    failed_tests = total_tests - passed_tests
    
    # Kategoriya bo'yicha natijalar (o'tdi — har testning passing_score bo'yicha)
    category_performance = test_results.values('test__category__name').annotate(
        count=Count('id'),
        avg_score=Avg('percentage'),
        passed=Count('id', filter=Q(percentage__gte=F('test__passing_score'))),
        failed=Count('id', filter=Q(percentage__lt=F('test__passing_score')))
    ).order_by('-avg_score')
    
    # Test turlari bo'yicha natijalar
    test_type_performance = test_results.values('test__test_type').annotate(
        count=Count('id'),
        avg_score=Avg('percentage')
    ).order_by('-avg_score')
    
    # Qiyinlik darajasi bo'yicha natijalar
    difficulty_performance = test_results.values('test__difficulty').annotate(
        count=Count('id'),
        avg_score=Avg('percentage')
    ).order_by('-avg_score')
    
    # Vaqt bo'yicha progress (kunlik)
    from django.db.models.functions import TruncDate
    daily_progress = test_results.annotate(
        day=TruncDate('completed_at')
    ).values('day').annotate(
        count=Count('id'),
        avg_score=Avg('percentage')
    ).order_by('day')[:30]
    
    # Eng yaxshi va eng yomon natijalar
    best_result = test_results.order_by('-percentage').first()
    worst_result = test_results.order_by('percentage').first()
    
    # O'rtacha vaqt (soniya) va o'qilishi oson format
    avg_time_sec = test_results.filter(time_taken__gt=0).aggregate(Avg('time_taken'))['time_taken__avg'] or 0
    avg_time = int(avg_time_sec)
    if avg_time >= 3600:
        avg_time_display = f"{avg_time // 3600} soat {(avg_time % 3600) // 60} d"
    elif avg_time >= 60:
        avg_time_display = f"{avg_time // 60} d"
    else:
        avg_time_display = f"{avg_time} s"
    
    # Video statistikasi (tanlangan davr uchun)
    video_progress_query = UserVideoProgress.objects.filter(user=request.user, watched=True)
    if start_date:
        video_progress_query = video_progress_query.filter(completed_at__gte=start_date)
    total_videos_watched = video_progress_query.count()
    
    # Grafiklar uchun ma'lumotlar
    daily_labels = []
    for item in daily_progress:
        if item['day']:
            # Agar day date object bo'lsa
            if hasattr(item['day'], 'strftime'):
                daily_labels.append(item['day'].strftime('%d.%m'))
            # Agar day string bo'lsa
            elif isinstance(item['day'], str):
                try:
                    from datetime import datetime
                    date_obj = datetime.strptime(item['day'], '%Y-%m-%d').date()
                    daily_labels.append(date_obj.strftime('%d.%m'))
                except:
                    daily_labels.append(str(item['day'])[:5])
            else:
                daily_labels.append(str(item['day'])[:5])
        else:
            daily_labels.append('')
    
    chart_data = {
        'category_labels': [item['test__category__name'] for item in category_performance],
        'category_scores': [round(item['avg_score'], 1) for item in category_performance],
        'category_counts': [item['count'] for item in category_performance],
        'daily_labels': daily_labels,
        'daily_scores': [round(item['avg_score'], 1) for item in daily_progress],
        'daily_counts': [item['count'] for item in daily_progress],
    }
    
    context = {
        'period': period,
        'total_tests': total_tests,
        'avg_score': round(avg_score, 1),
        'passed_tests': passed_tests,
        'failed_tests': failed_tests,
        'total_videos_watched': total_videos_watched,
        'category_performance': category_performance,
        'test_type_performance': test_type_performance,
        'difficulty_performance': difficulty_performance,
        'daily_progress': daily_progress,
        'best_result': best_result,
        'worst_result': worst_result,
        'avg_time': avg_time,
        'avg_time_display': avg_time_display,
        'chart_data': json.dumps(chart_data),
    }
    return render(request, 'core/analytics.html', context)


@login_required
def export_to_excel(request):
    """Test natijalarini Excel'ga export qilish"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        messages.error(request, gettext("Excel export funksiyasi ishlamayapti. Iltimos, openpyxl paketini o'rnating."))
        return redirect('core:profile')
    
    # Test natijalari
    test_results = UserTestResult.objects.filter(
        user=request.user,
        completed_at__isnull=False
    ).select_related('test', 'test__category').order_by('-completed_at')
    
    # Workbook yaratish
    wb = Workbook()
    ws = wb.active
    ws.title = "Test Natijalari"
    
    # Header
    headers = ['Sana', 'Test', 'Kategoriya', 'Ball', 'Foiz', "To'g'ri", "Noto'g'ri", 'Vaqt (soniya)', 'Holat']
    ws.append(headers)
    
    # Header styling
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    
    # Data
    for result in test_results:
        status = "O'tdi" if result.is_passed() else "O'tmadi"
        time_str = f"{result.time_taken // 60}:{result.time_taken % 60:02d}" if result.time_taken else "-"
        ws.append([
            result.completed_at.strftime('%d.%m.%Y %H:%M'),
            result.test.title,
            result.test.category.name,
            f"{result.score}/{result.total_questions}",
            f"{result.percentage:.1f}%",
            result.correct_answers,
            result.wrong_answers,
            time_str,
            status
        ])
    
    # Column width
    column_widths = [18, 40, 20, 12, 10, 10, 10, 15, 10]
    for i, width in enumerate(column_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
    
    # Response
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="test_natijalari_{request.user.username}_{timezone.now().strftime("%Y%m%d")}.xlsx"'
    wb.save(response)
    return response


@login_required
def weekly_summary(request):
    """Haftalik xulosa"""
    now = timezone.now()
    week_start = now - timedelta(days=now.weekday())
    week_start = week_start.replace(hour=0, minute=0, second=0, microsecond=0)
    week_end = week_start + timedelta(days=6, hours=23, minutes=59, seconds=59)
    
    # Test natijalari
    test_results = UserTestResult.objects.filter(
        user=request.user,
        completed_at__gte=week_start,
        completed_at__lte=week_end,
        completed_at__isnull=False
    ).select_related('test', 'test__category')
    
    # Video progress
    video_progress = UserVideoProgress.objects.filter(
        user=request.user,
        completed_at__gte=week_start,
        completed_at__lte=week_end,
        watched=True
    ).select_related('video', 'video__category')
    
    # Statistika
    total_tests = test_results.count()
    avg_score = test_results.aggregate(Avg('percentage'))['percentage__avg'] or 0
    total_videos = video_progress.count()
    study_days = StudyStreak.objects.filter(
        user=request.user,
        date__gte=week_start.date(),
        date__lte=week_end.date()
    ).count()
    
    context = {
        'week_start': week_start,
        'week_end': week_end,
        'test_results': test_results,
        'video_progress': video_progress,
        'total_tests': total_tests,
        'avg_score': round(avg_score, 1),
        'total_videos': total_videos,
        'study_days': study_days,
    }
    return render(request, 'core/weekly_summary.html', context)


@login_required
def monthly_report(request):
    """Oylik hisobot"""
    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_day = monthrange(now.year, now.month)[1]
    month_end = now.replace(day=last_day, hour=23, minute=59, second=59, microsecond=0)
    
    # Test natijalari
    test_results = UserTestResult.objects.filter(
        user=request.user,
        completed_at__gte=month_start,
        completed_at__lte=month_end,
        completed_at__isnull=False
    ).select_related('test', 'test__category')
    
    # Video progress
    video_progress = UserVideoProgress.objects.filter(
        user=request.user,
        completed_at__gte=month_start,
        completed_at__lte=month_end,
        watched=True
    ).select_related('video', 'video__category')
    
    # Kategoriya bo'yicha statistika
    category_stats = test_results.values('test__category__name').annotate(
        count=Count('id'),
        avg_score=Avg('percentage'),
        passed=Count('id', filter=Q(percentage__gte=60))
    ).order_by('-count')
    
    # Statistika
    total_tests = test_results.count()
    avg_score = test_results.aggregate(Avg('percentage'))['percentage__avg'] or 0
    total_videos = video_progress.count()
    study_days = StudyStreak.objects.filter(
        user=request.user,
        date__gte=month_start.date(),
        date__lte=month_end.date()
    ).count()
    
    context = {
        'month_start': month_start,
        'month_end': month_end,
        'test_results': test_results,
        'video_progress': video_progress,
        'category_stats': category_stats,
        'total_tests': total_tests,
        'avg_score': round(avg_score, 1),
        'total_videos': total_videos,
        'study_days': study_days,
    }
    return render(request, 'core/monthly_report.html', context)


@staff_member_required
def admin_toliq_yoriqnoma(request):
    """Admin uchun bitta sahifada to'liq yo'riqnoma — Test, Part, Savol qo'shish."""
    return render(request, 'admin/core/toliq_yoriqnoma.html')


@login_required
def practice_hub(request, skill='reading'):
    """Reading/Writing/Grammar AI mashq sahifasi."""
    from core.services.ai_practice import practice_page_catalog

    skill = (skill or request.GET.get('skill') or 'reading').strip().lower()
    if skill not in ('reading', 'writing', 'grammar'):
        skill = 'reading'

    from core.services.ai_language import get_ai_language
    from core.models import PracticeLabRecord
    catalog = practice_page_catalog(skill, lang=get_ai_language(request))
    draft = PracticeLabRecord.objects.filter(user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DRAFT).first()
    done = PracticeLabRecord.objects.filter(user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DONE).order_by('-created_at')[:30]
    lab_boot = {
        'draft': None if draft is None else {
            'title': draft.title,
            'level': draft.level,
            'mode': draft.mode,
            'label': draft.label,
            'type': draft.practice_type,
            'total': draft.total,
            'answered': sum(1 for value in (draft.state or {}).get('answers', {}).values() if str(value).strip()),
        },
        'history': [
            {
                'id': row.id,
                'title': row.title,
                'label': row.label,
                'level': row.level,
                'mode': row.mode,
                'type': row.practice_type,
                'correct': row.correct,
                'total': row.total,
            }
            for row in done
        ],
    }
    titles = {
        'reading': 'Reading mashqi',
        'writing': 'Writing mashqi',
        'grammar': 'Grammar mashqi',
    }
    template = 'core/practice/grammar.html' if skill == 'grammar' else 'core/practice/mashq.html'
    return render(request, template, {
        'skill': skill,
        'catalog': catalog,
        'lab_boot': lab_boot,
        'page_title': titles.get(skill, 'Mashq'),
    })


@login_required
@require_POST
def practice_generate(request):
    """AJAX: daraja + tur bo'yicha AI mashq yaratish."""
    from core.services.ai_language import get_ai_language
    from core.services.ai_practice import generate_practice, public_practice_payload, trim_practice_payload

    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (TypeError, json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}

    skill = str(body.get('skill') or 'reading').strip().lower()
    if skill not in ('reading', 'writing', 'grammar'):
        skill = 'reading'
    level = str(body.get('level') or ('B2' if skill == 'grammar' else 'B1')).strip()
    practice_type = str(body.get('practice_type') or body.get('type') or body.get('area') or '').strip()
    lang = get_ai_language(request)
    seed = str(body.get('seed') or body.get('nonce') or '').strip() or str(time.time_ns())
    prev = request.session.get('practice_payload') if isinstance(request.session.get('practice_payload'), dict) else {}
    avoid_fingerprint = ''
    if prev and str(prev.get('skill') or '') == skill:
        from core.services.ai_practice import _practice_fingerprint
        avoid_fingerprint = _practice_fingerprint(prev)

    from core.services.ai_practice import normalize_level, normalize_reading_type, normalize_writing_focus
    if skill == 'writing':
        kind = normalize_writing_focus(practice_type)
        level_key = normalize_level(level)
    elif skill == 'grammar':
        from core.services.grammar_practice import normalize_grammar_area, normalize_grammar_level, normalize_grammar_type
        level_key = normalize_grammar_level(level)
        kind = (
            normalize_grammar_area(practice_type)
            if practice_type.replace('-', '_').replace(' ', '_') in (
                'better_sentences', 'complex', 'verb_control', 'articles_nouns', 'fix_grammar', 'ielts_writing'
            ) or practice_type in (
                'better_sentences', 'complex', 'verb_control', 'articles_nouns', 'fix_grammar', 'ielts_writing'
            )
            else normalize_grammar_type(practice_type)
        )
    else:
        kind = normalize_reading_type(practice_type)
        level_key = normalize_level(level)
    recent_key = f"{skill}|{level_key}|{kind}"
    recent = request.session.get('practice_recent')
    if not isinstance(recent, dict):
        recent = {}
    seen = recent.get(recent_key) if isinstance(recent.get(recent_key), list) else []

    try:
        asked_count = int(body.get('count') or 0)
    except (TypeError, ValueError):
        asked_count = 0

    try:
        payload = generate_practice(
            skill=skill,
            level=level,
            practice_type=practice_type,
            lang=lang,
            seed=seed,
            avoid_fingerprint=avoid_fingerprint,
            avoid_titles=seen,
            count=asked_count or None,
        )
    except Exception as exc:
        from core.services import ai_practice as _ap
        seed2 = seed + ':err'
        if skill == 'grammar':
            from core.services.grammar_practice import _local_grammar, normalize_grammar_level
            payload = _local_grammar(
                normalize_grammar_level(level),
                practice_type or 'better_sentences',
                lang,
                count=asked_count or 5,
                seed=seed2,
            )
        elif skill == 'writing':
            variant = _ap._variant_index(
                seed2,
                level=_ap.normalize_level(level),
                practice_type=_ap.normalize_writing_focus(practice_type),
            )
            payload = _ap._freshen_writing_payload(
                _ap._local_writing(
                    _ap.normalize_level(level),
                    _ap.normalize_writing_focus(practice_type),
                    lang,
                    variant=variant,
                ),
                seed2,
            )
        else:
            variant = _ap._variant_index(
                seed2,
                level=_ap.normalize_level(level),
                practice_type=_ap.normalize_reading_type(practice_type),
            )
            payload = _ap._freshen_reading_payload(
                _ap._local_reading(
                    _ap.normalize_level(level),
                    _ap.normalize_reading_type(practice_type),
                    lang,
                    variant=variant,
                ),
                seed2,
            )
        payload = dict(payload)
        payload['provider_name'] = 'local'
        payload['raw_errors'] = [str(exc)[:180]]

    fresh_title = str(payload.get('title') or payload.get('task') or '').strip()
    if fresh_title:
        kept = [item for item in seen if str(item).strip() != fresh_title]
        recent[recent_key] = (kept + [fresh_title])[-8:]
        request.session['practice_recent'] = recent

    try:
        asked = int(body.get('count') or 0)
    except (TypeError, ValueError):
        asked = 0
    payload = trim_practice_payload(payload, skill, asked)
    # To'liq payload sessionda; clientga correct bermaymiz
    request.session['practice_payload'] = payload
    request.session.modified = True
    return JsonResponse({'ok': True, 'data': public_practice_payload(payload)})


@login_required
@require_POST
def practice_check(request):
    """AJAX: foydalanuvchi javoblarini tekshirish (sessiondagi payload bo'yicha)."""
    from core.services.ai_practice import check_practice_answers, locate_practice_evidence

    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (TypeError, json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}

    payload = request.session.get('practice_payload') or {}
    if not isinstance(payload, dict) or not payload:
        return JsonResponse(
            {'ok': False, 'error': 'Avval mashq yarating.'},
            status=400,
        )

    answers = body.get('answers') or {}
    if not isinstance(answers, dict):
        answers = {}
    answers = {str(k): v for k, v in answers.items()}
    action = str(body.get('action') or 'submit').strip().lower()
    only = str(body.get('only') or '').strip()
    from core.services.ai_language import get_ai_language, t
    lang = get_ai_language(request)

    if action == 'hint':
        if not only:
            return JsonResponse({'ok': False, 'error': 'Savol tanlanmagan.'}, status=400)
        skill_name = str(payload.get('skill') or 'reading').strip().lower()
        rows = payload.get('questions') if skill_name == 'reading' else payload.get('exercises')
        rows = rows if isinstance(rows, list) else []
        row = next((item for item in rows if isinstance(item, dict) and str(item.get('id')) == only), None)
        if row is None:
            return JsonResponse({'ok': False, 'error': 'Savol topilmadi.'}, status=404)
        try:
            level = int(body.get('level') or 1)
        except (TypeError, ValueError):
            level = 1
        level = min(3, max(1, level))
        hint = str(row.get('hint') or '').strip()
        expected = str(row.get('correct') or row.get('model') or '').strip().lower()
        if hint and expected and hint.strip().lower() == expected:
            hint = ''
        letter = ''
        where = ''
        if skill_name == 'grammar':
            target = str(row.get('target') or row.get('code') or '').strip()
            text = {
                1: t(lang, f'Diqqatni {target or "struktura"}ga qarating.', f'Сфокусируйтесь на {target or "структуре"}.'),
                2: hint or t(lang, 'Maqsadli strukturani tekshiring — shakl va bog‘lanish.', 'Проверьте целевую структуру — форму и связь.'),
                3: t(lang, 'Javobni ochishdan oldin, xato joyini belgilab, to‘liq jumla yozing.', 'Перед открытием ответа отметьте ошибку и напишите полное предложение.'),
            }[level]
            return JsonResponse({'ok': True, 'result': {'id': row.get('id'), 'level': level, 'text': text, 'paragraph': ''}})
        letter, _snippet = locate_practice_evidence(str(payload.get('passage') or ''), row)
        if letter:
            where = t(
                lang,
                f'Dalil {letter} bandida. O‘xshash so‘z har doim ham mos emas.',
                f'Доказательство в абзаце {letter}. Похожие слова не всегда означают совпадение.',
            )
        text = {
            1: where or t(lang, 'Shu fikrni bitta banddan qidiring. O‘xshash so‘z har doim ham mos emas.', 'Ищите эту мысль в одном абзаце. Похожие слова не всегда означают совпадение.'),
            2: hint or t(lang, 'Gap matnga zidmi yoki bu haqda umuman yozilmaganmi — shuni ajrating.', 'Определите: текст противоречит фразе или просто не говорит об этом.'),
            3: t(lang, 'Javobni ochishdan oldin, dalil bo‘ladigan gapni barmoq bilan ko‘rsating.', 'Перед ответом укажите предложение, которое служит доказательством.'),
        }[level]
        return JsonResponse({'ok': True, 'result': {'id': row.get('id'), 'level': level, 'text': text, 'paragraph': letter}})

    if action == 'probe':
        if not only:
            return JsonResponse({'ok': False, 'error': 'Savol tanlanmagan.'}, status=400)
        graded = check_practice_answers(payload, answers, only=only)
        item = graded['items'][0] if graded['items'] else None
        if item is None:
            return JsonResponse({'ok': False, 'error': 'Savol topilmadi.'}, status=404)
        return JsonResponse({'ok': True, 'result': {
            'id': item['id'],
            'is_correct': item['is_correct'],
            'answered': item['answered'],
        }})

    if action == 'reveal':
        if not only:
            return JsonResponse({'ok': False, 'error': 'Savol tanlanmagan.'}, status=400)
        graded = check_practice_answers(payload, answers, only=only)
        item = graded['items'][0] if graded['items'] else None
        if item is None:
            return JsonResponse({'ok': False, 'error': 'Savol topilmadi.'}, status=404)
        return JsonResponse({'ok': True, 'result': item})

    result = check_practice_answers(payload, answers)
    return JsonResponse({'ok': True, 'result': result})


def _lab_client_state(body):
    raw = body.get('state') if isinstance(body.get('state'), dict) else {}
    answers = raw.get('answers') if isinstance(raw.get('answers'), dict) else {}
    answers = {str(key)[:12]: str(value)[:4000] for key, value in list(answers.items())[:40]}
    flags = raw.get('flags') if isinstance(raw.get('flags'), dict) else {}
    flags = {str(key)[:12]: bool(value) for key, value in list(flags.items())[:40]}
    marks = []
    for mark in raw.get('marks') if isinstance(raw.get('marks'), list) else []:
        if not isinstance(mark, dict) or len(marks) >= 40:
            continue
        try:
            start = int(mark.get('start') or 0)
            end = int(mark.get('end') or 0)
        except (TypeError, ValueError):
            continue
        marks.append({
            'para': str(mark.get('para') or 'A')[:2],
            'start': max(0, start),
            'end': max(0, end),
            'note': str(mark.get('note') or '')[:500],
        })
    try:
        font = int(raw.get('font') or 18)
    except (TypeError, ValueError):
        font = 18
    try:
        active = int(raw.get('active') or 0)
    except (TypeError, ValueError):
        active = 0
    try:
        remain = int(raw.get('remain') or 0)
    except (TypeError, ValueError):
        remain = 0
    selected = raw.get('selectedWords') if isinstance(raw.get('selectedWords'), dict) else {}
    selected_words = {}
    for key, value in list(selected.items())[:40]:
        if isinstance(value, dict):
            selected_words[str(key)[:12]] = {
                str(word)[:40]: bool(on)
                for word, on in list(value.items())[:40]
            }
        elif isinstance(value, list):
            selected_words[str(key)[:12]] = {str(word)[:40]: True for word in value[:40]}
    return {
        'answers': answers,
        'flags': flags,
        'marks': marks,
        'font': min(26, max(16, font)),
        'active': max(0, active),
        'remain': max(0, remain),
        'selectedWords': selected_words,
    }


def _lab_meta(payload):
    skill = str((payload or {}).get('skill') or 'reading').strip().lower()
    rows = payload.get('questions') if skill == 'reading' else payload.get('exercises')
    rows = rows if isinstance(rows, list) else []
    return {
        'skill': skill if skill in ('reading', 'writing', 'grammar') else 'reading',
        'level': str(payload.get('level') or '')[:8],
        'practice_type': str(payload.get('practice_type') or '')[:40],
        'title': str(payload.get('title') or payload.get('task') or '')[:240],
        'label': str(payload.get('practice_label') or '')[:120],
        'total': len(rows),
    }


@login_required
@require_POST
def practice_lab(request):
    """Qoralama, davom ettirish va tugallangan mashqni shu hisobda saqlash."""
    from core.models import PracticeLabRecord
    from core.services.ai_practice import check_practice_answers, public_practice_payload

    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (TypeError, json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    action = str(body.get('action') or '').strip().lower()
    skill = str(body.get('skill') or 'reading').strip().lower()
    if skill not in ('reading', 'writing', 'grammar'):
        skill = 'reading'
    state = _lab_client_state(body)

    if action == 'park':
        payload = request.session.get('practice_payload') or {}
        if not isinstance(payload, dict) or not payload:
            return JsonResponse({'ok': False, 'error': 'Avval mashq yarating.'}, status=400)
        meta = _lab_meta(payload)
        # Payload skilli asosiy manba; body skill bilan moslashtiramiz.
        skill = meta.get('skill') or skill
        if skill not in ('reading', 'writing', 'grammar'):
            skill = 'reading'
        mode = str(body.get('mode') or 'practice')[:16]
        drafts = list(
            PracticeLabRecord.objects.filter(
                user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DRAFT,
            ).order_by('-updated_at')
        )
        for extra in drafts[1:]:
            extra.delete()
        defaults = {
            **meta,
            'skill': skill,
            'mode': mode,
            'public': public_practice_payload(payload),
            'secret': payload,
            'state': state,
            'result': {},
            'correct': 0,
        }
        if drafts:
            for key, value in defaults.items():
                setattr(drafts[0], key, value)
            drafts[0].save()
        else:
            PracticeLabRecord.objects.create(
                user=request.user,
                kind=PracticeLabRecord.KIND_DRAFT,
                **defaults,
            )
        return JsonResponse({'ok': True})

    if action == 'resume':
        drafts = list(
            PracticeLabRecord.objects.filter(
                user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DRAFT,
            ).order_by('-updated_at')
        )
        for extra in drafts[1:]:
            extra.delete()
        draft = drafts[0] if drafts else None
        secret = draft.secret if draft else None
        if not isinstance(secret, dict) or not secret:
            return JsonResponse({'ok': False, 'error': 'Saqlangan mashq topilmadi.'}, status=404)
        request.session['practice_payload'] = secret
        request.session.modified = True
        return JsonResponse({'ok': True, 'data': {
            'payload': public_practice_payload(secret),
            'state': draft.state or {},
            'mode': draft.mode,
            'type': draft.practice_type,
            'level': draft.level,
        }})

    if action == 'discard':
        PracticeLabRecord.objects.filter(
            user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DRAFT,
        ).delete()
        return JsonResponse({'ok': True})

    if action == 'finish':
        payload = request.session.get('practice_payload') or {}
        if not isinstance(payload, dict) or not payload:
            return JsonResponse({'ok': False, 'error': 'Avval mashq yarating.'}, status=400)
        answers = {str(key): value for key, value in state['answers'].items()}
        graded = check_practice_answers(payload, answers)
        meta = _lab_meta(payload)
        mode = str(body.get('mode') or 'practice')[:16]
        record = PracticeLabRecord.objects.create(
            user=request.user,
            kind=PracticeLabRecord.KIND_DONE,
            mode=mode,
            public=public_practice_payload(payload),
            secret={},
            state=state,
            result=graded,
            correct=graded.get('correct') or 0,
            **meta,
        )
        PracticeLabRecord.objects.filter(
            user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DRAFT,
        ).delete()
        older = list(
            PracticeLabRecord.objects.filter(
                user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DONE,
            ).order_by('-created_at').values_list('id', flat=True)[30:]
        )
        if older:
            PracticeLabRecord.objects.filter(id__in=older).delete()
        StudyStreak.update_streak(request.user)
        return JsonResponse({'ok': True, 'id': record.id, 'result': graded})

    if action == 'open':
        try:
            record_id = int(body.get('id') or 0)
        except (TypeError, ValueError):
            record_id = 0
        record = PracticeLabRecord.objects.filter(
            user=request.user, skill=skill, kind=PracticeLabRecord.KIND_DONE, id=record_id,
        ).first()
        if record is None:
            return JsonResponse({'ok': False, 'error': 'Mashq topilmadi.'}, status=404)
        return JsonResponse({'ok': True, 'data': {
            'payload': record.public or {},
            'result': record.result or {},
            'state': record.state or {},
            'mode': record.mode,
            'type': record.practice_type,
            'level': record.level,
        }})

    return JsonResponse({'ok': False, 'error': 'Noma’lum amal.'}, status=400)
