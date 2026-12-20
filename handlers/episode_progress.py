"""Private, explicit continuation based on confirmed delivery, never playback."""

import hashlib
import html
import logging

from telebot.types import InlineKeyboardMarkup

import db_manager as db
from season_queue import QueueStore
from . import season_delivery as seasons
from .button_styles import STYLE_PRIMARY, inline_button

logger = logging.getLogger(__name__)


def _button(keyboard, label, action, video_id):
    keyboard.add(inline_button(label, STYLE_PRIMARY,
                               callback_data=f"{action}::{video_id}"), row_width=1)


def _next_number(rows, last):
    if not last:
        return None
    previous = next(row for row in rows if row['id'] == last['video_id'])
    return int(previous['metadata']['episode_number']) + 1


def _target_episode(rows, last, quality):
    number = _next_number(rows, last)
    return next((row for row in seasons._ordered_episodes(rows, quality)
                 if int(row['metadata']['episode_number']) == number), None)


def _delivery_context(user_id, rows):
    last = db.get_last_confirmed_episode(user_id, [row['id'] for row in rows])
    previous = next((row for row in rows if last and row['id'] == last['video_id']), None)
    return last, previous, db.get_delivery_quality(user_id)


def _selected_quality(previous, preference):
    if preference is not None:
        return preference
    return seasons._quality(previous) if previous else ''


def _continuation_options(rows, last, quality):
    keyboard = InlineKeyboardMarkup(row_width=1)
    if not last:
        return keyboard, "لا توجد حلقة مؤكدة الإرسال لهذا الموسم بعد. اختر حلقة من المكتبة أولاً.\n"
    previous = next(row for row in rows if row['id'] == last['video_id'])
    number = int(previous['metadata']['episode_number'])
    text = f"آخر حلقة أرسلتها: {number} · {html.escape(seasons._quality(previous)[:40] or 'غير محددة')}\n"
    _button(keyboard, "📨 إعادة إرسال آخر حلقة", "episode_last", previous['id'])
    target = _target_episode(rows, last, quality)
    if target:
        _button(keyboard, f"▶️ الحلقة التالية: {number + 1} · {quality[:40] or 'غير محددة'}",
                "episode_next", target['id'])
    else:
        text += f"الحلقة {number + 1} غير متاحة بالجودة المحددة في هذا الموسم.\n"
    return keyboard, text


def _show_progress(bot, call, rows):
    last, previous, preference = _delivery_context(call.from_user.id, rows)
    keyboard, text = _continuation_options(rows, last, _selected_quality(previous, preference))
    title = html.escape(str(rows[0]['metadata']['series_name'])[:150])
    season = seasons.season_identity(rows[0])[1]
    edition = html.escape(str(rows[0]['metadata'].get('status') or '')[:40])
    season_label = f"الموسم {season}" if season else "جميع الحلقات"
    preference_label = html.escape(preference[:40] or 'غير محددة') if preference is not None else 'حسب آخر إرسال'
    text = f"📺 <b>{title}</b> — {season_label} · {edition}\n{text}الجودة المفضلة: {preference_label}\n"
    for quality, video_id in sorted({seasons._quality(row): row['id'] for row in rows}.items()):
        _button(keyboard, f"💾 تفضيل {quality[:40] or 'جودة غير محددة'}", "episode_quality", video_id)
    _button(keyboard, "↩️ إلغاء تفضيل الجودة", "episode_reset", rows[0]['id'])
    _button(keyboard, "🔄 تحديث الاستكمال", "episode_progress", rows[0]['id'])
    bot.send_message(call.message.chat.id, text + "هذا سجل إرسال، ولا يثبت تشغيل الحلقة أو مشاهدتها.",
                     reply_markup=keyboard, parse_mode="HTML")


def _enqueue_episode(bot, call, target, last):
    request = dict(chat_id=call.message.chat.id, user_id=call.from_user.id,
                   progress_message_id=call.message.message_id,
                   title=str(target['metadata']['series_name']), quality=seasons._quality(target),
                   missing=0, pace=1.1)
    # One action against the same confirmed position can enqueue only once,
    # even if the first job finishes between two concurrent callback requests.
    identity = f"{call.from_user.id}:{target['id']}:{last['confirmed_sent_at']}:{call.data.split('::')[0]}"
    request['dedupe_key'] = hashlib.sha256(identity.encode()).hexdigest()
    store = QueueStore()
    try:
        job = store.enqueue(request, [target])
    except Exception as exc:
        logger.warning("Episode enqueue unconfirmed: %s", type(exc).__name__)
        bot.answer_callback_query(call.id, "لم يتأكد حفظ الطلب. راجع التقدم قبل إعادة المحاولة.", show_alert=True)
        seasons.update_progress(bot, store.active_for(request))
        return
    if job is None:
        bot.answer_callback_query(call.id, "يوجد طلب جارٍ أو سبق حفظ هذا الاختيار. حدّث الاستكمال.", show_alert=True)
        seasons.update_progress(bot, store.active_for(request))
        return
    from worker_wake import wake_season_worker
    wake_season_worker()
    bot.answer_callback_query(call.id, "تم حفظ طلب الحلقة؛ التقدم يتغير بعد تأكيد الإرسال فقط.")
    seasons.update_progress(bot, store.get(job['id']))


def _send_episode(bot, call, rows, selection):
    action, selected_id = selection
    last, previous, preference = _delivery_context(call.from_user.id, rows)
    quality = _selected_quality(previous, preference)
    target = previous if action == 'episode_last' else _target_episode(rows, last, quality)
    if not target or target['id'] != selected_id:
        bot.answer_callback_query(call.id, "هذا الاختيار قديم أو الحلقة غير متاحة. حدّث خيارات الاستكمال.", show_alert=True)
        return
    _enqueue_episode(bot, call, target, last)


def dispatch(bot, call, action, video_id):
    """Use the Telegram actor's private history only; callback IDs never select a user."""
    chat = getattr(getattr(call, 'message', None), 'chat', None)
    if not chat or chat.type != 'private' or chat.id != call.from_user.id:
        bot.answer_callback_query(call.id, "خيارات الاستكمال والجودة متاحة في الخاص فقط.", show_alert=True)
        return
    if not video_id.isascii() or not video_id.isdecimal() or not 0 < int(video_id) <= 2147483647:
        bot.answer_callback_query(call.id, "بيانات الحلقة غير صالحة.", show_alert=True)
        return
    try:
        rows = seasons._season_rows(int(video_id))
        if not rows:
            bot.answer_callback_query(call.id, "الموسم غير متاح أو بياناته غير مكتملة.", show_alert=True)
            return
        if action in ('episode_next', 'episode_last'):
            _send_episode(bot, call, rows, (action, int(video_id)))
            return
        if action in ('episode_quality', 'episode_reset'):
            seed = next(row for row in rows if row['id'] == int(video_id))
            quality = seasons._quality(seed) if action == 'episode_quality' else None
            if db.set_delivery_quality(call.from_user.id, quality) is not True:
                bot.answer_callback_query(call.id, "لم يتأكد حفظ التفضيل. أعد فتح الخيارات.", show_alert=True)
                return
        bot.answer_callback_query(call.id)
        _show_progress(bot, call, rows)
    except Exception as exc:
        logger.warning("Episode options unavailable: %s", type(exc).__name__)
        bot.send_message(chat.id, "تعذّر قراءة أو حفظ خيارات الاستكمال حالياً. لم نعد إرسال أي حلقة.")
