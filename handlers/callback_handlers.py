# handlers/callback_handlers.py

import telebot
from telebot.types import InlineKeyboardMarkup
import html
import logging
import threading
from .button_styles import STYLE_DANGER, STYLE_PRIMARY, STYLE_SUCCESS, inline_button

from db_manager import (
    search_videos, get_videos, get_videos_ratings_bulk, VIDEOS_PER_PAGE,
    get_user_favorites, get_user_history, get_categories_tree,
    get_child_categories, get_category_by_id,
    is_video_favorite, add_to_favorites, remove_from_favorites,
    get_user_video_rating, get_video_rating_stats,
    add_video_rating, add_to_history, get_popular_videos, get_random_video,
    set_active_category_id, get_required_channels,
    move_videos_bulk, delete_category_and_contents,
    delete_category_by_id, move_videos_from_category,
    delete_videos_by_ids, get_video_by_id, get_all_user_ids,
    get_subscriber_count, get_bot_stats, add_required_channel,
    remove_required_channel, increment_video_view_count,
    get_unread_comments_count, get_bot_stats_or_none, get_bot_subscriber_count_or_none
)
from . import helpers
from . import season_delivery
from . import episode_progress
from . import follow_notifications
from . import rich_reports
from . import admin_handlers
from . import comment_handlers  # إضافة معالجات التعليقات
try:
    from . import thumbnails as thumbnail_flows
except ImportError:  # الصور المصغرة غير مسجّلة: أزرارها تبلغ صراحةً
    thumbnail_flows = None
from .helpers import create_hierarchical_category_keyboard
from update_metadata import run_update_and_report_progress

logger = logging.getLogger(__name__)

# أدوات الصيانة: قفل واحد لكل أداة حتى لا يتكرر التشغيل بنقرات/رسائل مكررة
_MAINTENANCE_LOCK = threading.Lock()
_MAINTENANCE_ACTIVE = set()
# إجراءات لوحة الأدمن المسموح بها في غير المحادثة الخاصة (عرض/تنقل فقط، بلا تغيير)
ADMIN_READ_ONLY_ACTIONS = frozenset({'noop', 'back_to_main'})


def _reserve_maintenance(name):
    with _MAINTENANCE_LOCK:
        if name in _MAINTENANCE_ACTIVE:
            return False
        _MAINTENANCE_ACTIVE.add(name)
        return True


def _release_maintenance(name):
    with _MAINTENANCE_LOCK:
        _MAINTENANCE_ACTIVE.discard(name)


def _run_maintenance(name, target, args):
    """يشغّل أداة الصيانة ثم يحرر القفل دائماً (فشل الأداة لا يقفل الزر للأبد)."""
    try:
        target(*args)
    except Exception as exc:
        logger.error("Maintenance %s failed: %s", name, type(exc).__name__, exc_info=True)
        try:
            args[0].send_message(args[1], "❌ توقفت عملية الصيانة بخطأ غير متوقع. راجع السجل.")
        except Exception:
            pass
    finally:
        _release_maintenance(name)

def register(bot, admin_ids):
    def _split(data):
        return (data or "").split(helpers.CALLBACK_DELIMITER)

    def _safe_page(value):
        return helpers.safe_page(value)

    def run_inline_menu_action(bot, call, key):
        """تنفيذ زر القائمة Inline بنفس أزرار لوحة الرد (للجروبات)."""
        chat = call.message.chat
        chat_id = chat.id
        user_id = call.from_user.id
        message = call.message
        try:
            if key == "videos":
                helpers.list_videos(bot, message)
            elif key == "popular":
                keyboard = InlineKeyboardMarkup(row_width=1)
                keyboard.add(inline_button("📈 الأكثر مشاهدة", STYLE_DANGER,
                                           callback_data="popular::most_viewed"))
                keyboard.add(inline_button("⭐ الأعلى تقييماً", STYLE_SUCCESS,
                                           callback_data="popular::highest_rated"))
                bot.send_message(chat_id, "اختر نوع الفيديوهات الشائعة:", reply_markup=keyboard)
            elif key == "favorites":
                videos, total_count = get_user_favorites(user_id, page=0)
                if not videos:
                    bot.send_message(chat_id, "💭 لا توجد فيديوهات في قائمتك المفضلة حالياً.")
                    return
                keyboard = helpers.safe_reply_markup(
                    helpers.create_paginated_keyboard, videos, total_count, 0,
                    "fav_page", "user_fav")
                if keyboard is None:
                    bot.send_message(chat_id, "❌ تعذّر عرض المفضلة حالياً، حاول مرة أخرى.")
                    return
                bot.send_message(chat_id, f"💖 <b>قائمة مفضلاتك</b>\n📊 العدد: "
                                          f"<code>{total_count}</code> فيديو",
                                 reply_markup=keyboard, parse_mode="HTML")
            elif key == "history":
                videos, total_count = get_user_history(user_id, page=0)
                if not videos:
                    bot.send_message(chat_id, "📭 سجل المشاهدة الخاص بك فارغ حالياً.")
                    return
                keyboard = helpers.safe_reply_markup(
                    helpers.create_paginated_keyboard, videos, total_count, 0,
                    "history_page", "user_history")
                if keyboard is None:
                    bot.send_message(chat_id, "❌ تعذّر عرض السجل حالياً، حاول مرة أخرى.")
                    return
                bot.send_message(chat_id, f"📺 <b>سجل مشاهداتك</b>\n📊 العدد: "
                                          f"<code>{total_count}</code> فيديو",
                                 reply_markup=keyboard, parse_mode="HTML")
            elif key == "random":
                video = get_random_video()
                if not video:
                    bot.send_message(chat_id, "لا توجد فيديوهات في قاعدة البيانات حالياً.")
                    return
                # الإرسال أولاً: لا عدّ مشاهدات/سجل من مصدر محذوف (فشل النسخ لا يحسب)
                copied = bot.copy_message(chat_id, video['chat_id'], video['message_id'])
                if type(getattr(copied, 'message_id', None)) is not int or copied.message_id <= 0:
                    bot.send_message(chat_id, "❌ تعذّر إرسال الفيديو حالياً. حاول مرة أخرى.")
                    return
                # المقاييس بعد نجاح النسخ فقط، وفشلها لا يُعلن خطأ للمستخدم ولا يُعاد
                for label, record in (("view", lambda: increment_video_view_count(video['id'])),
                                      ("history", lambda: add_to_history(user_id, video['id']))):
                    try:
                        record()
                    except Exception as exc:
                        logger.warning("Random video %s update failed: %s", label,
                                       type(exc).__name__)
                rating = helpers.safe_reply_markup(
                    helpers.create_video_action_keyboard, video['id'], user_id)
                bot.send_message(chat_id, "ما رأيك بهذا الفيديو؟ يمكنك تقييمه:",
                                 reply_markup=rating)
            elif key == "search":
                bot.send_message(chat_id, "🔎 <b>البحث عن فيديوهات</b>\n\n"
                                          "✏️ اكتب كلمة البحث بعد منشن البوت:\n"
                                          "<code>@اسم_البوت كلمة البحث</code>",
                                 parse_mode="HTML")
            else:
                bot.send_message(chat_id, "❌ زر غير معروف، أرسل /start من جديد.")
        except telebot.apihelper.ApiTelegramException as error:
            logger.error(f"Inline menu action {key} failed: {error}")
            try:
                bot.send_message(chat_id, "❌ تعذّر تنفيذ الإجراء حالياً. حاول مرة أخرى.")
            except Exception:  # noqa: BLE001 - الإبلاغ اختياري
                pass

    @bot.callback_query_handler(func=lambda call: True)
    def callback_query(call):
        try:
            user_id = call.from_user.id
            data = _split(getattr(call, 'data', '') or '')
            action = data[0] if data else ''

            if action == 'follow_stop':
                follow_notifications.dispatch(bot, call, action, data[1] if len(data) == 2 else '')
                return

            # Stopping your own request must work even if subscription checks fail.
            if action in ('season_stop', 'season_status'):
                season_delivery.dispatch(bot, call, action, data[1] if len(data) == 2 else '')
                return

