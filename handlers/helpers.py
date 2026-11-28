# handlers/helpers.py

import telebot
from telebot.types import InlineKeyboardMarkup, ReplyKeyboardMarkup
import math
import re
import logging
import os
from html import escape as html_escape
from .button_styles import (
    STYLE_DANGER,
    STYLE_PRIMARY,
    STYLE_SUCCESS,
    disabled_button,
    inline_button,
    keyboard_button,
    web_app_keyboard_button,
)
from db_manager import (
    get_child_categories, get_category_by_id, get_user_video_rating,
    get_video_rating_stats, VIDEOS_PER_PAGE, CALLBACK_DELIMITER,
    get_required_channels, is_video_favorite, get_categories_tree,
    get_videos_ratings_bulk,  # إضافة الدالة الجديدة
)
from utils import video_title, clean_display_title
from miniapp import miniapp_url, MINIAPP_KEYBOARD_TEXT
from urllib.parse import quote

logger = logging.getLogger(__name__)

# القواميس المشتركة لتخزين حالة المستخدمين
admin_steps = {}
user_last_search = {}

# أقصى رقم صفحة مقبول من callback_data (حماية من قيم مشوّهة)
MAX_PAGE_INDEX = 9999


def get_admin_ids():
    """معرّفات الأدمن من ``ADMIN_IDS`` (نفس القائمة التي يقرأها webhook_bot)."""
    raw = os.getenv("ADMIN_IDS") or ""
    ids = set()
    for part in raw.replace(";", ",").split(","):
        try:
            ids.add(int(part.strip()))
        except ValueError:
            continue
    return ids


def safe_page(value, default=0):
    """تحويل رقم صفحة قادم من callback إلى عدد صحيح غير سالب ومحدود."""
    try:
        page = int(value)
    except (TypeError, ValueError):
        return default
    if page < 0 or page > MAX_PAGE_INDEX:
        return default
    return page


# ============================================
# 🌟 دالة جديدة: بناء شجرة التصنيفات الهرمية
# ============================================
def build_category_tree(categories):
    """
    تنظم التصنيفات بشكل شجري هرمي مع إضافة رموز وإيموجي
    
    Args:
        categories: قائمة جميع التصنيفات من قاعدة البيانات
    
    Returns:
        list: قائمة منظمة بشكل شجري مع الرموز والإيموجي
    """
    tree = []
    cats_by_parent = {}
    
    # تجميع التصنيفات حسب parent_id
    for cat in categories:
        parent_id = cat.get('parent_id')
        if parent_id not in cats_by_parent:
            cats_by_parent[parent_id] = []
        cats_by_parent[parent_id].append(cat)
    
    def insert_cats(parent_id, prefix="", level=0):
        """دالة مساعدة لإدراج التصنيفات بشكل متداخل"""
        children = cats_by_parent.get(parent_id, [])
        
        for child in sorted(children, key=lambda x: x['name']):
            # اختيار الإيموجي والرمز حسب المستوى
            if level == 0:
                # تصنيف رئيسي
                emoji = "📂"
                display_name = f"{emoji} {child['name']}"
            elif level == 1:
                # تصنيف فرعي مستوى أول
                emoji = "🌿"
                display_name = f"{prefix}└─ {emoji} {child['name']}"
            else:
                # تصنيفات فرعية أعمق
                emoji = "🔸"
                display_name = f"{prefix}└─ {emoji} {child['name']}"
            
            tree.append({
                'id': child['id'],
                'name': display_name,
                'original_name': child['name'],
                'level': level,
                'parent_id': parent_id
            })
            
            # إضافة التصنيفات الفرعية بشكل متداخل
            next_prefix = prefix + ("    " if level == 0 else "  ")
            insert_cats(child['id'], next_prefix, level + 1)
    
    # البدء من التصنيفات الرئيسية (parent_id = None)
    insert_cats(None, "", 0)
    
    return tree


def removable_reply_keyboard():
    """لوحة رد تُرسل بعد مسح الجروب فيظل الشات بلا أزرار (زر فارغ عرض 4 بايتات)."""
    return ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=False,
                               is_persistent=False)


