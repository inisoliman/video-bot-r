"""اختبارات أوفلاين لمسار البحث Inline.

يستخدم الاختبار كائنات TeleBot حقيقية وpayload حقيقياً، مع بوت وهمي يسجل
الاستجابات ويحقن الاستثناءات المجدولة بصورة منفصلة عن الاستدعاءات.
"""
import support  # noqa: F401

import html
import math
import unittest
from types import SimpleNamespace

import requests
from telebot.apihelper import ApiHTTPException, ApiTelegramException


class CapturingBot:
    def __init__(self, exceptions=None):
        self.handlers = []
        self.calls = []
        self.exceptions = list(exceptions or [])

    def inline_handler(self, _filter):
        def decorator(func):
            self.handlers.append(func)
            return func
        return decorator

    def answer_inline_query(self, query_id, results, **kwargs):
        call = SimpleNamespace(query_id=query_id, results=results, kwargs=kwargs)
        self.calls.append(call)
        if self.exceptions:
            raise self.exceptions.pop(0)
        return True


def inline_query(offset="0", query="بحث"):
    return SimpleNamespace(
        id="query-1",
        query=query,
        offset=offset,
        from_user=SimpleNamespace(id=42),
    )


def api_error(description, code=400):
    payload = {"ok": False, "error_code": code, "description": description}
    return ApiTelegramException("answerInlineQuery", payload, payload)


def http_error(status_code=500):
    response = SimpleNamespace(
        status_code=status_code,
        reason="Server Error",
        text="failure",
    )
    return ApiHTTPException("answerInlineQuery", response)


def video_row(video_id=1, content_type="VIDEO", **overrides):
    row = {
        "id": video_id,
        "file_id": f"FILE-{video_id}-ABCDEFGHIJKLMNOP",
        "caption": "عنوان <b>وسم</b> & نص 😀",
        "display_title": "العنوان المعدّل",
        "content_type": content_type,
        "avg_rating": 4.25,
        "view_count": 1200,
        "category_name": "تصنيف",
    }
    row.update(overrides)
    return row


