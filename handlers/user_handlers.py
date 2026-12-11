# handlers/user_handlers.py

import telebot
from telebot.types import (
    CopyTextButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
)
import logging
import os
import re
import sys
from html import escape as html_escape
from urllib.parse import quote
from .button_styles import STYLE_DANGER, STYLE_PRIMARY, STYLE_SUCCESS, inline_button

from db_manager import (
    add_bot_user, get_popular_videos, search_videos,
    get_random_video, increment_video_view_count, get_categories_tree, add_video,
    get_active_category_id, get_user_favorites, get_user_history, add_to_history,
    get_user_state, clear_user_state  # إضافة دوال الحالة
)
from .helpers import (
    main_menu, create_paginated_keyboard,
    create_video_action_keyboard, user_last_search, generate_grouping_key,
    check_subscription, list_videos, link_bot_private
)
from . import comment_handlers  # إضافة معالجات التعليقات
from . import ephemeral_messages
from .group_settings import group_menu_autodelete_enabled
from utils import extract_video_metadata
from miniapp import MINIAPP_KEYBOARD_TEXT, app_base_url, miniapp_url
from state_manager import (
    set_user_waiting_for_input, States, get_user_waiting_context, 
    clear_user_waiting_state, state_handler 
)

logger = logging.getLogger(__name__)

# --- التطبيق المصغّر (Mini App) ---
LIBRARY_COMMAND = "library"
LIBRARY_BUTTON_TEXT = "📱 فتح مكتبة الفيديوهات"
# المعامل الذي يحقنه تيليجرام عند فتح رابط web_app (داخله الـ initData الحقيقي)
_INITDATA_QUERY_PARAM = "tgWebAppData"
# تلميح الجروب في /library (صيغة ثابتة تُختبَر)
GROUP_LIBRARY_HINT = (
    "📱 مكتبة الفيديوهات:\n"
    "👇 اضغط الزر أدناه لفتح المكتبة وتصفح الفيديوهات.\n"
    "✉️ لإرسال فيديو إلى محادثتك الخاصة، افتح المكتبة واضغط زر 'فتح' على الفيديو."
)
# نفس التلميح حين يتعذّر بناء الرابط (اسم بوت غير صالح أو APP_URL بلا https)
GROUP_LIBRARY_HINT_NO_LINK = (
    "📱 مكتبة الفيديوهات متاحة في الخاص فقط:\n"
    f"👇 أرسل /{LIBRARY_COMMAND} في المحادثة الخاصة مع البوت."
)
# الأوامر التي يسجّلها هذا الملف فعلياً (الأمر الوحيد: handlers/commands.py)؛
# تُستخدم لمطابقة القائمة المنشورة بالمُسجَّل فعلاً
REGISTERED_COMMANDS = frozenset({
    "start", "search", LIBRARY_COMMAND, "my_comments", "myid", "cancel",
    "title", "edit_title", "comments", "delete_all_comments", "delete_user_comments",
    "delete_old_comments", "comments_stats",
})


def library_webapp_url():
    """رابط التطبيق المصغّر للاستخدام في web_app buttons.

    web_app buttons (KeyboardButton و InlineKeyboardButton) لا تحتاج أي parameter -
    Telegram يحقن initData تلقائيًا عند الفتح. الرابط المباشر فقط.
    """
    return miniapp_url()


def build_library_markup():
    """لوحة زر واحدة تفتح التطبيق المصغّر، أو None إذا لم يكن APP_URL بصيغة https."""
    url = library_webapp_url()
    if not url:
        return None
    keyboard = InlineKeyboardMarkup(row_width=1)
    # InlineKeyboardButton المباشر (لا نمط ملوّن): تيليجرام يرفض style مع web_app
    keyboard.add(InlineKeyboardButton(LIBRARY_BUTTON_TEXT, web_app=WebAppInfo(url=url)))
    return keyboard


def miniapp_webapp_url():
    """مرادف لـ library_webapp_url (يبقى الاسم متاحاً للمستدعين القدامى)."""
    return library_webapp_url()


# نص رسالة المكتبة في الخاص (يستخدمها /library وزر لوحة المفاتيح معاً)
LIBRARY_PROMPT_TEXT = "📱 <b>مكتبة الفيديوهات</b>\nافتح التطبيق المصغّر من الزر أدناه:"
LIBRARY_PROMPT_FALLBACK = ("📱 مكتبة الفيديوهات غير متاحة حالياً. "
                           "استخدم 🔍 بحث أو 🎬 عرض كل الفيديوهات.")


def send_library_prompt(bot, message):
    """يرسل زر ``web_app`` أو رابط ``t.me`` البديل، أو نصاً عند تعذّر كليهما.

    نقطة واحدة يستخدمها أمر /library وزر لوحة الرد النصي: يوصل المستخدم إلى
    زر ``web_app`` داخل رسالة — المسار الموثوق الذي يفتح التطبيق مع بيانات
    الإطلاق (initData) على كل الأجهزة.
    """
    markup = build_library_markup()
    if markup is not None:
        bot.reply_to(message, LIBRARY_PROMPT_TEXT, reply_markup=markup)
        return True
    group_link = library_group_link()
    if group_link:
        fallback_markup = InlineKeyboardMarkup(row_width=1)
        fallback_markup.add(InlineKeyboardButton(LIBRARY_BUTTON_TEXT, url=group_link))
        bot.reply_to(message, LIBRARY_PROMPT_TEXT, reply_markup=fallback_markup)
        return True
    bot.reply_to(message, LIBRARY_PROMPT_FALLBACK)
    return False


