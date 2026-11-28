#!/usr/bin/env python3
# ==============================================================================
# ملف: webhook_bot.py (محدث للعمل مع Render)
# الوصف: البوت الرئيسي باستخدام webhook - محسن لـ Render
# ==============================================================================

import os
import hmac  # للمقارنة الآمنة ضد timing attacks
import json
import logging
import threading  # إضافة threading
import time
from datetime import timedelta
from functools import wraps
from html import escape as html_escape
from flask import Flask, request, jsonify, abort, Response
from werkzeug.exceptions import HTTPException
import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import Update

# استيراد الوحدات المخصصة
from db_manager import verify_and_repair_schema
from handlers import register_all_handlers
from handlers.commands import publish_command_menu
from handlers import telegram_rate_limit as rate_limit
from state_manager import state_manager
from history_cleaner import start_history_cleanup

# --- إعداد نظام التسجيل ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# --- المتغيرات البيئية مع قيم افتراضية للاختبار ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL") 
CHANNEL_ID = os.getenv("CHANNEL_ID")
ADMIN_IDS_STR = os.getenv("ADMIN_IDS", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "default_secret")
APP_URL = os.getenv("APP_URL")

# --- توكن إدارة المسارات الحساسة (اختياري، لا يمنع الإقلاع) ---
# ترتيب الأولوية: WEBHOOK_MANAGEMENT_TOKEN ثم WEBHOOK_SECRET إن كان مضبوطاً يدوياً فقط.
# القيمة الافتراضية "default_secret" لا تُعتبر بيانات اعتماد أبداً.
_DEFAULT_WEBHOOK_SECRET = "default_secret"
_RAW_MANAGEMENT_TOKEN = os.getenv("WEBHOOK_MANAGEMENT_TOKEN")
WEBHOOK_MANAGEMENT_TOKEN_RAW_SET = bool(_RAW_MANAGEMENT_TOKEN)
MANAGEMENT_TOKEN = (_RAW_MANAGEMENT_TOKEN or "").strip()
if not MANAGEMENT_TOKEN and WEBHOOK_SECRET and WEBHOOK_SECRET != _DEFAULT_WEBHOOK_SECRET:
    MANAGEMENT_TOKEN = WEBHOOK_SECRET
MANAGEMENT_HEADER = "X-Admin-Token"

# هل نسمح بحذف التحديثات المعلّقة عند إعداد webhook؟ افتراضياً لا
WEBHOOK_DROP_PENDING = os.getenv("WEBHOOK_DROP_PENDING", "0").strip().lower() in ("1", "true", "yes", "on")

# الأنواع المسموحة للتحديثات (channel_post مطلوب لفهم منشورات القناة)
WEBHOOK_ALLOWED_UPDATES = ["message", "edited_message", "channel_post", "edited_channel_post",
                           "callback_query", "inline_query", "my_chat_member",
                           "chosen_inline_result"]

# Render يستخدم PORT بدلاً من WEBHOOK_PORT
PORT = int(os.getenv("PORT", "10000"))

# طباعة المتغيرات للتشخيص (بدون كشف القيم الحساسة)
logger.info(f"🔍 Environment Check:")
logger.info(f"BOT_TOKEN: {'✅ Set' if BOT_TOKEN else '❌ Missing'}")
logger.info(f"DATABASE_URL: {'✅ Set' if DATABASE_URL else '❌ Missing'}")
logger.info(f"CHANNEL_ID: {'✅ Set' if CHANNEL_ID else '❌ Missing'}")
logger.info(f"ADMIN_IDS: {'✅ Set' if ADMIN_IDS_STR else '❌ Missing'}")
logger.info(f"APP_URL: {'✅ Set' if APP_URL else '❌ Missing'}")
logger.info(f"PORT: {PORT}")
if MANAGEMENT_TOKEN:
    logger.info("WEBHOOK_MANAGEMENT_TOKEN: ✅ Set (management routes authenticated)")
elif WEBHOOK_MANAGEMENT_TOKEN_RAW_SET:
    logger.warning("⚠️ WEBHOOK_MANAGEMENT_TOKEN is set but empty after stripping; management routes disabled")
elif WEBHOOK_SECRET != _DEFAULT_WEBHOOK_SECRET:
    logger.warning("⚠️ WEBHOOK_SECRET is configured and is reused as the management credential")
else:
    logger.warning("⚠️ No management credential configured; /set_webhook and /admin/* "
                   "will answer 503 (health and webhook are unaffected)")

# تحذير صريح عند الإقلاع: بدون WEBHOOK_SECRET مضبوط يدوياً، لا يُتحقَّق من هوية
# تيليجرام على مسار الـ webhook فيُقبل أي طلب يعرف الرابط. القيمة الافتراضية
# (default_secret) لا تُرسل كـ secret_token ولا تُفحص، فهي ليست اعتماداً فعلياً.
if not WEBHOOK_SECRET or WEBHOOK_SECRET == _DEFAULT_WEBHOOK_SECRET:
    logger.warning(
        "⚠️ WEBHOOK_SECRET is not set: webhook updates are NOT authenticated "
        "(any caller that knows the URL can post updates). Set WEBHOOK_SECRET "
        "in the Render environment to enable the X-Telegram-Bot-Api-Secret-Token check."
    )

# التحقق من المتغيرات المطلوبة
missing_vars = []
if not BOT_TOKEN: missing_vars.append("BOT_TOKEN")
if not DATABASE_URL: missing_vars.append("DATABASE_URL")
if not CHANNEL_ID: missing_vars.append("CHANNEL_ID")
if not ADMIN_IDS_STR: missing_vars.append("ADMIN_IDS")
if not APP_URL: missing_vars.append("APP_URL")

if missing_vars:
    logger.critical(f"❌ MISSING ENVIRONMENT VARIABLES: {', '.join(missing_vars)}")
    logger.critical("📋 Required variables:")
    logger.critical("   BOT_TOKEN=your_bot_token")
    logger.critical("   DATABASE_URL=your_postgres_url")
    logger.critical("   CHANNEL_ID=-1001234567890")
    logger.critical("   ADMIN_IDS=123456789,987654321")
    logger.critical("   APP_URL=https://your-app.onrender.com")
    exit(1)

# التحقق من استخدام HTTPS
if APP_URL and not APP_URL.startswith('https://'):
    logger.critical("❌ APP_URL must use HTTPS for security!")
    logger.critical(f"   Current: {APP_URL}")
    logger.critical("   Required: https://your-app.onrender.com")
    exit(1)

try:
    ADMIN_IDS = [int(x.strip()) for x in ADMIN_IDS_STR.split(",") if x.strip()]
    logger.info(f"✅ ADMIN_IDS parsed: {len(ADMIN_IDS)} admins")
except ValueError as e:
    logger.critical(f"❌ ADMIN_IDS format error: {e}")
    exit(1)

# --- إعداد Flask والBot ---
app = Flask(__name__)
# GroupCleanupBot يسجّل كل رسالة يرسلها البوت إلى الجروبات في طابور حذف دائم
# (group_message_cleanup)، فلا تضيع المواعيد عند إعادة التشغيل ولا تلمس رسائل الأعضاء.
from group_cleanup import GroupCleanup, GroupCleanupBot, set_anchor_sender, set_enabled_checker, start_group_cleanup
bot = GroupCleanupBot(BOT_TOKEN, parse_mode='HTML')
bot.cleanup = GroupCleanup(bot)
# مرساة لوحة الرد: العامل يعيد إرسال رسالة الترحيب (بالأزرار) قبل حذف القديمة.
# مفتاح الإيقاف يُقرأ من إعدادات الأدمن نفسها، فلا يوجد مساران مختلفان.
from handlers.user_handlers import resend_group_welcome
from handlers.group_settings import group_menu_autodelete_enabled
set_anchor_sender(resend_group_welcome)
set_enabled_checker(group_menu_autodelete_enabled)
# حارس مؤازرة واحد (انظر init_bot): يمنع تسجيل المعالجات/بدء العمال مرتين
# إذا استُدعيت التهيئة من __main__ ثم من hook في gunicorn داخل نفس العملية.
_BOT_INIT_DONE = False

# --- إعداد Rate Limiting ---
# ملاحظة: لا يوجد حد افتراضي عام. الحد العام القديم ("50 per hour") كان يخنق حركة
# تيليجرام الشرعية ويؤخر تحديثات المستخدمين. الآن: webhook له حماية لكل IP فقط،
# ومسارات الإدارة لها حد صريح، ومسارات الصحة مستثناة.
try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    
    limiter = Limiter(
        app=app,
        key_func=get_remote_address,
        storage_uri="memory://"
    )
    logger.info("✅ Rate limiting enabled")
except ImportError:
    logger.warning("⚠️ Flask-Limiter not installed. Rate limiting disabled.")
    limiter = None

MANAGEMENT_RATE_LIMIT = "120 per hour"
WEBHOOK_RATE_LIMIT = "600 per minute"

def _limited(limit_value, deduct_when=None):
    """تطبيق حد معدل صريح عند توفر Flask-Limiter فقط (لا حد عام على الحالة كلها)."""
    if limiter is None:
        return lambda func: func
    if deduct_when is None:
        return limiter.limit(limit_value)
    return limiter.limit(limit_value, deduct_when=deduct_when)

# --- حماية مسارات الإدارة (Fail closed) ---
def _client_token():
    """التوكن المُقدَّم من العميل: الهيدر أولاً ثم وسيط token في الـ query."""
    return (request.headers.get(MANAGEMENT_HEADER) or "").strip() or \
        (request.args.get("token") or "").strip()

def _token_matches(candidate):
    """مقارنة ثابتة الزمن لا تكشف التوكن المكوَّن."""
    if not MANAGEMENT_TOKEN or not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), MANAGEMENT_TOKEN.encode("utf-8"))

def _management_unavailable():
    # لا نكشف أي توكن أو إعداد حساس هنا
    return jsonify({"status": "error", "message": "Management API disabled: no management credential configured"}), 503