def link_bot_private(idle_bot, chat_id, bot_username, group_username=""):
    """رابط البوت في «الخاص» ليبدأ منه العضو: ``?startgroup=<جروبنا>`` أو بلا معامل.

    ``startgroup`` يعيد المستخدم إلى الجروب نفسه بعد فتح الخاص، فلا يضطر العضو للبحث
    عن البوت؛ يُضاف فقط إذا كان الجروب يسمح للأعضاء بإضافة البوتات (وإلا فتح الكارت
    يرسل خطأ في الجروب). يُبنى من اسم مُتحقَّق فقط، وإلا يعود ``https://t.me/<bot>``.
    """
    base = f"https://t.me/{bot_username}"
    if not group_username:
        return base
    if not members_can_add_bots(idle_bot, chat_id):
        return base
    return f"{base}?startgroup={group_username}"


def members_can_add_bots(bot, chat_id):
    """هل يسمح الجروب للأعضاء بإضافة بوتات؟ (قراءة فقط؛ أي فشل ⇒ False).

    إعداد ``can_add_bots`` في ``chat.permissions`` غير متاح إلا لمسؤول الجروب، فالفشل
    في القراءة يمنع بناء رابط يكسر فتح الكارت في الجروب.
    """
    try:
        chat = bot.get_chat(chat_id)
    except Exception as exc:  # noqa: BLE001 - غياب الإذن يعني بلا رابط startgroup
        logger.debug(f"Cannot read chat permissions for {chat_id}: {type(exc).__name__}")
        return False
    permissions = getattr(chat, "permissions", None)
    return bool(getattr(permissions, "can_add_bots", False))


