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


# ---------------------------------------------------------------------------
# الإعدادات الأساسية
# ---------------------------------------------------------------------------
bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"

# 2 عامل افتراضياً (قابل للتجاوز بـ WEB_CONCURRENCY). القيمة القديمة كانت
# ``min(4, cpu*2+1)`` وتتجاوز 2 على أجهزة بسيطة، بلا فائدة هنا.
_workers_env = os.getenv('WEB_CONCURRENCY')
workers = (_workers_env and int(_workers_env)) or min(2, _cpu_count())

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
    """تهيئة البوت داخل كل عامل بعد الانقسام.

    init_bot يتحقق/يبني هيكل قاعدة البيانات، يسجّل المعالجات، يضبط الويبهوك
    (idempotent) ويبدأ عمّال التنظيف الدائمين. يُستدعى بعد الانقسام فقط لأن
    الوحدة لا تستدعيه تحت import (كما هو حال `python webhook_bot.py` الكلاسيكي).
    """
    server.log.info(f"Worker {worker.pid} spawned")
    try:
        import webhook_bot

        if not webhook_bot.init_bot():
            server.log.warning(
                f"Worker {worker.pid}: init_bot reported an incomplete startup")
    except Exception as exc:  # noqa: BLE001 - لا نُسقط العامل بفشل التهيئة
        # لا نسجّل رسالة الاستثناء الخام (قد تحتوي قيم إعداد)
        server.log.warning(
            f"Worker {worker.pid}: init_bot failed: {type(exc).__name__}")


def worker_abort(worker):
    worker.log.info(f"Worker {worker.pid} received SIGABRT signal")