def _management_forbidden():
    return jsonify({"status": "error", "message": "Unauthorized"}), 401

def management_route(func):
    """يجعل مسارات الإدارة تفشل بأمان دون بيانات اعتماد مُعدّة.

    - بدون توكن إدارة مُعدّ: 503 (لا نعتمد على admin_id ولا على IP).
    - توكن خاطئ أو مفقود: 401.
    - مقارنة ثابتة الزمن على الهيدر ``X-Admin-Token`` (أو ``?token=``).
    المحاولات غير المصرَّح بها لا تُستهلك من حد المعدل كي لا تُقفل المسار عن المالك.
    """
    func.is_management_route = True

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            if not MANAGEMENT_TOKEN:
                logger.warning(f"🔒 Management route {request.path} called without configured credential (503)")
                return _management_unavailable()
            if not _token_matches(_client_token()):
                logger.warning(f"❌ Management auth failed for {request.path} from {request.remote_addr}")
                return _management_forbidden()
            return func(*args, **kwargs)
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Management route error on {request.path}: {e}", exc_info=True)
            return jsonify({"status": "error", "message": "server_error"}), 500

    return _limited(MANAGEMENT_RATE_LIMIT,
                    deduct_when=lambda response: response.status_code != 401)(wrapper)

# --- Routes ---
@app.route("/", methods=["GET"])
def health_check():
    # استثناء من rate limiting لأن Render يستخدمه للـ health checks
    return jsonify({
        "status": "healthy",
        "bot": "video-bot-webhook",
        "version": "2.0.0",
        "webhook_configured": bool(APP_URL)
    })

# استثناء health endpoint من rate limiting
if limiter:
    limiter.exempt(health_check)

@app.route("/health", methods=["GET"])
def health():
    try:
        from db_manager import get_db_connection
        with get_db_connection() as conn:
            if conn:
                db_status = "connected"
            else:
                db_status = "disconnected"
    except Exception as e:
        # لا نُسرّب رسالة الاستدعاء الداخلية (قد تحتوي مضيف/مستخدم القاعدة)
        logger.warning("Health DB check failed: %s", type(e).__name__)
        db_status = f"error: {type(e).__name__}"
    
    return jsonify({
        "status": "ok",
        "database": db_status,
        "bot_token": "configured" if BOT_TOKEN else "missing",
        "webhook_configured": bool(APP_URL)
    })

# استثناء health endpoint من rate limiting
if limiter:
    limiter.exempt(health)

@app.route("/live", methods=["GET"])
def live():
    """Liveness: العملية تعمل. لا يلمس قاعدة البيانات ولا Telegram."""
    return jsonify({"status": "alive"})

if limiter:
    limiter.exempt(live)

@app.route("/ready", methods=["GET"])
def ready():
    """Readiness: الحالة الأخيرة المعروفة لفحص المخطط والقاعدة.

    لا ننفذ اتصالاً بقاعدة البيانات داخل الطلب، بل نقرأ علم التهيئة فقط.
    الحالة قديمة 503 حتى يكتمل ``init_bot``; فشل فحص المخطط يبقى 503.
    """
    state = app.config.get("READY_STATE") or "initializing"
    detail = app.config.get("READY_DETAIL")
    if state == "ready":
        return jsonify({"status": "ready"})
    payload = {"status": "not_ready", "state": state}
    if detail:
        payload["detail"] = detail
    return jsonify(payload), 503

if limiter:
    limiter.exempt(ready)

@app.route(f"/bot{BOT_TOKEN}", methods=["POST"])
@_limited(WEBHOOK_RATE_LIMIT)
def webhook():
    # الحد العام القديم (50/hour) أُزيل لأنه كان يخنق حركة تيليجرام الشرعية.
    # تبقى حماية لكل IP على مسار الـ webhook فقط، والمسارات الأخرى بلا حد عام.
    try:
        # 🔐 التحقق الإلزامي من WEBHOOK_SECRET عند تعيينه بشكل مخصص
        # Telegram يرسل دائماً secret_token في الـ header إذا تم تكوينه عبر setWebhook
        # المرجع: https://core.telegram.org/bots/api#setwebhook
        if WEBHOOK_SECRET and WEBHOOK_SECRET != _DEFAULT_WEBHOOK_SECRET:
            secret_token = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
            # استخدام hmac.compare_digest لمنع timing attacks
            if not secret_token or not hmac.compare_digest(
                secret_token.encode("utf-8"), WEBHOOK_SECRET.encode("utf-8")
            ):
                logger.warning(
                    f"❌ Webhook secret mismatch/missing from {request.remote_addr} - "
                    f"rejecting request (403)"
                )
                abort(403)  # رفض الطلب بشكل صريح
        
        if request.content_type != 'application/json':
            logger.warning(f"Invalid content-type: {request.content_type}")
            abort(400)
        
        # JSON غير صالح يُرفض بـ 400 صراحةً بدل اعتباره طلباً ناجحاً
        json_data = request.get_json(silent=True)
        if not isinstance(json_data, dict) or not json_data:
            logger.warning("Empty or malformed JSON received")
            abort(400)
        
        update = Update.de_json(json_data)
        if not isinstance(update, Update) or not getattr(update, "update_id", None):
            logger.warning("Invalid update object")
            abort(400)
        
        # معالجة التحديث
        process_update(update)
        
        return jsonify({"ok": True})
        
    except HTTPException:
        # 400/403/429 وغيرها تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Webhook error: {e}", exc_info=True)
        return jsonify({"error": "server_error"}), 500

def process_update(update):
    try:
        # معالجة حالة المستخدم أولاً (/cancel قبل أي حالة)
        if update.message and update.message.from_user:
            if state_manager.handle_message(update.message, bot):
                return
        
        # معالجة أنواع التحديثات المختلفة
        if update.message:
            bot.process_new_messages([update.message])
        elif update.callback_query:
            bot.process_new_callback_query([update.callback_query])
        elif update.inline_query:
            bot.process_new_inline_query([update.inline_query])
        elif update.channel_post:
            bot.process_new_channel_posts([update.channel_post])
        elif update.edited_message:
            bot.process_new_edited_messages([update.edited_message])
        elif update.edited_channel_post:
            bot.process_new_edited_channel_posts([update.edited_channel_post])
        else:
            logger.info(f"Unhandled update type id={update.update_id}")
            
    except Exception as e:
        # لا نعيد الرمي: التحديث عُولج أو فشل بالفعل، وإعادته إلى تيليجرام تُكرر العمل
        logger.error(f"Process update error: {e}", exc_info=True)

def _webhook_allowed_updates(include_channel_post):
    allowed = [u for u in WEBHOOK_ALLOWED_UPDATES if u != "channel_post"]
    if include_channel_post:
        allowed.insert(2, "channel_post")
    return allowed

_TRUTHY_PARAMS = ("1", "true", "yes", "on")

def _flag_param(name):
    """قراءة علم منطقي من الـ query أو جسم الطلب (افتراضياً False)."""
    value = request.args.get(name)
    if value is None and request.form is not None:
        value = request.form.get(name)
    return str(value or "").strip().lower() in _TRUTHY_PARAMS

def _requested_drop_pending(allow_param):
    """هل طُلب صراحةً حذف التحديثات المعلّقة؟

    الافتراضي دائماً False. يمكن طلبه بـ ``?drop_pending_updates=1`` ومع
    ``confirm=1`` (مفسّر فقط عند ``allow_param=True``).
    """
    if not allow_param:
        return False
    return _flag_param("drop_pending_updates") and _flag_param("confirm")

def _configure_webhook(drop_pending_updates, allowed_updates, remove_first=False):
    """إعداد webhook بدون كشف الأسرار وإرجاع نتيجة حقيقية.

    - لا حذف مسبق (``remove_first``) إلا عند الطلب صراحة.
    - ``drop_pending_updates`` لا يكون True إلا عند الطلب صراحة.
    - ``secret_token`` يُمرَّر فقط إذا كان ``WEBHOOK_SECRET`` مضبوطاً يدوياً.
    """
    webhook_url = f"{APP_URL}/bot{BOT_TOKEN}"
    if remove_first:
        bot.remove_webhook()
        logger.info("🗑️ Old webhook removed (explicitly requested)")

    webhook_params = {
        'url': webhook_url,
        'max_connections': 40,
        'drop_pending_updates': bool(drop_pending_updates),
        'allowed_updates': list(allowed_updates),
    }
    if WEBHOOK_SECRET and WEBHOOK_SECRET != _DEFAULT_WEBHOOK_SECRET:
        webhook_params['secret_token'] = WEBHOOK_SECRET
        logger.info("🔐 Webhook secret token configured")
    else:
        logger.warning("⚠️ Using webhook without secret token (less secure)")

    return bot.set_webhook(**webhook_params)

@app.route("/set_webhook", methods=["POST"])
@management_route
def set_webhook():

    try:
        # القيم الافتراضية الآمنة: لا حذف للتحديثات المعلّقة، وإتاحة channel_post
        drop_pending = _requested_drop_pending(True)
        remove_first = _flag_param("remove_first") and _flag_param("confirm")
        result = _configure_webhook(
            drop_pending_updates=drop_pending,
            allowed_updates=_webhook_allowed_updates(include_channel_post=True),
            remove_first=remove_first,
        )
        # لا نعيد الرابط الكامل لأنه يحتوي BOT_TOKEN
        safe_url = f"{APP_URL}/bot<redacted>"

        if result:
            logger.info(f"✅ Webhook set (url redacted) drop_pending={drop_pending}")
            return jsonify({
                "status": "success",
                "webhook": safe_url,
                "drop_pending_updates": drop_pending,
                "allowed_updates": _webhook_allowed_updates(include_channel_post=True),
            })
        else:
            logger.error("❌ Failed to set webhook")
            return jsonify({
                "status": "failed",
                "error": "Could not set webhook"
            }), 500

    except HTTPException:
        raise
    except Exception as e:
        # الكشف عن الرسالة التشغيلية فقط، بلا أسرار
        logger.error(f"Set webhook error: {type(e).__name__}")
        return jsonify({
            "status": "error",
            "message": "server_error"
        }), 500