# رابط التطبيق المصغّر الرئيسي (Main Mini App) — الطريقة الصحيحة للجروب:
# زر web_app لا يعمل خارج المحادثة الخاصة، وهذا الرابط يُفتح «في المحادثة الحالية»
# (جروب أو خاص) ويحقن initData بسياق chat_type/chat_instance. بلا وصول للرسائل.
_GROUP_BOT_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{5,32}")
_GROUP_BOT_USERNAME_VAR = "MINIAPP_BOT_USERNAME"
# ذاكرة get_me لكل بوت (فارغة عند الإقلاع): تُسقَط أول قراءة إن غيّر الاختبار
# اسم ``bot.username``، وتُثبَّت بعد أول قراءة ناجحة.
_MINUSERS_CACHE = {}


def _valid_bot_server():
    """بوت تيليجرام الحالي من ``webhook_bot`` للقراءة فقط (أو None إن لم يُستورد)."""
    module = sys.modules.get("webhook_bot")
    return getattr(module, "bot", None) if module is not None else None


def _cached_bot_username(server, declared):
    """اسم من get_me مخزَّن، ويُعاد جلبُه إن تغيّر ``bot.username`` المعلن."""
    entry = _MINUSERS_CACHE.get(id(server))
    if entry is None or entry[0] != declared:
        try:
            me = server.get_me()
        except Exception as error:  # noqa: BLE001 - غياب الاسم يعني بلا زر لا فشل
            logger.debug(f"MINIAPP bot username lookup failed: {error}")
            _MINUSERS_CACHE[id(server)] = (declared, None)
            return None
        name = str(getattr(me, "username", "") or "")
        _MINUSERS_CACHE[id(server)] = (declared, name)
        return name
    return entry[1]


def _valid_bot_username(server):
    """اسم مستخدم صالح في ``[A-Za-z0-9_]{5,32}`` من البيئة ثم get_me، وإلا None."""
    for name in (os.environ.get(_GROUP_BOT_USERNAME_VAR), getattr(server, "username", None)):
        candidate = (name or "").strip().lstrip("@").strip()
        if _GROUP_BOT_USERNAME_RE.fullmatch(candidate):
            return candidate
    if server is None:
        return None
    candidate = (_cached_bot_username(server, getattr(server, "username", None)) or "")
    candidate = candidate.strip().lstrip("@").strip()
    return candidate if _GROUP_BOT_USERNAME_RE.fullmatch(candidate) else None


def library_group_link():
    """رابط ``https://t.me/<bot>?startapp=library`` لفتح المكتبة في الجروب، أو None.

    يُبنى من اسم بوت مُتحقَّق فقط (متغيّر البيئة ثم ``get_me``)؛ لا يقرأ أي بيانات من
    الطلب ولا يضمّن initData أو رموزاً أو أسراراً. يتطلب APP_URL بـ https لأن الصفحة
    نفسها لا تُنشر بدونه.
    """
    if not app_base_url():
        return None
    username = _valid_bot_username(_valid_bot_server())
    if not username:
        return None
    return f"https://t.me/{username}?startapp={LIBRARY_COMMAND}"


def build_group_library_markup():
    """زر URL عادي (لا web_app) يفتح المكتبة في المحادثة الحالية، أو None."""
    url = library_group_link()
    if not url:
        return None
    keyboard = InlineKeyboardMarkup(row_width=1)
    keyboard.add(InlineKeyboardButton(LIBRARY_BUTTON_TEXT, url=url))
    return keyboard


def group_welcome_text(bot_username):
    """نص ترحيب الجروب الموحّد الذي يرسله /start."""
    return (
        "🎬 <b>مكتبة الفيديوهات</b>\n\n"
        f"🔍 البحث: اكتب <b>@{html_escape(bot_username) or 'اسم البوت'}</b> ثم كلمة البحث\n"
        "📱 المكتبة: أرسل /library هنا\n\n"
        "⬇️ استخدم الأزرار أدناه، أو ابدأ البوت في الخاص للمكتبة المصغّرة."
    )


def _registered_command_names(bot):
    """الأوامر المسجّلة فعلاً على bot (قراءة فقط؛ None إذا تعذّرت المعرفة).

    pyTelegramBotAPI 4.x يخزّن ``bot.message_handlers`` كقائمة قواميس
    ``{"function", "pass_bot", "filters"}`` حيث ``filters["commands"]`` = أسماء
    الأوامر؛ الإصدارات/الاختبارات الأقدم تعرّض كائنات ``_handlers`` بخاصية filters.
    """
    handlers = None
    for attribute in ("message_handlers", "_message_handlers", "_handlers"):
        collected = getattr(bot, attribute, None)
        if isinstance(collected, (list, tuple)) and collected:
            handlers = collected
            break
    if not handlers:
        return None
    registered = set()
    for handler in handlers:
        filters = handler.get("filters") if isinstance(handler, dict) else getattr(handler, "filters", None)
        if not isinstance(filters, dict):
            continue
        for item in filters.get("commands") or []:
            name = item if isinstance(item, str) else getattr(item, "commands", None)
            if isinstance(name, str):
                registered.add(name.strip().lower())
            elif name:
                registered.update(str(c).lower() for c in name)
    return registered


