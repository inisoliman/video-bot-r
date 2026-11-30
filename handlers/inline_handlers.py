# handlers/inline_handlers.py

import html
import logging
import math

import requests
from telebot.apihelper import ApiHTTPException, ApiTelegramException
from telebot.types import (
    InlineQueryResultArticle,
    InlineQueryResultCachedDocument,
    InlineQueryResultCachedVideo,
    InputTextMessageContent,
)

import config
import db_manager as db
from utils import video_title


logger = logging.getLogger(__name__)
INLINE_CACHE_TIME = getattr(config, "INLINE_CACHE_TIME", 300)
INLINE_EMPTY_CACHE_TIME = min(INLINE_CACHE_TIME, 30)
INLINE_PAGE_SIZE = 25
MAX_INLINE_OFFSET = 1_000_000
NETWORK_ERRORS = (
    ApiHTTPException,
    requests.ConnectionError,
    requests.Timeout,
    TimeoutError,
    OSError,
)


def _safe_offset(raw_offset):
    try:
        offset = int(raw_offset or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(offset, MAX_INLINE_OFFSET))


def _number(value):
    if value is None:
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if math.isfinite(number) else 0


def _plain_caption(video, title, description):
    """يبني caption نصياً محافظاً على العنوان والإحصاءات دون قطع كيانات HTML."""
    caption = str(video.get("caption") or title)
    title_text = str(video_title(video, fallback="") or "")
    if title_text and title_text not in caption:
        caption = f"{title_text}\n\n{caption}"
    base = caption[:1024]
    with_description = f"{base}\n\n{description}"
    return with_description if len(with_description) <= 1024 else base


def _description(video):
    rating = _number(video.get("avg_rating"))
    views = _number(video.get("view_count"))
    category = video.get("category_name") or "غير مصنف"
    parts = []
    if rating > 0:
        parts.append(f"⭐ {rating:.1f}")
    if views > 0:
        parts.append(f"👁️ {int(views):,}")
    parts.append(f"📂 {category}")
    return " | ".join(parts)[:1024]


def create_inline_result(video, use_document=False):
    """يبني نتيجة inline حقيقية دون حقول مصغّرة غير مدعومة."""
    try:
        file_id = str(video.get("file_id") or "").strip()
        if len(file_id) < 10:
            return None
        title = str(video_title(video, fallback="فيديو بدون عنوان"))
        title = title.replace("\n", " ").replace("\r", " ").strip()[:60]
        description = _description(video)
        caption = html.escape(_plain_caption(video, title, description), quote=False)
        content_type = str(video.get("content_type") or "").strip().lower()
        result_id = str(video.get("id"))
        if content_type == "video" and not use_document:
            return InlineQueryResultCachedVideo(
                id=result_id,
                video_file_id=file_id,
                title=title,
                description=description,
                caption=caption,
                parse_mode="HTML",
            )
        return InlineQueryResultCachedDocument(
            id=result_id,
            document_file_id=file_id,
            title=title,
            description=description,
            caption=caption,
            parse_mode="HTML",
        )
    except (TypeError, ValueError, KeyError, OverflowError):
        logger.warning("Skipped invalid inline result")
        return None


def _error_result(title="❌ حدث خطأ", description="حاول مرة أخرى"):
    return InlineQueryResultArticle(
        id="error",
        title=title,
        description=description,
        input_message_content=InputTextMessageContent(message_text=title),
    )


def _no_results_result(query):
    return InlineQueryResultArticle(
        id="no_results",
        title="❌ لا توجد نتائج",
        description=f'لم يتم العثور على نتائج مطابقة لـ "{query}"',
        input_message_content=InputTextMessageContent(
            message_text="❌ لم يتم العثور على نتائج"
        ),
    )


def _is_video_type_error(error):
    return (
        isinstance(error, ApiTelegramException)
        and getattr(error, "error_code", None) == 400
        and "VIDEO_CONTENT_TYPE_INVALID" in str(getattr(error, "description", ""))
    )


def _is_definite_rejection(error):
    return isinstance(error, ApiTelegramException) and getattr(error, "error_code", None) == 400


def _answer(bot, query_id, results, **kwargs):
    """يجيب مرة واحدة؛ أخطاء الشبكة أو الحالة الغامضة لا تُعاد إجابةً."""
    try:
        bot.answer_inline_query(query_id, results, **kwargs)
        return True
    except NETWORK_ERRORS as error:
        logger.warning("Inline answer failed: %s", type(error).__name__)
    except ApiTelegramException as error:
        logger.warning("Inline answer rejected: %s", type(error).__name__)
    return False


def _send_error_article(bot, query_id, title="❌ تعذّر عرض النتائج"):
    """يرسل خطأً صريحاً مرة واحدة دون محاولة وسائط أو إعادة استدعاء."""
    return _answer(
        bot,
        query_id,
        [_error_result(title, "حاول مرة أخرى")],
        cache_time=0,
    )


def register(bot):
    """يسجّل معالج استعلام Inline."""

    @bot.inline_handler(lambda query: True)
    def handle_inline_query(inline_query):
        query_text = inline_query.query.strip()
        offset = _safe_offset(inline_query.offset)
        try:
            videos = db.search_videos_for_inline(
                query_text, offset=offset, limit=INLINE_PAGE_SIZE
            )
        except Exception as error:
            logger.warning("Inline database search failed: %s", type(error).__name__)
            videos = None

        if videos is None:
            _send_error_article(bot, inline_query.id, "❌ تعذّر البحث حالياً")
            return
        if not videos:
            if offset == 0:
                _answer(
                    bot,
                    inline_query.id,
                    [_no_results_result(query_text)],
                    cache_time=INLINE_EMPTY_CACHE_TIME,
                )
            else:
                _answer(
                    bot,
                    inline_query.id,
                    [],
                    cache_time=INLINE_EMPTY_CACHE_TIME,
                    next_offset="",
                )
            return

        results = [result for video in videos if (result := create_inline_result(video))]
        if not results:
            _send_error_article(bot, inline_query.id, "❌ لا توجد نتائج صالحة")
            return
        next_offset = str(offset + INLINE_PAGE_SIZE) if len(videos) == INLINE_PAGE_SIZE else ""
        try:
            bot.answer_inline_query(
                inline_query.id,
                results,
                cache_time=INLINE_CACHE_TIME,
                is_personal=False,
                next_offset=next_offset,
            )
        except ApiTelegramException as error:
            if _is_video_type_error(error):
                fallback = [
                    result for video in videos
                    if (result := create_inline_result(video, use_document=True))
                ]
                try:
                    bot.answer_inline_query(
                        inline_query.id,
                        fallback,
                        cache_time=INLINE_CACHE_TIME,
                        is_personal=False,
                        next_offset=next_offset,
                    )
                except ApiTelegramException as fallback_error:
                    if _is_definite_rejection(fallback_error):
                        _send_error_article(bot, inline_query.id)
                    else:
                        logger.warning(
                            "Inline fallback failed: %s", type(fallback_error).__name__
                        )
                except NETWORK_ERRORS as fallback_error:
                    logger.warning(
                        "Inline fallback failed: %s", type(fallback_error).__name__
                    )
            elif _is_definite_rejection(error):
                _send_error_article(bot, inline_query.id)
            else:
                logger.warning("Inline answer failed: %s", type(error).__name__)
        except NETWORK_ERRORS as error:
            logger.warning("Inline answer failed: %s", type(error).__name__)