# ملاحظة: سنجيب على callback_query في كل معالج حسب الحاجة بدلاً من الرد الفوري هنا

            is_subscribed, unsub_channels = helpers.check_subscription(bot, user_id)

            # 2. فرض التحقق قبل تنفيذ أي إجراء
            if action != "check_subscription" and not is_subscribed:
                if not unsub_channels:
                    # (False, []) تعني «تعذّر التحقق» لا «لا قنوات»: لا ادعاء بعدم الاشتراك
                    retry = InlineKeyboardMarkup(row_width=1)
                    retry.add(inline_button("🔄 إعادة محاولة التحقق 🟢", STYLE_SUCCESS,
                                            callback_data="check_subscription"))
                    retry_msg = ("⚠️ <b>تعذّر التحقق من الاشتراك الآن</b>\n\n"
                                 "لم نتمكن من قراءة قنوات الاشتراك أو تأكيد عضويتك. "
                                 "أعد المحاولة بعد قليل.")
                    try:
                        bot.edit_message_text(retry_msg, call.message.chat.id,
                                              call.message.message_id, reply_markup=retry)
                    except telebot.apihelper.ApiTelegramException:
                        bot.send_message(call.message.chat.id, retry_msg, reply_markup=retry)
                    return
                markup = InlineKeyboardMarkup(row_width=1)
                for channel in unsub_channels:
                    try:
                        link = f"https://t.me/{channel['channel_name']}" if not str(channel['channel_id']).startswith('-100') else f"https://t.me/c/{str(channel['channel_id']).replace('-100', '')}"
                        markup.add(inline_button(f"📢 اشترك في {channel['channel_name']} 🔵", STYLE_PRIMARY, url=link))
                    except Exception as e:
                        logger.error(f"Could not create link for channel {channel['channel_id']}: {e}")

                markup.add(inline_button("🔄 تحقق من الاشتراك الآن 🟢", STYLE_SUCCESS, callback_data="check_subscription"))

                sub_msg = "🛑 <b>يجب الاشتراك في القنوات التالية أولاً</b>\n\nلمتابعة استخدام البوت، يرجى الاشتراك ثم الضغط على زر التحقق."
                try:
                    bot.edit_message_text(sub_msg,
                                        call.message.chat.id, call.message.message_id, reply_markup=markup)
                except telebot.apihelper.ApiTelegramException as e:
                    bot.send_message(call.message.chat.id, sub_msg, reply_markup=markup)

                return

            # --- إذا كان مشتركاً، أكمل تنفيذ الأمر ---
            if action == "check_subscription":
                # إعادة فحص الاشتراك
                is_subscribed, unsub_channels = helpers.check_subscription(bot, user_id)
                
                if is_subscribed:
                    try:
                        bot.delete_message(call.message.chat.id, call.message.message_id)
                    except Exception as e:
                        logger.warning(f"Could not delete subscription check message: {e}")
                    
                    welcome_text = (
                        "🎬 <b>أهلاً بك في بوت البحث عن الفيديوهات!</b>\n\n"
                        "يمكنك الآن:\n"
                        "• 🎬 عرض كل الفيديوهات\n"
                        "• 🔥 مشاهدة الفيديوهات الشائعة\n"
                        "• 🍿 الحصول على اقتراح عشوائي\n"
                        "• 🔍 البحث عن فيديوهات معينة\n\n"
                        "<i>استمتع بوقتك!</i> 😊"
                    )
                    bot.send_message(call.message.chat.id, welcome_text,
                                     reply_markup=helpers.main_menu(
                                         chat_type=getattr(call.message.chat, "type", "private")))
                else:
                    if not unsub_channels:
                        # (False, []): تعذّر التحقق — لا نعرض «لم تشترك» بلا قنوات
                        retry = InlineKeyboardMarkup(row_width=1)
                        retry.add(inline_button("🔄 إعادة محاولة التحقق 🟢", STYLE_SUCCESS,
                                                callback_data="check_subscription"))
                        retry_msg = ("⚠️ <b>تعذّر التحقق من الاشتراك الآن</b>\n\n"
                                     "لم نتمكن من تأكيد عضويتك في القنوات. أعد المحاولة بعد قليل.")
                        try:
                            bot.edit_message_text(retry_msg, call.message.chat.id,
                                                  call.message.message_id, reply_markup=retry)
                        except telebot.apihelper.ApiTelegramException:
                            bot.send_message(call.message.chat.id, retry_msg, reply_markup=retry)
                        return
                    # إعادة إنشاء رسالة الاشتراك مع القنوات التي لم يشترك فيها المستخدم
                    markup = InlineKeyboardMarkup(row_width=1)
                    for channel in unsub_channels:
                        try:
                            # إنشاء رابط القناة
                            channel_id_str = str(channel['channel_id'])
                            if channel_id_str.startswith('-100'):
                                # قناة بمعرف رقمي
                                link = f"https://t.me/c/{channel_id_str.replace('-100', '')}"
                            elif channel_id_str.startswith('@'):
                                # قناة باسم مستخدم
                                link = f"https://t.me/{channel_id_str[1:]}"
                            else:
                                # قناة باسم مستخدم بدون @
                                link = f"https://t.me/{channel_id_str}"
                            
                            markup.add(inline_button(f"📢 اشترك في {channel['channel_name']} 🔵", STYLE_PRIMARY, url=link))
                        except Exception as e:
                            logger.error(f"Could not create link for channel {channel['channel_id']}: {e}")
                    
                    markup.add(inline_button("🔄 تحقق من الاشتراك الآن 🟢", STYLE_SUCCESS, callback_data="check_subscription"))
                    
                    try:
                        bot.edit_message_text(
                            "❌ <b>لم تشترك في جميع القنوات بعد</b>\n\nيرجى الاشتراك في القنوات التالية لاستخدام البوت:",
                            call.message.chat.id,
                            call.message.message_id,
                            reply_markup=markup
                        )
                    except Exception as e:
                        logger.error(f"Error updating subscription message: {e}")
                        bot.answer_callback_query(call.id, "❌ لم تشترك في جميع القنوات بعد.", show_alert=True)
                        
                return

            # --- معالجة المفضلة والسجل ---
            if action == "fav":
                if len(data) < 3 or not data[2].isdigit():
                    bot.answer_callback_query(call.id, "خطأ في بيانات الفيديو.", show_alert=True)
                    return
                action_type, video_id = data[1], int(data[2])

                try:
                    if action_type == "remove":
                        changed = remove_from_favorites(user_id, video_id)
                    else:
                        changed = add_to_favorites(user_id, video_id)
                except Exception as exc:
                    logger.error("Favorite %s failed for %s: %s", action_type, user_id,
                                 type(exc).__name__)
                    bot.answer_callback_query(
                        call.id,
                        "❌ تعذّر تحديث المفضلة (خطأ في قاعدة البيانات). حاول مرة أخرى.",
                        show_alert=True)
                    return
                if changed is False:
                    # إزالة عنصر غير موجود/إضافة موجود = لا تغيير فعلي: لا ادعاء نجاح
                    if action_type == "remove":
                        text = "ℹ️ الفيديو ليس في المفضلة أصلاً."
                    else:
                        text = "ℹ️ الفيديو موجود في المفضلة أصلاً."
                    bot.answer_callback_query(call.id, text)
                    return
                if changed is not True:
                    logger.warning("Favorite %s unconfirmed for %s", action_type, user_id)
                    bot.answer_callback_query(
                        call.id, "⚠️ لم يتأكد تحديث المفضلة. حاول مرة أخرى.", show_alert=True)
                    return
                if action_type == "remove":
                    text = "💔 تم إزالة الفيديو من المفضلة."
                else:
                    text = "💖 تم إضافة الفيديو إلى المفضلة بنجاح!"

                new_keyboard = helpers.safe_reply_markup(
                    helpers.create_video_action_keyboard, video_id, user_id)
                if new_keyboard is None:
                    bot.answer_callback_query(call.id, "❌ حدث خطأ في تحديث الأزرار. حاول مرة أخرى.",
                                              show_alert=True)
                    return
                bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=new_keyboard)
                bot.answer_callback_query(call.id, text)
                return

            elif action in ["fav_page", "history_page"]:
                page = _safe_page(data[2] if len(data) > 2 else 0)

                if action == "fav_page":
                    videos, total_count = get_user_favorites(user_id, page)
                    prefix = "fav_page"
                    title = "💖 <b>قائمة مفضلاتك</b>"
                else:
                    videos, total_count = get_user_history(user_id, page)
                    prefix = "history_page"
                    title = "📺 <b>سجل مشاهداتك</b>"

                if not videos:
                    bot.edit_message_text("لا توجد المزيد من النتائج.", call.message.chat.id, call.message.message_id)
                    return

                keyboard = helpers.safe_reply_markup(
                    helpers.create_paginated_keyboard, videos, total_count, page, prefix, "user_data")
                if keyboard is None:
                    bot.answer_callback_query(call.id, "❌ تعذّر عرض النتائج حالياً.", show_alert=True)
                    return
                bot.edit_message_text(title, call.message.chat.id, call.message.message_id, reply_markup=keyboard)
                return

            # --- معالجة البحث ---
            elif action == "search_type":
                search_type = data[1] if len(data) > 1 else ""
                query_data = helpers.user_last_search.get(call.message.chat.id)

                if not query_data or 'query' not in query_data:
                    bot.edit_message_text("❌ انتهت صلاحية البحث أو لم ترسل كلمة البحث. يرجى إرسال الكلمة المفتاحية الآن.",
                                        call.message.chat.id, call.message.message_id)
                    return

                query = query_data['query']

                if search_type == "normal":
                    # 🌟 استخدام الكيبورد الهرمي الجديد للبحث
                    keyboard = InlineKeyboardMarkup(row_width=1)
                    
                    # استخدام الدالة الهرمية لعرض التصنيفات أولاً
                    categories = get_categories_tree()
                    tree = helpers.build_category_tree(categories)
                    
                    for cat in tree:
                        keyboard.add(inline_button(
                            f"📁 {cat['name']}", 
                            STYLE_PRIMARY,
                            callback_data=f"search_scope::{cat['id']}::0"
                        ))
                    
                    # زر "بحث في كل التصنيفات" يظهر أخيراً
                    keyboard.add(inline_button("🌐 بحث في كل التصنيفات 🟠", STYLE_SUCCESS, callback_data=f"search_scope::all::0"))
                    keyboard.add(inline_button("↩️ رجوع 🟢", STYLE_SUCCESS, callback_data="back_to_main"))

                    bot.edit_message_text(f"🎯 <b>أين تريد البحث عن</b> \"<code>{html.escape(str(query))}</code>\"؟", call.message.chat.id, call.message.message_id, reply_markup=keyboard)
                elif search_type == "advanced":
                    keyboard = InlineKeyboardMarkup(row_width=2)
                    keyboard.add(
                        inline_button("📺 الجودة 🔵", STYLE_PRIMARY, callback_data="adv_filter::quality"),
                        inline_button("🗣️ الحالة 🟣", STYLE_PRIMARY, callback_data="adv_filter::status")
                    )
                    keyboard.add(inline_button("↩️ رجوع 🟢", STYLE_SUCCESS, callback_data="back_to_main"))
                    bot.edit_message_text("⚙️ <b>اختر فلتر للبحث المتقدم:</b>", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

            elif action == "adv_filter":
                filter_type = data[1] if len(data) > 1 else ""
                query_data = helpers.user_last_search.get(call.message.chat.id)

                if not query_data or 'query' not in query_data:
                    bot.edit_message_text("❌ انتهت صلاحية البحث. يرجى إرسال الكلمة المفتاحية الآن.",
                                        call.message.chat.id, call.message.message_id)
                    return

                if filter_type == "quality":
                    keyboard = InlineKeyboardMarkup(row_width=3)
                    qualities = ["1080p", "720p", "480p", "360p"]
                    buttons = [inline_button(f"📺 {q}", STYLE_PRIMARY, callback_data=f"adv_search::quality::{q}::0") for q in qualities]
                    keyboard.add(*buttons)
                    keyboard.add(inline_button("↩️ رجوع للفلاتر 🟢", STYLE_SUCCESS, callback_data="search_type::advanced"))
                    bot.edit_message_text("📺 <b>اختر الجودة:</b>", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

                elif filter_type == "status":
                    keyboard = InlineKeyboardMarkup(row_width=2)
                    statuses = ["مترجم", "مدبلج"]
                    buttons = [inline_button(f"🗣️ {s}", STYLE_PRIMARY, callback_data=f"adv_search::status::{s}::0") for s in statuses]
                    keyboard.add(*buttons)
                    keyboard.add(inline_button("↩️ رجوع للفلاتر 🟢", STYLE_SUCCESS, callback_data="search_type::advanced"))
                    bot.edit_message_text("🗣️ <b>اختر الحالة:</b>", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

            elif action == "adv_search":
                if len(data) < 3:
                    bot.answer_callback_query(call.id, "خطأ في بيانات البحث.", show_alert=True)
                    return
                filter_type, filter_value = data[1], data[2]
                page = _safe_page(data[3] if len(data) > 3 else 0)
                query_data = helpers.user_last_search.get(call.message.chat.id)

                if not query_data or 'query' not in query_data:
                    bot.edit_message_text("❌ انتهت صلاحية البحث. يرجى إرسال الكلمة المفتاحية الآن.",
                                        call.message.chat.id, call.message.message_id)
                    return

                query = query_data['query']
                safe_query = html.escape(str(query))   # الوضع الافتراضي HTML: لا صدى خام
                kwargs = {'query': query, 'page': page}

                if filter_type == 'quality':
                    kwargs['quality'] = filter_value
                elif filter_type == 'status':
                    kwargs['status'] = filter_value

                videos, total_count = search_videos(**kwargs)

                if not videos:
                    bot.edit_message_text(f"❌ لا توجد نتائج للبحث المتقدم عن \"{safe_query}\".", call.message.chat.id, call.message.message_id)
                    return

                action_prefix = f"adv_search::{filter_type}"
                context_id = filter_value
                keyboard = helpers.create_paginated_keyboard(videos, total_count, page, action_prefix, context_id)
                bot.edit_message_text(f"🔍 <b>نتائج البحث المتقدم عن</b> \"<code>{safe_query}</code>\":", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

            elif action == "search_scope":
                if len(data) < 2:
                    bot.answer_callback_query(call.id, "خطأ في بيانات البحث.", show_alert=True)
                    return
                scope = data[1]
                page = _safe_page(data[2] if len(data) > 2 else 0)
                query_data = helpers.user_last_search.get(call.message.chat.id)

                if not query_data or 'query' not in query_data:
                    bot.edit_message_text("❌ انتهت صلاحية البحث. يرجى إرسال الكلمة المفتاحية الآن.",
                                        call.message.chat.id, call.message.message_id)
                    return

                query = query_data['query']
                category_id = int(scope) if scope.isdigit() else None
                videos, total_count = search_videos(query=query, page=page, category_id=category_id)

                if not videos:
                    bot.edit_message_text(f"❌ لا توجد نتائج لـ \"{html.escape(str(query))}\".", call.message.chat.id, call.message.message_id)
                    return

                prefix = "search_scope"
                keyboard = helpers.create_paginated_keyboard(videos, total_count, page, prefix, scope)
                bot.edit_message_text(f"🔍 <b>نتائج البحث عن</b> \"<code>{html.escape(str(query))}</code>\":", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

            # --- معالجات الأدمن ---
            elif action == "admin":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return

                sub_action = data[1] if len(data) > 1 else ""
                # لوحة الأدمن تعمل في المحادثة الخاصة فقط: لا افتراض «خاص» عند غياب المحادثة
                chat = getattr(getattr(call, 'message', None), 'chat', None)
                in_private = getattr(chat, 'type', None) == 'private'
                if sub_action not in ADMIN_READ_ONLY_ACTIONS and not in_private:
                    bot.answer_callback_query(call.id, "⛔ أوامر الإدارة متاحة في المحادثة الخاصة فقط",
                                              show_alert=True)
                    return

                # عرض/تعديل عنوان الفيلم (display title) - للأدمن فقط
                if sub_action.startswith("title"):
                    bot.answer_callback_query(call.id)
                    comment_handlers.dispatch_title_action(bot, call, admin_ids, sub_action, data[2:])
                    return

                # معالجات التعليقات من لوحة الأدمن
                if sub_action == "view_comments":
                    bot.answer_callback_query(call.id)
                    comment_handlers.show_all_comments(bot, user_id, admin_ids, page=0, unread_only=False)
                    return
                
                elif sub_action == "comments_stats":
                    bot.answer_callback_query(call.id)
                    comment_handlers.handle_comments_stats(bot, user_id, admin_ids)
                    return
                
                elif sub_action == "delete_all_comments":
                    bot.answer_callback_query(call.id)
                    comment_handlers.handle_delete_all_comments(bot, user_id, admin_ids)
                    return
                
                elif sub_action == "delete_old_comments":
                    bot.answer_callback_query(call.id)
                    comment_handlers.handle_delete_old_comments(bot, user_id, admin_ids, "30")
                    return

                elif sub_action == "edit_title":
                    # تدفق بالحالة في DB بدل next_step (لا يعمل بثبات في وضع webhook)
                    bot.answer_callback_query(call.id)
                    comment_handlers.prompt_title_video_id(bot, user_id)
                    return

                elif sub_action == "cancel_title_id":
                    # إلغاء طلب رقم الفيديو قبل إرسال الرقم
                    comment_handlers.cancel_title_video_id(bot, call, user_id)
                    return

                elif sub_action == "rename_title":
                    # تعديل اسم الفيديو الظاهر بالبحث عن الاسم الحالي
                    bot.answer_callback_query(call.id)
                    comment_handlers.prompt_title_name(bot, user_id)
                    return

                elif sub_action == "set_miniapp_limit":
                    # حالة مخزّنة waiting_miniapp_limit بدل الرقم الحر التالي
                    if admin_handlers.begin_miniapp_limit(bot, user_id, admin_ids):
                        bot.answer_callback_query(call.id)
                    else:
                        bot.answer_callback_query(call.id, "❌ تعذّر بدء تحديد الحد (قاعدة البيانات).",
                                                  show_alert=True)
                    return

                elif sub_action == "toggle_group_autodelete":
                    admin_handlers.toggle_group_menu_autodelete(bot, call)
                    return

                elif sub_action == "add_new_cat":
                    keyboard = InlineKeyboardMarkup()
                    keyboard.add(inline_button("📂 تصنيف رئيسي جديد 🟢", STYLE_SUCCESS, callback_data="admin::add_cat_main"))
                    keyboard.add(inline_button("🌿 تصنيف فرعي 🔵", STYLE_PRIMARY, callback_data="admin::add_cat_sub_select_parent"))
                    keyboard.add(inline_button("↩️ إلغاء 🟡", STYLE_DANGER, callback_data="back_to_main"))
                    bot.edit_message_text("➕ <b>اختر نوع التصنيف الذي تريد إضافته:</b>", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

                elif sub_action == "add_cat_main":
                    admin_handlers.begin_category(bot, user_id, admin_ids)

                elif sub_action == "add_cat_sub_select_parent":
                    # 🌟 استخدام الكيبورد الهرمي الجديد
                    move_keyboard = create_hierarchical_category_keyboard("admin::add_cat_sub_set_parent", add_back_button=False)
                    
                    if not move_keyboard.keyboard or len(move_keyboard.keyboard) == 0:
                        bot.answer_callback_query(call.id, "أنشئ تصنيفاً رئيسياً أولاً.", show_alert=True)
                        return

                    move_keyboard.add(inline_button("↩️ إلغاء 🟡", STYLE_DANGER, callback_data="back_to_main"))
                    bot.edit_message_text("🎯 <b>اختر التصنيف الأب:</b>", call.message.chat.id, call.message.message_id, reply_markup=move_keyboard)

                elif sub_action == "add_cat_sub_set_parent":
                    if len(data) < 3 or not str(data[2]).isdigit():
                        bot.answer_callback_query(call.id, "❌ رقم التصنيف الأب غير صالح.", show_alert=True)
                        return
                    admin_handlers.begin_category(bot, user_id, admin_ids, int(data[2]))

                elif sub_action == "delete_category_select":
                    # 🌟 استخدام الكيبورد الهرمي الجديد
                    delete_keyboard = create_hierarchical_category_keyboard("admin::delete_category_confirm", add_back_button=False)
                    
                    if not delete_keyboard.keyboard or len(delete_keyboard.keyboard) == 0:
                        bot.answer_callback_query(call.id, "لا توجد تصنيفات لحذفها.", show_alert=True)
                        return

                    delete_keyboard.add(inline_button("↩️ إلغاء 🟡", STYLE_DANGER, callback_data="back_to_main"))
                    bot.edit_message_text("🗑️ <b>اختر التصنيف الذي تريد حذفه:</b>", call.message.chat.id, call.message.message_id, reply_markup=delete_keyboard)

                elif sub_action == "delete_category_confirm":
                    if len(data) < 3 or not str(data[2]).isdigit():
                        bot.answer_callback_query(call.id, "❌ رقم التصنيف غير صالح.", show_alert=True)
                        return
                    category_id = int(data[2])
                    category = get_category_by_id(category_id)
                    if not category:
                        bot.answer_callback_query(call.id, "❌ التصنيف غير موجود.", show_alert=True)
                        return
                    keyboard = InlineKeyboardMarkup(row_width=1)
                    keyboard.add(inline_button("🗑️ حذف التصنيف مع كل فيديوهاته 🔴", STYLE_DANGER, callback_data=f"admin::delete_cat_and_videos::{category_id}"))
                    keyboard.add(inline_button("📦 نقل فيديوهاته لتصنيف آخر 🔵", STYLE_PRIMARY, callback_data=f"admin::delete_cat_move_videos_select_dest::{category_id}"))
                    keyboard.add(inline_button("↩️ إلغاء 🟢", STYLE_SUCCESS, callback_data="admin::cancel_delete_cat"))
                    bot.edit_message_text(
                        f"⚠️ <b>أنت على وشك حذف</b> "
                        f"\"<code>{html.escape(str(category.get('name') or category_id))}</code>\""
                        "\n\nماذا أفعل بالفيديوهات؟",
                        call.message.chat.id, call.message.message_id, reply_markup=keyboard,
                        parse_mode="HTML")

                elif sub_action == "delete_cat_and_videos":
                    if len(data) < 3 or not str(data[2]).isdigit():
                        bot.answer_callback_query(call.id, "❌ رقم التصنيف غير صالح.", show_alert=True)
                        return
                    admin_handlers.delete_category_with_contents(bot, user_id, admin_ids, data[2], call=call)
                    return

                elif sub_action == "delete_cat_move_videos_select_dest":
                    if len(data) < 3 or not str(data[2]).isdigit():
                        bot.answer_callback_query(call.id, "❌ رقم التصنيف غير صالح.", show_alert=True)
                        return
                    old_category_id = int(data[2])
                    # قارئ أدمن صارم: فشل القاعدة ليس «لا يوجد تصنيف آخر»
                    try:
                        all_categories = admin_handlers.fetch_admin_categories()
                    except Exception as exc:
                        logger.error("Admin category list failed: %s", type(exc).__name__)
                        bot.answer_callback_query(call.id, "❌ تعذّرت قراءة التصنيفات من قاعدة البيانات.",
                                                  show_alert=True)
                        return
                    categories = [cat for cat in all_categories if cat['id'] != old_category_id]

                    if not categories:
                        bot.edit_message_text("❌ لا يوجد تصنيف آخر لنقل الفيديوهات إليه.", call.message.chat.id, call.message.message_id)
                        return

                    # 🌟 استخدام الشجرة الهرمية مع استبعاد التصنيف المحذوف
                    tree = helpers.build_category_tree(categories)
                    keyboard = InlineKeyboardMarkup(row_width=1)
                    for cat in tree:
                        keyboard.add(inline_button(f"📁 {cat['name']}", STYLE_PRIMARY, callback_data=f"admin::delete_cat_move_videos_confirm::{old_category_id}::{cat['id']}"))
                    keyboard.add(inline_button("↩️ إلغاء 🟡", STYLE_DANGER, callback_data="admin::cancel_delete_cat"))
                    bot.edit_message_text("🎯 <b>اختر التصنيف الذي ستُنقل إليه الفيديوهات:</b>", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

                elif sub_action == "delete_cat_move_videos_confirm":
                    if len(data) < 4 or not str(data[2]).isdigit() or not str(data[3]).isdigit():
                        bot.answer_callback_query(call.id, "❌ بيانات النقل غير مكتملة. لم يتغير شيء.", show_alert=True)
                        return
                    admin_handlers.move_category_contents(bot, user_id, admin_ids, data[2], data[3], call=call)
                    return

                elif sub_action == "cancel_delete_cat":
                    bot.edit_message_text("👍 <b>تم إلغاء عملية حذف التصنيف.</b>", call.message.chat.id, call.message.message_id)

                elif sub_action == "move_video_by_id":
                    admin_handlers.begin_move(bot, user_id, admin_ids)

                elif sub_action == "delete_videos_by_ids":
                    admin_handlers.begin_delete(bot, user_id, admin_ids)

                elif sub_action == "move_confirm":
                    new_category_id = data[2] if len(data) > 2 else ''
                    # التصنيف الهدف: رقم موجب أو "none" (بلا تصنيف)؛ غيرهما مرفوض
                    if new_category_id != 'none' and not (
                            str(new_category_id).isdigit() and int(new_category_id) > 0):
                        bot.answer_callback_query(call.id, "❌ بيانات النقل غير مكتملة.", show_alert=True)
                        return
                    # الأرقام تُقرأ من الحالة المخزّنة (لا ذاكرة عملية)
                    admin_handlers.move_now(bot, user_id, admin_ids, new_category_id, call=call)
                    return

                elif sub_action == "confirm_delete_ids":
                    admin_handlers.delete_now(bot, user_id, admin_ids, call=call)
                    return

                elif sub_action == "cancel_flow":
                    admin_handlers.cancel_flow(bot, user_id, admin_ids, call=call)
                    return

                elif sub_action == "remove_channel_confirm":
                    if len(data) < 3:
                        bot.answer_callback_query(call.id, "❌ بيانات القناة غير مكتملة.", show_alert=True)
                        return
                    admin_handlers.remove_channel_now(bot, user_id, admin_ids, data[2])
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action in ("update_metadata", "heal_archive"):
                    # نقرات متعددة: قفل واحد لكل أداة صيانة (لا تشغيل مزدوج لنفس العملية)
                    if not _reserve_maintenance(sub_action):
                        bot.answer_callback_query(call.id, "⏳ هذه العملية قيد التنفيذ بالفعل. انتظر انتهاءها.",
                                                  show_alert=True)
                        return
                    label = ("⏳ تم إرسال طلب تحديث البيانات..." if sub_action == "update_metadata"
                             else "⏳ تم إرسال طلب إصلاح شامل للأرشيف (جلب الصور المصغرة)...")
                    try:
                        msg = bot.edit_message_text(label, call.message.chat.id, call.message.message_id)
                        if sub_action == "update_metadata":
                            job = run_update_and_report_progress
                            args = (bot, call.message.chat.id, call.message.message_id)
                        else:
                            from scripts.heal_archive import run_heal_archive
                            job = run_heal_archive
                            args = (bot, call.message.chat.id, call.message.message_id)
                        threading.Thread(target=_run_maintenance, args=(sub_action, job, args),
                                         daemon=True).start()
                    except Exception as exc:
                        _release_maintenance(sub_action)
                        logger.error("Could not start maintenance %s: %s", sub_action, type(exc).__name__)
                        bot.answer_callback_query(call.id, "❌ تعذّر بدء عملية الصيانة.", show_alert=True)
                        return
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action == "list_documents":
                    # قارئ أدمن صارم محدود: فشل القراءة لا يُعرض كـ«لا مستندات»
                    try:
                        docs = admin_handlers.fetch_document_videos_for_admin()
                    except Exception as exc:
                        logger.error("Admin document list failed: %s", type(exc).__name__)
                        bot.answer_callback_query(call.id, "❌ تعذّر جلب المستندات من قاعدة البيانات.",
                                                  show_alert=True)
                        return
                    if docs is None:
                        bot.answer_callback_query(call.id, "❌ تعذّر جلب المستندات من قاعدة البيانات.",
                                                  show_alert=True)
                        return
                    if not docs:
                        bot.answer_callback_query(call.id, "✅ لا يوجد ملفات مسجلة كمستندات!", show_alert=True)
                        return
                    # نصوص عادية مهربة فقط (لا Markdown/HTML من بيانات القاعدة)
                    lines = [f"📄 الملفات المسجلة كمستندات ({len(docs)}):", ""]
                    for doc in docs[:30]:
                        title = str(doc.get('caption') or doc.get('file_name') or 'بدون عنوان')[:40]
                        lines.append(f"• ID: {doc.get('id')} - {title}")
                    if len(docs) > 30:
                        lines.append(f"... و{len(docs) - 30} ملف آخر")
                    lines.append("")
                    lines.append("💡 اضغط 'تحويل الكل إلى فيديو' لتحويلها تلقائياً.")
                    bot.send_message(call.message.chat.id, "\n".join(lines))
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action == "convert_all_docs":
                    # قفل تكرار النقر: تشغيل واحد فقط لكل عملية تحويل
                    if not _reserve_maintenance(sub_action):
                        bot.answer_callback_query(call.id, "⏳ التحويل قيد التنفيذ بالفعل.", show_alert=True)
                        return
                    try:
                        from scripts.convert_docs_to_video import run_convert_all_docs
                        bot.edit_message_text("⏳ جارِ بدء عملية تحويل المستندات إلى فيديوهات...",
                                              call.message.chat.id, call.message.message_id)
                        threading.Thread(target=_run_maintenance,
                                         args=(sub_action, run_convert_all_docs,
                                               (bot, call.message.chat.id, call.message.message_id)),
                                         daemon=True).start()
                    except Exception as exc:
                        _release_maintenance(sub_action)
                        logger.error("Could not start document conversion: %s", type(exc).__name__)
                        bot.answer_callback_query(call.id, "❌ تعذّر بدء التحويل.", show_alert=True)
                        return
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action in ("set_default_thumb", "manual_thumb"):
                    # الصور المصغرة: تحقق كامل داخل handlers.thumbnails (فشل البدء يُبلغ عنه)
                    if thumbnail_flows is None:
                        bot.answer_callback_query(call.id, "❌ ميزة الصور المصغرة غير متاحة.",
                                                  show_alert=True)
                        return
                    ok, shown = thumbnail_flows.begin(bot, user_id, admin_ids, sub_action)
                    if not ok:
                        bot.answer_callback_query(call.id, f"❌ تعذّر بدء العملية: {shown}",
                                                  show_alert=True)
                        return
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action == "cancel_thumb":
                    if thumbnail_flows is None:
                        bot.answer_callback_query(call.id, "❌ ميزة الصور المصغرة غير متاحة.",
                                                  show_alert=True)
                        return
                    thumbnail_flows.cancel(bot, user_id, admin_ids, call)
                    return

                elif sub_action == "set_active":
                    # 🌟 استخدام الكيبورد الهرمي الجديد
                    keyboard = create_hierarchical_category_keyboard("admin::setcat", add_back_button=False)
                    
                    if not keyboard.keyboard or len(keyboard.keyboard) == 0:
                        bot.answer_callback_query(call.id, "لا توجد تصنيفات حالياً.", show_alert=True)
                        return

                    keyboard.add(inline_button("↩️ إلغاء 🟡", STYLE_DANGER, callback_data="back_to_main"))
                    bot.edit_message_text("🔘 <b>اختر التصنيف الذي تريد تفعيله:</b>", call.message.chat.id, call.message.message_id, reply_markup=keyboard)

                elif sub_action == "setcat":
                    # تفعيل تصنيف موجود فقط، وتأكيد النجاح صراحةً (لا مبلغ نجاح بلا حفظ)
                    if len(data) < 3 or not str(data[2]).isdigit():
                        bot.answer_callback_query(call.id, "❌ رقم التصنيف غير صالح.", show_alert=True)
                        return
                    category_id = int(data[2])
                    category = get_category_by_id(category_id)
                    if not category:
                        bot.answer_callback_query(call.id, "❌ التصنيف غير موجود. لم يتغير شيء.",
                                                  show_alert=True)
                        return
                    name = html.escape(str(category.get('name') or category_id))
                    if set_active_category_id(category_id) is True:
                        bot.edit_message_text(
                            f"✅ <b>تم تفعيل التصنيف</b> \"<code>{name}</code>\" <b>بنجاح.</b>",
                            call.message.chat.id, call.message.message_id, parse_mode="HTML")
                    else:
                        bot.answer_callback_query(call.id, "❌ تعذّر حفظ التصنيف النشط (قاعدة البيانات).",
                                                  show_alert=True)
                    return

                elif sub_action == "add_channel":
                    admin_handlers.begin_channel_add(bot, user_id, admin_ids)

                elif sub_action == "remove_channel":
                    admin_handlers.begin_channel_remove(bot, user_id, admin_ids)

                elif sub_action == "list_channels":
                    admin_handlers.list_channels(bot, call.message.chat.id)

                elif sub_action == "broadcast":
                    # تدفق مخزّن في DB بدل next_step (غير موثوق في وضع webhook)
                    admin_handlers.prompt_broadcast(bot, user_id, admin_ids)
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action == "cancel_broadcast":
                    admin_handlers.cancel_broadcast(bot, user_id, admin_ids, call)
                    return

                elif sub_action == "sub_count":
                    count = get_bot_subscriber_count_or_none()
                    if count is None:
                        bot.answer_callback_query(call.id, "❌ تعذّر جلب عدد المشتركين من قاعدة البيانات.",
                                                  show_alert=True)
                        return
                    bot.send_message(call.message.chat.id, f"👤 إجمالي عدد المشتركين: {count}")
                    bot.answer_callback_query(call.id)
                    return

                elif sub_action == "stats":
                    stats = get_bot_stats_or_none()
                    if stats is None:
                        bot.answer_callback_query(call.id, "❌ تعذّر جلب الإحصائيات من قاعدة البيانات.",
                                                  show_alert=True)
                        return
                    popular = get_popular_videos()
                    viewed_line = rated_line = None
                    stats_text = (f"📊 <b>إحصائيات المحتوى</b>\n\n"
                                f"- إجمالي الفيديوهات: {stats['video_count']}\n"
                                f"- إجمالي التصنيفات: {stats['category_count']}\n"
                                f"- إجمالي المشاهدات: {stats['total_views']}\n"
                                f"- إجمالي التقييمات: {stats['total_ratings']}")

                    if popular["most_viewed"]:
                        most_viewed = popular["most_viewed"][0]
                        title = ((most_viewed.get('caption') or "").split('\n')[0] or "فيديو")[:80]
                        stats_text += (f"\n\n🔥 الأكثر مشاهدة: {html.escape(title)} "
                                       f"({most_viewed.get('view_count') or 0} مشاهدة)")
                        viewed_line = (f"🔥 الأكثر مشاهدة: {title} "
                                       f"({most_viewed.get('view_count') or 0} مشاهدة)")

                    if popular["highest_rated"] and popular["highest_rated"][0].get('avg_rating') is not None:
                        highest_rated = popular["highest_rated"][0]
                        title = ((highest_rated.get('caption') or "").split('\n')[0] or "فيديو")[:80]
                        stats_text += (f"\n⭐ الأعلى تقييماً: {html.escape(title)} "
                                       f"({float(highest_rated['avg_rating']):.1f}/5)")
                        rated_line = (f"⭐ الأعلى تقييماً: {title} "
                                      f"({float(highest_rated['avg_rating']):.1f}/5)")

                    # Rich مهيكل RTL واحد؛ إن فشل/لم يُؤكد فالنص المهرب نفسه كـHTML مرة واحدة.
                    # العناوين الديناميكية في Rich نص عادي حرفي (لا HTML مُفسَّر).
                    rich_reports.send_rich_or_plain(
                        bot, call.message.chat.id,
                        rich_reports.build_stats_report(stats, viewed_line, rated_line),
                        stats_text)
                    bot.answer_callback_query(call.id)
                    return

            elif action == "popular":
                sub_action = data[1]
                popular_data = get_popular_videos()
                videos = popular_data.get(sub_action, [])
                title = "📈 <b>الفيديوهات الأكثر مشاهدة</b>" if sub_action == "most_viewed" else "⭐ <b>الفيديوهات الأعلى تقييماً</b>"

                if videos:
                    keyboard = helpers.create_paginated_keyboard(videos, len(videos), 0, "popular_page", sub_action)
                    bot.edit_message_text(title, call.message.chat.id, call.message.message_id, reply_markup=keyboard)
                else:
                    bot.edit_message_text("لا توجد فيديوهات كافية لعرضها حالياً.", call.message.chat.id, call.message.message_id)
            
            elif action == "popular_page":
                sub_action = data[1]
                page = int(data[2])
                popular_data = get_popular_videos()
                videos = popular_data.get(sub_action, [])
                title = "📈 <b>الفيديوهات الأكثر مشاهدة</b>" if sub_action == "most_viewed" else "⭐ <b>الفيديوهات الأعلى تقييماً</b>"
                
                if videos:
                    # حساب الفيديوهات للصفحة المحددة
                    start_idx = page * VIDEOS_PER_PAGE
                    end_idx = start_idx + VIDEOS_PER_PAGE
                    page_videos = videos[start_idx:end_idx]
                    
                    keyboard = helpers.create_paginated_keyboard(page_videos, len(videos), page, "popular_page", sub_action)
                    bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=keyboard)
                else:
                    bot.edit_message_text("لا توجد فيديوهات كافية لعرضها حالياً.", call.message.chat.id, call.message.message_id)
                

            elif action == "back_to_cats":
                helpers.list_videos(bot, call.message, edit_message=call.message)

            elif action == "back_to_main":
                try:
                    bot.delete_message(call.message.chat.id, call.message.message_id)
                except Exception as e:
                    logger.warning(f"Could not delete previous menu message: {e}")

                chat_type = getattr(call.message.chat, "type", "private")
                try:
                    if chat_type == "private":
                        bot.send_message(
                            call.message.chat.id,
                            "🏠 <b>القائمة الرئيسية:</b>",
                            reply_markup=helpers.main_menu(chat_type=chat_type),
                            parse_mode="HTML"
                        )
                    else:
                        bot.send_message(
                            call.message.chat.id,
                            "🏠 <b>القائمة الرئيسية:</b>",
                            reply_markup=helpers.inline_main_menu(),
                            parse_mode="HTML"
                        )
                except telebot.apihelper.ApiTelegramException as error:
                    # لوحة الرد مرفوضة في هذه المحادثة: لا نُسقط الرد كله
                    logger.warning(f"Main menu send failed ({type(error).__name__}); retrying inline")
                    bot.send_message(call.message.chat.id, "🏠 <b>القائمة الرئيسية:</b>",
                                     reply_markup=helpers.inline_main_menu(),
                                     parse_mode="HTML")
                bot.answer_callback_query(call.id)

            elif action == "menu":
                # أزرار القائمة Inline (الجروب): تنفّذ نفس وظيفة زر لوحة الرد مباشرة،
                # فإعادة إرسال النص لا تُشغّل معالجاً (المعالجات مقيّدة بمحتوى الرسالة).
                bot.answer_callback_query(call.id)
                run_inline_menu_action(bot, call, data[1] if len(data) > 1 else "")

            elif action in ("season", "season_send"):
                season_delivery.dispatch(bot, call, action, data[1] if len(data) == 2 else '')

            elif action == 'follow_series':
                follow_notifications.dispatch(bot, call, action, data[1] if len(data) == 2 else '')

            elif action in ('episode_progress', 'episode_next', 'episode_last',
                            'episode_quality', 'episode_reset'):
                episode_progress.dispatch(bot, call, action, data[1] if len(data) == 2 else '')

            elif action == "video":
                try:
                    # يدعم الصيغة القديمة (video::id::message_id::chat_id) والصيغة الأخرى (video::id::chat_id::message_id)
                    _, video_id, message_id, chat_id = data
                    
                    # التحقق من صحة البيانات
                    if not video_id.isdigit() or not message_id.isdigit():
                        bot.answer_callback_query(call.id, "خطأ في بيانات الفيديو.", show_alert=True)
                        return
                    
                    video_id_int = int(video_id)
                    message_id_int = int(message_id)
                    chat_id_int = int(chat_id)
                    try:
                        video_row = get_video_by_id(video_id_int)
                    except Exception:
                        video_row = None
                    if video_row:
                        # نستخدم أرقام الرسالة/القناة المحفوظة (أدق من بيانات الزر القديم)
                        message_id_int = video_row.get('message_id') or message_id_int
                        chat_id_int = video_row.get('chat_id') or chat_id_int
                    
                    sent = bot.copy_message(call.message.chat.id, chat_id_int, message_id_int)
                    confirmed_id = getattr(sent, 'message_id', None)
                    if type(confirmed_id) is not int or confirmed_id <= 0:
                        bot.answer_callback_query(call.id, "لم يتأكد إرسال الفيديو.", show_alert=True)
                        return
                    # Measurement errors must never replay a confirmed media send.
                    for record in (lambda: increment_video_view_count(video_id_int),
                                   lambda: add_to_history(user_id, video_id_int)):
                        try:
                            record()
                        except Exception as exc:
                            logger.warning("Video metric failed after delivery: %s", type(exc).__name__)
                    
                    # إضافة لوحة التقييم
                    rating_keyboard = helpers.create_video_action_keyboard(video_id_int, user_id)
                    bot.send_message(call.message.chat.id, "⭐ <b>قيّم هذا الفيديو:</b>", reply_markup=rating_keyboard)
                    
                except telebot.apihelper.ApiTelegramException as e:
                    logger.error(f"Telegram API error handling video {video_id}: {e}", exc_info=True)
                    if "message not found" in str(e).lower():
                        bot.answer_callback_query(call.id, "❌ الفيديو غير متاح حالياً. ربما تم حذفه من القناة.", show_alert=True)
                    elif "chat not found" in str(e).lower():
                        bot.answer_callback_query(call.id, "❌ القناة غير متاحة حالياً.", show_alert=True)
                    else:
                        bot.answer_callback_query(call.id, "❌ حدث خطأ أثناء إرسال الفيديو.", show_alert=True)
                except Exception as e:
                    logger.error(f"Unexpected error handling video callback: {e}", exc_info=True)
                    bot.answer_callback_query(call.id, "❌ حدث خطأ غير متوقع.", show_alert=True)

            elif action == "rate":
                try:
                    _, video_id, rating = data
                    
                    # التحقق من صحة البيانات
                    if not video_id.isdigit() or not rating.isdigit():
                        bot.answer_callback_query(call.id, "خطأ في بيانات التقييم.", show_alert=True)
                        return
                    
                    video_id_int = int(video_id)
                    rating_int = int(rating)
                    
                    # التحقق من نطاق التقييم
                    if rating_int < 1 or rating_int > 5:
                        bot.answer_callback_query(call.id, "التقييم يجب أن يكون بين 1 و 5.", show_alert=True)
                        return
                    
                    # إضافة التقييم
                    if add_video_rating(video_id_int, user_id, rating_int):
                        new_keyboard = helpers.create_video_action_keyboard(video_id_int, user_id)
                        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=new_keyboard)
                        bot.answer_callback_query(call.id, f"⭐ تم تقييم الفيديو بـ {rating_int} نجوم! شكراً لك.")
                    else:
                        bot.answer_callback_query(call.id, "❌ حدث خطأ في حفظ التقييم. حاول مرة أخرى.")
                        
                except Exception as e:
                    logger.error(f"Error handling rating callback: {e}", exc_info=True)
                    bot.answer_callback_query(call.id, "❌ حدث خطأ أثناء حفظ التقييم.")

            elif action == "cat":
                try:
                    _, category_id_str, page_str = data
                    
                    # التحقق من صحة البيانات
                    if not category_id_str.isdigit() or not page_str.isdigit():
                        bot.answer_callback_query(call.id, "خطأ في بيانات التصنيف.", show_alert=True)
                        return
                    
                    category_id, page = int(category_id_str), int(page_str)
                    
                    # الحصول على معلومات التصنيف
                    category = get_category_by_id(category_id)
                    if not category:
                        bot.edit_message_text("❌ التصنيف غير موجود.", call.message.chat.id, call.message.message_id)
                        return
                    
                    # الحصول على التصنيفات الفرعية والفيديوهات
                    child_categories = get_child_categories(category_id)
                    videos, total_count = get_videos(category_id, page)
                    
                    if not child_categories and not videos:
                        empty_keyboard = helpers.create_combined_keyboard([], [], 0, 0, category_id)
                        bot.edit_message_text(
                            f"📂 التصنيف \"{category['name']}\"\n\n"
                            "هذا التصنيف فارغ حالياً. لا توجد أقسام فرعية أو فيديوهات.",
                            call.message.chat.id, 
                            call.message.message_id,
                            reply_markup=empty_keyboard
                        )
                    else:
                        keyboard = helpers.create_combined_keyboard(child_categories, videos, total_count, page, category_id)
                        content_info = []
                        if child_categories:
                            content_info.append(f"{len(child_categories)} قسم فرعي")
                        if videos:
                            content_info.append(f"{total_count} فيديو")
                        
                        content_text = " • ".join(content_info) if content_info else "فارغ"
                        
                        bot.edit_message_text(
                            f"📂 محتويات تصنيف \"{category['name']}\"\n"
                            f"📊 المحتوى: {content_text}",
                            call.message.chat.id, 
                            call.message.message_id, 
                            reply_markup=keyboard
                        )
                        
                except Exception as e:
                    logger.error(f"Error handling category callback: {e}", exc_info=True)
                    bot.answer_callback_query(call.id, "❌ حدث خطأ أثناء تحميل التصنيف.")
                
            # --- معالجات التعليقات ---
            elif action == "add_comment":
                comment_handlers.handle_add_comment(bot, call)

            elif action == "my_comments":
                # [إصلاح] كان يمرّر call.message (هوية البوت) بدلاً من المُستدعي
                page = _safe_page(data[1] if len(data) > 1 else 0)
                comment_handlers.show_user_comments(bot, user_id, page, caller=call)

            elif action == "thread":
                comment_handlers.open_member_thread(bot, call)

            elif action == "thread_write":
                comment_handlers.start_followup(bot, call, admin_ids)

            elif action == "thread_view":
                comment_handlers.view_admin_thread(bot, call, admin_ids)

            elif action == "cancel_reply":
                comment_handlers.handle_cancel_reply(bot, call, admin_ids)

            elif action == "admin_title":
                # معاينة/حفظ/تعديل/استعادة عنوان الفيديو (كان لا يصل إلى أي معالج)
                sub_action = data[1] if len(data) > 1 else ""
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.dispatch_title_action(bot, call, admin_ids, sub_action, data[2:])

            elif action == "title_name":
                # اختيار الفيديو من نتائج البحث بالاسم ثم طلب الاسم الجديد
                sub_action = data[1] if len(data) > 1 else ""
                if sub_action == "pick" and len(data) > 2:
                    comment_handlers._pick_candidate(bot, call, admin_ids, data[2])
                else:
                    bot.answer_callback_query(call.id, "❌ طلب غير صالح", show_alert=True)

            elif action == "admin_comments":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                page = _safe_page(data[1] if len(data) > 1 else 0)
                comment_handlers.show_all_comments(bot, user_id, admin_ids, page, unread_only=False)
                bot.answer_callback_query(call.id)

            elif action == "admin_comments_unread":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                page = _safe_page(data[1] if len(data) > 1 else 0)
                comment_handlers.show_all_comments(bot, user_id, admin_ids, page, unread_only=True)
                bot.answer_callback_query(call.id)
            
            elif action == "reply_comment":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.handle_reply_comment(bot, call, admin_ids)
            
            elif action == "mark_read":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.handle_mark_read(bot, call, admin_ids)
            
            elif action == "delete_comment":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.handle_delete_comment(bot, call, admin_ids)
            
            elif action == "confirm_delete_comment":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.confirm_delete_comment(bot, call, admin_ids)
            
            # معالجات الحذف الجماعي
            elif action == "confirm_delete_all_comments":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.confirm_delete_all_comments(bot, call, admin_ids)
            
            elif action == "confirm_delete_user_comments":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.confirm_delete_user_comments(bot, call, admin_ids)
            
            elif action == "confirm_delete_old_comments":
                if user_id not in admin_ids:
                    bot.answer_callback_query(call.id, "⛔ هذا الأمر للإدارة فقط", show_alert=True)
                    return
                comment_handlers.confirm_delete_old_comments(bot, call, admin_ids)
            
            # [تم حذف الكود المكرر - المعالجة تتم في action == "admin" أعلاه]
            elif action == "noop":
                # عناوين اللوحة/أزرار عرض فقط: يُؤكَّد النقر بدل السقوط في استثناء
                bot.answer_callback_query(call.id)

        except telebot.apihelper.ApiTelegramException as e:
            logger.error(f"Telegram API error in callback query: {e}", exc_info=True)
            try:
                if "query is too old" in str(e).lower():
                    # لا نحاول الرد على query قديم
                    pass
                elif "message is not modified" in str(e).lower():
                    bot.answer_callback_query(call.id, "تم تحديث المحتوى.")
                else:
                    bot.answer_callback_query(call.id, "❌ حدث خطأ في الاتصال. حاول مرة أخرى.", show_alert=True)
            except Exception as e_inner:
                logger.error(f"Could not answer callback query after API error: {e_inner}")
        except Exception as e:
            logger.error(f"Unexpected callback query error: {e}", exc_info=True)
            try:
                bot.answer_callback_query(call.id, "❌ حدث خطأ غير متوقع. حاول مرة أخرى.", show_alert=True)
            except Exception as e_inner:
                logger.error(f"Could not answer callback query after unexpected error: {e_inner}")
