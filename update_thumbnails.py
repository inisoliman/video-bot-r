#!/usr/bin/env python3
"""
سكريبت لاستخراج وحفظ thumbnails للفيديوهات القديمة.

هذا السكريبت يُنفذ مرة واحدة فقط بعد إضافة ميزة inline query.
يقوم باستخراج thumbnail_file_id من الفيديوهات وحفظه في قاعدة البيانات.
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

# قراءة المتغيرات من البيئة (تحقق/إنشاء البوت عند الطلب فقط، لا وقت الاستيراد)
BOT_TOKEN = os.getenv("BOT_TOKEN")
bot = None


def _admin_ids():
    """معرّفات المشرفين الرقمية الصالحة من البيئة (بلا استثناء)."""
    ids = []
    for part in os.getenv("ADMIN_IDS", "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return ids


def _require_runtime():
    """يتحقق من الإعدادات وينشئ البوت مرة واحدة؛ يعيد ``(bot, admin_id)`` أو ``(None, None)``."""
    global bot
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.error("❌ BOT_TOKEN not found in environment variables")
        return None, None
    admins = _admin_ids()
    if not admins:
        logger.error("❌ ADMIN_IDS not found in environment variables")
        return None, None
    if bot is None:
        bot = telebot.TeleBot(token)
    return bot, admins[0]


def extract_thumbnail_for_video(video, telegram_bot=None, admin_id=None):
    """
    استخراج thumbnail لفيديو واحد.
    
    Args:
        video: dict مع بيانات الفيديو
        telegram_bot/admin_id: حقن اختياري للاختبار (بلا إنشاء بوت)
    
    Returns:
        thumbnail_file_id أو None
    """
    try:
        # إرسال الفيديو للأدمن الأول
        if telegram_bot is not None:
            client = telegram_bot
            admin_id = admin_id if admin_id is not None else (_admin_ids() or [None])[0]
        else:
            client, configured_admin_id = _require_runtime()
            if client is None:
                return None
            admin_id = admin_id if admin_id is not None else configured_admin_id
        if admin_id is None:
            logger.error("❌ No admin id available")
            return None
        
        logger.info(f"Extracting thumbnail for video {video['id']}: {video.get('caption', video.get('file_name'))}")
        
        # إرسال الفيديو
        sent_message = client.send_video(
            chat_id=admin_id,
            video=video['file_id'],
            caption=f"🔄 استخراج thumbnail للفيديو #{video['id']}"
        )
        
        # استخراج thumbnail_file_id
        if sent_message.video and sent_message.video.thumb:
            thumbnail_id = sent_message.video.thumb.file_id
            logger.info(f"✅ Thumbnail extracted: {thumbnail_id[:20]}...")
            
            # حذف الرسالة
            try:
                client.delete_message(admin_id, sent_message.message_id)
            except Exception as e:
                logger.warning(f"Could not delete message: {type(e).__name__}")
            
            return thumbnail_id
        else:
            logger.warning(f"⚠️ No thumbnail found for video {video['id']}")
            return None
            
    except Exception as e:
        logger.error(f"❌ Error extracting thumbnail for video {video['id']}: {type(e).__name__}")
        return None


def update_thumbnails_batch(batch_size=10, delay=2, telegram_bot=None, admin_id=None):
    """
    تحديث thumbnails لدفعة من الفيديوهات.
    
    Args:
        batch_size: عدد الفيديوهات في كل دفعة
        delay: التأخير بين كل فيديو (بالثواني)
        telegram_bot/admin_id: حقن اختياري للاختبار
    """
    logger.info("🚀 Starting thumbnail extraction...")
    
    # جلب الفيديوهات بدون thumbnail
    videos = db.get_videos_without_thumbnail(limit=batch_size)
    
    if not videos:
        logger.info("✅ All videos have thumbnails!")
        return 0
    
    logger.info(f"📊 Found {len(videos)} videos without thumbnails")
    
    success_count = 0
    failed_count = 0
    
    for i, video in enumerate(videos, 1):
        logger.info(f"Processing {i}/{len(videos)}...")
        
        # استخراج thumbnail
        thumbnail_id = extract_thumbnail_for_video(
            video, telegram_bot=telegram_bot, admin_id=admin_id)
        
        if thumbnail_id:
            # حفظ في قاعدة البيانات
            if db.update_video_thumbnail(video['id'], thumbnail_id):
                success_count += 1
                logger.info(f"✅ Updated video {video['id']}")
            else:
                failed_count += 1
                logger.error(f"❌ Failed to update database for video {video['id']}")
        else:
            failed_count += 1
        
        # تأخير لتجنب rate limiting
        if i < len(videos):
            time.sleep(delay)
    
    logger.info(f"\n📊 Summary:")
    logger.info(f"  ✅ Success: {success_count}")
    logger.info(f"  ❌ Failed: {failed_count}")
    logger.info(f"  📝 Total: {len(videos)}")
    
    return success_count

def main():
    """الدالة الرئيسية"""
    try:
        client, admin_id = _require_runtime()
        if client is None:
            sys.exit(1)

        logger.info("="*50)
        logger.info("Thumbnail Extraction Script")
        logger.info("="*50)
        
        # التحقق من الاتصال بقاعدة البيانات
        logger.info("🔌 Connecting to database...")
        db.ensure_schema()
        logger.info("✅ Database connected")
        
        # تحديث thumbnails
        total_updated = 0
        max_iterations = 10  # حد أقصى 10 دفعات (200 فيديو)
        
        for iteration in range(max_iterations):
            logger.info(f"\n🔄 Batch {iteration + 1}/{max_iterations}")
            
            updated = update_thumbnails_batch(
                batch_size=20, delay=2, telegram_bot=client, admin_id=admin_id)
            total_updated += updated
            
            if updated == 0:
                logger.info("✅ No more videos to process")
                break
            
            # تأخير بين الدفعات
            if iteration < max_iterations - 1:
                logger.info("⏳ Waiting 10 seconds before next batch...")
                time.sleep(10)
        
        logger.info(f"\n🎉 Completed! Total videos updated: {total_updated}")
        
    except KeyboardInterrupt:
        logger.info("\n⚠️ Script interrupted by user")
    except Exception as e:
        logger.error(f"❌ Fatal error: {type(e).__name__}", exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    main()
