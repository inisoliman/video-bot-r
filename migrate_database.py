#!/usr/bin/env python3
# ==============================================================================
# ملف: migrate_database.py
# الوصف: سكربت (يدوي) لنسخ البيانات من الجداول القديمة إلى الجداول الجديدة.
#
#        ⚠️ لم يعد هذا السكربت يحذف الجداول القديمة ولا الـ sequences إطلاقاً:
#        النسخ فقط، مع إبقاء كل جدول مصدر كما هو. أي حذف لاحق قرار يدوي بعد
#        مراجعة النسخة الاحتياطية والتأكد من البيانات (ON CONFLICT DO NOTHING
#        قد يتجاوز صفوفاً متعارضة، وتساوي عدد الصفوف لا يثبت تكافؤ المحتوى).
#
# الاستخدام: python migrate_database.py
# ==============================================================================

import logging
import os
from urllib.parse import urlparse

import psycopg2
from psycopg2.extras import DictCursor

# إعداد التسجيل
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# قراءة اتصال قاعدة البيانات (بدون تحقق/خروج وقت الاستيراد)
DATABASE_URL = os.environ.get('DATABASE_URL')
DB_CONFIG = None

# خريطة الجداول القديمة -> الجديدة
TABLE_MAPPINGS = {
    'videoarchive': {
        'new_table': 'video_archive',
        'column_mappings': {
            'messageid': 'message_id',
            'chatid': 'chat_id',
            'filename': 'file_name',
            'fileid': 'file_id',
            'categoryid': 'category_id',
            'viewcount': 'view_count',
            'uploaddate': 'upload_date',
            'groupingkey': 'grouping_key',
            # الأعمدة بنفس الاسم
            'id': 'id',
            'caption': 'caption',
            'metadata': 'metadata'
        }
    },
    'botusers': {
        'new_table': 'bot_users',
        'column_mappings': {
            'userid': 'user_id',
            'firstname': 'first_name',
            'joindate': 'join_date',
            'username': 'username'
        }
    },
    'userfavorites': {
        'new_table': 'user_favorites',
        'column_mappings': {
            'userid': 'user_id',
            'videoid': 'video_id',
            'dateadded': 'date_added',
            'id': 'id'
        }
    },
    'userhistory': {
        'new_table': 'user_history',
        'column_mappings': {
            'userid': 'user_id',
            'videoid': 'video_id',
            'lastwatched': 'last_watched',
            'id': 'id'
        }
    },
    'videoratings': {
        'new_table': 'video_ratings',
        'column_mappings': {
            'videoid': 'video_id',
            'userid': 'user_id',
            'rating': 'rating',
            'createdat': 'created_at',
            'id': 'id'
        }
    },
    'userstates': {
        'new_table': 'user_states',
        'column_mappings': {
            'userid': 'user_id',
            'state': 'state',
            'context': 'context',
            'lastupdate': 'last_update'
        }
    },
    'botsettings': {
        'new_table': 'bot_settings',
        'column_mappings': {
            'settingkey': 'setting_key',
            'settingvalue': 'setting_value'
        }
    },
    'requiredchannels': {
        'new_table': 'required_channels',
        'column_mappings': {
            'channelid': 'channel_id',
            'channelname': 'channel_name',
            'id': 'id'
        }
    }
}

# أسماء الـ sequences القديمة — تُذكر في خطة التنظيف اليدوية فقط، ولا تُحذف هنا.
LEGACY_SEQUENCE_NAMES = (
    'videoarchive_id_seq',
    'userfavorites_id_seq',
    'userhistory_id_seq',
    'videoratings_id_seq',
    'requiredchannels_id_seq'
)


def _quote_identifier(name):
    """تهريب هوية جدول/عمود كـ PostgreSQL identifier (كعلامات الاقتباس المزدوجة)."""
    text = str(name)
    if not text:
        raise ValueError("empty identifier")
    if "\x00" in text:
        raise ValueError("NUL in identifier")
    return '"' + text.replace('"', '""') + '"'


