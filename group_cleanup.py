# ==============================================================================
# ملف: group_cleanup.py
# الوصف: حذف رسائل البوت في الجروبات بعد مدة محددة، بشكل دائم عبر قاعدة البيانات.
#
# لماذا جدول وليس threading.Timer؟
#   الخيوط تعيش داخل عملية Python فقط. أي إعادة نشر/إعادة تشغيل على Render تقتلها،
#   فتضيع المواعيد. هنا كل رسالة مجدولة صف في group_message_cleanup، وعامل واحد
#   يستأنف من الطابور بعد أي إعادة تشغيل.
#
# قواعد صارمة:
#   - الحذف في group/supergroup فقط؛ الخاص والقنوات لا تُلمس.
#   - أوامر الأعضاء وأزرار القائمة فقط تُحذف بعد وصول نتيجة البوت.
#   - الفيديوهات تبقى ثلاث ساعات، وبقية ردود البوت ساعة افتراضياً.
# ==============================================================================

import logging
import math
import threading
import time
from types import SimpleNamespace

import telebot
from telebot.apihelper import ApiTelegramException

import db_manager
from worker_wake import _EVENTS, wait_timeout

logger = logging.getLogger(__name__)

GROUP_CHAT_TYPES = frozenset({'group', 'supergroup'})
ANCHOR_KIND = 'anchor'
DEFAULT_TTL_MINUTES = 60
VIDEO_TTL_SECONDS = 3 * 60 * 60
WORKER_INTERVAL_SECONDS = 30
MAX_ATTEMPTS = 5
PURGE_EVERY_SECONDS = 3600

# مستخدمة من webhook_bot: تقرأ مفتاح الإيقاف من bot_settings.
_enabled_checker = None
_enabled_cache = None
_enabled_checked_at = 0.0
_enabled_cache_checker = None
_ENABLED_REFRESH_SECONDS = 900

_worker = None
_worker_lock = threading.Lock()


def set_enabled_checker(checker):
    """تسجيل دالة تعيد هل الميزة مفعّلة (تُقرأ من إعدادات الأدمن)."""
    global _enabled_checker
    _enabled_checker = checker if callable(checker) else None
    global _enabled_cache, _enabled_checked_at
    _enabled_cache = None
    _enabled_checked_at = 0.0
    return _enabled_checker


def _feature_enabled():
    global _enabled_cache, _enabled_checked_at, _enabled_cache_checker
    if _enabled_checker is None:
        return True
    now = time.monotonic()
    if (_enabled_cache_checker is _enabled_checker and _enabled_cache is not None
            and now - _enabled_checked_at < _ENABLED_REFRESH_SECONDS):
        return _enabled_cache
    try:
        state = _enabled_checker()
    except Exception as exc:  # noqa: BLE001 - نمنع الحذف عند عدم معرفة الإعداد
        logger.warning("Group cleanup setting unavailable: %s", type(exc).__name__)
        _enabled_cache = False
        _enabled_checked_at = now
        _enabled_cache_checker = _enabled_checker
        return False
    if state is None:
        _enabled_cache = False
    else:
        _enabled_cache = bool(state)
    _enabled_checked_at = now
    _enabled_cache_checker = _enabled_checker
    return _enabled_cache


def update_enabled_cache(state):
    """Apply a successfully saved admin setting immediately in this process."""
    global _enabled_cache, _enabled_checked_at, _enabled_cache_checker
    _enabled_cache = bool(state)
    _enabled_checked_at = time.monotonic()
    _enabled_cache_checker = _enabled_checker
    _EVENTS['group'].set()


def _ttl_seconds():
    """مدة البقاء بالثواني (افتراضياً ساعة، وقابلة للتغيير من البيئة)."""
    raw = None
    try:
        import os
        raw = os.getenv("GROUP_MESSAGE_TTL_MINUTES")
        minutes = int(raw) if raw is not None else DEFAULT_TTL_MINUTES
    except (TypeError, ValueError):
        minutes = DEFAULT_TTL_MINUTES
    return max(60, minutes * 60)


