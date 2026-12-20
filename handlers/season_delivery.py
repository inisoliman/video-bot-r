"""Quality-specific, ordered episode delivery using the existing archive metadata."""

import html
import logging
import re

from telebot.types import InlineKeyboardMarkup

import db_manager as db
from season_queue import QueueStore
from .button_styles import STYLE_DANGER, STYLE_PRIMARY, STYLE_SUCCESS, inline_button

logger = logging.getLogger(__name__)


def _positive_integer(number):
    text = str(number)
    return int(text) if text.isdecimal() and int(text) > 0 else None


def canonical_series_name(name):
    """Remove a repeated episode marker or media suffix from legacy titles."""
    title = str(name or '').strip()
    title = re.sub(r'\.(?:mp4|mkv|avi|mov|webm)$', '', title, flags=re.IGNORECASE)
    title = re.sub(r'\s*[/|_-]*\s*(?:e|episode|الحلقة)\s*0*\d+$', '', title,
                   flags=re.IGNORECASE)
    return title.strip(' /|_-').strip()


def season_identity(video):
    metadata = video.get('metadata') or {}
    if not isinstance(metadata, dict):
        return None
    name = canonical_series_name(metadata.get('series_name')).lower()
    episode = _positive_integer(metadata.get('episode_number'))
    season = metadata.get('season_number')
    if not name or episode is None or (season is not None and _positive_integer(season) is None):
        return None
    return (name, _positive_integer(season),
            video.get('category_id'), metadata.get('status') or '')


def _quality(video):
    return str(video['metadata'].get('quality_resolution') or '').strip().upper().replace('P', 'p')


def add_season_buttons(keyboard, videos):
    seen = set()
    for video in videos:
        identity = season_identity(video)
        if identity is None or identity in seen:
            continue
        seen.add(identity)
        name = canonical_series_name(video['metadata']['series_name'])[:45]
        label = f"الموسم {identity[1]} كامل" if identity[1] else "جميع الحلقات"
        keyboard.add(inline_button(f"📺 {name} — {label}", STYLE_SUCCESS,
                                   callback_data=f"season::{video['id']}"), row_width=1)
        keyboard.add(inline_button(f"▶️ {name} — استكمال وجودة مفضلة", STYLE_PRIMARY,
                                   callback_data=f"episode_progress::{video['id']}"), row_width=1)
        keyboard.add(inline_button(f"🔔 تابع {name} — تنبيه خاص للحلقات الجديدة", STYLE_PRIMARY,
                                   callback_data=f"follow_series::{video['id']}"), row_width=1)


def _season_rows(video_id):
    rows = db.get_series_videos(video_id)
    seed = next((row for row in rows if row['id'] == video_id), None)
    identity = season_identity(seed) if seed else None
    if identity is None:
        return []
    return [row for row in rows if season_identity(row) == identity]


def _ordered_episodes(rows, quality):
    episodes = {}
    # Newest archive row wins if the same episode/quality was uploaded twice.
    for row in sorted(rows, key=lambda row: row['id'], reverse=True):
        if _quality(row) == quality:
            episodes.setdefault(int(row['metadata']['episode_number']), row)
    return [episodes[number] for number in sorted(episodes)]