def _db_config():
    """بناء إعدادات الاتصال عند الطلب؛ غياب DATABASE_URL يفشل هنا لا وقت الاستيراد."""
    global DB_CONFIG
    if DB_CONFIG is None:
        database_url = os.environ.get('DATABASE_URL')
        if not database_url:
            raise SystemExit(
                "❌ خطأ: يجب تعيين DATABASE_URL\n"
                "   مثال: set DATABASE_URL=postgresql://user:password@host:port/database"
            )
        result = urlparse(database_url)
        DB_CONFIG = {
            'user': result.username,
            'password': result.password,
            'host': result.hostname,
            'port': result.port,
            'dbname': result.path[1:]
        }
    return DB_CONFIG


def get_connection():
    """إنشاء اتصال بقاعدة البيانات"""
    return psycopg2.connect(**_db_config())


def table_exists(cursor, table_name):
    """التحقق من وجود جدول"""
    cursor.execute("""
        SELECT EXISTS (
            SELECT FROM information_schema.tables 
            WHERE table_schema = 'public' AND table_name = %s
        )
    """, (table_name,))
    return cursor.fetchone()[0]


def get_table_count(cursor, table_name):
    """جلب عدد السجلات في جدول (اسم مهرب)"""
    cursor.execute("SELECT COUNT(*) FROM " + _quote_identifier(table_name))
    return cursor.fetchone()[0]


def analyze_tables(cursor):
    """تحليل الجداول الموجودة"""
    print("\n" + "=" * 60)
    print("📊 تحليل الجداول")
    print("=" * 60)

    results = {}

    for old_table, mapping in TABLE_MAPPINGS.items():
        new_table = mapping['new_table']

        old_exists = table_exists(cursor, old_table)
        new_exists = table_exists(cursor, new_table)

        old_count = get_table_count(cursor, old_table) if old_exists else 0
        new_count = get_table_count(cursor, new_table) if new_exists else 0

        results[old_table] = {
            'old_exists': old_exists,
            'new_exists': new_exists,
            'old_count': old_count,
            'new_count': new_count,
            'new_table': new_table
        }

        status = "✅" if not old_exists else ("⚠️" if old_count > 0 else "🔵")
        print(f"\n{status} {old_table} -> {new_table}")
        print(f"   القديم: {'موجود' if old_exists else 'غير موجود'} ({old_count} سجل)")
        print(f"   الجديد: {'موجود' if new_exists else 'غير موجود'} ({new_count} سجل)")

        if old_exists and old_count > 0 and new_count >= old_count:
            print("   ℹ️  البيانات موجودة بالفعل في الجدول الجديد")

    return results