def _menu_label(text):
    # نفس نص الزر قبل/بعد إضافة الدوائر الملوّنة.
    return ' '.join(text.translate(str.maketrans('', '', '🟢🔴🟡🔵🟣🟠️')).split())


class GroupCleanup:
    """يسجّل رسائل البوت في الجروبات ويشغّل عامل الحذف الدائم."""

    def __init__(self, bot):
        self.bot = bot
        self.ttl_seconds = _ttl_seconds()

    # --- التسجيل ---
    def _is_enabled(self):
        return _feature_enabled()

    def record_sent(self, message):
        """تسجيل رسالة أرسلها البوت الآن؛ تتجاهل غير الجروبات بلا أي خطأ."""
        if message is None:
            return
        chat = getattr(message, 'chat', None)
        if getattr(chat, 'type', None) not in GROUP_CHAT_TYPES:
            return
        chat_id = getattr(chat, 'id', None)
        message_id = getattr(message, 'message_id', None)
        if not chat_id or not message_id:
            return
        if not self._is_enabled():
            return
        try:
            ttl = (VIDEO_TTL_SECONDS if getattr(message, 'content_type', None)
                   in ('video', 'document') else self.ttl_seconds)
            db_manager.enqueue_group_message_deletion(
                chat_id, message_id, ttl)
        except Exception as exc:  # noqa: BLE001 - لا نكسر الإرسال أبداً
            logger.warning(
                "Group cleanup enqueue failed: %s", type(exc).__name__)

    def mark_anchor(self, chat_id, message_id):
        """توافق مع /start القديم: الترحيب الآن رسالة عادية قابلة للتنظيف."""
        if not isinstance(chat_id, int) or chat_id >= 0 or not self._is_enabled():
            return
        try:
            db_manager.enqueue_group_message_deletion(
                chat_id, message_id, self.ttl_seconds)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Group cleanup anchor mark failed: %s", type(exc).__name__)

    def is_group_request(self, message):
        """لا نحذف حديث الأعضاء أو أوامر موجّهة لبوت آخر."""
        if getattr(getattr(message, 'chat', None), 'type', None) not in GROUP_CHAT_TYPES:
            return False
        if not self._is_enabled():
            return False
        text = (getattr(message, 'text', None) or '').strip()
        if text.startswith('/'):
            return self._is_bot_command(text)
        from handlers.helpers import main_menu
        return any(_menu_label(text) == _menu_label(button['text'])
                   for row in main_menu(chat_type='group').keyboard for button in row)

    def _is_bot_command(self, text):
        from handlers.user_handlers import REGISTERED_COMMANDS
        command, _, target = text.split()[0][1:].partition('@')
        if command not in REGISTERED_COMMANDS | {'search_help'}:
            return False
        if not target:
            return True
        try:
            return target.lower() == self.bot.user.username.lower()
        except Exception as exc:
            logger.warning('Group command identity unavailable: %s', type(exc).__name__)
            return False

    def delete_request(self, message):
        """يُستدعى بعد إرسال مؤكد؛ فشل الحذف لا يُسقط النتيجة ويُحفظ لإعادة المحاولة."""
        if getattr(message, '_group_cleanup_requested', False):
            return
        if not self.is_group_request(message):
            return
        message._group_cleanup_requested = True
        delay = 0
        try:
            if self.bot.delete_message(message.chat.id, message.message_id) is True:
                return
        except Exception as exc:  # الحذف أفضل جهد؛ العامل يتولى إعادة المحاولة.
            from handlers.telegram_rate_limit import retry_after_seconds
            delay = math.ceil(retry_after_seconds(exc) or 0)
            logger.warning('Group command deletion deferred: %s', type(exc).__name__)
        try:
            db_manager.enqueue_group_message_deletion(
                message.chat.id, message.message_id, delay)
        except Exception as exc:
            logger.warning('Group command enqueue failed: %s', type(exc).__name__)


