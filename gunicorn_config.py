# ==============================================================================
# ملف: gunicorn_config.py
# الوصف: إعدادات Gunicorn للإنتاج (بديل اختياري عن `python webhook_bot.py`)
# ==============================================================================
#
# نقطة التشغيل الفعلية على Render هي ``python webhook_bot.py`` (خدمة واحدة، خيط
# واحد للتنظيف). هذا الملف موجود لمن يريد تشغيل الخدمة عبر Gunicorn، ولهذا يجب أن
# يُحاكي السلوك نفسه بالضبط:
#
#   * ``preload_app = False`` **مهم**: التحميل المسبق ينسخ تجمع اتصالات قاعدة
#     البيانات وتوابعه من العملية الأب إلى كل عامل، فتفتح العمال على نفس
#     المقابس/الخيوط، ويتوفى الخيط (تنظيف الجروبات) بعد الانقسام فلا يعمل في أي
#     عامل. بدون تحميل مسبق يستورد كل عامل الوحدة من جديد ويسجّل معالجات الخاص به.
#   * ``post_fork`` يستدعي ``init_bot()`` بعد الانقسام: الوحدة لا تستدعيه إلا تحت
#     ``if __name__ == "__main__"`` (كما هو مقصود لتشغيلها المباشر)، فبدون هذا
#     الـ hook تسجّل المعالجات صفراً ولا يستجيب البوت لأي تحديث عبر Gunicorn.
#     ``init_bot`` مؤازرة (idempotent) فلا خطر من استدعائها أكثر من مرة.
#   * العمال قليلون: كل عامل يضبط webhook (idempotent) ويستعلم طابور الحذف
#     (SKIP LOCKED يمنع التعارض)، لكن زيادة العمال تزيد استهلاك الذاكرة/القاعدة
#     بلا فائدة لخدمة واجهة ويب هوك.

import multiprocessing
import os


def _cpu_count() -> int:
    return multiprocessing.cpu_count() or 1


# سقف صريح لعدد العمال: خدمة ويبهوك لا تستفيد من عمال كثيرين (كل عامل يضبط
# الويبهوك ويستعلم طابور الحذف)، وزيادتها تستهلك ذاكرة/اتصالات بلا فائدة.
MAX_WORKERS = 8


def _parse_workers(raw):
    """عدد العمال من WEB_CONCURRENCY: قيمة صحيحة موجبة أو فشل إقلاع صريح.

    القيمة غير الصالحة/الصفرية/السالبة كانت تمر سابقاً إلى ``int()`` أو تُستبدل
    بصمت بالافتراضي. هنا نفشل عند تحميل الإعداد (fail fast) برسالة واضحة بدل
    تشغيل عدد عمال غير مقصود.
    """
    text = (raw or "").strip() if isinstance(raw, str) else ("" if raw is None else str(raw).strip())
    if not text:
        return min(2, _cpu_count())
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise ValueError(
            f"WEB_CONCURRENCY must be a positive integer between 1 and {MAX_WORKERS}, got {text!r}"
        )
    if value < 1:
        raise ValueError(
            f"WEB_CONCURRENCY must be a positive integer between 1 and {MAX_WORKERS}, got {value}"
        )
    if value > MAX_WORKERS:
        raise ValueError(
            f"WEB_CONCURRENCY must be <= {MAX_WORKERS}, got {value}"
        )
    return value


# ---------------------------------------------------------------------------
# الإعدادات الأساسية
# ---------------------------------------------------------------------------
bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"

# عاملان افتراضياً (قابل للتجاوز بـ WEB_CONCURRENCY بحد أقصى MAX_WORKERS). القيمة
# القديمة كانت ``min(4, cpu*2+1)`` وتتجاوز 2 على أجهزة بسيطة، بلا فائدة هنا.
workers = _parse_workers(os.getenv('WEB_CONCURRENCY'))

# لا تحميل مسبق: انظر الشرح أعلاه (fork-safety لتجمع القاعدة وخيوط التنظيف).
preload_app = False
worker_class = "sync"
worker_connections = 1000
timeout = 120          # مراساة أولى + /admin/update_thumbnails قد يطولان
graceful_timeout = 30
keepalive = 5
max_requests = 1000    # إعادة تدوير العمال لتقريب تسريب الذاكرة
max_requests_jitter = 100