def migrate_table(cursor, old_table, mapping):
    """نسخ بيانات جدول قديم إلى الجديد. يعيد نتيجة معلنة (لا يُخفي الفشل).

    النتيجة dict: ``status`` (copied|skipped|failed)، ``copied``، ``source_count``،
    ``needs_review`` (تعارض/نقص محتمل)، و``reason`` عند التخطي/الفشل.
    """
    new_table = mapping['new_table']
    column_mappings = mapping['column_mappings']

    result = {
        'old_table': old_table,
        'new_table': new_table,
        'status': 'skipped',
        'copied': 0,
        'source_count': 0,
        'needs_review': False,
        'reason': None,
    }

    # جلب أعمدة الجدول القديم الموجودة فعلياً
    cursor.execute("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
    """, (old_table,))
    existing_old_columns = [row[0] for row in cursor.fetchall()]

    # جلب أعمدة الجدول الجديد الموجودة فعلياً
    cursor.execute("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
    """, (new_table,))
    existing_new_columns = [row[0] for row in cursor.fetchall()]

    # بناء قائمة الأعمدة للنقل
    old_cols = []
    new_cols = []

    for old_col, new_col in column_mappings.items():
        if old_col in existing_old_columns and new_col in existing_new_columns:
            old_cols.append(old_col)
            new_cols.append(new_col)

    result['source_count'] = get_table_count(cursor, old_table)

    if not old_cols:
        result['status'] = 'skipped'
        result['reason'] = 'no_mapped_columns'
        logger.warning(f"  ⚠️ لا توجد أعمدة متطابقة للنقل من {old_table}: أُبقيت الأصول بلا نسخ")
        return result

    old_cols_str = ", ".join(_quote_identifier(col) for col in old_cols)
    new_cols_str = ", ".join(_quote_identifier(col) for col in new_cols)
    migrate_query = (
        f"INSERT INTO {_quote_identifier(new_table)} ({new_cols_str}) "
        f"SELECT {old_cols_str} FROM {_quote_identifier(old_table)} "
        "ON CONFLICT DO NOTHING"
    )

    try:
        cursor.execute(migrate_query)
        copied = cursor.rowcount
    except Exception as e:
        result['status'] = 'failed'
        result['reason'] = type(e).__name__
        logger.error(f"  ❌ خطأ في ترحيل {old_table}: {type(e).__name__}")
        return result

    result['status'] = 'copied'
    result['copied'] = copied
    result['needs_review'] = copied != result['source_count']
    logger.info(f"  ✅ نُسخ {copied} سجل من {old_table} إلى {new_table} (المصدر: {result['source_count']})")
    if result['needs_review']:
        logger.warning(
            f"  ⚠️ {old_table}: عدد المنسوخ ({copied}) لا يساوي عدد المصدر "
            f"({result['source_count']}) — تعارضات محتملة تستوجب مراجعة يدوية"
        )
    return result


def manual_cleanup_plan(old_tables):
    """عبارات حذف مقترحة للمراجعة اليدوية فقط — لا تُنفَّذ من هذا السكربت أبداً."""
    statements = []
    for table in old_tables:
        statements.append(f"DROP TABLE IF EXISTS {_quote_identifier(table)};")
    for sequence in LEGACY_SEQUENCE_NAMES:
        statements.append(f"DROP SEQUENCE IF EXISTS {_quote_identifier(sequence)};")
    return statements


def _print_manual_cleanup(old_tables, out=print):
    out("\n" + "=" * 60)
    out("🧹 تنظيف يدوي مطلوب (لم يُنفَّذ شيء تلقائياً)")
    out("=" * 60)
    out("تم إبقاء كل الجداول والـ sequences القديمة كما هي. هذه العبارات للمراجعة فقط:")
    for statement in manual_cleanup_plan(old_tables):
        out(f"   {statement}")
    out("⚠️ نفّذها يدوياً فقط بعد: (1) نسخة احتياطية جديدة وقابلة للاستعادة،")
    out("   (2) مراجعة المحتوى والتكافؤ بعينك — تساوي عدد الصفوف لا يثبت التكافؤ.")
    out("   (3) التأكد من عدم وجود كتابة جديدة إلى الجداول القديمة.")


def _print_results(results, out=print):
    out("\n" + "=" * 60)
    out("📊 نتائج النسخ")
    out("=" * 60)
    for result in results:
        if result['status'] == 'copied':
            out(f"   ✅ {result['old_table']} -> {result['new_table']}: "
                f"نُسخ {result['copied']} من {result['source_count']}")
        elif result['status'] == 'failed':
            out(f"   ❌ {result['old_table']}: فشل ({result['reason']})")
        else:
            out(f"   ⚠️ {result['old_table']}: لم يُنسخ ({result['reason']})")
    out("⚠️ لم يتم التحقق من تكافؤ البيانات: ON CONFLICT DO NOTHING قد يتجاوز")
    out("   صفوفاً متعارضة، وعدد الصفوف وحده لا يثبت حفظ كل البيانات.")


