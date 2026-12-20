"""Opt-in private text notifications; no automatic video delivery."""

import html
import logging
import threading

from telebot import apihelper
from telebot.types import InlineKeyboardMarkup

import db_manager as db
from series_follow import FollowSession, FollowStore, series_identity
from .button_styles import STYLE_DANGER, STYLE_PRIMARY, inline_button
from .telegram_rate_limit import retry_after_seconds
from worker_wake import _EVENTS, wait_timeout

logger = logging.getLogger(__name__)
_START_LOCK = threading.Lock()
_THREAD = None


def _stop_button(follow_id):
    return inline_button('🔕 إلغاء متابعة المسلسل', STYLE_DANGER,
                         callback_data=f'follow_stop::{follow_id}')


def dispatch(bot, call, action, selection):
    """Private actor is the only owner; cancellation never requires channel membership."""
    chat = getattr(getattr(call, 'message', None), 'chat', None)
    if not chat or chat.type != 'private' or chat.id != call.from_user.id:
        bot.answer_callback_query(call.id, 'المتابعة والتنبيهات متاحة في الخاص فقط.', show_alert=True)
        return
    if not selection.isascii() or not selection.isdecimal() or not 0 < int(selection) <= 2147483647:
        bot.answer_callback_query(call.id, 'بيانات المتابعة غير صالحة.', show_alert=True)
        return
    try:
        store = FollowStore()
        if action == 'follow_stop':
            stopped = store.disable(call.from_user.id, int(selection))
            bot.answer_callback_query(call.id, 'تم إلغاء المتابعة.' if stopped else 'المتابعة غير متاحة.', show_alert=True)
        else:
            _enable(bot, call, store, int(selection))
    except Exception as error:
        logger.warning('Series consent unconfirmed: %s', type(error).__name__)
        bot.answer_callback_query(call.id, 'تعذّر تأكيد حفظ المتابعة. أعد فتح الخيارات وحاول مجدداً.', show_alert=True)


def _enable(bot, call, store, video_id):
    video = db.get_video_by_id(video_id)
    if not video or series_identity(video) is None:
        bot.answer_callback_query(call.id, 'المسلسل غير متاح أو بياناته غير مكتملة.', show_alert=True)
        return
    follow_id = store.enable(call.from_user.id, video)
    keyboard = InlineKeyboardMarkup(row_width=1)
    keyboard.add(_stop_button(follow_id))
    bot.answer_callback_query(call.id, 'تم حفظ المتابعة.')
    try:
        bot.send_message(call.from_user.id,
                         '🔔 ستصلك تنبيهات خاصة للحلقات التي تضاف لاحقاً، عبر مواسم هذا المسلسل '
                         'داخل التصنيف ونسخة اللغة نفسها. لا تُرسل الفيديوهات تلقائياً. '
                         'يمكنك الإلغاء من الزر أدناه، أو إعادة فتح هذا الاختيار لإظهار زر الإلغاء.', reply_markup=keyboard)
    except Exception as error:
        # Consent is committed; failure to display controls must not negate it.
        logger.warning('Series follow controls unavailable: %s', type(error).__name__)


def _notice_keyboard(notice):
    keyboard = InlineKeyboardMarkup(row_width=1)
    keyboard.add(inline_button('📺 فتح الموسم واختيار الجودة', STYLE_PRIMARY,
                               callback_data=f"season::{notice['video_id']}"))
    keyboard.add(_stop_button(notice['follow_id']))
    return keyboard


class FollowWorker:
    """Durable intent and explicit outcomes; ambiguous messages are not retried."""

    def __init__(self, bot, store=None):
        self.bot = bot
        self.store = store if store is not None else FollowStore()

    def run_once(self):
        """One serialized notification per pass, gated by consent and subscription."""
        from .helpers import check_subscription
        with self.store.poll_session() as session:
            if session is None:
                return False, None
            notice = session.prepare()
            next_due = session.next_due_at if isinstance(session, FollowSession) else None
            if notice is None or not check_subscription(self.bot, notice['user_id'])[0]:
                return bool(notice), next_due
            if apihelper.RETRY_ON_ERROR:
                return True, next_due
            if session.begin_send(notice):
                self._send(session, notice)
                if callable(getattr(type(session), 'next_deadline', None)):
                    next_due = session.next_deadline()
            return True, next_due

    def _send(self, session, notice):
        title = html.escape(notice['series_name'][:150])
        edition = html.escape(notice['edition'][:40])
        season = f"الموسم {notice['season']} · " if notice['season'] else ''
        try:
            sent = self.bot.send_message(notice['user_id'],
                f"🔔 <b>{title}</b> · {edition}\n{season}الحلقة {notice['episode']} متاحة الآن في الأرشيف.",
                parse_mode='HTML', reply_markup=_notice_keyboard(notice), timeout=30)
        except Exception as error:
            self._rejected(session, notice, error)
            return
        message_id = getattr(sent, 'message_id', None)
        confirmed = type(message_id) is int and message_id > 0
        session.finish(notice, 'sent' if confirmed else 'uncertain', message_id if confirmed else None)

    def _rejected(self, session, notice, error):
        delay = retry_after_seconds(error)
        if delay is not None:
            session.retry(notice, max(30, delay))
            return
        code = error.error_code if isinstance(error, apihelper.ApiTelegramException) else None
        session.finish(notice, 'failed' if code in (400, 403, 404) else 'uncertain')
        if code == 403:
            self.store.disable(notice['user_id'], notice['follow_id'])

    def run(self):
        """Polling keeps deadlines in PostgreSQL and logs no payloads or identities."""
        wake = _EVENTS['follow']
        while True:
            wake.clear()
            try:
                worked, next_due = self.run_once()
            except Exception as error:
                logger.warning('Series notification interrupted: %s', type(error).__name__)
                worked, next_due = False, None
            wake.wait(1.1 if worked else wait_timeout(next_due))


def start_follow_worker(bot):
    """Start one thread per process after schema bootstrap; PostgreSQL arbitrates senders."""
    global _THREAD
    with _START_LOCK:
        if _THREAD is None or not _THREAD.is_alive():
            _THREAD = threading.Thread(target=FollowWorker(bot).run, name='series-notifications', daemon=True)
            _THREAD.start()
