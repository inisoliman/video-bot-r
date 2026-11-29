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
#   - لا تُسجَّل إلا الرسائل التي يرسلها البوت نفسه إلى group/supergroup.
#   - رسائل الأعضاء والقنوات والخاص لا تُلمس إطلاقاً.
#   - رسالة «المرساة» التي تحمل لوحة الرد تُستبدل قبل حذفها، فلا تختفي الأزرار.
# ==============================================================================

import logging
import threading
import time

import telebot
from telebot.apihelper import ApiTelegramException

import db_manager

logger = logging.getLogger(__name__)

GROUP_CHAT_TYPES = frozenset({'group', 'supergroup'})
ANCHOR_KIND = 'anchor'
DEFAULT_TTL_MINUTES = 60
WORKER_INTERVAL_SECONDS = 30
MAX_ATTEMPTS = 5
PURGE_EVERY_SECONDS = 3600

# مستخدمة من handlers/user_handlers: تعيد إرسال رسالة الترحيب بلوحة الرد.
_anchor_sender = None
# مستخدمة من webhook_bot: تقرأ مفتاح الإيقاف من bot_settings.
_enabled_checker = None

_worker = None
_worker_lock = threading.Lock()


def set_anchor_sender(sender):
    """تسجيل دالة (bot, chat_id) -> Message تعيد إرسال رسالة الترحيب باللوحة."""
    global _anchor_sender
    _anchor_sender = sender if callable(sender) else None
    return _anchor_sender


def set_enabled_checker(checker):
    """تسجيل دالة تعيد هل الميزة مفعّلة (تُقرأ من إعدادات الأدمن)."""
    global _enabled_checker
    _enabled_checker = checker if callable(checker) else None
    return _enabled_checker


def _feature_enabled():
    if _enabled_checker is None:
        return True
    try:
        return bool(_enabled_checker())
    except Exception as exc:  # noqa: BLE001 - الإعداد لا يوقف التنظيف
        logger.warning("Group cleanup setting unavailable: %s", type(exc).__name__)
        return True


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


class GroupCleanup:
    """يسجّل رسائل البوت في الجروبات ويشغّل عامل الحذف الدائم."""

    def __init__(self, bot):
        self.bot = bot
        self.ttl_seconds = _ttl_seconds()
        self._enabled_checked_at = 0.0
        self._enabled_value = True

    # --- التسجيل ---
    def _is_enabled(self):
        now = time.monotonic()
        if now - self._enabled_checked_at < 60:
            return self._enabled_value
        self._enabled_value = _feature_enabled()
        self._enabled_checked_at = now
        return self._enabled_value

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
            db_manager.enqueue_group_message_deletion(
                chat_id, message_id, self.ttl_seconds)
        except Exception as exc:  # noqa: BLE001 - لا نكسر الإرسال أبداً
            logger.warning(
                "Group cleanup enqueue failed: %s", type(exc).__name__)

    def mark_anchor(self, chat_id, message_id):
        """تثبيت رسالة الترحيب كمرساة تُستبدل ولا تُحذف بلا بديل."""
        try:
            db_manager.mark_group_message_anchor(
                chat_id, message_id, self.ttl_seconds)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Group cleanup anchor mark failed: %s", type(exc).__name__)


class GroupCleanupBot(telebot.TeleBot):
    """TeleBot يسجّل كل رسالة يرسلها إلى جروب في طابور الحذف.

    لا يلمس رسائل الأعضاء: التسجيل يحدث فقط بعد إرسال البوت نفسه، ومن كائن
    الرسالة العائد من Telegram (فيه chat.type).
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

    def reply_to(self, message, text, *args, **kwargs):
        return self._record(super().reply_to(message, text, *args, **kwargs))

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
        try:
            db_manager.requeue_stale_group_deletions()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Group cleanup resume failed: %s", type(exc).__name__)
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="group-cleanup", daemon=True)
        self._thread.start()
        logger.info(
            "Group cleanup worker started (ttl=%ss)", self.cleanup.ttl_seconds)
        return self

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                if _feature_enabled():
                    self._process_due()
                    self._purge_occasionally()
            except Exception as exc:  # noqa: BLE001 - العامل لا يموت
                logger.warning(
                    "Group cleanup cycle failed: %s", type(exc).__name__)
            self._stop.wait(WORKER_INTERVAL_SECONDS)

    def _purge_occasionally(self):
        now = time.monotonic()
        if now - self._last_purge < PURGE_EVERY_SECONDS:
            return
        self._last_purge = now
        db_manager.purge_finished_group_deletions()

    def _process_due(self):
        rows = db_manager.claim_due_group_deletions()
        for row in rows:
            try:
                if row.get('kind') == ANCHOR_KIND:
                    self._replace_anchor(row)
                else:
                    self._delete(row)
            except Exception as exc:  # noqa: BLE001 - صف واحد لا يوقف الدفعة
                logger.warning(
                    "Group cleanup row %s failed: %s",
                    row.get('id'), type(exc).__name__)
                self._retry_or_skip(row, exc)

    def _replace_anchor(self, row):
        """إرسال مرساة جديدة أولاً، ثم حذف القديمة: الأزرار لا تختفي أبداً."""
        sender = _anchor_sender
        if sender is None:
            db_manager.finish_group_deletion(
                row['id'], 'skipped', 'no anchor sender')
            return
        try:
            sent = sender(self.bot, row['chat_id'])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Group anchor resend failed in %s: %s",
                row['chat_id'], type(exc).__name__)
            self._retry_or_skip(row, exc)
            return
        if sent is None or not getattr(sent, 'message_id', None):
            self._retry_or_skip(row, RuntimeError("anchor send returned no message"))
            return
        try:
            db_manager.mark_group_message_anchor(
                row['chat_id'], sent.message_id, self.cleanup.ttl_seconds)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Group anchor reschedule failed: %s", type(exc).__name__)
        # القديمة تُحذف الآن فقط، بعد أن أصبحت الجديدة موجودة فعلاً.
        self._delete(row)

    def _delete(self, row):
        try:
            self.bot.delete_message(row['chat_id'], row['message_id'])
        except ApiTelegramException as exc:
            description = str(getattr(exc, 'description', '') or '').lower()
            if getattr(exc, 'error_code', None) == 429:
                db_manager.retry_group_deletion(
                    row['id'], self._retry_after(exc), '429')
                return
            if any(marker in description for marker in (
                    'message to delete not found',
                    "message can't be deleted",
                    'message can not be deleted',
                    'not enough rights',
                    'message_id_invalid')):
                db_manager.finish_group_deletion(
                    row['id'], 'skipped', description)
                return
            self._retry_or_skip(row, exc)
        except Exception as exc:  # noqa: BLE001
            self._retry_or_skip(row, exc)
        else:
            db_manager.finish_group_deletion(row['id'], 'done')

    @staticmethod
    def _retry_after(exc):
        try:
            return int(exc.result_json['parameters']['retry_after'])
        except (AttributeError, KeyError, TypeError, ValueError):
            return 60

    def _retry_or_skip(self, row, exc):
        attempts = int(row.get('attempts') or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            db_manager.finish_group_deletion(
                row['id'], 'skipped', type(exc).__name__)
            return
        delay = min(300, 30 * attempts)
        db_manager.retry_group_deletion(
            row['id'], delay, type(exc).__name__)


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