def main(connection=None, ask=None, out=print):
    """الدالة الرئيسية.

    ``connection``/``ask``/``out`` قابلة للحقن للاختبارات؛ الاستخدام CLI كما هو.
    لا يُحذف أي جدول أو sequence هنا إطلاقاً.
    """
    ask = ask or input

    out("\n" + "=" * 60)
    out("🔄 بدء عملية نسخ بيانات الجداول القديمة")
    out("=" * 60)
    out("ℹ️ النسخ فقط: لن يُحذف أي جدول أو sequence.")

    conn = connection or get_connection()
    cursor = None
    try:
        cursor = conn.cursor(cursor_factory=DictCursor)
        db_config = _db_config()
        out(f"📍 الاتصال بـ: {db_config['host']}/{db_config['dbname']}")

        # 1. تحليل الجداول
        analysis = analyze_tables(cursor)

        # 2. خطة النسخ (كل جدول قديم يبقى في مكانه)
        tables_to_migrate = []
        old_tables = []

        for old_table, info in analysis.items():
            if info['old_exists']:
                old_tables.append(old_table)
                if info['old_count'] > 0:
                    tables_to_migrate.append(old_table)

        if not old_tables:
            out("\n✅ لا توجد جداول قديمة. قاعدة البيانات نظيفة!")
            return 0

        out("\n" + "=" * 60)
        out("⚠️ الجداول التالية سيتم التعامل معها:")
        out("=" * 60)
        if tables_to_migrate:
            out(f"\n📦 سيتم نسخ البيانات من: {', '.join(tables_to_migrate)}")
        out(f"📌 سيبقى كل جدول قديم دون حذف: {', '.join(old_tables)}")

        confirm = ask("\n❓ هل تريد متابعة النسخ فقط (بلا حذف)؟ (نعم/yes/y للمتابعة): ").strip().lower()

        if confirm not in ['نعم', 'yes', 'y']:
            out("❌ تم الإلغاء — لم يتغيّر شيء.")
            return 0

        # 3. نسخ البيانات في معاملة واحدة
        results = []
        if tables_to_migrate:
            out("\n" + "=" * 60)
            out("📦 نسخ البيانات")
            out("=" * 60)
            for old_table in tables_to_migrate:
                results.append(migrate_table(cursor, old_table, TABLE_MAPPINGS[old_table]))

        failures = [r for r in results if r['status'] != 'copied']
        if failures:
            # فشل/ترحيل غير مؤكد: تراجع عن كل النسخ، والأصول باقية بالكامل
            conn.rollback()
            _print_results(results, out)
            out("\n❌ فشل النسخ: تم التراجع عن كل البيانات المنسوخة.")
            out("✅ لم يُحذف أي جدول أو sequence، وبيانات المصدر كما هي.")
            return 1

        if results:
            conn.commit()
        _print_results(results, out)

        # 4. خطة التنظيف اليدوية (بلا تنفيذ)
        _print_manual_cleanup(old_tables, out)

        # 5. إحصائيات نهائية (أفضل جهد؛ لا تُغيّر النتيجة)
        try:
            cursor.execute("SELECT COUNT(*) FROM " + _quote_identifier("video_archive"))
            videos = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM " + _quote_identifier("bot_users"))
            users = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM " + _quote_identifier("categories"))
            categories = cursor.fetchone()[0]
            out("\n📊 الإحصائيات الحالية:")
            out(f"   🎬 الفيديوهات: {videos}")
            out(f"   👥 المستخدمون: {users}")
            out(f"   📂 التصنيفات: {categories}")
        except Exception as e:
            out(f"ℹ️ تعذّر قراءة الإحصائيات: {type(e).__name__}")

        out("\n" + "=" * 60)
        out("✅ اكتمل النسخ (بلا حذف). يلزم تنظيف يدوي مُراجَع.")
        out("=" * 60)
        return 0

    except Exception as e:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001 - لا نُخفي BaseException
            pass
        logger.error(f"❌ خطأ عام: {type(e).__name__}")
        return 1
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())