class InlineHandlerTest(unittest.TestCase):
    def setUp(self):
        from handlers import inline_handlers
        self.module = inline_handlers
        self.original_search = inline_handlers.db.search_videos_for_inline
        self.addCleanup(self._restore_search)

    def _restore_search(self):
        self.module.db.search_videos_for_inline = self.original_search

    def _register(self, rows, exceptions=None):
        bot = CapturingBot(exceptions)
        self.module.register(bot)
        self.module.db.search_videos_for_inline = lambda *args, **kwargs: rows
        return bot

    def test_video_uses_cached_video_without_unsupported_thumbnail_field(self):
        bot = self._register([video_row(thumbnail_file_id="THUMB-ID")])
        bot.handlers[0](inline_query())
        payload = bot.calls[0].results[0].to_dict()
        self.assertEqual(payload["type"], "video")
        self.assertEqual(payload["video_file_id"], "FILE-1-ABCDEFGHIJKLMNOP")
        self.assertNotIn("thumbnail_file_id", payload)

    def test_document_and_unknown_types_use_cached_document(self):
        for content_type in ("DOCUMENT", None, "unknown"):
            with self.subTest(content_type=content_type):
                bot = self._register([video_row(content_type=content_type)])
                bot.handlers[0](inline_query())
                payload = bot.calls[0].results[0].to_dict()
                self.assertEqual(payload["type"], "document")
                self.assertEqual(payload["document_file_id"], "FILE-1-ABCDEFGHIJKLMNOP")

    def test_caption_is_escaped_bounded_and_keeps_visible_text(self):
        caption = "<b>وسم</b> & نص 😀 " + ("ا" * 1200)
        bot = self._register([video_row(caption=caption)])
        bot.handlers[0](inline_query())
        payload = bot.calls[0].results[0].to_dict()
        visible = html.unescape(payload["caption"])
        self.assertIn("<b>وسم</b> & نص 😀", visible)
        self.assertIn("العنوان المعدّل", visible)
        self.assertLessEqual(len(visible), 1024)
        self.assertNotIn("<b>", payload["caption"])
        self.assertIn("&lt;", payload["caption"])
        self.assertIn("b&gt;", payload["caption"])
        self.assertIn("&amp;", payload["caption"])

    def test_long_html_entities_are_not_cut(self):
        caption = "&" * 1200
        bot = self._register([video_row(caption=caption)])
        bot.handlers[0](inline_query())
        payload = bot.calls[0].results[0].to_dict()
        visible = html.unescape(payload["caption"])
        self.assertLessEqual(len(visible), 1024)
        self.assertTrue(visible.endswith("&"))
        self.assertTrue(payload["caption"].endswith("&amp;"))

    def test_caption_preserves_description_suffix_when_it_fits(self):
        bot = self._register([video_row(caption="نص قصير")])
        bot.handlers[0](inline_query())
        payload = bot.calls[0].results[0].to_dict()
        visible = html.unescape(payload["caption"])
        self.assertIn("⭐ 4.2", visible)
        self.assertIn("👁️ 1,200", visible)
        self.assertIn("📂 تصنيف", visible)

    def test_nullable_and_nonfinite_statistics_do_not_break_result(self):
        for rating, views in ((None, None), (math.inf, -math.inf), (10**1000, 10**1000)):
            with self.subTest(rating=rating, views=views):
                bot = self._register([video_row(avg_rating=rating, view_count=views)])
                bot.handlers[0](inline_query())
                self.assertEqual(bot.calls[0].results[0].to_dict()["type"], "video")

    def test_negative_and_outlandish_offsets_are_bounded(self):
        seen = []
        bot = self._register([])
        self.module.db.search_videos_for_inline = lambda *args, **kwargs: seen.append(kwargs["offset"]) or []
        bot.handlers[0](inline_query(offset="-7"))
        bot.handlers[0](inline_query(offset="999999999999999999999999"))
        self.assertEqual(seen, [0, 1_000_000])

    def test_empty_first_page_is_article_and_later_page_is_empty(self):
        bot = self._register([])
        bot.handlers[0](inline_query(offset="0"))
        bot.handlers[0](inline_query(offset="25"))
        self.assertEqual(bot.calls[0].results[0].to_dict()["type"], "article")
        self.assertEqual(bot.calls[1].results, [])
        self.assertEqual(bot.calls[1].kwargs["next_offset"], "")

    def test_database_error_is_not_reported_as_no_results(self):
        bot = self._register(None)
        bot.handlers[0](inline_query())
        payload = bot.calls[0].results[0].to_dict()
        self.assertEqual(payload["type"], "article")
        self.assertIn("تعذّر", payload["title"])

    def test_real_inline_database_helper_distinguishes_failure_from_empty_rows(self):
        import db_manager

        original_strict = db_manager.execute_query_strict
        self.addCleanup(setattr, db_manager, "execute_query_strict", original_strict)
        bot = CapturingBot()
        self.module.register(bot)

        def raise_database_failure(*_args, **_kwargs):
            raise RuntimeError("database unavailable")

        db_manager.execute_query_strict = raise_database_failure
        bot.handlers[0](inline_query())
        failure = bot.calls[0].results[0].to_dict()
        self.assertIn("تعذّر", failure["title"])

        db_manager.execute_query_strict = lambda *_args, **_kwargs: []
        bot.handlers[0](inline_query())
        empty = bot.calls[1].results[0].to_dict()
        self.assertIn("لا توجد نتائج", empty["title"])
        self.assertNotIn("تعذّر", empty["title"])

    def test_video_type_error_falls_back_to_documents_and_keeps_pagination(self):
        rows = [video_row(index) for index in range(1, 26)]
        bot = self._register(
            rows,
            exceptions=[api_error("Bad Request: VIDEO_CONTENT_TYPE_INVALID")],
        )
        bot.handlers[0](inline_query(offset="25"))
        self.assertEqual(len(bot.calls), 2)
        self.assertEqual(bot.calls[0].kwargs["next_offset"], "50")
        self.assertEqual(bot.calls[1].kwargs["next_offset"], "50")
        self.assertEqual(len(bot.calls[0].results), 25)
        self.assertEqual(len(bot.calls[1].results), 25)
        first = [item.to_dict() for item in bot.calls[0].results]
        fallback = [item.to_dict() for item in bot.calls[1].results]
        self.assertTrue(all(item["type"] == "video" for item in first))
        self.assertTrue(all(item["type"] == "document" for item in fallback))
        self.assertEqual(
            [item["id"] for item in first],
            [item["id"] for item in fallback],
        )
        self.assertEqual(
            [item["video_file_id"] for item in first],
            [item["document_file_id"] for item in fallback],
        )

    def test_unrelated_400_sends_error_article_without_media_retry(self):
        bot = self._register(
            [video_row()],
            exceptions=[api_error("Bad Request: QUERY_TOO_SHORT")],
        )
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 2)
        self.assertEqual(bot.calls[1].results[0].to_dict()["type"], "article")

    def test_fallback_400_sends_error_article_without_recursion(self):
        bot = self._register(
            [video_row()],
            exceptions=[
                api_error("Bad Request: VIDEO_CONTENT_TYPE_INVALID"),
                api_error("Bad Request: DOCUMENT_CONTENT_TYPE_INVALID"),
            ],
        )
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 3)
        self.assertEqual(bot.calls[2].results[0].to_dict()["type"], "article")

    def test_fallback_network_error_does_not_send_another_answer(self):
        bot = self._register(
            [video_row()],
            exceptions=[
                api_error("Bad Request: VIDEO_CONTENT_TYPE_INVALID"),
                requests.ConnectionError("offline"),
            ],
        )
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 2)

    def test_fallback_rate_limit_does_not_send_another_answer(self):
        bot = self._register(
            [video_row()],
            exceptions=[
                api_error("Bad Request: VIDEO_CONTENT_TYPE_INVALID"),
                api_error("Too Many Requests: retry after 5", code=429),
            ],
        )
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 2)

    def test_initial_network_timeout_does_not_send_another_answer(self):
        bot = self._register([video_row()], exceptions=[requests.Timeout("timeout")])
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 1)

    def test_initial_http_5xx_does_not_send_another_answer(self):
        bot = self._register([video_row()], exceptions=[http_error(500)])
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 1)

    def test_rate_limit_does_not_trigger_document_fallback(self):
        bot = self._register([video_row()], exceptions=[api_error("Too Many Requests", code=429)])
        bot.handlers[0](inline_query())
        self.assertEqual(len(bot.calls), 1)


if __name__ == "__main__":
    unittest.main()