class GroupCleanupBot(telebot.TeleBot):
    """TeleBot يسجّل كل رسالة يرسلها إلى جروب في طابور الحذف.

    الخاص لا يدخل الطابور، وحذف أمر العضو يحدث بعد وصول الرد فقط.
    """

    cleanup = None

    def _record(self, result):
        if self.cleanup is not None and result is not None:
            try:
                if isinstance(result, (list, tuple)):
                    for item in result:
                        self.cleanup.record_sent(item)
                else:
                    self.cleanup.record_sent(result)
            except Exception as exc:  # noqa: BLE001 - التسجيل لا يكسر الإرسال
                logger.warning(
                    "Group cleanup record failed: %s", type(exc).__name__)
        return result

    def send_message(self, chat_id, text, *args, **kwargs):
        return self._record(super().send_message(chat_id, text, *args, **kwargs))

    def reply_to(self, message, text, **kwargs):
        if self.cleanup is None or not self.cleanup.is_group_request(message):
            return super().reply_to(message, text, **kwargs)
        # لا نترك اقتباس الأمر المحذوف، ولا نربط الرد الثاني برسالة حُذفت بالفعل.
        sent = self.send_message(message.chat.id, text, **kwargs)
        if type(getattr(sent, 'message_id', None)) is int and sent.message_id > 0:
            self.cleanup.delete_request(message)
        return sent

    def copy_message(self, chat_id, from_chat_id, message_id, *args, **kwargs):
        result = super().copy_message(
            chat_id, from_chat_id, message_id, *args, **kwargs)
        if self.cleanup is not None and result is not None:
            try:
                chat = self.get_chat(chat_id)
                if getattr(chat, 'type', None) in GROUP_CHAT_TYPES:
                    self.cleanup.record_sent(SimpleNamespace(
                        message_id=getattr(result, 'message_id', None),
                        chat=chat, content_type='video'))
            except Exception as exc:  # noqa: BLE001 - التسجيل لا يكسر النسخ
                logger.warning(
                    "Group cleanup copy record failed: %s", type(exc).__name__)
        return result

    def send_video(self, chat_id, video, *args, **kwargs):
        return self._record(super().send_video(chat_id, video, *args, **kwargs))

    def send_document(self, chat_id, document, *args, **kwargs):
        return self._record(super().send_document(chat_id, document, *args, **kwargs))

    def send_photo(self, chat_id, photo, *args, **kwargs):
        return self._record(super().send_photo(chat_id, photo, *args, **kwargs))

    def send_audio(self, chat_id, audio, *args, **kwargs):
        return self._record(super().send_audio(chat_id, audio, *args, **kwargs))

    def send_animation(self, chat_id, animation, *args, **kwargs):
        return self._record(super().send_animation(chat_id, animation, *args, **kwargs))

    def send_voice(self, chat_id, voice, *args, **kwargs):
        return self._record(super().send_voice(chat_id, voice, *args, **kwargs))

    def send_sticker(self, chat_id, sticker, *args, **kwargs):
        return self._record(super().send_sticker(chat_id, sticker, *args, **kwargs))

    def send_location(self, chat_id, latitude, longitude, *args, **kwargs):
        return self._record(
            super().send_location(chat_id, latitude, longitude, *args, **kwargs))

    def send_contact(self, chat_id, phone_number, first_name, *args, **kwargs):
        return self._record(
            super().send_contact(chat_id, phone_number, first_name, *args, **kwargs))

    def send_poll(self, chat_id, question, options, *args, **kwargs):
        return self._record(
            super().send_poll(chat_id, question, options, *args, **kwargs))

    def send_dice(self, chat_id, *args, **kwargs):
        return self._record(super().send_dice(chat_id, *args, **kwargs))

    def send_media_group(self, chat_id, media, *args, **kwargs):
        return self._record(
            super().send_media_group(chat_id, media, *args, **kwargs))

    def forward_message(self, chat_id, from_chat_id, message_id, *args, **kwargs):
        return self._record(
            super().forward_message(
                chat_id, from_chat_id, message_id, *args, **kwargs))