def show_quality_choices(bot, call, video_id):
    rows = _season_rows(video_id)
    if not rows:
        bot.answer_callback_query(call.id, "لا توجد حلقات معرّفة لهذا الموسم.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(row_width=1)
    qualities = {_quality(row): row['id'] for row in rows}
    for quality, representative in sorted(qualities.items()):
        count = len(_ordered_episodes(rows, quality))
        keyboard.add(inline_button(f"📺 {quality or 'جودة غير محددة'} · {count} حلقة",
                                   STYLE_SUCCESS, callback_data=f"season_send::{representative}"))
    bot.answer_callback_query(call.id)
    title = html.escape(str(rows[0]['metadata']['series_name'])[:150])
    season = season_identity(rows[0])[1]
    label = f"الموسم {season}" if season else "جميع الحلقات"
    bot.send_message(call.message.chat.id,
                     f"📺 <b>{title}</b> — {label}\nاختر الجودة لإرسال الحلقات بالترتيب.\n"
                     "العدد بجوار كل جودة هو عدد الحلقات المتاحة بها فقط.",
                     reply_markup=keyboard, parse_mode='HTML')


def update_progress(bot, job):
    """Render persisted counts; a notice failure never changes queue state."""
    if job is None:
        return
    labels = {'queued': '⏳ في الطابور / انتظار الموعد', 'running': '⏳ جارٍ الإرسال',
              'completed': '✅ اكتمل الإرسال', 'cancelled': '⏹ تم إيقاف الإرسال',
              'failed': '⚠️ توقف الإرسال بسبب رفض Telegram',
              'uncertain': '⚠️ توقف الإرسال: نتيجة حلقة غير مؤكدة؛ لن تُعاد تلقائياً'}
    label = '⏹ طُلب الإيقاف؛ قد تكتمل الحلقة الجاري إرسالها' if (
        job['stop_requested'] and job['status'] == 'running') else labels[job['status']]
    text = (f"📺 <b>{html.escape(job['title'][:150])}</b> — {html.escape(job['quality'] or 'غير محددة')}\n"
            f"{label}\nالإرسال المؤكد: {job['sent_count']}/{job['total']}\n"
            f"حلقات متاحة بجودات أخرى وغير متاحة بهذه الجودة: {job['missing']}.")
    keyboard = InlineKeyboardMarkup(row_width=1)
    keyboard.add(inline_button('🔄 تحديث التقدم', STYLE_PRIMARY,
                               callback_data=f"season_status::{job['id']}"))
    if job['chat_id'] == job['user_id'] and job.get('seed_video_id'):
        keyboard.add(inline_button('▶️ استكمال وجودة مفضلة', STYLE_PRIMARY,
                                   callback_data=f"episode_progress::{job['seed_video_id']}"))
    if job['status'] in ('queued', 'running') and not job['stop_requested']:
        keyboard.add(inline_button('⏹ إيقاف الإرسال', STYLE_DANGER,
                                   callback_data=f"season_stop::{job['id']}"))
    try:
        bot.edit_message_text(text=text, chat_id=job['chat_id'], message_id=job['progress_message_id'],
                              reply_markup=keyboard, parse_mode='HTML')
    except Exception as error:
        logger.warning('Season progress notice failed: %s', type(error).__name__)


def start_season_delivery(bot, call, video_id):
    rows = _season_rows(video_id)
    selected = next((row for row in rows if row['id'] == video_id), None)
    if selected is None:
        bot.answer_callback_query(call.id, "لم تعد هذه الجودة متاحة. اختر الموسم من جديد.", show_alert=True)
        return
    episodes = _ordered_episodes(rows, _quality(selected))
    request = dict(chat_id=call.message.chat.id, user_id=call.from_user.id,
                   progress_message_id=call.message.message_id,
                   title=str(selected['metadata']['series_name']), quality=_quality(selected),
                   missing=len({int(row['metadata']['episode_number']) for row in rows}) - len(episodes),
                   pace=1.1 if call.message.chat.type == 'private' else 3.1)
    store = QueueStore()
    try:
        job = store.enqueue(request, episodes)
    except Exception as error:
        # A lost commit response may mean the request exists. Never enqueue a retry here.
        logger.warning('Season enqueue unconfirmed: %s', type(error).__name__)
        bot.answer_callback_query(call.id, 'لم يتأكد حفظ الطلب؛ لا تعِد الضغط قبل مراجعة التقدم.', show_alert=True)
        update_progress(bot, store.active_for(request))
        return
    if job is None:
        bot.answer_callback_query(call.id, 'يوجد طلب إرسال موسم بالفعل في هذه المحادثة.', show_alert=True)
        update_progress(bot, store.active_for(request))
        return
    from worker_wake import wake_season_worker
    wake_season_worker()
    bot.answer_callback_query(call.id, 'تم حفظ طلب الإرسال.')
    update_progress(bot, store.get(job['id']))


def queue_control(bot, call, action, job_id):
    """Only the requester in the original chat may inspect or stop this request."""
    store = QueueStore()
    job = store.get(job_id)
    if job is None or job['user_id'] != call.from_user.id or job['chat_id'] != call.message.chat.id:
        bot.answer_callback_query(call.id, 'هذا الطلب ليس لك في هذه المحادثة.', show_alert=True)
        return
    if action == 'season_stop':
        store.cancel(job_id, dict(user_id=call.from_user.id, chat_id=call.message.chat.id))
    bot.answer_callback_query(call.id)
    update_progress(bot, store.get(job_id))


def dispatch(bot, call, action, video_id):
    if (not str(video_id).isascii() or not str(video_id).isdecimal()
            or not 0 < int(video_id) <= 2147483647):
        bot.answer_callback_query(call.id, "بيانات الموسم غير صالحة.", show_alert=True)
        return
    if action == 'season':
        show_quality_choices(bot, call, int(video_id))
    elif action in ('season_stop', 'season_status'):
        queue_control(bot, call, action, int(video_id))
    elif action == 'season_send':
        start_season_delivery(bot, call, int(video_id))
