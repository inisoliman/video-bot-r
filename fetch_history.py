# ==============================================================================
# ملف: fetch_history.py
# الوصف: أداة قديمة (one-shot) لجلب تاريخ القناة — معطّلة عمداً.
#
# سبب التعطيل بعد قراءة Telegram Bot API والهيكل الحالي فعلياً:
# 1) Bot API لا يوفّر واجهة لجلب تاريخ قناة كامل. الكود القديم كان يستخدم
#    bot.get_updates(offset=...)، وهذا يعيد تحديثات البوت المعلّقة فقط (ويصبح
#    فارغاً/معطّلاً بمجرد تفعيل الـ webhook)، ولا يقرأ الرسائل القديمة في القناة.
# 2) الكود كان يكتب عمود video_archive.category، وهذا العمود غير موجود في
#    الهيكل الحالي؛ كل INSERT كان سيفشل ويُبتلع في except فيطبع خطأ بلا صفوف.
# 3) الحلقة كانت بلا سقف محاولات (while True + sleep(30)) على أخطاء دائمة.
#
# البدائل الحالية (أدوات مشغّل معتمدة):
# - الفيديوهات الجديدة تُسجّل تلقائياً عند وصول منشورات القناة (webhook_bot).
# - لإعادة جلب file_id/thumbnail لأرشيف قائم: fix_database_file_ids.py
#   أو /admin/fix_videos_professional.
# - لإعادة تعيين file_id قبل إعادة الجلب: reset_file_ids.py --confirm.
# - للنسخ الاحتياطي: scripts/pg_backup.py (COPY text صحيح).
#
# الاستيراد آمن تماماً: لا اتصال شبكة، لا قاعدة بيانات، لا sys.exit وقت الاستيراد.
# ==============================================================================

RETIRED_MESSAGE = """\
⛔ fetch_history.py معطّل: لا يمكن جلب تاريخ القناة عبر Telegram Bot API.

السبب:
  • getUpdates يعيد تحديثات البوت المعلّقة فقط (لا تاريخ القناة)، ويتوقف عند
    تفعيل الـ webhook.
  • الهيكل القديم المستخدم هنا (video_archive.category) لم يعد موجوداً.

البدائل:
  • الفيديوهات الجديدة تُسجّل تلقائياً عند وصول منشورات القناة.
  • إعادة جلب file_id/thumbnail: python fix_database_file_ids.py
    أو مسار /admin/fix_videos_professional.
  • إعادة تعيين file_id: python reset_file_ids.py --confirm.
  • نسخة احتياطية: python scripts/pg_backup.py <out.sql>

لم يُجرَ أي اتصال شبكة أو قاعدة بيانات. راجع docs/audit/operations-review.md.
"""


def main():
    """يطبع إرشاد التعطيل ويعيد رمز خروج 2 (لم يُنفَّذ شيء)."""
    print(RETIRED_MESSAGE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())