def _reconcile_published_menu(bot):
    """لا يُنشر أمر بلا معالج: قائمة الأوامر المنشورة تُطابق ما سُجّل فعلاً.

    أثناء register() نعرف بدقة الأوامر المسجّلة (حتى مع bot وهمي في الاختبارات)،
    لذلك نحذف من MEMBER_COMMANDS أي اسم من REGISTERED_COMMANDS يفتقد معالجاً.
    """
    registered = _registered_command_names(bot)
    if registered is None:
        return None
    try:
        from .commands import MEMBER_COMMANDS
    except ImportError:
        return None
    for index in range(len(MEMBER_COMMANDS) - 1, -1, -1):
        name = MEMBER_COMMANDS[index][0]
        # حذف فقط ما نتوقع أن نكون سجّلناه هنا، حتى لا تُمس أوامر الإدارة
        if name in REGISTERED_COMMANDS and name not in registered:
            del MEMBER_COMMANDS[index]
            logger.warning(f"⚠️ /{name} has no handler; removed from the published command menu")
    return MEMBER_COMMANDS


def register(bot, channel_id, admin_ids):

    # --- حارس المجموعة لأوامر أدمن التعليقات/العنوان ---
    def refuse_outside_private(message, refuse_text):
        """رفض أوامر الإدارة خارج المحادثة الخاصة.

        غير الأدمن: الرفض المعتاد نفسه (reply_to). الأدمن: إشعار ephemeral مستهدف
        به وحده، وقيمته تُعاد كما هي بلا أي إرسال عام بديل — فشل الإرسال أو فشل
        قراءة الحالة لا يُتبَع بـ reply_to/public. فحص ملكية الحالة مسؤولية
        handlers/ephemeral_messages وحده؛ لا تُقرأ الحالة هنا.
        """
        user = getattr(message, 'from_user', None)
        user_id = getattr(user, 'id', None)
        if user_id is None or user_id not in admin_ids:
            bot.reply_to(message, "⛔ هذا الأمر للإدارة فقط")
            return True
        return ephemeral_messages.send_admin_notice(bot, message, refuse_text, admin_ids)


    # --- معالج حالة البحث (State Handler) ---
    @state_handler(States.WAITING_SEARCH_QUERY)
    def handle_search_query_state(message, bot, context):
        """
        يتلقى كلمة البحث من المستخدم بعد ضغطه على زر '🔍 بحث'
        ويحولها إلى معالج البحث المباشر.
        """
        if message.text == "/cancel":
            clear_user_waiting_state(message.from_user.id)
            bot.reply_to(message, "تم إلغاء عملية البحث.")
            return
        
        # نرسل الرسالة إلى معالج البحث المباشر (الذي سيبدأ عملية البحث)
        # ونقوم بمسح الحالة مباشرة لكي لا يتعارض مع الأوامر الأخرى
        clear_user_waiting_state(message.from_user.id)
        handle_private_text_search_direct(message, bot)

    def safe_reply(message, text, **kwargs):
        """رد لا يجعل فشل تنسيقه إرسالاً صامتاً: بلا HTML عند خطأ تحليل النص."""
        try:
            return bot.reply_to(message, text, **kwargs)
        except telebot.apihelper.ApiTelegramException as error:
            if "parse entities" not in str(getattr(error, "description", error)).lower():
                raise
            fallback = dict(kwargs)
            fallback.pop("parse_mode", None)
            # الإبقاء على reply_markup: لوحة/زر صالح كافٍ ليظهر الرد الذي فشل تنسيق نصه
            return bot.reply_to(message, text, **fallback)

    def private_start_markup(uname, group_username, message):
        """زر يُنقل العضو إلى «الخاص» لبدء البوت، أو None إن لم يصلح اسم البوت."""
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname or ""):
            return None
        url = link_bot_private(bot, message.chat.id, uname, group_username or "")
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton("🤖 ابدأ البوت في الخاص", url=url))
        return markup

    def group_start_reply(message):
        """بدء البوت من مجموعة أو قناة: شرح + أزرار Reply دائمة وزر للخاص.

        لوحة الرد (main_menu) ترسل للجروب بدون زر web_app، وكل إرسال مستقل حتى لا
        يوقف فشلُ الأول الثاني.

        رسالة الترحيب تحمل لوحة الرد وتدخل التنظيف مثل بقية الردود؛ لا يعيد
        عامل التنظيف إرسالها دورياً. الحذف التلقائي لرسائل البوت خيار
        أدمن (افتراضياً مفعّل) ويُقرأ من bot_settings.
        """
        chat = getattr(message, "chat", None)
        chat_type = str(getattr(chat, "type", "group") or "group")
        chat_id = getattr(chat, "id", None)
        try:
            bot_info = bot.get_me()
        except Exception as error:  # noqa: BLE001 - نكمل برسالة عامة بلا زر
            logger.warning(f"get_me failed for group /start: {type(error).__name__}")
            bot_info = None
        uname = str(getattr(bot_info, "username", "") or "")
        group_username = str(getattr(chat, "username", "") or "")
        title = html_escape(str(getattr(chat, "title", "") or "المحادثة الخاصة"))
        welcome_text = group_welcome_text(uname)
        # رسالة الترحيب تحمل لوحة الرد وتُحذف في الموعد المعتاد.
        welcome_msg = safe_reply(message, welcome_text, parse_mode="HTML",
                                 reply_markup=main_menu(uname, chat_type=chat_type))
        # رسالة الزر الخاص تدخل التنظيف العادي بعد المدة نفسها.
        markup = private_start_markup(uname, group_username, message)
        private_btn_msg = None
        if markup is not None:
            private_btn_msg = safe_reply(message, f"▶️ اضغط الزر أدناه للانتقال إلى الخاص مع {title}:",
                       reply_markup=markup)
        # mark_anchor متوافق مع الاسم القديم، ويجدول الآن حذف الترحيب فقط.
        if (chat_type in ('group', 'supergroup') and chat_id and welcome_msg
                and group_menu_autodelete_enabled()):
            cleanup = getattr(bot, "cleanup", None)
            if cleanup is not None and hasattr(cleanup, "mark_anchor"):
                cleanup.mark_anchor(chat_id, welcome_msg.message_id)

    @bot.message_handler(commands=["start"])
    def start(message):
        user = getattr(message, "from_user", None)
        user_id = getattr(user, "id", None)
        if user_id is None:
            logger.warning("Ignoring /start without from_user")
            return
        chat = getattr(message, "chat", None)
        chat_type = str(getattr(chat, "type", "private") or "private")
        if chat_type in ("group", "supergroup", "channel"):
            group_start_reply(message)
            return
        # إضافة المستخدم إلى قاعدة البيانات: فشل قاعدة البيانات لا يمنع الترحيب
        try:
            add_bot_user(user_id, getattr(user, "username", None),
                         getattr(user, "first_name", None))
        except Exception as error:  # noqa: BLE001 - نكمل للترحيب دائماً
            logger.warning(f"Could not record bot user {user_id}: {type(error).__name__}")

        # التحقق من الاشتراك في القنوات المطلوبة
        try:
            is_subscribed, unsub_channels = check_subscription(bot, user_id)
        except Exception as error:  # noqa: BLE001 - أي فشل تحقق = رفض (fail closed)
            logger.warning(f"Subscription check failed: {type(error).__name__}")
            is_subscribed, unsub_channels = False, []

        if not is_subscribed:
            if not unsub_channels:
                # تعذّر التحقق (قاعدة/تيليجرام) لا «لا قنوات»: لا نُدّعي قنوات
                # ناقصة ولا نعرض أزراراً وهمية، بل إعادة محاولة صريحة.
                retry_markup = InlineKeyboardMarkup(row_width=1)
                retry_markup.add(inline_button("🔄 تحقق من الاشتراك الآن", STYLE_SUCCESS,
                                               callback_data="check_subscription"))
                safe_reply(
                    message,
                    "⚠️ تعذّر التحقق من اشتراكك في القنوات المطلوبة الآن.\n\n"
                    "حاول مرة أخرى بعد قليل بالضغط على الزر أدناه.",
                    reply_markup=retry_markup)
                return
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
                    
                    markup.add(inline_button(f"📢 اشترك في {channel['channel_name']}", STYLE_PRIMARY, url=link))
                except Exception as e:
                    logger.error(f"Could not create link for channel {channel['channel_id']}: {e}")
            
            markup.add(inline_button("✅ لقد اشتركت، تحقق الآن", STYLE_SUCCESS, callback_data="check_subscription"))
            
            welcome_text = (
                "🤖 مرحباً بك في بوت البحث عن الفيديوهات!\n\n"
                "📋 للاستفادة من البوت، يجب عليك الاشتراك في القنوات التالية أولاً:\n"
                "👇 اضغط على الأزرار أدناه للاشتراك"
            )
            
            safe_reply(message, welcome_text, reply_markup=markup)
            return
        
        # إذا كان المستخدم مشتركاً في جميع القنوات
        bot_info = bot.get_me()
        bot_username = html_escape(str(getattr(bot_info, "username", "") or ""))
        welcome_text = (
            "🎬 أهلاً بك في بوت البحث عن الفيديوهات!\n\n"
            "يمكنك الآن:\n"
            "• 🎬 عرض كل الفيديوهات\n"
            "• 🔥 مشاهدة الفيديوهات الشائعة\n"
            "• 🍿 الحصول على اقتراح عشوائي\n"
            "• 🔍 البحث عن فيديوهات معينة\n\n"
            f"🔍 <b>بحث سريع في أي محادثة:</b>\n"
            f"<b>@{bot_username}</b> ثم اكتب كلمة البحث\n\n"
            + ("📱 المكتبة المصغّرة متاحة عبر /library\n\n" if library_webapp_url() else "")
            + "استمتع بوقتك! 😊"
        )
        
        safe_reply(message, welcome_text, reply_markup=main_menu(bot_info.username), parse_mode="HTML")
        search_markup = InlineKeyboardMarkup()
        search_markup.add(InlineKeyboardButton(
            "🔍 ابحث الآن في أي محادثة", switch_inline_query=""))
        bot.send_message(
            message.chat.id, "💡 انقر لبدء البحث الفوري:", reply_markup=search_markup)

    @bot.message_handler(commands=["myid"])
    def get_my_id(message):
        user_id = str(message.from_user.id)
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton("📋 نسخ المعرّف", copy_text=CopyTextButton(text=user_id)))
        bot.reply_to(message, f"معرف حسابك هو: <code>{html_escape(user_id)}</code>",
                     reply_markup=markup, parse_mode="HTML")

    @bot.message_handler(commands=[LIBRARY_COMMAND])
    def handle_library_command(message):
        """فتح المكتبة: web_app في الخاص، ورابط تيليجرام المباشر في الجروب فقط.

        زر web_app لا يعمل خارج المحادثة الخاصة، والجروب لا يملك زر قائمة؛ لذلك
        يُرسل رابط التطبيق المصغّر الرئيسي الذي يفتحه تيليجرام في المحادثة الحالية.
        """
        if message.chat.type in ("group", "supergroup"):
            markup = build_group_library_markup()
            if markup is not None:
                bot.reply_to(message, GROUP_LIBRARY_HINT, reply_markup=markup,
                             parse_mode="HTML")
            else:
                bot.reply_to(message, GROUP_LIBRARY_HINT_NO_LINK, parse_mode="HTML")
            return
        if message.chat.type != "private":
            bot.reply_to(message, "📱 مكتبة الفيديوهات متاحة في المحادثة الخاصة فقط. أرسل /library هناك.")
            return
        send_library_prompt(bot, message)

    # [تعديل] المطابقة بـ `in` لتدعم النصوص القديمة والجديدة (بعد إضافة الدوائر الملوّنة 🟢🔴🟡🔵🟣🟠)
    @bot.message_handler(func=lambda message: message.text and "عرض كل الفيديوهات" in message.text)
    def handle_list_videos_button(message):
        list_videos(bot, message)
        
    @bot.message_handler(func=lambda message: message.text and "المفضلة" in message.text and "عرض" not in message.text) 
    def handle_favorites_button(message):
        bot.send_chat_action(message.chat.id, 'typing')
        videos, total_count = get_user_favorites(message.from_user.id, page=0)
        if not videos:
            bot.reply_to(message, "💭 لا توجد فيديوهات في قائمتك المفضلة حالياً.")
            return
        keyboard = create_paginated_keyboard(videos, total_count, 0, "fav_page", "user_fav")
        bot.reply_to(message, f"💖 <b>قائمة مفضلاتك</b>\n📊 العدد: <code>{total_count}</code> فيديو", reply_markup=keyboard)
        
    @bot.message_handler(func=lambda message: message.text and "سجل المشاهدة" in message.text) 
    def handle_history_button(message):
        bot.send_chat_action(message.chat.id, 'typing')
        videos, total_count = get_user_history(message.from_user.id, page=0)
        if not videos:
            bot.reply_to(message, "📭 سجل المشاهدة الخاص بك فارغ حالياً.")
            return
        keyboard = create_paginated_keyboard(videos, total_count, 0, "history_page", "user_history")
        bot.reply_to(message, f"📺 <b>سجل مشاهداتك</b>\n📊 العدد: <code>{total_count}</code> فيديو", reply_markup=keyboard)


    @bot.message_handler(func=lambda message: message.text and "الفيديوهات الشائعة" in message.text)
    def handle_popular_videos_button(message):
        show_popular_videos(message)

    @bot.message_handler(func=lambda message: message.text and MINIAPP_KEYBOARD_TEXT in message.text)
    def handle_miniapp_button(message):
        """المسار الأساسي لزر الميني أب في لوحة الرد (نصي في كل الأحوال).

        الضغط على الزر يرسل النص، فيرد البوت دائماً برد واحد: في الخاص زر
        ``web_app`` داخل رسالة (نفس مسار /library — يفتح التطبيق مع بيانات
        الإطلاق على كل الأجهزة)، وفي الجروب رابط
        ``t.me/<bot>?startapp=library`` أو تلميح نصي.
        """
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", "private") or "private"
        if chat_type in ("group", "supergroup"):
            markup = build_group_library_markup()
            if markup is not None:
                bot.reply_to(message, GROUP_LIBRARY_HINT, reply_markup=markup,
                             parse_mode="HTML")
            else:
                bot.reply_to(message, GROUP_LIBRARY_HINT_NO_LINK, parse_mode="HTML")
            return
        if chat_type != "private":
            return  # لا لوحة مفاتيح ثابتة في القنوات/الأنواع الأخرى
        logger.info(f"Mini App keyboard button pressed in private chat by user "
                    f"{message.from_user.id}; replying with the web_app button")
        send_library_prompt(bot, message)
        return

    @bot.message_handler(func=lambda message: message.text and message.text.startswith("🔍 بحث"))
    def handle_search_button(message):
        # [تعديل] إبقاء الحالة لـ "البحث" فقط في الخاص: حالة الانتظار مخزّنة بمفتاح
        # المستخدم، فزرّ لوحة الجروب كان يزرعها فتصير أول رسالة خاصة لاحقة بحثاً.
        # في الجروبات/القنوات نرشد إلى البحث المدعوم (/search أو منشن البوت) بلا حالة.
        chat_type = str(getattr(getattr(message, "chat", None), "type", "private") or "private")
        if chat_type in ("group", "supergroup", "channel"):
            bot.reply_to(message,
                         "🔎 للبحث في هذه المحادثة أرسل: /search ثم كلمة البحث\n"
                         "(أو اكتب منشن البوت ثم كلمة البحث مباشرة.)")
            return
        set_user_waiting_for_input(message.from_user.id, States.WAITING_SEARCH_QUERY)
        bot.reply_to(message, "🔎 <b>البحث عن فيديوهات</b>\n\n✏️ أرسل الآن الكلمة المفتاحية التي تريد البحث عنها:\n\n💡 أو استخدم /cancel للإلغاء")

    @bot.message_handler(func=lambda message: message.text and "اقترح لي فيلم" in message.text)
    def handle_random_suggestion(message):

        bot.send_chat_action(message.chat.id, 'typing')
        video = get_random_video()
        if not video:
            bot.reply_to(message, "لا توجد فيديوهات في قاعدة البيانات حالياً.")
            return
        video_id = video['id']
        # النسخ أولاً: العدّادات/السجل لا تُكتب إلا بعد تأكيد تيليجرام للإرسال.
        try:
            sent = bot.copy_message(message.chat.id, video['chat_id'], video['message_id'])
        except Exception as e:
            logger.error(f"Error sending random video {video_id}: {type(e).__name__}")
            bot.reply_to(message, "عذراً، حدث خطأ أثناء محاولة إرسال هذا الفيديو.")
            return
        if type(getattr(sent, 'message_id', None)) is not int or sent.message_id <= 0:
            # نتيجة غير مؤكدة (None/False): لا إرسال مؤكد ⇒ لا عدّاد ولا سجل
            logger.error(f"Random video {video_id} was not confirmed by Telegram")
            bot.reply_to(message, "عذراً، حدث خطأ أثناء محاولة إرسال هذا الفيديو.")
            return

        cleanup = getattr(bot, 'cleanup', None)
        if callable(getattr(cleanup, 'delete_request', None)):
            cleanup.delete_request(message)

        # بعد نجاح الإرسال: القياسات «بأفضل جهد» معزولة — فشلها لا يُعلن فشل
        # الإرسال ولا يدفع لإعادة إرسال الوسائط (النوع فقط في السجل).
        try:
            increment_video_view_count(video_id)
        except Exception as e:  # noqa: BLE001 - القياس لا يُسقط الإرسال الناجح
            logger.warning(f"Random video view count failed: {type(e).__name__}")
        try:
            add_to_history(message.from_user.id, video_id)  # تتبع المشاهدة
        except Exception as e:  # noqa: BLE001 - القياس لا يُسقط الإرسال الناجح
            logger.warning(f"Random video history failed: {type(e).__name__}")
        try:
            rating_keyboard = create_video_action_keyboard(video_id, message.from_user.id)
            bot.send_message(message.chat.id, "ما رأيك بهذا الفيديو؟ يمكنك تقييمه:",
                             reply_markup=rating_keyboard)
        except Exception as e:  # noqa: BLE001 - أزرار التقييم اختيارية بعد نجاح الإرسال
            logger.warning(f"Random video rating prompt failed: {type(e).__name__}")

    # --- [جديد] دالة مساعدة للبحث المباشر ---
    def handle_private_text_search_direct(message, bot):
        query = message.text.strip()
        user_last_search[message.chat.id] = {'query': query}
        keyboard = InlineKeyboardMarkup(row_width=2)
        keyboard.add(
            inline_button("🔎 بحث عادي", STYLE_SUCCESS, callback_data="search_type::normal"),
            inline_button("⚙️ بحث متقدم", STYLE_PRIMARY, callback_data="search_type::advanced")
        )
        # العرض فقط يُهرَّب (الافتراضي HTML): الاستعلام الخام يبقى مخزّناً للبحث
        bot.reply_to(message, f"اختر نوع البحث عن \"{html_escape(query)}\":", reply_markup=keyboard)

    @bot.message_handler(commands=["search"])
    def handle_search_command(message):
        if message.chat.type == "private":
            set_user_waiting_for_input(message.from_user.id, States.WAITING_SEARCH_QUERY)
            msg = bot.reply_to(message, "أرسل الكلمة المفتاحية للبحث:")
        else:
            if len(message.text.split()) > 1:
                query = " ".join(message.text.split()[1:])
                perform_group_search(message, query)
            else:
                bot.reply_to(message, "يرجى إدخال كلمة البحث بعد الأمر /search")

    def show_popular_videos(message):
        keyboard = InlineKeyboardMarkup(row_width=1)
        keyboard.add(inline_button("📈 الأكثر مشاهدة", STYLE_DANGER, callback_data="popular::most_viewed"))
        keyboard.add(inline_button("⭐ الأعلى تقييماً", STYLE_SUCCESS, callback_data="popular::highest_rated"))
        bot.reply_to(message, "اختر نوع الفيديوهات الشائعة:", reply_markup=keyboard)

    def perform_group_search(message, query):
        user_last_search[message.chat.id] = {'query': query}
        videos, total_count = search_videos(query=query, page=0)
        # العرض فقط يُهرَّب: الاستعلام الخام يُستخدم في البحث ويبقى مخزّناً كما هو
        display_query = html_escape(query)
        if not videos:
            bot.reply_to(message, f"لم يتم العثور على نتائج للبحث عن \"{display_query}\".")
            return
        keyboard = create_paginated_keyboard(videos, total_count, 0, "search_all", "all")
        bot.reply_to(message, f"نتائج البحث عن \"{display_query}\":", reply_markup=keyboard)

    # --- معالجات التعليقات ---
    @bot.message_handler(commands=["my_comments"])
    def handle_my_comments_command(message):
        """عرض محادثات المستخدم"""
        comment_handlers.show_user_comments(bot, message.from_user.id, page=0, message=message)

    @bot.message_handler(commands=["title", "edit_title"])
    def handle_title_command(message):
        """تعديل عنوان العرض لفيديو (أدمن فقط): /title <ID> <العنوان الجديد>"""
        if message.chat.type != 'private':
            # لا يبدأ تعديل العنوان من مجموعة: إشعار خاص ephemeral للأدمن فقط
            return refuse_outside_private(message, "⛔ هذا الأمر متاح في المحادثة الخاصة فقط")
        if message.from_user.id not in admin_ids:
            bot.reply_to(message, "⛔ هذا الأمر للإدارة فقط")
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 2 or not parts[1].strip().isdigit():
            bot.reply_to(message, "الاستخدام: /title <ID> <العنوان الجديد>")
            return
        video_id = int(parts[1])
        if len(parts) >= 3 and parts[2].strip():
            comment_handlers.start_title_edit(bot, message.from_user.id, video_id, admin_ids)
            comment_handlers.process_title_text(bot, message, admin_ids)
        else:
            comment_handlers.start_title_edit(bot, message.from_user.id, video_id, admin_ids)
    
    @bot.message_handler(commands=["comments"])
    def handle_admin_comments_command(message):
        """عرض جميع التعليقات للأدمن (في الخاص فقط: لا عرض بيانات إدارة في مجموعة)"""
        if message.chat.type != 'private':
            return refuse_outside_private(message, "⛔ أوامر الإدارة متاحة في المحادثة الخاصة فقط")
        if message.from_user.id not in admin_ids:
            bot.reply_to(message, "⛔ هذا الأمر للإدارة فقط")
            return
        comment_handlers.show_all_comments(bot, message.from_user.id, admin_ids, page=0, unread_only=False)
    
    @bot.message_handler(commands=["delete_all_comments"])
    def handle_delete_all_comments_command(message):
        """حذف جميع التعليقات (أدمن فقط، في الخاص فقط)"""
        if message.chat.type != 'private':
            return refuse_outside_private(message, "⛔ أوامر الإدارة متاحة في المحادثة الخاصة فقط")
        comment_handlers.handle_delete_all_comments(bot, message.from_user.id, admin_ids)
    
    @bot.message_handler(commands=["delete_user_comments"])
    def handle_delete_user_comments_command(message):
        """حذف تعليقات مستخدم معين (أدمن فقط، في الخاص فقط)"""
        if message.chat.type != 'private':
            return refuse_outside_private(message, "⛔ أوامر الإدارة متاحة في المحادثة الخاصة فقط")
        comment_handlers.handle_delete_user_comments(bot, message.from_user.id, admin_ids, message.text)
    
    @bot.message_handler(commands=["delete_old_comments"])
    def handle_delete_old_comments_command(message):
        """حذف التعليقات القديمة (أدمن فقط، في الخاص فقط)"""
        if message.chat.type != 'private':
            return refuse_outside_private(message, "⛔ أوامر الإدارة متاحة في المحادثة الخاصة فقط")
        comment_handlers.handle_delete_old_comments(bot, message.from_user.id, admin_ids, message.text)
    
    @bot.message_handler(commands=["comments_stats"])
    def handle_comments_stats_command(message):
        """عرض إحصائيات التعليقات (أدمن فقط، في الخاص فقط)"""
        if message.chat.type != 'private':
            return refuse_outside_private(message, "⛔ أوامر الإدارة متاحة في المحادثة الخاصة فقط")
        comment_handlers.handle_comments_stats(bot, message.from_user.id, admin_ids)
    
    @bot.message_handler(commands=["cancel"])
    def handle_cancel_command(message):
        """إلغاء العملية الحالية (تشمل طلب الرد على محادثة)"""
        clear_user_state(message.from_user.id)
        clear_user_waiting_state(message.from_user.id)
        bot.reply_to(message, "✅ تم إلغاء العملية")

    try:
        comment_handlers.ADMIN_IDS[:] = list(admin_ids)
        comment_handlers._admin_notify_bot = bot
    except Exception as exc:
        logger.warning(f"Could not publish admin list to comment handlers: {exc}")

    # لا يُنشر أمر في القائمة بلا معالج مسجّل (يُحذف /library تلقائياً إن غاب)
    try:
        _reconcile_published_menu(bot)
    except Exception as exc:
        logger.warning(f"Could not reconcile command menu: {type(exc).__name__}")
    
    # معالج النصوص للتعليقات والردود
    @bot.message_handler(func=lambda message: message.text and not message.text.startswith("/") and message.chat.type == "private", content_types=["text"])
    def handle_comment_text_states(message):
        """معالج النصوص للتعليقات والردود"""
        # التحقق من حالة المستخدم
        state = get_user_state(message.from_user.id)
        
        if state:
            state_name = state.get('state')
            
            # معالجة التعليق أو متابعة المحادثة
            if state_name == 'waiting_comment':
                if comment_handlers.process_comment_text(bot, message):
                    return
            
            # معالجة الرد (للأدمن)
            elif state_name == 'replying_comment':
                if message.from_user.id in admin_ids:
                    if comment_handlers.process_reply_text(bot, message, admin_ids):
                        return

            # تعديل عنوان العرض (للأدمن فقط)
            elif state_name == 'editing_display_title':
                if message.from_user.id in admin_ids:
                    if comment_handlers.process_title_text(bot, message, admin_ids):
                        return

            # انتظار رقم الفيديو لتعديل عنوانه (للأدمن فقط): يُقبل النص الحر ويُعاد الطلب عند الخطأ
            elif state_name == 'waiting_title_video_id':
                if message.from_user.id in admin_ids:
                    if comment_handlers.process_title_video_id(bot, message, admin_ids):
                        return

            # تعديل اسم الفيديو الظاهر: الاسم الحالي للبحث أو «قديم => جديد»
            elif state_name == 'title_rename_search':
                if message.from_user.id in admin_ids:
                    if comment_handlers.process_title_name_text(bot, message, admin_ids):
                        return

            # بعد اختيار الفيديو: الاسم الجديد
            elif state_name == 'title_rename_new':
                if message.from_user.id in admin_ids:
                    if comment_handlers.process_title_new_name(bot, message, admin_ids):
                        return
        
        # إذا لم تكن هناك حالة، استخدم معالج البحث الافتراضي
        handle_private_text_search_direct(message, bot)

    @bot.message_handler(content_types=["video", "document"])
    def handle_new_video(message):
        """معالج الفيديوهات الجديدة المضافة للقناة (يدعم الفيديو والملفات)"""
        if str(message.chat.id) != channel_id:
            return

        active_category_id = get_active_category_id()
        if not active_category_id:
            logger.warning(f"No active category set. Message {message.message_id} will not be saved.")
            return

        # تحديد ما إذا كان المحتوى فيديو أو ملفاً
        content_obj = message.video or message.document
        if not content_obj:
            return

        # إذا كان ملفاً، سنتأكد أنه فيديو (اختياري، يمكننا قبول أي ملف كفيديو)
        content_type = 'VIDEO' if message.video else 'DOCUMENT'
        
        file_name = getattr(content_obj, 'file_name', f"video_{message.message_id}.mp4")
        file_id = content_obj.file_id
        
        # استخراج الميتا داتا من الكابشن
        metadata = extract_video_metadata(message.caption)
        if message.video:
            metadata['duration'] = message.video.duration
            if 'quality_resolution' not in metadata and message.video.height:
                metadata['quality_resolution'] = f"{message.video.height}p"

        thumbnail_file_id = None
        
        # محاولة استخراج الصورة المصغرة والبيانات الكاملة عبر تمرير الرسالة للأدمن
        # (لأن تليجرام أحياناً لا يرسل thumbnail_file_id في رسائل القنوات للبوتات)
        try:
            admin_id = admin_ids[0] if admin_ids else None
            if admin_id:
                forwarded = bot.forward_message(admin_id, message.chat.id, message.message_id)
                
                # استخراج البيانات من الرسالة الموجهة
                if forwarded.video:
                    content_type = 'VIDEO'
                    file_id = forwarded.video.file_id # استخدام file_id المحدث
                    if forwarded.video.thumb:
                        thumbnail_file_id = forwarded.video.thumb.file_id
                elif forwarded.document:
                    file_id = forwarded.document.file_id
                    if forwarded.document.thumb:
                        thumbnail_file_id = forwarded.document.thumb.file_id
                
                # حذف الرسالة الموجهة
                try:
                    bot.delete_message(admin_id, forwarded.message_id)
                except Exception:  # noqa: BLE001 - لا نُخفي BaseException
                    pass
        except Exception as e:
            logger.warning(f"Could not refine metadata via forward for message {message.message_id}: {e}")
            # إذا فشل التمرير، نحاول استخدام البيانات المتوفرة مباشرة
            if content_obj and hasattr(content_obj, 'thumb') and content_obj.thumb:
                thumbnail_file_id = content_obj.thumb.file_id

        # إنشاء مفتاح التجميع
        grouping_key = generate_grouping_key(metadata, message.caption, file_name)
        
        # إضافة الفيديو لقاعدة البيانات
        video_db_id = add_video(
            message_id=message.message_id, 
            caption=message.caption, 
            chat_id=message.chat.id,
            file_name=file_name, 
            file_id=file_id, 
            metadata=metadata,
            grouping_key=grouping_key, 
            category_id=active_category_id,
            thumbnail_file_id=thumbnail_file_id,
            content_type=content_type
        )
        
        if video_db_id:
            logger.info(f"✅ Indexed {content_type} {message.message_id} (DB ID: {video_db_id}) with thumb: {thumbnail_file_id is not None}")
        else:
            logger.error(f"❌ Failed to index message {message.message_id}")
