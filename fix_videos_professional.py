#!/usr/bin/env python3
"""
الحل الاحترافي النهائي: جلب file_id و thumbnail من القناة
باستخدام message_id و chat_id فقط!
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
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# قراءة المتغيرات من البيئة
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
ADMIN_IDS = os.getenv("ADMIN_IDS", "").split(",")

# البوت يُنشأ عند الطلب فقط (لا اتصال/تحقق وقت الاستيراد)
bot = None


def _require_telegram_config():
    """يتحقق من إعدادات Telegram ويعيد admin_id الأول، أو None مع سبب مسجّل."""
    global bot
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.error("❌ BOT_TOKEN not found")
        return None
    admin_ids = [part.strip() for part in os.getenv("ADMIN_IDS", "").split(",") if part.strip()]
    if not admin_ids:
        logger.error("❌ ADMIN_IDS not found")
        return None
    try:
        admin_id = int(admin_ids[0])
    except ValueError:
        logger.error("❌ ADMIN_IDS is not a numeric Telegram user id")
        return None
    if bot is None:
        bot = telebot.TeleBot(token)
    return admin_id


def fix_videos_from_channel(telegram_bot=None, admin_id=None):
    """
    الحل الاحترافي: جلب file_id و thumbnail من القناة مباشرة.

    ``telegram_bot``/``admin_id`` اختياريان للاختبار: عند تمريرهما لا يُنشأ بوت.
    """
    try:
        logger.info("="*60)
        logger.info("🚀 بدء الإصلاح الاحترافي...")
        logger.info("="*60)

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
        
        # جلب الفيديوهات بدون file_id أو بدون thumbnail
        sql = """
            SELECT id, message_id, chat_id, file_id, thumbnail_file_id, caption
            FROM video_archive
            WHERE message_id IS NOT NULL 
              AND chat_id IS NOT NULL
              AND (file_id IS NULL OR thumbnail_file_id IS NULL)
            ORDER BY id ASC
            LIMIT 100
        """
        videos = db.execute_query(sql, fetch="all")
        
        if not videos:
            logger.info("✅ جميع الفيديوهات لديها file_id و thumbnail!")
            return 0
        
        logger.info(f"📊 وجدت {len(videos)} فيديو تحتاج إصلاح")
        
        total_updated = 0
        failed_count = 0
        
        for i, video in enumerate(videos, 1):
            copied = None
            forwarded = None
            try:
                logger.info(f"\n[{i}/{len(videos)}] معالجة فيديو ID: {video['id']}")
                
                # جلب الرسالة من القناة باستخدام copy_message
                # هذا يعمل لأننا نرسل لمكان مختلف (الأدمن)
                try:
                    # نسخ الرسالة للأدمن
                    copied = bot_client.copy_message(
                        chat_id=admin_id,
                        from_chat_id=video['chat_id'],
                        message_id=video['message_id']
                    )
                    
                    # الآن نجلب الرسالة المنسوخة
                    # لكن copy_message لا يعيد الرسالة الكاملة!
                    # الحل: نستخدم forward ثم نحذفها
                    
                    forwarded = bot_client.forward_message(
                        chat_id=admin_id,
                        from_chat_id=video['chat_id'],
                        message_id=video['message_id']
                    )
                    
                    # استخراج البيانات
                    if forwarded.video:
                        new_file_id = forwarded.video.file_id
                        new_thumbnail_id = forwarded.video.thumb.file_id if forwarded.video.thumb else None
                        
                        # تحديث قاعدة البيانات: commit=True صريح + احتساب فقط عند
                        # صفٍ مؤكد مُعاد. لا إعادة إرسال/رفع عند نتيجة قاعدة غير مؤكدة.
                        update_sql = """
                            UPDATE video_archive
                            SET file_id = COALESCE(%s, file_id),
                                thumbnail_file_id = COALESCE(%s, thumbnail_file_id)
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
                            logger.info(f"  ✅ تم التحديث: file_id={bool(new_file_id)}, thumbnail={bool(new_thumbnail_id)}")
                        else:
                            failed_count += 1
                            logger.error(f"  ❌ لم يُؤكَّد تحديث الفيديو {video['id']} (لا صف مطابق أو خطأ قاعدة)")
                    else:
                        logger.warning(f"  ⚠️ الرسالة ليست فيديو!")
                        failed_count += 1
                    
                except telebot.apihelper.ApiTelegramException as e:
                    if "message to forward not found" in str(e).lower() or "message to copy not found" in str(e).lower():
                        logger.warning(f"  ⚠️ الرسالة محذوفة من القناة")
                        failed_count += 1
                    else:
                        logger.error(f"  ❌ خطأ Telegram: {type(e).__name__}")
                        failed_count += 1
                    continue
                
                # تأخير بسيط لتجنب rate limiting
                time.sleep(0.3)
                
            except Exception as e:
                logger.error(f"  ❌ خطأ في معالجة الفيديو {video['id']}: {type(e).__name__}")
                failed_count += 1
                continue
            finally:
                # حذف الرسائل المؤقتة دائماً (نسخ/إعادة توجيه) حتى عند فشل القاعدة
                for temporary in (copied, forwarded):
                    if temporary is None:
                        continue
                    try:
                        bot_client.delete_message(admin_id, temporary.message_id)
                    except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                        pass
        
        logger.info("\n" + "="*60)
        logger.info("📊 ملخص النتائج:")
        logger.info(f"  ✅ تم التحديث: {total_updated}")
        logger.info(f"  ❌ فشل: {failed_count}")
        logger.info(f"  📝 المجموع: {len(videos)}")
        logger.info("="*60)
        
        return total_updated
        
    except Exception as e:
        logger.error(f"❌ خطأ فادح: {type(e).__name__}", exc_info=True)
        return 0

def main():
    """الدالة الرئيسية"""
    try:
        admin_id = _require_telegram_config()
        if admin_id is None:
            sys.exit(1)

        # التحقق من الاتصال بقاعدة البيانات
        logger.info("🔌 الاتصال بقاعدة البيانات...")
        db.ensure_schema()
        logger.info("✅ تم الاتصال بنجاح\n")

        # إصلاح الفيديوهات
        total = fix_videos_from_channel(bot, admin_id)
        
        if total > 0:
            logger.info(f"\n🎉 تم! إصلاح {total} فيديو")
            logger.info("💡 شغّل السكريبت مرة أخرى لإصلاح المزيد")
        else:
            logger.info("\n✅ لا توجد فيديوهات تحتاج إصلاح!")
        
    except KeyboardInterrupt:
        logger.info("\n⚠️ تم الإيقاف بواسطة المستخدم")
    except Exception as e:
        logger.error(f"❌ خطأ فادح: {type(e).__name__}", exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    main()