# ---------------------------------------------------------------------------
# التسجيل
# ---------------------------------------------------------------------------
accesslog = "-"
errorlog = "-"
loglevel = "info"
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)s'

# ---------------------------------------------------------------------------
# الأمان
# ---------------------------------------------------------------------------
limit_request_line = 4096
limit_request_fields = 100
limit_request_field_size = 8190

# ---------------------------------------------------------------------------
# الأداء
# ---------------------------------------------------------------------------
enable_stdio_inheritance = True

# نُبقي المسجّلات التي أنشأتها الوحدة عند الاستيراد شغّالة، وإلا فقد صارت
# سجلات البوت (logger.*) صامتة داخل العمال.
disable_existing_loggers = False


# ---------------------------------------------------------------------------
# هوكس التشغيل
# ---------------------------------------------------------------------------
def on_starting(server):
    server.log.info("Gunicorn server is starting...")


def on_reload(server):
    server.log.info("Gunicorn server is reloading...")


def when_ready(server):
    server.log.info("Gunicorn server is ready. Spawning workers")


def worker_int(worker):
    worker.log.info(f"Worker {worker.pid} received INT signal")


def pre_fork(server, worker):
    server.log.info(f"Worker {worker.pid} is being forked")


def post_fork(server, worker):
    """تهيئة البوت داخل كل عامل بعد الانقسام — فشلها يُسقط العامل صراحةً.

    init_bot يتحقق/يبني هيكل قاعدة البيانات، يسجّل المعالجات، يضبط الويبهوك
    (idempotent) ويبدأ عمّال التنظيف الدائمين. يُستدعى بعد الانقسام فقط لأن
    الوحدة لا تستدعيه تحت import (كما هو حال `python webhook_bot.py` الكلاسيكي).

    السياسة المعتمدة: **فشل قاتل** (fatal abort) لا استمرار أعمى. سابقاً كان
    يُسجَّل تحذير فقط، فيبقى العامل يخدم بلا معالجات مسجّلة ويعلن نجاحاً وهمياً.
    الآن:
      * ``init_bot()`` أعاد False (فشل المخطط أو تسجيل المعالجات) أو رفع استثناءً
        => لا سجل نجاح، ولا التزام صامت، ويُرفع الاستثناء نفسه بعد تسجيل نوعه
        فقط، فيتلاشى العامل ويفشل الإقلاع بدل خدمة ناقصة.
    الشفاء بالطريقة نفسها: كون الفشل قاتلاً فلا يُنتظر «إعادة محاولة على العامل
    نفسه»؛ يصلح المشغّل الإعداد/القاعدة ثم يعيد Gunicorn إنشاء العامل، ويُعاد
    الاستدعاء من الصفر بلا حارس ``_BOT_INIT_DONE`` قديم (العامل جديد).
    """
    server.log.info(f"Worker {worker.pid} spawned")
    try:
        import webhook_bot
    except Exception as exc:  # noqa: BLE001 - نوع الاستثناء وحده في السجل
        server.log.critical(
            f"Worker {worker.pid}: importing webhook_bot failed: {type(exc).__name__}; aborting worker")
        raise

    try:
        ready = webhook_bot.init_bot()
    except Exception as exc:  # noqa: BLE001 - نُسقط العامل بفشل التهيئة
        # لا نسجّل رسالة الاستثناء الخام (قد تحتوي قيم إعداد)
        server.log.critical(
            f"Worker {worker.pid}: init_bot failed: {type(exc).__name__}; aborting worker")
        raise

    if not ready:
        detail = webhook_bot.app.config.get("READY_DETAIL") or "init_bot returned False"
        error = RuntimeError(f"init_bot did not complete for worker {worker.pid}: {detail}")
        server.log.critical(f"Worker {worker.pid}: {detail}; aborting worker")
        raise error

    server.log.info(f"Worker {worker.pid}: bot initialized and ready")


def worker_abort(worker):
    worker.log.info(f"Worker {worker.pid} received SIGABRT signal")