class GroupCleanupWorker:
    """عامل واحد يقرأ الطابور من قاعدة البيانات ويحذف المستحق."""

    def __init__(self, cleanup):
        self.cleanup = cleanup
        self.bot = cleanup.bot
        self._stop = threading.Event()
        self._thread = None
        self._last_purge = 0.0

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        if self.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="group-cleanup", daemon=True)
        self._thread.start()
        logger.info(
            "Group cleanup worker started (ttl=%ss)", self.cleanup.ttl_seconds)
        return self

    def stop(self):
        self._stop.set()
        _EVENTS['group'].set()

    def _run(self):
        while not self._stop.is_set():
            _EVENTS['group'].clear()
            worked, next_due = self._run_once()
            timeout = 1 if worked else wait_timeout(next_due)
            _EVENTS['group'].wait(timeout)

    def _run_once(self):
        try:
            if _feature_enabled():
                db_manager.retire_group_message_anchors()
                db_manager.requeue_stale_group_deletions(lease_seconds=300)
                worked = self._process_due()
                self._purge_occasionally()
                return worked, db_manager.earliest_group_deletion_at()
            return False, None
        except Exception as exc:  # noqa: BLE001 - العامل لا يموت
            logger.warning(
                "Group cleanup cycle failed: %s", type(exc).__name__)
            return False, None

    def _purge_occasionally(self):
        now = time.monotonic()
        if now - self._last_purge < PURGE_EVERY_SECONDS:
            return
        self._last_purge = now
        db_manager.purge_finished_group_deletions()

    def _process_due(self):
        rows = db_manager.claim_due_group_deletions(limit=25)
        for row in rows:
            if not _feature_enabled():
                return
            try:
                # صف مرساة وصل رغم الاستبعاد الدفاعي: لا يحذف ولا ينهي التتبع.
                if row.get('kind') == ANCHOR_KIND:
                    db_manager.retire_group_message_anchors()
                    continue
                self._delete(row)
            except Exception as exc:  # noqa: BLE001 - صف واحد لا يوقف الدفعة
                logger.warning(
                    "Group cleanup row %s failed: %s",
                    row.get('id'), type(exc).__name__)
                self._retry_or_skip(row, exc)
        return bool(rows)

    def _delete(self, row):
        try:
            self.bot.delete_message(row['chat_id'], row['message_id'])
        except ApiTelegramException as exc:
            description = str(getattr(exc, 'description', '') or '').lower()
            if getattr(exc, 'error_code', None) == 429:
                db_manager.retry_group_deletion(
                    row['id'], self._retry_after(exc), '429',
                    claim_token=row.get('claim_token'))
                return
            if any(marker in description for marker in (
                    'message to delete not found',
                    "message can't be deleted",
                    'message can not be deleted',
                    'not enough rights',
                    'message_id_invalid')):
                db_manager.finish_group_deletion(
                    row['id'], 'skipped', description,
                    claim_token=row.get('claim_token'))
                return
            self._retry_or_skip(row, exc)
        except Exception as exc:  # noqa: BLE001
            self._retry_or_skip(row, exc)
        else:
            db_manager.finish_group_deletion(
                row['id'], 'done', claim_token=row.get('claim_token'))

    @staticmethod
    def _retry_after(exc):
        from handlers.telegram_rate_limit import retry_after_seconds
        seconds = retry_after_seconds(exc)
        return int(seconds) if seconds is not None else 60

    def _retry_or_skip(self, row, exc):
        attempts = int(row.get('attempts') or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            db_manager.finish_group_deletion(
                row['id'], 'skipped', type(exc).__name__,
                claim_token=row.get('claim_token'))
            return
        delay = min(300, 30 * attempts)
        db_manager.retry_group_deletion(
            row['id'], delay, type(exc).__name__,
            claim_token=row.get('claim_token'))


def start_group_cleanup(cleanup):
    """تشغيل العامل مرة واحدة لكل عملية (idempotent)."""
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return _worker
        _worker = GroupCleanupWorker(cleanup).start()
        return _worker


def stop_group_cleanup():
    """إيقاف العامل (للاختبارات/الإغلاق الرشيق)."""
    global _worker
    with _worker_lock:
        if _worker is not None:
            _worker.stop()
            _worker = None
