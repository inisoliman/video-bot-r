# handlers/inline_handlers.py

from telebot.types import (
    InlineQueryResultCachedDocument,
    InlineQueryResultArticle,
    InputTextMessageContent
)
import logging
import os

import config
import db_manager as db
from utils import video_title


class InlineQueryResultCachedDocumentWithThumb(InlineQueryResultCachedDocument):
    """InlineQueryResultCachedDocument مع دعم thumbnail_file_id (Telegram Bot API يدعمها لكن pyTelegramBotAPI لا يمررها)."""

    def __init__(self, *args, thumbnail_file_id=None, **kwargs):
        self._thumb_file_id = thumbnail_file_id
        super().__init__(*args, **kwargs)

    def to_dict(self):
        data = super().to_dict()
        if self._thumb_file_id:
            data['thumbnail_file_id'] = self._thumb_file_id
        return data


logger = logging.getLogger(__name__)
INLINE_CACHE_TIME = getattr(config, "INLINE_CACHE_TIME", 300)
INLINE_EMPTY_CACHE_TIME = min(INLINE_CACHE_TIME, 30)

def register(bot):
    """تسجيل معالج inline query"""
    
    @bot.inline_handler(lambda query: True)
    def handle_inline_query(inline_query):
        """
        معالج الـ inline query الرئيسي.
        """
        try:
            query_text = inline_query.query.strip()
            user_id = inline_query.from_user.id
            offset = inline_query.offset
            
            # تحديد الصفحة (offset)
            if not offset:
                offset_val = 0
            else:
                try:
                    offset_val = int(offset)
                except ValueError:
                    offset_val = 0

            logger.info(f"📥 Inline query user={user_id} q='{query_text}' offset={offset_val}")
            
            # البحث في قاعدة البيانات مع الـ offset
            try:
                # نطلب 25 نتيجة
                videos = db.search_videos_for_inline(query_text, offset=offset_val, limit=25)
                logger.info(f"📊 DB returned {len(videos) if videos else 0} videos")
            except Exception as db_err:
                logger.error(f"❌ DB search error: {db_err}", exc_info=True)
                videos = None
            
            if not videos:
                # إذا لم تكن هناك نتائج في الصفحة الأولى، نرسل رسالة "لا يوجد"
                if offset_val == 0:
                    logger.info(f"⚠️ No videos found for '{query_text}'")
                    results = [
                        InlineQueryResultArticle(
                            id='no_results',
                            title='❌ لا توجد نتائج',
                            description=f'لم يتم العثور على فيديوهات تطابق "{query_text}"',
                            input_message_content=InputTextMessageContent(
                                message_text='❌ لم يتم العثور على نتائج'
                            )
                        )
                    ]
                    bot.answer_inline_query(inline_query.id, results, cache_time=INLINE_EMPTY_CACHE_TIME)
                else:
                    # إذا كنا في صفحة تالية ولا توجد نتائج إضافية، نرسل قائمة فارغة (نهاية التمرير)
                    bot.answer_inline_query(inline_query.id, [], cache_time=INLINE_EMPTY_CACHE_TIME, next_offset="")
            else:
                # استراتيجية العرض
                logger.info(f"🔄 Processing results offset={offset_val}...")
                
                # حساب الـ offset القادم
                if len(videos) < 25:
                    next_offset = ""
                else:
                    next_offset = str(offset_val + 25)

                # دائماً document مع thumbnail إن وُجد
                results = []
                for video in videos:
                    res = create_inline_result(video)
                    if res:
                        results.append(res)

                if not results:
                    logger.warning("⚠️ No valid results generated")
                    results = [
                        InlineQueryResultArticle(
                            id='no_valid_results',
                            title='⚠️ لا توجد نتائج',
                            description='جرب كلمة بحث أخرى',
                            input_message_content=InputTextMessageContent(
                                message_text='⚠️ لا توجد نتائج'
                            )
                        )
                    ]
                    bot.answer_inline_query(inline_query.id, results, cache_time=INLINE_EMPTY_CACHE_TIME)
                else:
                    try:
                        bot.answer_inline_query(
                            inline_query.id,
                            results,
                            cache_time=INLINE_CACHE_TIME,
                            is_personal=False,
                            next_offset=next_offset
                        )
                        logger.info(f"✅ Sent {len(results)} results (Next offset: '{next_offset}')")
                    except Exception as e:
                        logger.error(f"❌ Unexpected send error: {e}")
            
        except Exception as e:
            logger.error(f"Error in inline query handler: {e}", exc_info=True)
            try:
                error_result = [
                    InlineQueryResultArticle(
                        id='error',
                        title='❌ حدث خطأ',
                        description='حاول مرة أخرى',
                        input_message_content=InputTextMessageContent(
                            message_text='❌ حدث خطأ أثناء البحث'
                        )
                    )
                ]
                bot.answer_inline_query(inline_query.id, error_result, cache_time=0)
            except Exception as e_inner:
                logger.error(f"Failed to send error response: {e_inner}")

def create_inline_result(video, use_document=False):
    """
    تحويل بيانات الفيديو إلى InlineQueryResult.
    دائماً يرسل كـ Document لأن الملفات مُرفوعة أصلاً كوثائق في تيليجرام.
    """
    try:
        # التحقق من وجود file_id
        file_id = video.get('file_id')
        if not file_id:
            return None
        
        # التأكد أن file_id هو string وصالح
        file_id = str(file_id).strip()
        if not file_id or len(file_id) < 10:
            return None
        
        # المصغرة
        thumbnail_file_id = video.get('thumbnail_file_id')
        if thumbnail_file_id:
            thumbnail_file_id = str(thumbnail_file_id).strip() or None

        # العنوان: display_title المعدّل من الأدمن ← caption ← file_name
        title = video_title(video, fallback='فيديو بدون عنوان')
        
        # تنظيف العنوان
        title = title.replace('\n', ' ').replace('\r', ' ').strip()
        if len(title) > 60:
            title = title[:57] + '...'
        
        # الوصف
        rating = round(video.get('avg_rating', 0), 1)
        views = video.get('view_count', 0)
        category = video.get('category_name', 'غير مصنف')
        
        description_parts = []
        if rating > 0: description_parts.append(f"⭐ {rating}")
        if views > 0: description_parts.append(f"👁️ {views:,}")
        if category: description_parts.append(f"📂 {category}")
        
        description = " | ".join(description_parts) if description_parts else "فيديو"
        if len(description) > 60:
            description = description[:57] + "..."
        
        # الكابشن الكامل (يُبنى من العنوان المعروض إن لم يوجد caption)
        caption_text = video.get('caption')
        title_text = video_title(video, fallback='')
        full_caption = caption_text or title_text or title
        if caption_text and title_text and title_text not in caption_text:
            # العنوان المعدّل يظهر أولاً حتى يظهر التعديل في النتيجة
            full_caption = f"{title_text}\n\n{caption_text}"
        final_caption = full_caption
        if description and description not in full_caption:
             final_caption = f"{full_caption}\n\n{description}"
        
        if len(final_caption) > 1024:
            final_caption = final_caption[:1021] + '...'

        # دائماً document مع thumbnail_file_id إن وُجد
        return InlineQueryResultCachedDocumentWithThumb(
            id=str(video['id']),
            title=title,
            document_file_id=file_id,
            description=description,
            caption=final_caption,
            parse_mode='HTML',
            thumbnail_file_id=thumbnail_file_id,
        )
        
    except Exception as e:
        logger.error(f"Error creating inline result for video {video.get('id')}: {e}", exc_info=True)
        return None
