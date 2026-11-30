#!/usr/bin/env python3
"""
سكريبت لإصلاح قاعدة البيانات: جلب file_id و thumbnail من القناة.

المشكلة: الفيديوهات في قاعدة البيانات بدون file_id
الحل: نجلب الرسائل من القناة ونحدث file_id و thumbnail_file_id
"""

import os
import sys
import time
import logging
import telebot

# إضافة المسار الحالي للـ path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db_manager as db

# إعداد logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# قراءة المتغيرات من البيئة
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")

# البوت يُنشأ عند الطلب فقط (لا اتصال/تحقق وقت الاستيراد)
bot = None


def _require_telegram_config():
    """يتحقق من إعدادات Telegram ويعيد admin_id الأول، أو None مع سبب مسجّل."""
    global bot
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.error("❌ BOT_TOKEN not found in environment variables")
        return None
    if not os.getenv("CHANNEL_ID"):
        logger.error("❌ CHANNEL_ID not found in environment variables")
        return None
    admin_ids = [part.strip() for part in os.getenv("ADMIN_IDS", "").split(",") if part.strip()]
    if not admin_ids:
        logger.error("❌ ADMIN_IDS not found in environment variables")
        return None
    try:
        admin_id = int(admin_ids[0])
    except ValueError:
        logger.error("❌ ADMIN_IDS is not a numeric Telegram user id")
        return None
    if bot is None:
        bot = telebot.TeleBot(token)
    return admin_id


def fix_database_file_ids(telegram_bot=None, admin_id=None):
    """
    إصلاح قاعدة البيانات بجلب file_id و thumbnail من القناة.

    ``telegram_bot``/``admin_id`` اختياريان للاختبار: عند تمريرهما لا يُنشأ بوت.
    """
    try:
        logger.info("🚀 Starting database fix: fetching file_id and thumbnails from channel...")

        if telegram_bot is not None:
            bot_client = telegram_bot
        else:
            admin_id = _require_telegram_config()
            if admin_id is None:
                return 0
            bot_client = bot
        if admin_id is None:
            logger.error("❌ No admin ID configured")
            return 0
        
        # جلب جميع الفيديوهات من قاعدة البيانات
        sql = """
            SELECT id, message_id, chat_id, file_id, thumbnail_file_id
            FROM video_archive
            WHERE message_id IS NOT NULL AND chat_id IS NOT NULL
            ORDER BY id DESC
            LIMIT 2000
        """
        videos = db.execute_query(sql, fetch="all")
        
        if not videos:
            logger.info("✅ No videos found in database!")
            return 0
        
        logger.info(f"📊 Found {len(videos)} videos in database")
        
        total_updated = 0
        failed_count = 0
        skipped_count = 0
        
        for i, video in enumerate(videos, 1):
            try:
                logger.info(f"Processing {i}/{len(videos)}: Video ID {video['id']}, Message ID {video['message_id']}")
                
                # إذا كان file_id موجود بالفعل، نتخطى
                if video.get('file_id') and video.get('thumbnail_file_id'):
                    logger.info(f"⏭️ Video {video['id']} already has file_id and thumbnail, skipping")
                    skipped_count += 1
                    continue
                
                # جلب الرسالة من القناة باستخدام forward
                try:
                    # نسخ الرسالة للأدمن
                    forwarded = bot_client.forward_message(
                        chat_id=admin_id,
                        from_chat_id=video['chat_id'],
                        message_id=video['message_id']
                    )
                    
                    # استخراج file_id و thumbnail
                    if forwarded.video:
                        new_file_id = forwarded.video.file_id
                        new_thumbnail_id = forwarded.video.thumb.file_id if forwarded.video.thumb else None
                        
                        # تحديث قاعدة البيانات: commit=True صريح + احتساب فقط عند
                        # نتائج كتابة مؤكدة (صف مُعاد). execute_query يبتلع أخطاء psycopg2
                        # ويعيد False/None، فلا يُحتسب أي تحديث غير مؤكد.
                        update_sql = """
                            UPDATE video_archive
                            SET file_id = %s, thumbnail_file_id = %s
                            WHERE id = %s
                            RETURNING id
                        """
                        updated_rows = db.execute_query_strict(
                            update_sql,
                            (new_file_id, new_thumbnail_id, video['id']),
                            fetch="all",
                            commit=True,
                        )
                        if updated_rows:
                            total_updated += 1
                            logger.info(f"✅ Updated video {video['id']}: file_id={bool(new_file_id)}, thumbnail={bool(new_thumbnail_id)}")
                        else:
                            failed_count += 1
                            logger.error(f"❌ Update not confirmed for video {video['id']} (no matching row or DB error)")
                    else:
                        logger.warning(f"⚠️ Forwarded message for video {video['id']} is not a video")
                        failed_count += 1
                    
                    # حذف الرسالة المعاد توجيهها
                    try:
                        bot_client.delete_message(admin_id, forwarded.message_id)
                    except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                        pass
                    
                except Exception as e:
                    logger.error(f"❌ Error forwarding message for video {video['id']}: {type(e).__name__}")
                    failed_count += 1
                    continue
                
                # تأخير بسيط
                time.sleep(0.3)
                
            except Exception as e:
                logger.error(f"❌ Error processing video {video['id']}: {type(e).__name__}")
                failed_count += 1
                continue
        
        logger.info(f"\n📊 Summary:")
        logger.info(f"  ✅ Updated: {total_updated}")
        logger.info(f"  ⏭️ Skipped: {skipped_count}")
        logger.info(f"  ❌ Failed: {failed_count}")
        logger.info(f"  📝 Total: {len(videos)}")
        
        return total_updated
        
    except Exception as e:
        logger.error(f"❌ Fatal error: {type(e).__name__}", exc_info=True)
        return 0

def main():
    """الدالة الرئيسية"""
    try:
        logger.info("="*50)
        logger.info("Database Fix Script - Fetch file_id from Channel")
        logger.info("="*50)

        admin_id = _require_telegram_config()
        if admin_id is None:
            sys.exit(1)

        # التحقق من الاتصال بقاعدة البيانات
        logger.info("🔌 Connecting to database...")
        db.ensure_schema()
        logger.info("✅ Database connected")

        # إصلاح قاعدة البيانات
        total = fix_database_file_ids(bot, admin_id)

        logger.info(f"\n🎉 Completed! Total videos updated: {total}")

    except KeyboardInterrupt:
        logger.info("\n⚠️ Script interrupted by user")
    except Exception as e:
        logger.error(f"❌ Fatal error: {type(e).__name__}", exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    main()