@app.route("/admin/update_thumbnails", methods=["GET", "POST"])
@management_route
def admin_update_thumbnails():
    """
    مسار للأدمن لتحديث thumbnails للفيديوهات القديمة.
    يعمل بدون الحاجة لـ shell access.
    """
    try:
        import threading
        import db_manager as db
        
        # التحقق من وجود admin_id في الطلب
        admin_id = request.args.get('admin_id') or request.form.get('admin_id')
        
        if not admin_id:
            return jsonify({
                "status": "error",
                "message": "Missing admin_id parameter"
            }), 400
        
        try:
            admin_id = int(admin_id)
        except ValueError:
            return jsonify({
                "status": "error",
                "message": "Invalid admin_id"
            }), 400
        
        # التحقق من أن المستخدم admin
        if admin_id not in ADMIN_IDS:
            return jsonify({
                "status": "error",
                "message": "Unauthorized"
            }), 403
        
        def update_thumbnails_background():
            """تحديث thumbnails في الخلفية"""
            try:
                logger.info("🚀 Starting thumbnail extraction in background...")
                
                total_updated = 0
                batch_size = 20  # دفعات أكبر قليلاً
                max_iterations = 100  # زيادة الحد الأقصى لـ 100 دفعة (2000 فيديو)
                
                for iteration in range(max_iterations):
                    videos = db.get_videos_without_thumbnail(limit=batch_size)
                    
                    if not videos:
                        logger.info("✅ No more videos to process")
                        break
                    
                    for video in videos:
                        try:
                            # التحقق من صحة file_id
                            if not video.get('file_id'):
                                logger.warning(f"Video {video['id']} has no file_id, skipping")
                                continue
                            
                            # إرسال الفيديو للأدمن
                            sent_message = bot.send_video(
                                chat_id=admin_id,
                                video=video['file_id'],
                                caption=f"🔄 استخراج thumbnail #{video['id']}"
                            )
                            
                            # استخراج thumbnail
                            if sent_message.video and sent_message.video.thumb:
                                thumbnail_id = sent_message.video.thumb.file_id
                                
                                # حفظ في قاعدة البيانات
                                if db.update_video_thumbnail(video['id'], thumbnail_id):
                                    total_updated += 1
                                    logger.info(f"✅ Updated video {video['id']}")
                                
                                # حذف الرسالة
                                try:
                                    bot.delete_message(admin_id, sent_message.message_id)
                                except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                                    pass
                            
                            time.sleep(1)  # تأخير بسيط
                            
                        except Exception as e:
                            # 429 رسمي: انتظار retry_after قبل الفيديو التالي (لا إعادة محاولة)
                            rate_limit.sleep_after_429(e, time.sleep)
                            logger.error(f"Error updating video {video['id']}: {e}")
                            # متابعة مع الفيديو التالي
                            continue
                    
                    time.sleep(5)  # تأخير بين الدفعات
                
                # إرسال رسالة للأدمن بالنتيجة
                bot.send_message(
                    admin_id,
                    f"✅ <b>تم تحديث Thumbnails</b>\n\n"
                    f"📊 عدد الفيديوهات: {html_escape(str(total_updated))}\n"
                    f"🎉 العملية مكتملة!",
                    parse_mode="HTML"
                )
                
                logger.info(f"🎉 Thumbnail extraction completed! Total: {total_updated}")
                
            except Exception as e:
                logger.error(f"Error in background thumbnail update: {e}", exc_info=True)
                try:
                    bot.send_message(
                        admin_id,
                        f"❌ حدث خطأ أثناء تحديث Thumbnails:\n{str(e)}"
                    )
                except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                    pass
        
        # تشغيل في thread منفصل
        thread = threading.Thread(target=update_thumbnails_background, daemon=True)
        thread.start()
        
        return jsonify({
            "status": "success",
            "message": "Thumbnail update started in background. You will receive a message when complete."
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Admin update thumbnails error: {e}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

@app.route("/admin/extract_channel_thumbnails", methods=["GET", "POST"])
@management_route
def admin_extract_channel_thumbnails():
    """
    استخراج thumbnails من القناة للفيديوهات القديمة.
    يعمل بدون shell access.
    """
    try:
        import threading
        import db_manager as db
        
        # التحقق من admin_id
        admin_id = request.args.get('admin_id') or request.form.get('admin_id')
        
        if not admin_id:
            return jsonify({
                "status": "error",
                "message": "Missing admin_id parameter"
            }), 400
        
        try:
            admin_id = int(admin_id)
        except ValueError:
            return jsonify({
                "status": "error",
                "message": "Invalid admin_id"
            }), 400
        
        if admin_id not in ADMIN_IDS:
            return jsonify({
                "status": "error",
                "message": "Unauthorized"
            }), 403
        
        def extract_thumbnails_background():
            """استخراج thumbnails من القناة في الخلفية"""
            try:
                logger.info("🚀 Starting channel thumbnail extraction...")
                
                # جلب الفيديوهات بدون thumbnails
                videos = db.get_videos_without_thumbnail(limit=5000)  # زيادة الحد لمعالجة جميع الفيديوهات بسرعة
                
                if not videos:
                    bot.send_message(
                        admin_id,
                        "✅ جميع الفيديوهات لديها thumbnails بالفعل!"
                    )
                    return
                
                bot.send_message(
                    admin_id,
                    f"🔄 بدء استخراج thumbnails لـ {len(videos)} فيديو..."
                )
                
                total_updated = 0
                failed_count = 0
                
                for video in videos:
                    try:
                        if not video.get('message_id') or not video.get('chat_id'):
                            failed_count += 1
                            continue
                        
                        # نسخ الرسالة للأدمن لاستخراج thumbnail
                        # لا يمكن forward على نفس القناة!
                        message = bot.copy_message(
                            chat_id=admin_id,  # إرسال للأدمن
                            from_chat_id=video['chat_id'],
                            message_id=video['message_id']
                        )
                        
                        # الآن نحتاج جلب الرسالة المنسوخة للحصول على thumbnail
                        # لكن copy_message لا يعيد message object كامل!
                        # الحل: نستخدم file_id الموجود ونرسله للأدمن
                        
                        if video.get('file_id'):
                            # إرسال الفيديو للأدمن باستخدام file_id
                            sent = bot.send_video(
                                chat_id=admin_id,
                                video=video['file_id'],
                                caption=f"🔄 استخراج thumbnail #{video['id']}"
                            )
                            
                            # استخراج thumbnail
                            if sent.video and sent.video.thumb:
                                thumbnail_id = sent.video.thumb.file_id
                                
                                if db.update_video_thumbnail(video['id'], thumbnail_id):
                                    total_updated += 1
                                    logger.info(f"✅ Updated video {video['id']}")
                                else:
                                    failed_count += 1
                            else:
                                logger.warning(f"No thumbnail in sent message for video {video['id']}")
                                failed_count += 1
                            
                            # حذف الرسالة
                            try:
                                bot.delete_message(admin_id, sent.message_id)
                            except Exception:
                                pass
                        else:
                            logger.warning(f"Video {video['id']} has no file_id")
                            failed_count += 1
                        
                        time.sleep(0.5)
                        
                    except Exception as e:
                        # 429 رسمي: انتظار retry_after قبل الإدخال التالي (لا إعادة محاولة،
                        # ولا نوم إيقاع عادي في مسار الخطأ كما كان: continue)
                        rate_limit.sleep_after_429(e, time.sleep)
                        logger.error(f"Error extracting thumbnail for video {video['id']}: {e}")
                        failed_count += 1
                        continue
                
                # إرسال النتيجة
                bot.send_message(
                    admin_id,
                    f"✅ <b>اكتمل استخراج Thumbnails!</b>\n\n"
                    f"📊 الإحصائيات:\n"
                    f"• نجح: {html_escape(str(total_updated))}\n"
                    f"• فشل: {html_escape(str(failed_count))}\n"
                    f"• المجموع: {html_escape(str(len(videos)))}",
                    parse_mode="HTML"
                )
                
                logger.info(f"🎉 Channel thumbnail extraction completed! Success: {total_updated}, Failed: {failed_count}")
                
            except Exception as e:
                logger.error(f"Error in channel thumbnail extraction: {e}", exc_info=True)
                try:
                    bot.send_message(
                        admin_id,
                        f"❌ حدث خطأ أثناء استخراج Thumbnails:\n{str(e)}"
                    )
                except Exception:
                    pass
        
        # تشغيل في thread منفصل
        thread = threading.Thread(target=extract_thumbnails_background, daemon=True)
        thread.start()
        
        return jsonify({
            "status": "success",
            "message": "Channel thumbnail extraction started. You will receive a message when complete."
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Admin extract channel thumbnails error: {e}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

@app.route('/admin/fix_videos_professional', methods=['GET'])
@management_route
def admin_fix_videos_professional():
    """الحل الاحترافي: جلب file_id و thumbnail من القناة"""
    try:
        import db_manager as db
        
        admin_id = request.args.get('admin_id')
        
        if not admin_id or int(admin_id) not in ADMIN_IDS:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        
        admin_id = int(admin_id)
        
        def fix_videos_background():
            """إصلاح الفيديوهات في الخلفية"""
            try:
                logger.info("🚀 Starting professional video fix...")
                
                # نجلب فقط الفيديوهات بدون file_id (وليس thumbnail)
                # لأن بعض الفيديوهات ليس لها thumbnails أصلاً
                sql = """
                    SELECT id, message_id, chat_id, file_id, thumbnail_file_id
                    FROM video_archive
                    WHERE message_id IS NOT NULL 
                      AND chat_id IS NOT NULL
                      AND file_id IS NULL
                    ORDER BY id ASC
                    LIMIT 100
                """
                videos = db.execute_query(sql, fetch="all")
                
                if not videos:
                    bot.send_message(admin_id, "✅ جميع الفيديوهات لديها file_id و thumbnail بالفعل!")
                    return
                
                total_updated = 0
                failed_count = 0
                
                for video in videos:
                    try:
                        # دائماً نحتاج إعادة جلب file_id من القناة لأن الموجود قد يكون Document
                        # وليس Video، لذلك نتجاهل file_id الموجود ونجلب الصحيح
                        try:
                            forwarded = bot.forward_message(
                                chat_id=admin_id,
                                from_chat_id=video['chat_id'],
                                message_id=video['message_id']
                            )
                            
                            if forwarded.video:
                                new_file_id = forwarded.video.file_id
                                new_thumbnail_id = forwarded.video.thumb.file_id if forwarded.video.thumb else None
                                
                                # تحديث file_id و thumbnail (حتى لو كان thumbnail = NULL)
                                update_sql = """
                                    UPDATE video_archive
                                    SET file_id = %s,
                                        thumbnail_file_id = %s
                                    WHERE id = %s
                                """
                                db.execute_query(update_sql, (new_file_id, new_thumbnail_id, video['id']), commit=True)
                                total_updated += 1
                                
                                if new_thumbnail_id:
                                    logger.info(f"✅ Updated file_id + thumbnail for video {video['id']}")
                                else:
                                    logger.info(f"✅ Updated file_id (no thumbnail) for video {video['id']}")
                            else:
                                failed_count += 1
                                logger.warning(f"⚠️ No video in forwarded message for video {video['id']}")
                            
                            # حذف الرسالة المُعاد توجيهها
                            try:
                                bot.delete_message(admin_id, forwarded.message_id)
                            except Exception:
                                pass
                        except Exception as e:
                            # 429 رسمي: انتظار retry_after قبل الفيديو التالي (لا إعادة محاولة)
                            rate_limit.sleep_after_429(e, time.sleep)
                            logger.error(f"Error forwarding video {video['id']}: {e}")
                            failed_count += 1
                        
                        time.sleep(0.3)
                        
                    except Exception as e:
                        logger.error(f"Error fixing video {video['id']}: {e}")
                        failed_count += 1
                        continue
                
                bot.send_message(
                    admin_id,
                    f"✅ <b>اكتمل الإصلاح الاحترافي!</b>\n\n"
                    f"📊 الإحصائيات:\n"
                    f"• نجح: {html_escape(str(total_updated))}\n"
                    f"• فشل: {html_escape(str(failed_count))}\n"
                    f"• المجموع: {html_escape(str(len(videos)))}\n\n"
                    f"💡 شغّل المسار مرة أخرى لإصلاح المزيد",
                    parse_mode="HTML"
                )
                
            except Exception as e:
                logger.error(f"Error in fix videos background: {e}", exc_info=True)
                try:
                    bot.send_message(admin_id, f"❌ حدث خطأ أثناء الإصلاح:\n{str(e)}")
                except Exception:
                    pass
        
        thread = threading.Thread(target=fix_videos_background, daemon=True)
        thread.start()
        
        return jsonify({
            "status": "success",
            "message": "Professional video fix started. You will receive a message when complete."
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Admin fix videos error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500
@app.route("/admin/optimize_db", methods=["GET", "POST"])
@management_route
def admin_optimize_db():
    """
    تحسين قاعدة البيانات عبر الويب: إنشاء الفهارس.
    """
    try:
        import threading
        # import db_optimizer dynamically to avoid circular imports or early init
        import db_optimizer

        admin_id = request.args.get('admin_id') or request.form.get('admin_id')

        if not admin_id:
            return jsonify({
                "status": "error",
                "message": "Missing admin_id parameter"
            }), 400

        try:
            admin_id = int(admin_id)
        except ValueError:
            return jsonify({
                "status": "error",
                "message": "Invalid admin_id"
            }), 400

        if admin_id not in ADMIN_IDS:
            return jsonify({
                "status": "error",
                "message": "Unauthorized"
            }), 403

        def optimize_background():
            """تنفيذ التحسين في الخلفية"""
            try:
                logger.info("🚀 Starting database optimization from web...")
                
                bot.send_message(
                    admin_id,
                    "🔧 <b>بدء عملية تحسين قاعدة البيانات</b>...\n"
                    "سيتم إنشاء الفهارس لزيادة سرعة البحث.\n"
                    "قد تستغرق العملية دقيقة أو دقيقتين.",
                    parse_mode="HTML"
                )
                
                result = db_optimizer.main()
                
                if result:
                    msg = "✅ <b>تم تحسين قاعدة البيانات بنجاح!</b>\nأصبح البحث الآن أسرع."
                else:
                    msg = "⚠️ <b>انتهت العملية مع بعض الملاحظات</b>\nراجع السجلات للتفاصيل."
                    
                bot.send_message(admin_id, msg, parse_mode="HTML")
                logger.info(f"🎉 API Optimization completed! Result: {result}")
                
            except Exception as e:
                logger.error(f"Error in background optimization: {e}", exc_info=True)
                try:
                    bot.send_message(
                        admin_id,
                        f"❌ حدث خطأ أثناء تحسين القاعدة:\n{str(e)}"
                    )
                except Exception:
                    pass

        # تشغيل في thread منفصل
        thread = threading.Thread(target=optimize_background, daemon=True)
        thread.start()

        return jsonify({
            "status": "success",
            "message": "Optimization started in background. You will receive a message when complete."
        })

    except Exception as e:
        logger.error(f"Admin optimize db error: {e}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

@app.route("/admin/migrate_database", methods=["GET", "POST"])
@management_route
def admin_migrate_database():
    """
    ترحيل قاعدة البيانات عبر الويب: ترحيل البيانات من الجداول القديمة وحذفها.
    الاستخدام: https://your-bot.onrender.com/admin/migrate_database?admin_id=YOUR_ID
    """
    try:
        import threading
        import psycopg2
        from psycopg2.extras import DictCursor
        
        admin_id = request.args.get('admin_id') or request.form.get('admin_id')
        
        if not admin_id:
            return jsonify({
                "status": "error",
                "message": "Missing admin_id parameter. Usage: /admin/migrate_database?admin_id=YOUR_ID"
            }), 400
        
        try:
            admin_id = int(admin_id)
        except ValueError:
            return jsonify({
                "status": "error",
                "message": "Invalid admin_id"
            }), 400
        
        if admin_id not in ADMIN_IDS:
            return jsonify({
                "status": "error",
                "message": "Unauthorized"
            }), 403
        
        # خريطة الجداول القديمة -> الجديدة
        TABLE_MAPPINGS = {
            'videoarchive': 'video_archive',
            'botusers': 'bot_users',
            'userfavorites': 'user_favorites',
            'userhistory': 'user_history',
            'videoratings': 'video_ratings',
            'userstates': 'user_states',
            'botsettings': 'bot_settings',
            'requiredchannels': 'required_channels'
        }
        
        def table_exists(cursor, table_name):
            cursor.execute("""
                SELECT EXISTS (
                    SELECT FROM information_schema.tables 
                    WHERE table_schema = 'public' AND table_name = %s
                )
            """, (table_name,))
            return cursor.fetchone()[0]
        
        def get_table_count(cursor, table_name):
            try:
                cursor.execute(f"SELECT COUNT(*) FROM {table_name}")
                return cursor.fetchone()[0]
            except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                return 0
        
        def migrate_background():
            """تنفيذ الترحيل في الخلفية"""
            try:
                from urllib.parse import urlparse
                
                result = urlparse(DATABASE_URL)
                db_config = {
                    'user': result.username,
                    'password': result.password,
                    'host': result.hostname,
                    'port': result.port,
                    'dbname': result.path[1:]
                }
                
                conn = psycopg2.connect(**db_config)
                cursor = conn.cursor(cursor_factory=DictCursor)
                
                bot.send_message(
                    admin_id,
                    "🔄 <b>بدء عملية ترحيل قاعدة البيانات</b>...\n"
                    "سيتم تحليل الجداول وترحيل البيانات.",
                    parse_mode="HTML"
                )
                
                # تحليل الجداول
                analysis_text = "📊 <b>تحليل الجداول:</b>\n\n"
                tables_to_drop = []
                
                for old_table, new_table in TABLE_MAPPINGS.items():
                    old_exists = table_exists(cursor, old_table)
                    new_exists = table_exists(cursor, new_table)
                    
                    old_count = get_table_count(cursor, old_table) if old_exists else 0
                    new_count = get_table_count(cursor, new_table) if new_exists else 0
                    
                    # 📊 أسماء الجداول ثابتة معروفة: نعرضها ككود محاط بوسوم ثابتة
                    if old_exists:
                        tables_to_drop.append(old_table)
                        status = "⚠️" if old_count > 0 else "🔵"
                        analysis_text += (f"{status} <code>{old_table}</code> "
                                          f"({html_escape(str(old_count))}) → "
                                          f"<code>{new_table}</code> "
                                          f"({html_escape(str(new_count))})\n")
                    else:
                        analysis_text += f"✅ <code>{old_table}</code> (غير موجود)\n"
                
                bot.send_message(admin_id, analysis_text, parse_mode="HTML")
                
                if not tables_to_drop:
                    bot.send_message(
                        admin_id,
                        "✅ <b>قاعدة البيانات نظيفة!</b>\n"
                        "لا توجد جداول قديمة للحذف.",
                        parse_mode="HTML"
                    )
                    cursor.close()
                    conn.close()
                    return
                
                # حذف الجداول القديمة
                deleted_count = 0
                for table in tables_to_drop:
                    try:
                        cursor.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
                        deleted_count += 1
                        logger.info(f"✅ Dropped table: {table}")
                    except Exception as e:
                        logger.error(f"Error dropping {table}: {e}")
                
                conn.commit()
                
                # تنظيف sequences
                old_sequences = [
                    'videoarchive_id_seq',
                    'userfavorites_id_seq',
                    'userhistory_id_seq',
                    'videoratings_id_seq',
                    'requiredchannels_id_seq'
                ]
                
                for seq in old_sequences:
                    try:
                        cursor.execute(f"DROP SEQUENCE IF EXISTS {seq} CASCADE")
                    except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                        pass
                
                conn.commit()
                
                # النتيجة النهائية
                bot.send_message(
                    admin_id,
                    f"✅ <b>اكتمل الترحيل بنجاح!</b>\n\n"
                    f"🗑️ تم حذف {html_escape(str(deleted_count))} جدول قديم\n"
                    f"🧹 تم تنظيف الـ sequences",
                    parse_mode="HTML"
                )
                
                cursor.close()
                conn.close()
                logger.info("🎉 Database migration completed!")
                
            except Exception as e:
                logger.error(f"Migration error: {e}", exc_info=True)
                try:
                    bot.send_message(
                        admin_id,
                        f"❌ حدث خطأ أثناء الترحيل:\n<code>{html_escape(str(e))}</code>",
                        parse_mode="HTML"
                    )
                except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                    pass
        
        # تشغيل في thread منفصل
        thread = threading.Thread(target=migrate_background, daemon=True)
        thread.start()
        
        return jsonify({
            "status": "success",
            "message": "Database migration started. You will receive a Telegram message with results."
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Admin migrate database error: {e}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
@app.route("/webhook_info", methods=["GET"])
@management_route
def webhook_info():
    try:
        info = bot.get_webhook_info()
        webhook_url = getattr(info, "url", "") or ""
        # الرابط يحتوي BOT_TOKEN: نعرض المسار فقط دون التوكن
        safe_url = ""
        if webhook_url and BOT_TOKEN:
            safe_url = webhook_url.replace(BOT_TOKEN, "<redacted>")
        return jsonify({
            "url": safe_url,
            "pending_updates": getattr(info, "pending_update_count", None),
            "last_error": getattr(info, "last_error_message", None),
            "max_connections": getattr(info, "max_connections", None),
            "allowed_updates": getattr(info, "allowed_updates", None),
        })
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Webhook info error: {e}")
        return jsonify({"error": "server_error"}), 500

@app.route("/thumbnail/<file_id>", methods=["GET"])
def get_thumbnail(file_id):
    """
    مسار لعرض الصور المصغرة.
    يعيد التوجيه إلى مسار وسيط على نفس المضيف يعيد إرسال الملف بالتوكن من الخادم،
    فلا يظهر BOT_TOKEN في الرابط المُعاد ولا في سجل المتصفح/الوسيط.
    """
    try:
        # جلب مسار الملف من تيليجرام
        file_info = bot.get_file(file_id)
        file_path = getattr(file_info, "file_path", None)
        if not file_path:
            abort(404)

        # رابط الوسيط يُبنى من APP_URL (المُتحقق منه HTTPS) لا من عنوان الطلب،
        # تفادياً لأي إعادة توجيه مفتوحة بقرار المتصل.
        from urllib.parse import quote
        from flask import redirect
        if not APP_URL:
            abort(404)
        proxy_url = f"{APP_URL.rstrip('/')}/telegram_file/{quote(file_path, safe='/')}"
        return redirect(proxy_url)
        
    except HTTPException:
        raise
    except Exception as e:
        # لا نسجل التوكن ولا العنوان الكامل
        logger.error(f"Thumbnail fetch error for file_id={str(file_id)[:16]}...: {e}")
        abort(404)

def _is_unsafe_file_path(file_path):
    """رفض مسارات غير آمنة قبل استخدامها في بناء رابط تيليجرام.

    نمنع العناصر النسبية ``..``، المسارات المطلقة، روابط خارجية (``://``)،
    وحروف التحكم، حتى لا يستطيع العميل توجيه الطلب الخادمي إلى مسار مختلف.
    """
    if not file_path:
        return True
    if file_path.startswith("/"):
        return True
    if "://" in file_path:
        return True
    if ".." in file_path.split("/"):
        return True
    # أي حارف تحكم أو رموز استعلام/مقطع غير مقبولة داخل مسار ملف
    for ch in file_path:
        if ord(ch) < 0x20 or ch in ("?", "#", "%"):
            return True
    return False


@app.route("/telegram_file/<path:file_path>", methods=["GET"])
def telegram_file_proxy(file_path):
    """وسيط يحمّل ملف تيليجرام على الخادم ويُعيد مضمونه بلا توكن للعميل.

    بدلاً من إعادة توجيه 302 إلى ``api.telegram.org`` مع التوكن في ترويسة
    ``Location`` (تسريب)، يحمّل الخادم الملف باستخدام التوكن وبثّ المضمون
    للراعي. التوكن يبقى داخل الخادم فقط ولا يظهر في أي ترويسة أو رابط يصل
    للعميل؛ فشل التحميل يُعيد 502 بلا أسرار.
    """
    if not BOT_TOKEN or not file_path:
        abort(404)
    if _is_unsafe_file_path(file_path):
        abort(400)
    from urllib.parse import quote
    file_url = "https://api.telegram.org/file/bot{0}/{1}".format(
        BOT_TOKEN, quote(file_path, safe="/"))
    try:
        import requests
        upstream = requests.get(file_url, timeout=30, stream=True)
    except Exception as exc:  # noqa: BLE001 - فشل الشبكة لا يجب أن يُسرب التوكن
        logger.warning("Telegram file fetch failed: %s", type(exc).__name__)
        abort(502)

    if upstream.status_code != 200:
        logger.warning("Telegram file fetch returned %s", upstream.status_code)
        upstream.close()
        abort(502)

    # الإغلاق بعد استهلاك التدفق بالكامل، لا قبله: إغلاق قبل قراءات
    # ``iter_content`` يُفرغ الجسم ويعيد استجابة فارغة (200 بلا صورة).
    def _stream():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    headers = {
        "Content-Type": upstream.headers.get("Content-Type",
                                             "application/octet-stream"),
        "Cache-Control": "private, max-age=300",
    }
    content_length = upstream.headers.get("Content-Length")
    if content_length:
        headers["Content-Length"] = content_length
    return Response(_stream(), status=200, headers=headers)


@app.route("/admin/publish_commands", methods=["POST"])
@management_route
def admin_publish_commands():
    """إعادة نشر قائمة الأوامر (BotCommand) للأعضاء والأدمن. يعيد التقرير فقط بلا أسرار."""
    try:
        report = publish_command_menu(bot, ADMIN_IDS)
        logger.info("✅ Command menu re-published from management route")
        return jsonify({"status": "success", "report": report})
    except HTTPException:
        raise
    except Exception as e:
        # لا نكشف أي توكن أو تفاصيل حساسة
        logger.error(f"Publish commands error: {type(e).__name__}")
        return jsonify({"status": "error", "message": "server_error"}), 500

@app.route("/admin/diagnose_file_ids", methods=["GET", "POST"])
@management_route
def admin_diagnose_file_ids():
    """
    تشخيص مشكلة file_id - يفحص 5 فيديوهات ويُقارن file_id المحفوظ مع الفعلي
    """
    try:
        admin_id = request.args.get('admin_id') or request.form.get('admin_id')
        
        if not admin_id:
            return jsonify({"status": "error", "message": "Missing admin_id parameter"}), 400
        
        admin_id = int(admin_id)
        if admin_id not in ADMIN_IDS:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        
        # جلب 5 فيديوهات للتشخيص
        from db_manager import execute_query
        videos = execute_query("""
            SELECT id, message_id, chat_id, file_id, content_type, caption
            FROM video_archive
            WHERE message_id IS NOT NULL AND chat_id IS NOT NULL AND file_id IS NOT NULL
            ORDER BY id DESC
            LIMIT 5
        """, fetch="all")
        
        if not videos:
            bot.send_message(admin_id, "❌ لا توجد فيديوهات للتشخيص!")
            return jsonify({"status": "error", "message": "No videos found"}), 404
        
        # تفاصيل التشخيص تُجمع منفصلة لتوضع داخل <blockquote expandable> (HTML حقيقي)
        # كل قيمة ديناميكية (caption/النوع/المعرّفات/نص الاستثناء) تُهرَّب قبل الإدراج.
        report_body = ""
        
        for v in videos:
            try:
                # إعادة توجيه الفيديو لفحص نوعه الحقيقي
                forwarded = bot.forward_message(
                    chat_id=admin_id,
                    from_chat_id=v['chat_id'],
                    message_id=v['message_id']
                )
                
                actual_type = "UNKNOWN"
                actual_file_id = None
                
                if forwarded.video:
                    actual_type = "VIDEO"
                    actual_file_id = forwarded.video.file_id
                elif forwarded.document:
                    actual_type = "DOCUMENT"
                    actual_file_id = forwarded.document.file_id
                
                # مقارنة
                stored_file_id = v['file_id']
                match = "✅" if stored_file_id == actual_file_id else "❌"
                
                # caption ديناميكي: يُهرَّب كاملاً (لا تنقية يدوية لرموز Markdown)
                caption_short = html_escape((v['caption'] or "بدون عنوان")[:30])
                
                report_body += f"📹 ID {html_escape(str(v['id']))}: {caption_short}\n"
                report_body += f"   النوع الفعلي: {html_escape(str(actual_type))}\n"
                report_body += f"   النوع المحفوظ: {html_escape(str(v['content_type'] or 'NULL'))}\n"
                report_body += f"   file_id متطابق: {match}\n\n"
                
                # حذف الرسالة المُعاد توجيهها
                try:
                    bot.delete_message(admin_id, forwarded.message_id)
                except Exception:
                    pass
                
                # تأخير الإيقاع العادي في مسار النجاح فقط (كما كان؛ لا نوم على الخطأ)
                time.sleep(0.3)
                
            except Exception as e:
                # 429 رسمي: انتظار retry_after قبل الفيديو التالي (لا إعادة محاولة،
                # ولا نوم إيقاع عادي في مسار الخطأ)
                rate_limit.sleep_after_429(e, time.sleep)
                report_body += (f"📹 ID {html_escape(str(v['id']))}: ❌ خطأ: "
                                f"{html_escape(str(e)[:50])}\n\n")
        report = ("🔍 <b>تقرير التشخيص</b>\n\n"
                  "<blockquote expandable>" + report_body.rstrip() + "</blockquote>")

        bot.send_message(admin_id, report, parse_mode="HTML")
        
        return jsonify({"status": "success", "message": "Diagnosis sent to admin"})
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except ApiTelegramException as e:
        # 429 رسمي: انتظار retry_after المعلن قبل تقرير الخطأ (لا إعادة محاولة)
        rate_limit.sleep_after_429(e, time.sleep)
        logger.error(f"Diagnosis error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500
    except Exception as e:
        logger.error(f"Diagnosis error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/admin/db_stats", methods=["GET"])
@management_route
def admin_db_stats():
    """
    إحصائيات شاملة لقاعدة البيانات - لفحص حالة الفيديوهات
    """
    try:
        import psycopg2
        from psycopg2.extras import DictCursor
        
        admin_id = request.args.get('admin_id')
        
        if not admin_id:
            return jsonify({"status": "error", "message": "Missing admin_id parameter"}), 400
        
        admin_id = int(admin_id)
        if admin_id not in ADMIN_IDS:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        
        conn = psycopg2.connect(DATABASE_URL)
        cursor = conn.cursor(cursor_factory=DictCursor)
        
        # إحصائيات مختلفة
        stats = {}
        
        # إجمالي الفيديوهات
        cursor.execute("SELECT COUNT(*) FROM video_archive")
        stats['total_videos'] = cursor.fetchone()[0]
        
        # فيديوهات مع file_id صالح (أكثر من 20 حرف)
        cursor.execute("SELECT COUNT(*) FROM video_archive WHERE file_id IS NOT NULL AND LENGTH(file_id) >= 20")
        stats['valid_file_id'] = cursor.fetchone()[0]
        
        # فيديوهات بدون file_id
        cursor.execute("SELECT COUNT(*) FROM video_archive WHERE file_id IS NULL")
        stats['null_file_id'] = cursor.fetchone()[0]
        
        # فيديوهات مع file_id قصير
        cursor.execute("SELECT COUNT(*) FROM video_archive WHERE file_id IS NOT NULL AND LENGTH(file_id) < 20")
        stats['short_file_id'] = cursor.fetchone()[0]
        
        # فيديوهات حسب content_type
        cursor.execute("SELECT content_type, COUNT(*) FROM video_archive GROUP BY content_type")
        stats['by_content_type'] = {row[0] or 'NULL': row[1] for row in cursor.fetchall()}
        
        # أحدث 5 أخطاء في البحث (فيديوهات موجودة لكن بدون file_id صالح)
        cursor.execute("""
            SELECT id, caption, file_id, content_type 
            FROM video_archive 
            WHERE file_id IS NULL OR LENGTH(file_id) < 20
            ORDER BY id DESC 
            LIMIT 5
        """)
        stats['problem_videos'] = [dict(row) for row in cursor.fetchall()]
        
        cursor.close()
        conn.close()
        
        # إرسال التقرير للأدمن
        report = (
            f"📊 إحصائيات قاعدة البيانات\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"📹 إجمالي الفيديوهات: {stats['total_videos']:,}\n"
            f"✅ file_id صالح: {stats['valid_file_id']:,}\n"
            f"❌ file_id فارغ: {stats['null_file_id']:,}\n"
            f"⚠️ file_id قصير: {stats['short_file_id']:,}\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"📂 حسب النوع:\n"
        )
        for ct, count in stats['by_content_type'].items():
            report += f"  • {ct}: {count:,}\n"
        
        if stats['problem_videos']:
            report += f"\n❗ فيديوهات بها مشكلة:\n"
            for v in stats['problem_videos'][:3]:
                caption = (v['caption'] or 'بدون عنوان')[:30]
                report += f"  • ID {v['id']}: {caption}\n"
        
        bot.send_message(admin_id, report)
        
        return jsonify({
            "status": "success",
            "stats": stats
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"DB stats error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/admin/fix_content_types", methods=["GET", "POST"])
@management_route
def admin_fix_content_types():
    """
    إصلاح أنواع المحتوى (Video/Document) بشكل تلقائي
    يقوم بالتحقق من كل فيديو عبر محاولة إرساله كفيديو
    """
    try:
        import threading
        import psycopg2
        
        admin_id = request.args.get('admin_id')
        limit = int(request.args.get('limit', 10000))
        query_text = request.args.get('q')  # بحث مخصص
        
        if not admin_id:
            return jsonify({"status": "error", "message": "Missing admin_id parameter"}), 400
        
        admin_id = int(admin_id)
        if admin_id not in ADMIN_IDS:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403

        def fix_task(admin_id, limit, query_text):
            conn = None
            try:
                conn = psycopg2.connect(DATABASE_URL)
                cursor = conn.cursor()
                
                if query_text:
                    # فحص نتائج بحث معينة فقط
                    search_pattern = f"%{query_text}%"
                    cursor.execute("""
                        SELECT id, file_id, caption, content_type 
                        FROM video_archive 
                        WHERE file_id IS NOT NULL 
                          AND LENGTH(file_id) >= 20
                          AND (caption ILIKE %s OR file_name ILIKE %s)
                        ORDER BY id DESC 
                        LIMIT %s
                    """, (search_pattern, search_pattern, limit))
                    bot.send_message(admin_id, f"🔍 جاري فحص الفيديوهات التي تحتوي على '{query_text}'...")
                else:
                    # فحص الكل
                    cursor.execute("""
                        SELECT id, file_id, caption, content_type 
                        FROM video_archive 
                        WHERE file_id IS NOT NULL 
                          AND LENGTH(file_id) >= 20
                        ORDER BY id DESC 
                        LIMIT %s
                    """, (limit,))
                
                videos = cursor.fetchall()
                
                total = len(videos)
                fixed_docs = 0
                confirmed_videos = 0
                errors = 0
                
                bot.send_message(admin_id, f"🛠️ بدأ فحص {total} فيديو... سيتم إعلامك عند الانتهاء.")
                
                for index, v in enumerate(videos):
                    vid, file_id, caption, current_type = v
                    
                    try:
                        # نحاول إرسال الفيديو كفيديو (بشكل صامت)
                        # نرسله لنفس الأدمن
                        msg = bot.send_video(
                            admin_id, 
                            file_id, 
                            caption="Test", 
                            disable_notification=True
                        )
                        
                        # نجح الإرسال كفيديو -> هو فيديو حقاً
                        # الأهم: نأخذ الـ file_id الجديد من الرسالة ونحفظه!
                        # لأن الـ file_id القديم قد يكون Document ID وهذا يسبب فشل الـ Inline
                        new_file_id = msg.video.file_id
                        
                        if new_file_id != file_id or current_type != 'VIDEO':
                            cursor.execute(
                                "UPDATE video_archive SET content_type = 'VIDEO', file_id = %s WHERE id = %s", 
                                (new_file_id, vid)
                            )
                            conn.commit()
                            # إذا تغير الـ file_id نعتبره إصلاح
                            if new_file_id != file_id:
                                fixed_docs += 1 # نعده كإصلاح لأنه تم تحديث الـ ID
                            else:
                                confirmed_videos += 1
                        else:
                            confirmed_videos += 1
                        
                        # نحذف رسالة الاختبار فوراً
                        try:
                            bot.delete_message(admin_id, msg.message_id)
                        except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                            pass
                            
                    except ApiTelegramException as e:
                        if "VIDEO_CONTENT_TYPE_INVALID" in str(e) or "Wrong file identifier/HTTP URL specified" in str(e):
                            # فشل كفيديو -> هو وثيقة (Document)
                            if current_type != 'DOCUMENT':
                                cursor.execute("UPDATE video_archive SET content_type = 'DOCUMENT' WHERE id = %s", (vid,))
                                conn.commit()
                                # لا نزيد العداد هنا لأننا نركز على تحويل الـ IDs

                        else:
                            # خطأ آخر (مثل FloodWait)
                            logger.error(f"Error checking video {vid}: {e}")
                            errors += 1
                            # 429 رسمي: ننتظر retry_after المعلن؛ البديل الثابت 10 ثوانٍ
                            # يبقى فقط عند غياب القيمة الرسمية (لا إعادة محاولة للإرسال)
                            if not rate_limit.sleep_after_429(e, time.sleep) and "Retry in" in str(e):
                                time.sleep(10) # انتظار طويل إذا كان FloodWait
                    
                    except Exception as e:
                        logger.error(f"Unexpected error checking video {vid}: {e}")
                        errors += 1
                    
                    # تجنب الـ Flood Limits
                    time.sleep(0.5)
                    
                    # تحديث الحالة كل 50 فيديو
                    if (index + 1) % 50 == 0:
                        logger.info(f"Progress: {index + 1}/{total} (Fixed: {fixed_docs}, Confirmed: {confirmed_videos})")
                
                cursor.close()
                conn.close()
                
                report = (
                    f"✅ <b>تم انتهاء الفحص والإصلاح</b>\n\n"
                    f"📊 الإجمالي: {html_escape(str(total))}\n"
                    f"📹 فيديوهات مؤكدة: {html_escape(str(confirmed_videos))}\n"
                    f"📄 تم تحويلها لوثائق: {html_escape(str(fixed_docs))}\n"
                    f"❌ أخطاء: {html_escape(str(errors))}\n\n"
                    f"الآن يمكنك إعادة تفعيل ميزة الصور المصغرة! 🖼️"
                )
                bot.send_message(admin_id, report, parse_mode="HTML")
                
            except Exception as e:
                logger.error(f"Fix task error: {e}", exc_info=True)
                bot.send_message(admin_id, f"❌ حدث خطأ أثناء الفحص: {e}")
                if conn: conn.close()
        
        # تشغيل في الخلفية
        thread = threading.Thread(target=fix_task, args=(admin_id, limit, query_text))
        thread.daemon = True
        thread.start()
        
        return jsonify({
            "status": "success", 
            "message": "Task started in background. You will receive a report via Telegram."
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Endpoint error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/admin/test_search", methods=["GET"])
@management_route
def admin_test_search():
    """
    فحص البحث - يظهر ماذا يحدث عند البحث عن كلمة معينة
    """
    try:
        import psycopg2
        from psycopg2.extras import DictCursor
        
        admin_id = request.args.get('admin_id')
        query = request.args.get('q', '')
        
        if not admin_id:
            return jsonify({"status": "error", "message": "Missing admin_id parameter"}), 400
        
        if not query:
            return jsonify({"status": "error", "message": "Missing q (query) parameter. Use ?q=كلمة"}), 400
        
        admin_id = int(admin_id)
        if admin_id not in ADMIN_IDS:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        
        conn = psycopg2.connect(DATABASE_URL)
        cursor = conn.cursor(cursor_factory=DictCursor)
        
        search_pattern = f"%{query}%"
        
        # البحث في caption
        cursor.execute("""
            SELECT id, caption, file_name, content_type 
            FROM video_archive 
            WHERE caption ILIKE %s 
            LIMIT 10
        """, (search_pattern,))
        caption_results = cursor.fetchall()
        
        # البحث في file_name
        cursor.execute("""
            SELECT id, caption, file_name, content_type 
            FROM video_archive 
            WHERE file_name ILIKE %s 
            LIMIT 10
        """, (search_pattern,))
        filename_results = cursor.fetchall()
        
        # البحث الكامل (مثل inline)
        cursor.execute("""
            SELECT id, caption, file_name, file_id, content_type 
            FROM video_archive 
            WHERE file_id IS NOT NULL 
              AND LENGTH(file_id) >= 20
              AND (caption ILIKE %s OR file_name ILIKE %s)
            LIMIT 10
        """, (search_pattern, search_pattern))
        full_results = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        # إرسال التقرير
        report = f"🔍 فحص البحث عن: {query}\n"
        report += "━━━━━━━━━━━━━━━━━━━\n"
        
        report += f"\n📝 نتائج في caption: {len(caption_results)}\n"
        for r in caption_results[:3]:
            caption = (r['caption'] or '')[:40]
            report += f"  • ID {r['id']}: {caption}\n"
        
        report += f"\n📁 نتائج في file_name: {len(filename_results)}\n"
        for r in filename_results[:3]:
            fname = (r['file_name'] or '')[:40]
            report += f"  • ID {r['id']}: {fname}\n"
        
        report += f"\n✅ نتائج البحث الكامل (inline): {len(full_results)}\n"
        for r in full_results[:3]:
            caption = (r['caption'] or r['file_name'] or '')[:40]
            report += f"  • ID {r['id']}: {caption}\n"
        
        if not full_results:
            report += "\n⚠️ لا نتائج! تحقق من أن الكلمة موجودة في عنوان الفيديو"
        
        bot.send_message(admin_id, report)
        
        return jsonify({
            "status": "success",
            "query": query,
            "caption_results": len(caption_results),
            "filename_results": len(filename_results),
            "full_results": len(full_results)
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Test search error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/admin/debug_search", methods=["GET"])
@management_route
def admin_debug_search():
    """
    فحص تفصيلي للبحث - يُقارن بين البحث البسيط والمعقد
    """
    try:
        import psycopg2
        from psycopg2.extras import DictCursor
        
        admin_id = request.args.get('admin_id')
        query = request.args.get('q', '')
        
        if not admin_id:
            return jsonify({"status": "error", "message": "Missing admin_id parameter"}), 400
        
        if not query:
            return jsonify({"status": "error", "message": "Missing q (query) parameter"}), 400
        
        admin_id = int(admin_id)
        if admin_id not in ADMIN_IDS:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        
        conn = psycopg2.connect(DATABASE_URL)
        cursor = conn.cursor(cursor_factory=DictCursor)
        
        search_pattern = f"%{query}%"
        results = {}
        
        # 1. بحث بسيط جداً (بدون JOINs)
        start = time.time()
        cursor.execute("""
            SELECT id, caption, file_name, file_id, content_type,
                   LENGTH(file_id) as file_id_len
            FROM video_archive 
            WHERE caption ILIKE %s OR file_name ILIKE %s
            ORDER BY id DESC LIMIT 10
        """, (search_pattern, search_pattern))
        simple_results = cursor.fetchall()
        results['simple_search'] = {
            'count': len(simple_results),
            'time_ms': round((time.time() - start) * 1000, 2),
            'samples': []
        }
        for r in simple_results[:5]:
            results['simple_search']['samples'].append({
                'id': r['id'],
                'caption': (r['caption'] or '')[:30],
                'file_id_len': r['file_id_len'],
                'content_type': r['content_type']
            })
        
        # 2. بحث مع شرط file_id
        start = time.time()
        cursor.execute("""
            SELECT id, caption, file_name, file_id, content_type
            FROM video_archive 
            WHERE (caption ILIKE %s OR file_name ILIKE %s)
              AND file_id IS NOT NULL 
              AND LENGTH(file_id) >= 20
            ORDER BY id DESC LIMIT 10
        """, (search_pattern, search_pattern))
        filtered_results = cursor.fetchall()
        results['filtered_search'] = {
            'count': len(filtered_results),
            'time_ms': round((time.time() - start) * 1000, 2)
        }
        
        # 3. بحث كامل (مثل inline)
        start = time.time()
        cursor.execute("""
            SELECT 
                v.id, v.file_id, v.caption, v.file_name, v.view_count,
                v.thumbnail_file_id, v.chat_id, v.message_id, v.content_type,
                c.name as category_name
            FROM video_archive v
            LEFT JOIN categories c ON v.category_id = c.id
            WHERE 
                v.file_id IS NOT NULL 
                AND LENGTH(v.file_id) >= 20
                AND (
                    v.caption ILIKE %s OR 
                    v.file_name ILIKE %s OR 
                    c.name ILIKE %s
                )
            ORDER BY v.view_count DESC
            LIMIT 25
        """, (search_pattern, search_pattern, search_pattern))
        full_results = cursor.fetchall()
        results['inline_search'] = {
            'count': len(full_results),
            'time_ms': round((time.time() - start) * 1000, 2)
        }
        
        cursor.close()
        conn.close()
        
        # إرسال التقرير
        report = f"🔬 فحص تفصيلي للبحث عن: {query}\n"
        report += "━━━━━━━━━━━━━━━━━━━\n\n"
        
        report += f"📌 بحث بسيط: {results['simple_search']['count']} نتيجة ({results['simple_search']['time_ms']}ms)\n"
        for s in results['simple_search']['samples'][:3]:
            report += f"  • ID {s['id']}: len={s['file_id_len']}, type={s['content_type']}\n"
        
        report += f"\n📌 بحث مع فلتر file_id: {results['filtered_search']['count']} نتيجة ({results['filtered_search']['time_ms']}ms)\n"
        
        report += f"\n📌 بحث inline الكامل: {results['inline_search']['count']} نتيجة ({results['inline_search']['time_ms']}ms)\n"
        
        if results['simple_search']['count'] > 0 and results['inline_search']['count'] == 0:
            report += "\n⚠️ الفيديوهات موجودة لكن file_id غير صالح أو قصير!"
        elif results['simple_search']['count'] == 0:
            report += "\n⚠️ الكلمة غير موجودة في أي caption أو file_name!"
        
        bot.send_message(admin_id, report)
        
        return jsonify({
            "status": "success",
            "query": query,
            "results": results
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Debug search error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/admin/force_refresh_all_file_ids", methods=["GET", "POST"])
@management_route
def admin_force_refresh_all_file_ids():
    """
    إعادة جلب file_id لجميع الفيديوهات من القناة (حتى لو كان موجود)
    هذا يصلح المشكلة: الفيديوهات لديها file_id لكنه Document وليس Video
    """
    try:
        import threading
        import psycopg2
        from psycopg2.extras import DictCursor
        
        admin_id = request.args.get('admin_id') or request.form.get('admin_id')
        offset = int(request.args.get('offset', 0))  # إضافة offset للتصفح
        
        if not admin_id:
            return jsonify({
                "status": "error",
                "message": "Missing admin_id parameter"
            }), 400
        
        try:
            admin_id = int(admin_id)
        except ValueError:
            return jsonify({
                "status": "error",
                "message": "Invalid admin_id"
            }), 400
        
        if admin_id not in ADMIN_IDS:
            return jsonify({
                "status": "error",
                "message": "Unauthorized"
            }), 403
        
        def refresh_background():
            try:
                from urllib.parse import urlparse
                
                result = urlparse(DATABASE_URL)
                db_config = {
                    'user': result.username,
                    'password': result.password,
                    'host': result.hostname,
                    'port': result.port,
                    'dbname': result.path[1:]
                }
                
                conn = psycopg2.connect(**db_config)
                cursor = conn.cursor(cursor_factory=DictCursor)
                
                bot.send_message(
                    admin_id,
                    "🔄 <b>بدء إعادة جلب file_id لجميع الفيديوهات</b>...\n"
                    "⚠️ هذا سيستغرق وقتاً طويلاً!",
                    parse_mode="HTML"
                )
                
                # جلب جميع الفيديوهات (بغض النظر عن file_id) مع offset
                cursor.execute("""
                    SELECT id, message_id, chat_id
                    FROM video_archive
                    WHERE message_id IS NOT NULL 
                      AND chat_id IS NOT NULL
                    ORDER BY id ASC
                    LIMIT 100
                    OFFSET %s
                """, (offset,))
                videos = cursor.fetchall()
                
                if not videos:
                    bot.send_message(admin_id, "✅ لا توجد فيديوهات!")
                    cursor.close()
                    conn.close()
                    return
                
                total_updated = 0
                failed_count = 0
                video_count = 0
                doc_count = 0
                
                for video in videos:
                    try:
                        forwarded = bot.forward_message(
                            chat_id=admin_id,
                            from_chat_id=video['chat_id'],
                            message_id=video['message_id']
                        )
                        
                        if forwarded.video:
                            new_file_id = forwarded.video.file_id
                            new_thumbnail_id = forwarded.video.thumb.file_id if forwarded.video.thumb else None
                            content_type = "VIDEO"
                            
                            cursor.execute("""
                                UPDATE video_archive
                                SET file_id = %s,
                                    thumbnail_file_id = %s,
                                    content_type = %s
                                WHERE id = %s
                            """, (new_file_id, new_thumbnail_id, content_type, video['id']))
                            conn.commit()
                            total_updated += 1
                            video_count += 1
                            
                            logger.info(f"✅ Refreshed file_id for video {video['id']} (as {content_type})")
                        elif forwarded.document:
                            # الرسالة هي document وليست video - نسجل ذلك للتشخيص
                            new_file_id = forwarded.document.file_id
                            new_thumbnail_id = forwarded.document.thumb.file_id if forwarded.document.thumb else None
                            content_type = "DOCUMENT"
                            
                            cursor.execute("""
                                UPDATE video_archive
                                SET file_id = %s,
                                    thumbnail_file_id = %s,
                                    content_type = %s
                                WHERE id = %s
                            """, (new_file_id, new_thumbnail_id, content_type, video['id']))
                            conn.commit()
                            total_updated += 1
                            doc_count += 1
                            
                            logger.warning(f"⚠️ Video {video['id']} is actually a DOCUMENT, not a video!")
                        else:
                            failed_count += 1
                            logger.warning(f"⚠️ No video or document in forwarded message {video['id']}")
                        
                        try:
                            bot.delete_message(admin_id, forwarded.message_id)
                        except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                            pass
                        
                        # تأخير الإيقاع العادي في مسار النجاح فقط (كما كان؛ لا نوم على الخطأ)
                        time.sleep(0.3)
                        
                    except Exception as e:
                        # 429 رسمي: انتظار retry_after المعلن قبل الفيديو التالي (لا إعادة
                        # محاولة، ولا نوم إيقاع عادي في مسار الخطأ)
                        rate_limit.sleep_after_429(e, time.sleep)
                        logger.error(f"Error refreshing video {video['id']}: {e}")
                        failed_count += 1
                
                # إنشاء رابط المرة التالية
                next_offset = offset + 100
                next_url = f"{APP_URL}/admin/force_refresh_all_file_ids?admin_id={admin_id}&offset={next_offset}"
                
                message = (
                    f"✅ <b>اكتمل التحديث!</b>\n\n"
                    f"📊 الإحصائيات:\n"
                    f"• 🎬 فيديوهات حقيقية: {html_escape(str(video_count))}\n"
                    f"• 📄 مستندات (Documents): {html_escape(str(doc_count))}\n"
                    f"• ❌ فشل: {html_escape(str(failed_count))}\n"
                    f"• المجموع: {html_escape(str(len(videos)))}\n"
                    f"• Offset الحالي: {html_escape(str(offset))}\n\n"
                )
                
                if len(videos) == 100:
                    message += f"💡 للمتابعة، افتح:\n<code>{html_escape(next_url)}</code>"
                else:
                    message += "✅ <b>تم الانتهاء من جميع الفيديوهات!</b>"
                
                bot.send_message(admin_id, message, parse_mode="HTML")
                
                # مسح الـ cache بعد التحديث
                try:
                    from db_manager import clear_search_cache
                    clear_search_cache()
                    logger.info("Search cache cleared after force refresh")
                except Exception as cache_err:
                    logger.warning(f"Could not clear search cache: {cache_err}")
                
                cursor.close()
                conn.close()
                
            except Exception as e:
                # 429 رسمي في المسار العام: انتظار retry_after قبل تقرير الخطأ
                rate_limit.sleep_after_429(e, time.sleep)
                logger.error(f"Refresh error: {e}", exc_info=True)
                try:
                    bot.send_message(
                        admin_id,
                        f"❌ حدث خطأ:\n<code>{html_escape(str(e))}</code>",
                        parse_mode="HTML"
                    )
                except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                    pass
        
        thread = threading.Thread(target=refresh_background, daemon=True)
        thread.start()
        
        return jsonify({
            "status": "success",
            "message": "Refresh started. Check Telegram for results."
        })
        
    except HTTPException:
        # 400/403/404/429 تحتفظ بحالتها الأصلية بدل تحويلها إلى 500
        raise
    except Exception as e:
        logger.error(f"Admin force refresh error: {e}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500


# --- تهيئة البوت ---
def _set_ready_state(state, detail=None):
    """تسجيل حالة الجهوزية بشكل موحّد (يقرأه /ready ولا يلمس شبكة)."""
    app.config["READY_STATE"] = state
    app.config["READY_DETAIL"] = detail
    return state


def _miniapp_hourly_limit():
    """حد فتح المكتبة لكل IP في الساعة (إعداد الأدمن، 0 = بلا حد)."""
    try:
        from handlers.admin_handlers import miniapp_hourly_limit_by_ip
        return miniapp_hourly_limit_by_ip()
    except Exception as exc:
        logger.warning(f"⚠️ Mini App hourly limit unavailable: {type(exc).__name__}")
        return 0


def _register_miniapp():
    """تسجيل التطبيق المصغّر: فشله لا يؤثر على البوت أو الجهوزية إطلاقاً."""
    try:
        from miniapp import register_miniapp
        registered = register_miniapp(app, bot, hourly_limit_provider=_miniapp_hourly_limit)
        if registered:
            logger.info("✅ Mini App routes ready under /app")
        else:
            logger.info("Mini App routes were already registered")
        return bool(registered)
    except Exception as exc:
        # لا نص خطأ خام في السجلات (قد يحوي تفاصيل إعداد)
        logger.warning(f"⚠️ Mini App not registered (bot unaffected): {type(exc).__name__}")
        return False

def init_bot():
    # idempotent: gunicorn preload=False + post_fork hook could call twice in one
    # process (module import already triggers __main__ path in `python webhook_bot.py`).
    global _BOT_INIT_DONE
    if _BOT_INIT_DONE:
        return True
    logger.info("🤖 Initializing bot...")
    _set_ready_state("initializing")
    
    try:
        # فحص قاعدة البيانات
        verify_and_repair_schema()
        logger.info("✅ Database schema OK")
    except Exception as e:
        logger.error(f"❌ Database error: {e}")
        _set_ready_state("db_error", "database schema check failed")
        return False
    
    try:
        # تسجيل معالجات البوت
        register_all_handlers(bot, CHANNEL_ID, ADMIN_IDS)
        logger.info("✅ Bot handlers registered")
    except Exception as e:
        logger.error(f"❌ Handlers error: {e}")
        _set_ready_state("handlers_error", "handler registration failed")
        return False

    try:
        # قائمة الأوامر الأصلية (BotCommand): فشلها لا يؤثر على الجهوزية إطلاقاً
        report = publish_command_menu(bot, ADMIN_IDS)
        if report.get("default"):
            logger.info("✅ Command menu published (default + %s admin scopes)",
                        len(report.get("admins") or {}))
        else:
            logger.warning("⚠️ Command menu not published for default scope")
    except Exception as e:
        logger.warning(f"⚠️ Command menu publish failed (readiness unaffected): {type(e).__name__}")
    
    try:
        # إعداد webhook: لا حذف مسبق، ولا حذف للتحديثات المعلّقة إلا بالطلب الصريح
        result = _configure_webhook(
            drop_pending_updates=WEBHOOK_DROP_PENDING,
            allowed_updates=_webhook_allowed_updates(include_channel_post=True),
        )
        
        if result:
            # لا نطبع الرابط الكامل لأنه يحتوي BOT_TOKEN
            logger.info("✅ Webhook set (url redacted)")
        else:
            logger.warning("⚠️ Webhook setup failed")
    except Exception as e:
        logger.error(f"❌ Webhook error: {e}")
        # لا نتوقف هنا، سيتم إعداده لاحقاً
    
    # عامل حذف رسائل الجروبات: يبدأ بعد التأكد من وجود الجدول، ويستأنف من
    # قاعدة البيانات أي موعد معلّق (حتى بعد إعادة التشغيل). فشل بدء العامل لا
    # يمنع جهوزية البوت: الجدولة تبقى في قاعدة البيانات ويُستأنف في الجولة.
    try:
        # في الاختبارات يُستبدل bot بـ FakeBot بلا cleanup: نتجاهل البدء بهدوء
        cleanup = getattr(bot, "cleanup", None)
        if cleanup is not None:
            start_group_cleanup(cleanup)
    except Exception as e:
        logger.warning(f"⚠️ Group cleanup worker failed to start: {type(e).__name__}: {e}")
    
    _BOT_INIT_DONE = True
    _set_ready_state("ready")
    logger.info("🚀 Bot initialization completed!")
    
    # بدء تنظيف السجل
    start_history_cleanup()
    
    return True


# --- التطبيق المصغّر (Mini App): مسارات /app إضافية، معزولة عن فشل الإقلاع ---
_register_miniapp()


# --- تشغيل التطبيق ---
if __name__ == "__main__":
    logger.info("🔥 Starting Video Bot Webhook Server...")
    
    if not init_bot():
        logger.critical("💥 Bot initialization failed")
        exit(1)
    
    # تشغيل Flask على المنفذ الصحيح لـ Render
    logger.info(f"🌐 Starting Flask server on port {PORT}")
    app.run(host="0.0.0.0", port=PORT, debug=False)