def _int_id(value):
    """معرّف رقمي صحيح أو None (بيانات بيئة/إعدادات غير موثوقة)."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None

def check_subscription(bot, user_id):
    """
    Verifies if a user is subscribed to all required channels.
    This function is now centralized here.
    """
    required_channels = get_required_channels()
    if not required_channels:
        return True, []
    # أدمن من يدير القنوات المطلوبة يملكها أصلاً: لا نداء API لكل قناة
    try:
        admins = get_admin_ids()
    except Exception as exc:  # noqa: BLE001 - القائمة اختيارية للتحسين فقط
        logger.debug(f"Admin list unavailable for subscription check: {type(exc).__name__}")
        admins = set()
    if user_id in admins:
        return True, []
    
    unsubscribed = []
    for channel in required_channels:
        try:
            member = bot.get_chat_member(channel['channel_id'], user_id)
            if member.status not in ['member', 'administrator', 'creator']:
                unsubscribed.append(channel)
        except telebot.apihelper.ApiTelegramException as e:
            error_msg = str(e.description).lower() if hasattr(e, 'description') else str(e).lower()
            if 'user not found' in error_msg or 'chat not found' in error_msg or 'bad request' in error_msg:
                logger.warning(f"Could not check user {user_id} in channel {channel['channel_id']}. Assuming subscribed. Error: {e}")
            elif 'forbidden' in error_msg or 'kicked' in error_msg or 'left' in error_msg:
                # المستخدم غير مشترك أو محظور أو غادر القناة
                unsubscribed.append(channel)
            else:
                # في حالة أخطاء أخرى، نفترض عدم الاشتراك للأمان
                logger.error(f"Error checking subscription for user {user_id} in channel {channel['channel_id']}: {e}")
                unsubscribed.append(channel)
        except Exception as e:
            logger.error(f"Unexpected error checking subscription for user {user_id} in channel {channel['channel_id']}: {e}")
            unsubscribed.append(channel)
    
    return not unsubscribed, unsubscribed


def list_videos(bot, message, edit_message=None, parent_id=None):
    """
    Displays the category selection menu.
    This function is now centralized here.
    """
    keyboard = create_categories_keyboard(parent_id)
    text = "اختر تصنيفًا لعرض محتوياته:" if keyboard.keyboard and keyboard.keyboard[0] else "لا توجد تصنيفات متاحة حالياً."
    try:
        if edit_message:
            bot.edit_message_text(text, edit_message.chat.id, edit_message.message_id, reply_markup=keyboard)
        else:
            bot.reply_to(message, text, reply_markup=keyboard)
    except telebot.apihelper.ApiTelegramException as e:
        if 'message is not modified' not in e.description:
            logger.error(f"Error in list_videos: {e}")


def main_menu(bot_username=None, chat_type="private"):
    """لوحة الأزرار الرئيسية (reply keyboard).

    في الخاص: زر الميني أب يحمل حقل ``web_app`` الرسمي على ``KeyboardButton``
    فيفتحه العميل الداعم مباشرة داخل تيليجرام بلا أي رسالة في الشات. العميل
    الذي لا يدعم الحقل يرسل النص مكانه، فيعالجه ``handle_miniapp_button``
    بالمسار الاحتياطي (زر ``web_app`` داخل رسالة — نفس مسار /library).

    في غير الخاص: ``chat_type`` غير الخاص يعيد نسخة بلا حقل ``web_app``:
    تيليجرام يرفض حقل ``web_app`` في لوحة الرد خارج الخاص برسالة 400 فيُسقط
    الإرسال كله (كان يمنع CTA-group من الظهور)، والزر هناك يبقى نصياً.
    """
    in_private = (chat_type or "private") == "private"
    markup = ReplyKeyboardMarkup(
        resize_keyboard=True,
        one_time_keyboard=False,
        input_field_placeholder="✨ اختر أمرًا من القائمة أدناه 👇"
    )
    # [تعديل] إضافة أزرار المفضلة والسجل - ترتيب أفضل للديسكتوب
    # 🟢 أخضر = تصفح عام | 🔴 أحمر = الأكثر طلباً | 🟡 أصفر = مخصص لك | 🔵 أزرق = نشاطك | 🟣 بنفسجي = مميز | 🟠 برتقالي = بحث
    markup.row(
        keyboard_button("🎬 عرض كل الفيديوهات 🟢", STYLE_SUCCESS),
        keyboard_button("🔥 الفيديوهات الشائعة 🔴", STYLE_DANGER)
    )
    markup.row(
        keyboard_button("⭐ المفضلة 🟡", STYLE_PRIMARY),
        keyboard_button("📺 سجل المشاهدة 🔵", STYLE_PRIMARY)
    )
    markup.row(
        keyboard_button("🍿 اقترح لي فيلم 🟣", STYLE_SUCCESS),
        keyboard_button("🔍 بحث 🟠", STYLE_PRIMARY)
    )
    # زر التطبيق المصغّر:
    # - في الخاص: حقل ``web_app`` الرسمي على زر لوحة الرد — يفتحه العميل الداعم
    #   مباشرة داخل تيليجرام بلا رسالة في الشات، والعميل غير الداعم يرسل النص
    #   فيعالجه ``handle_miniapp_button`` بالمسار الاحتياطي (زر ``web_app`` داخل
    #   رسالة، نفس مسار /library).
    # - في غير الخاص: تيليجرام يرفض حقل ``web_app`` في لوحة الرد خارج الخاص
    #   (400) فتُسقط الرسالة كلها، لذلك يبقى الزر نصياً ويُعالَج بالرد على النص.
    miniapp_url_value = None
    try:
        miniapp_url_value = miniapp_url()
    except Exception as exc:
        logger.warning(f"Mini App keyboard button skipped: {type(exc).__name__}")
    if in_private:
        if miniapp_url_value:
            markup.row(web_app_keyboard_button(MINIAPP_KEYBOARD_TEXT,
                                               miniapp_url_value, STYLE_PRIMARY))
    else:
        markup.row(keyboard_button(MINIAPP_KEYBOARD_TEXT, STYLE_PRIMARY))

    return markup


def safe_reply_markup(builder, *args, **kwargs):
    """بناء لوحة أزرار بنفسها لا يُسقط المعالج عند خطأ بيانات/قاعدة.

    ``create_paginated_keyboard`` وأخواتها تقرأ التقييمات/التصنيفات من قاعدة البيانات؛
    فشلها كان يترك زر القائمة دون رد. هنا ترجع ``None`` ليبلّغ المعالج صراحةً.
    """
    try:
        return builder(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - المستدعي يبلّغ المستخدم
        logger.error(f"Could not build keyboard {getattr(builder, '__name__', builder)}: "
                     f"{type(exc).__name__}")
        return None


def inline_main_menu():
    """القائمة الرئيسية بنفس أزرار main_menu لكن كأزرار Inline تعمل في الجروب.

    لوحة الرد في الجروب تظهر لكل الأعضاء وتُخزَّن لآخر عضو أرسل (ويحظرها عملاء
    Telegram Desktop)، لذلك الجروب يستخدم هذه الأزرار بدلاً منها. كل زر يصل باسم
    ثابت (videos/popular/...) وينفّذه ``run_inline_menu_action`` في callback_handlers.
    الميني أب يبقى بلا زر هنا: وجود ``web_app`` في أي زر يُسقط الرسالة في الجروب.
    """
    rows = (
        (("🎬 عرض كل الفيديوهات 🟢", STYLE_SUCCESS, "videos"),
         ("🔥 الفيديوهات الشائعة 🔴", STYLE_DANGER, "popular")),
        (("⭐ المفضلة 🟡", STYLE_PRIMARY, "favorites"),
         ("📺 سجل المشاهدة 🔵", STYLE_PRIMARY, "history")),
        (("🍿 اقترح لي فيلم 🟣", STYLE_SUCCESS, "random"),
         ("🔍 بحث 🟠", STYLE_PRIMARY, "search")),
    )
    keyboard = InlineKeyboardMarkup(row_width=2)
    for row in rows:
        keyboard.add(*[inline_button(label, style, callback_data=f"menu::{key}")
                       for label, style, key in row])
    return keyboard



def create_categories_keyboard(parent_id=None):
    keyboard = InlineKeyboardMarkup(row_width=2)
    categories = get_child_categories(parent_id)
    # 📁 أيقونة موحدة لكل تصنيف لشكل أجمل ومنظم
    buttons = [inline_button(f"📁 {cat['name']}", STYLE_PRIMARY, callback_data=f"cat::{cat['id']}::0") for cat in categories]
    keyboard.add(*buttons)
    if parent_id:
        parent_category = get_category_by_id(parent_id)
        if parent_category and parent_category.get('parent_id') is not None:
            keyboard.add(inline_button("↩️ رجوع", STYLE_SUCCESS, callback_data=f"cat::{parent_category['parent_id']}::0"))
        else:
            keyboard.add(inline_button("🏠 التصنيفات الرئيسية", STYLE_SUCCESS, callback_data="back_to_cats"))
    return keyboard



# ============================================
# 🌟 دالة جديدة: إنشاء كيبورد هرمي للتصنيفات
# ============================================
def create_hierarchical_category_keyboard(callback_prefix, add_back_button=True):
    """
    تنشئ لوحة مفاتيح منظمة بشكل شجري لجميع التصنيفات
    
    Args:
        callback_prefix: البادئة المستخدمة في callback_data (مثل: "admin::move_confirm")
        add_back_button: إضافة زر رجوع أم لا
    
    Returns:
        InlineKeyboardMarkup: لوحة المفاتيح المنظمة
    """
    keyboard = InlineKeyboardMarkup(row_width=1)
    
    # جلب جميع التصنيفات
    all_categories = get_categories_tree()
    
    if not all_categories:
        keyboard.add(disabled_button("🚫 لا توجد تصنيفات", STYLE_DANGER))
        return keyboard
    
    # بناء الشجرة
    tree = build_category_tree(all_categories)
    
    # إضافة أزرار التصنيفات
    for cat in tree:
        keyboard.add(
            inline_button(
                cat['name'], 
                STYLE_PRIMARY,
                callback_data=f"{callback_prefix}::{cat['id']}"
            )
        )
    
    # إضافة زر الرجوع إذا كان مطلوباً
    if add_back_button:
        keyboard.add(inline_button("❌ إلغاء", STYLE_DANGER, callback_data="back_to_main"))
    
    return keyboard



def format_duration(seconds):
    if not seconds or not isinstance(seconds, (int, float)): return ""
    secs = int(seconds)
    mins, secs = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours:02}:{mins:02}:{secs:02}" if hours > 0 else f"{mins:02}:{secs:02}"


def format_video_display_info(video):
    metadata = video.get('metadata') or {}
    metadata = metadata if isinstance(metadata, dict) else {}
    # ⚠️ العنوان: display_title (تعديل الأدمن) له الأولوية المطلقة، ثم اسم المسلسل
    # من الميتاداتا، ثم أول سطر من caption، ثم file_name. (كان العكس فيفشل التعديل للمسلسلات)
    override = clean_display_title(video.get('display_title'))
    series_name = metadata.get('series_name')
    series_name = str(series_name).strip() if series_name else ""
    title_base = override or series_name or video_title(video)
    title_base = title_base.strip()
    season = metadata.get('season_number')
    episode = metadata.get('episode_number')
    parts = []
    if season: parts.append(f"م{season}")
    if episode: parts.append(f"ح{episode}")
    title_suffix = f" - {' '.join(parts)}" if parts else ""
    title = f"{video['id']}. {title_base}{title_suffix}"
    info_parts = []
    if metadata.get('status'): info_parts.append(metadata['status'])
    if metadata.get('quality_resolution'): info_parts.append(metadata['quality_resolution'])
    if metadata.get('duration'): info_parts.append(format_duration(metadata['duration']))
    info_line = f" ({' | '.join(info_parts)})" if info_parts else ""
    # [إصلاح] استخدام .get لتجنب KeyError في حال لم يتم تعيين القيمة بعد
    rating_value = video.get('avg_rating') 
    rating_text = f" ⭐ {rating_value:.1f}/5" if rating_value is not None and rating_value != 0 else ""
    views_text = f" 👁️ {video.get('view_count', 0)}"
    return f"{title}{info_line}{rating_text}{views_text}"


def create_paginated_keyboard(videos, total_count, current_page, action_prefix, context_id):
    keyboard = InlineKeyboardMarkup(row_width=1)

    # تحويل كائن DictRow إلى قاموس عادي
    mutable_videos = [dict(v) for v in videos] 
    
    # جلب جميع التقييمات دفعة واحدة (حل N+1)
    video_ids = [v['id'] for v in mutable_videos]
    ratings_dict = get_videos_ratings_bulk(video_ids)
    
    for video in mutable_videos:
        # إضافة avg_rating من القاموس
        rating_info = ratings_dict.get(video['id'], {'avg': 0, 'count': 0})
        video['avg_rating'] = rating_info['avg']

        # عرض معلومات الفيديو
        display_title = format_video_display_info(video)
        keyboard.add(inline_button(display_title, STYLE_PRIMARY, callback_data=f"video::{video['id']}::{video['message_id']}::{video['chat_id']}"))

    nav_buttons = []
    base_callback = f"{action_prefix}::{context_id}"

    total_pages = max(math.ceil(total_count / VIDEOS_PER_PAGE), 1)

    if current_page > 0:
        nav_buttons.append(inline_button("◀️ السابق", STYLE_PRIMARY, callback_data=f"{base_callback}::{current_page - 1}"))

    # مؤشر الصفحة في المنتصف (زر معطّل حقيقي: عرض فقط)
    nav_buttons.append(disabled_button(f"📄 {current_page + 1}/{total_pages}", STYLE_PRIMARY))

    if current_page < total_pages - 1:
        nav_buttons.append(inline_button("التالي ▶️", STYLE_PRIMARY, callback_data=f"{base_callback}::{current_page + 1}"))

    if nav_buttons:
        keyboard.add(*nav_buttons, row_width=3)

    keyboard.add(inline_button("🏠 القائمة الرئيسية", STYLE_SUCCESS, callback_data="back_to_main"))
    return keyboard


def create_combined_keyboard(child_categories, videos, total_video_count, current_page, parent_category_id):
    keyboard = InlineKeyboardMarkup()
    if child_categories:
        # 🗂️ عنوان قسم الأقسام الفرعية بشكل أنيق (زر معطّل: عرض فقط)
        keyboard.add(disabled_button("╭─ 🗂️ الأقسام الفرعية ─╮", STYLE_PRIMARY), row_width=1)
        cat_buttons = [inline_button(f"📁 {cat['name']}", STYLE_PRIMARY, callback_data=f"cat::{cat['id']}::0") for cat in child_categories]
        for i in range(0, len(cat_buttons), 2):
            keyboard.add(*cat_buttons[i:i+2])
    if videos:
        if child_categories:
            # 🎬 عنوان قسم الفيديوهات
            keyboard.add(disabled_button("╭─ 🎬 الفيديوهات ─╮", STYLE_PRIMARY), row_width=1)
        
        # تحويل كائنات DictRow
        mutable_videos = [dict(v) for v in videos] 

        # جلب جميع التقييمات دفعة واحدة (حل N+1)
        video_ids = [v['id'] for v in mutable_videos]
        ratings_dict = get_videos_ratings_bulk(video_ids)

        for video in mutable_videos:
            # إضافة avg_rating من القاموس
            rating_info = ratings_dict.get(video['id'], {'avg': 0, 'count': 0})
            video['avg_rating'] = rating_info['avg']

            display_title = format_video_display_info(video)
            keyboard.add(inline_button(f"▶️ {display_title}", STYLE_PRIMARY, callback_data=f"video::{video['id']}::{video['message_id']}::{video['chat_id']}") , row_width=1)

            
    nav_buttons = []
    total_pages = max(math.ceil(total_video_count / VIDEOS_PER_PAGE), 1) if total_video_count else 1

    if current_page > 0:
        nav_buttons.append(inline_button("◀️ السابق", STYLE_PRIMARY, callback_data=f"cat::{parent_category_id}::{current_page - 1}"))

    if videos and total_video_count > 0:
        # مؤشر الصفحة
        nav_buttons.append(disabled_button(f"📄 {current_page + 1}/{total_pages}", STYLE_PRIMARY))

    if current_page < total_pages - 1:
        nav_buttons.append(inline_button("التالي ▶️", STYLE_PRIMARY, callback_data=f"cat::{parent_category_id}::{current_page + 1}"))
    if nav_buttons:
        keyboard.add(*nav_buttons, row_width=3)
    parent_category = get_category_by_id(parent_category_id)
    if parent_category and parent_category.get('parent_id') is not None:
        keyboard.add(inline_button("↩️ رجوع", STYLE_SUCCESS, callback_data=f"cat::{parent_category['parent_id']}::0"), row_width=1)
    else:
        keyboard.add(inline_button("🏠 التصنيفات الرئيسية", STYLE_SUCCESS, callback_data="back_to_cats"), row_width=1)
    return keyboard


def create_video_action_keyboard(video_id, user_id):
    keyboard = InlineKeyboardMarkup(row_width=5)
    user_rating = get_user_video_rating(video_id, user_id)
    is_fav = is_video_favorite(user_id, video_id) # [تعديل] التحقق من حالة المفضلة

    # 💖 زر المفضلة بأيقونات ديناميكية معبّرة (قلب ممتلئ = في المفضلة / قلب أبيض = غير مضاف)
    fav_text = "💖 إزالة من المفضلة" if is_fav else "🤍 إضافة للمفضلة"
    fav_data = f"fav::remove::{video_id}" if is_fav else f"fav::add::{video_id}"
    keyboard.add(inline_button(fav_text, STYLE_DANGER if is_fav else STYLE_SUCCESS, callback_data=fav_data), row_width=1)

    # 🌟 عنوان قسم التقييم
    keyboard.add(disabled_button("─── ⭐ قيّم الفيديو ───", STYLE_PRIMARY), row_width=1)

    # أزرار التقييم: ⭐ للمختار، ☆ للباقي
    buttons = [inline_button("⭐" if user_rating and user_rating >= i else "☆", STYLE_PRIMARY, callback_data=f"rate::{video_id}::{i}") for i in range(1, 6)]
    keyboard.add(*buttons)
    
    stats = get_video_rating_stats(video_id)
    if stats and stats.get('avg') is not None and stats.get('count', 0) > 0:
        keyboard.add(disabled_button(f"📊 المتوسط: {stats['avg']:.1f}/5 • 👥 {stats['count']} تقييم", STYLE_PRIMARY), row_width=1)
    
    # 💬 زر التعليقات — نص أوضح
    keyboard.add(inline_button("💬 التعليقات والردود", STYLE_PRIMARY, callback_data=f"add_comment::{video_id}"), row_width=1)
    
    return keyboard



def generate_grouping_key(metadata, caption, file_name):
    series_name = metadata.get('series_name')
    if not series_name:
        raw_title = (caption or file_name or "").split('\n')[0]
        cleaned_title = re.sub(r'^[\d\s\W_-]+', '', raw_title).strip()
        series_name = cleaned_title
    if not series_name: return None
    sanitized_name = re.sub(r'[^a-zA-Z0-9\s-]', '', series_name).strip()
    sanitized_name = re.sub(r'\s+', '-', sanitized_name).lower()
    season = metadata.get('season_number')
    episode = metadata.get('episode_number')
    if season or episode:
        key_parts = ["series", sanitized_name]
        if season: key_parts.append(f"s{season:02d}")
        if episode: key_parts.append(f"e{episode:02d}")
        return "-".join(key_parts)
    else:
        return f"movie-{sanitized_name}"
