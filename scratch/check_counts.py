# scratch/check_counts.py
"""عدّ الفيديوهات حسب content_type — أداة تشغيل يدوية فقط.

الاستيراد لا يقرأ البيئة ولا يتصل بقاعدة البيانات: كل شيء داخل main() التي تُنادى
فقط عند التنفيذ المباشر ``python scratch/check_counts.py``.
"""
import os
from urllib.parse import urlparse


def main():
    database_url = os.environ.get('DATABASE_URL')
    if not database_url:
        print("Error: DATABASE_URL is not set.")
        return 1

    import psycopg2

    result = urlparse(database_url)
    conn = psycopg2.connect(
        user=result.username,
        password=result.password,
        host=result.hostname,
        port=result.port,
        dbname=result.path[1:]
    )
    try:
        cur = conn.cursor()
        cur.execute("SELECT content_type, COUNT(*) FROM video_archive GROUP BY content_type")
        rows = cur.fetchall()
        for row in rows:
            print(f"{row[0]}: {row[1]}")
        cur.close()
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
