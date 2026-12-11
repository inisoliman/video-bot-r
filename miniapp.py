#!/usr/bin/env python3
# ==============================================================================
# ملف: miniapp.py
# الوصف: مكتبة الفيديوهات كتطبيق مصغّر (Telegram Mini App / Web App).
#        يضيف مسارات قراءة فقط تحت /app، وصفحة HTML واحدة مكتفية بذاتها
#        (بلا CDN عدا سكربت Telegram Web App الرسمي)، ووسيطاً للصور المصغرة،
#        وتوثيقاً لتوقيع initData.
#        كل الكود هنا إضافي: لا يعدّل أي سلوك قائم في البوت.
# ==============================================================================

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from functools import wraps
from html import escape as html_escape
from urllib.parse import parse_qsl, quote

import db_manager

logger = logging.getLogger(__name__)

# --- ثوابت التطبيق ---
URL_PREFIX = "/app"
# حجم الصفحة مأخوذ من db_manager: هذا هو الحجم الوحيد الذي تفهمه LIMIT/OFFSET هناك،
# فلا يُمكِن للعميل أن يطلب حجماً آخر (كان 12 = إعادة فيديوهات وزر «التالي» دائماً مفعّلاً).
LIBRARY_PAGE_SIZE = db_manager.VIDEOS_PER_PAGE
MAX_PAGE_INDEX = 9999           # حماية من صفحات ضخمة أو مشوّهة
MAX_QUERY_LENGTH = 80           # حد البحث النصي
INIT_DATA_MAX_AGE = 24 * 3600   # صلاحية initData = 24 ساعة (مواصفة WebApp)
API_CACHE_CONTROL = "private, max-age=30"
# هيدر تعليمات CSP للصفحة قد يضيفه خدمة الاستضافة؛ لا نستخدم أي CDN أو خط خارجي.
NO_CACHE_CONTROL = "no-store"

# زر لوحة المفاتيح الرئيسية (يقرأه handlers.helpers، ويطابقه handlers.user_handlers)
MINIAPP_KEYBOARD_TEXT = "📱 مكتبة الميني أب 🟣"

# Slug التطبيق المسجل لدى البوت؛ رابط إعادة الفتح من الشات https://t.me/<bot>?startapp=library
# يطابق LIBRARY_COMMAND في handlers.user_handlers (لا نستوردها هنا لتجنب حلقة الاستيراد)
STARTAPP_SLUG = "library"

# حدود المتغيرات البيئية (تُقرأ عند الطلب لتبقى قابلة للاختبار دون إعادة استيراد)
_BOT_TOKEN_VARS = ("MINIAPP_BOT_TOKEN", "BOT_TOKEN")

# --- إرسال الفيديو من التطبيق المصغّر إلى محادثة المستخدم الخاصة ---
OPEN_VIDEO_SECONDS = 20           # مهلة انتظار تأكيد تيليجرام (ثوانٍ)
OPEN_VIDEO_COOLDOWN = 3           # أقل فاصل بين إرسالين لنفس (المستخدم، الفيديو)
OPEN_VIDEO_METRIC_WINDOW = 300    # لا تُحدَّث المشاهدة/السجل مرتين داخل هذه النافذة
OPEN_VIDEO_MAX_ENTRIES = 512      # سقف صريح (لا ذاكرة تخصيص غير محدودة)
MAX_REQUEST_ID_LENGTH = 64
DEFAULT_CAPTION_TITLE = "فيديو"


# ==============================================================================
# أدوات مساعدة
# ==============================================================================

def _now():
    """الوقت الحالي (قابل للاستبدال في الاختبارات)."""
    return time.time()


def _bot_token():
    for name in _BOT_TOKEN_VARS:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def app_base_url():
    """أصل التطبيق من APP_URL فقط إن كان HTTPS، وإلا "" (لا نثق بعنوان الطلب)."""
    url = (os.getenv("APP_URL") or "").strip()
    if not url.lower().startswith("https://"):
        return ""
    return url.rstrip("/")


def miniapp_url():
    """رابط صفحة المكتبة، أو None عندما لا يمكن نشر زر Web App."""
    base = app_base_url()
    return f"{base}{URL_PREFIX}" if base else None


def bot_deep_link(username):
    """رابط رجوع إلى البوت (للأجهزة التي لا تدعم فتح رابط Web App)."""
    name = (username or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,64}", name):
        return ""
    return f"https://t.me/{name}"


def _int_value(value, default=0, minimum=0, maximum=MAX_PAGE_INDEX):
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if parsed < minimum or parsed > maximum:
        return default
    return parsed


def _safe_thumbnail_url(video_id):
    return f"{URL_PREFIX}/thumb/{int(video_id)}"


def _metadata_dict(row):
    metadata = row.get('metadata') if hasattr(row, 'get') else None
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            metadata = None
    return metadata if isinstance(metadata, dict) else {}


def _row_get(row, key, default=None):
    try:
        value = row.get(key, default)
    except (AttributeError, TypeError):
        try:
            value = row[key]
        except (KeyError, IndexError, TypeError):
            return default
    return default if value is None else value


def _title_for(row):
    """عنوان العرض: display_title ثم أول سطر من caption ثم file_name (بلا بدائل آخر)."""
    for key in ('display_title', 'caption', 'file_name'):
        value = _row_get(row, key)
        if not value:
            continue
        text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
        first = text.split("\n")[0].strip()
        if first:
            return first[:120]
    return DEFAULT_CAPTION_TITLE


def _duration_text(row, metadata):
    """مدة العرض من الميتاداتا (ثوانٍ) بصيغة mm:ss أو hh:mm:ss."""
    raw = metadata.get('duration') if metadata else None
    try:
        seconds = int(float(raw))
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return ""
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return (f"{hours:d}:{minutes:02d}:{secs:02d}" if hours
            else f"{minutes:d}:{secs:02d}")


def _html_caption(title):
    """تسمية HTML آمنة: تيليجرام يفسّر < > & في الشرح، والعنوان قد يحويها."""
    return f"<b>{html_escape(str(title or DEFAULT_CAPTION_TITLE))}</b>"


def _manual_delivery(bot):
    """(send_video, send_document, api_errors): الإرسال المباشر من file_id.

    getattr يربط دوال الصنف كما يقرأ الدوال المخزّنة على المثيل؛ كلاهما صالح للبوت
    الحقيقي ولبدائل الاختبار. النجاح مشروط بإرجاع رسالة لا بقيمة None.
    """
    try:
        from telebot.apihelper import ApiTelegramException
        api_errors = ApiTelegramException
    except Exception:  # noqa: BLE001
        api_errors = Exception
    send_video = getattr(bot, "send_video", None)
    send_document = getattr(bot, "send_document", None)
    return (send_video if callable(send_video) else None,
            send_document if callable(send_document) else None,
            api_errors)


def _card_item(row):
    """بطاقة الفيديو: الحقول المعلنة فقط، بلا file_id ولا chat_id."""
    video_id = _row_get(row, 'id')
    metadata = _metadata_dict(row)
    category = _row_get(row, 'category_name') or _row_get(row, 'category') or ""
    return {
        'id': video_id,
        'title': _title_for(row),
        'category': str(category),
        'category_id': _row_get(row, 'category_id'),  # داخلي: يُسقط في _public_item
        'thumbnail_url': _safe_thumbnail_url(video_id),
        'views': int(_row_get(row, 'view_count', 0) or 0),
        '__duration': _duration_text(row, metadata),  # تُسقط في _public_item
    }


def _public_item(item):
    out = {key: value for key, value in item.items()
           if not key.startswith('__') and key != 'category_id'}
    out['duration'] = item.get('__duration', '')
    return out


def _with_category_names(items):
    """إضافة اسم التصنيف من get_categories_tree فقط للأصناف التي لا تحمل اسماً."""
    if not any(not item.get('category') for item in items):
        return items
    try:
        names = {row.get('id'): row.get('name') or '' for row in (db_manager.get_categories_tree() or [])}
    except Exception as exc:  # فشل الأسماء لا يُسقط المكتبة
        logger.warning("Mini App category names unavailable: %s", type(exc).__name__)
        return items
    for item in items:
        if not item.get('category'):
            item['category'] = str(names.get(item.get('category_id')) or "")
    if not any(item.get('category') for item in items):
        # لا تصنيفات مطابقة: نُسقط الحقل بدل قراءة شجرة التصنيفات بلا فائدة
        for item in items:
            item['category'] = ""
    return items


def _video_exists(video_id):
    try:
        return bool(db_manager.get_video_by_id(video_id))
    except Exception as exc:
        logger.warning("Mini App video lookup failed for %s: %s", video_id, type(exc).__name__)
        return False


def _categories():
    """التصنيفات مع العدد من الدالة المخصصة، أو من شجرة التصنيفات (بنية أقدم)."""
    lookup = getattr(db_manager, "get_miniapp_categories", None)
    if callable(lookup):
        return lookup()
    rows = []
    for row in db_manager.get_categories_tree() or []:
        name = _row_get(row, "name")
        if name:
            rows.append({"id": _row_get(row, "id"), "name": name, "count": 0})
    return rows


def _thumbnail_file_id(video_id):
    """thumbnail_file_id من الدالة المخصصة إن وُجدت، وإلا من صف الفيديو (بنية أقدم)."""
    lookup = getattr(db_manager, "get_miniapp_video_thumbnail", None)
    if callable(lookup):
        return lookup(video_id)
    row = db_manager.get_video_by_id(video_id) or {}
    return _row_get(row, "thumbnail_file_id") or None


# ==============================================================================
# توثيق initData (مواصفة Telegram WebApp)
# ==============================================================================

_SAFE_INITDATA_CHARS = re.compile(r"^[\x20-\x7e\t\r\n\u0600-\u06ff]*$")


def _parse_init_data(init_data):
    """تفكيك initData إلى (pairs, data_check_string, hash) أو None إن كان غير صالح."""
    raw = (init_data or "").strip()
    if not raw or len(raw) > 4096 or not _SAFE_INITDATA_CHARS.match(raw):
        return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    received_hash = None
    check_pairs = []
    for key, value in pairs:
        if key == "hash":
            if received_hash is not None:
                return None  # تكرار الهاش = محاولة تعمية
            received_hash = value
            continue
        check_pairs.append((key, value))
    if not received_hash or not check_pairs:
        return None
    # Telegram WebApp hashes are exactly 64 lowercase ASCII hex characters.
    if re.fullmatch(r"[0-9a-f]{64}", received_hash) is None:
        return None
    check_pairs.sort(key=lambda pair: pair[0])
    data_check_string = "\n".join(f"{key}={value}" for key, value in check_pairs)
    return check_pairs, data_check_string, received_hash


def _signature(secret_key, data_check_string):
    return hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()


def validate_init_data(init_data, bot_token=None, now=None, max_age=INIT_DATA_MAX_AGE):
    """التحقق من initData وفق المواصفة.

    secret_key = HMAC_SHA256(key="WebAppData", msg=BOT_TOKEN)
    hash       = hex(HMAC_SHA256(key=secret_key, msg=data_check_string))

    Returns:
        dict | None: يحوي user (dict أو None) وauth_date (int) عند النجاح، وإلا None
        (توقيع خاطئ أو منتهي، auth_date غائب/قديم/مستقبلي).
    """
    token = (bot_token if bot_token is not None else _bot_token()) or ""
    if not token:
        logger.warning("Mini App initData rejected: no bot token configured")
        return None
    parsed = _parse_init_data(init_data)
    if parsed is None:
        return None
    _pairs, data_check_string, received_hash = parsed

    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected = _signature(secret_key, data_check_string)
    if not hmac.compare_digest(expected, received_hash):
        return None

    data = dict(_pairs)
    try:
        auth_date = int(data.get("auth_date") or 0)
    except (TypeError, ValueError):
        return None
    current = int(now if now is not None else _now())
    if auth_date <= 0:
        return None
    if current - auth_date > max_age:
        return None          # منتهٍ
    if auth_date - current > 300:
        return None          # تاريخ مستقبلي (ساعة الخادم لا توثق)

    user = None
    try:
        parsed_user = json.loads(data.get("user") or "")
    except (TypeError, ValueError):
        parsed_user = None
    if isinstance(parsed_user, dict):
        user_id = parsed_user.get("id")
        if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
            user = parsed_user
        elif isinstance(user_id, str) and user_id.isdigit():
            parsed_user = dict(parsed_user)
            parsed_user["id"] = int(user_id)
            user = parsed_user
    return {"user": user, "auth_date": auth_date, "data": data}


# ==============================================================================
# الصفحة (HTML+CSS+JS في ملف واحد، RTL، وضع داكن)
# ==============================================================================

_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<meta name="referrer" content="no-referrer">
<title>مكتبة الفيديو</title>
<style>
:root{
  --bg:#0e1015;--surface:#161a22;--surface-2:#1d2230;--line:#2a3040;
  --text:#eef1f7;--muted:#98a2b6;--accent:#4f8cff;--accent-2:#26c6a8;
  --danger:#ff6b6b;--radius:16px;--shadow:0 6px 18px rgba(0,0,0,.28);
  --tg-safe-top:0px;--tg-safe-bottom:0px;--tg-safe-left:0px;--tg-safe-right:0px;
  --tg-content-safe-top:0px;--tg-content-safe-bottom:0px;
}
@media (prefers-color-scheme: light){
  :root{--bg:#f5f7fb;--surface:#ffffff;--surface-2:#eef2f9;--line:#dbe2ee;
        --text:#121722;--muted:#5b667a;--shadow:0 6px 16px rgba(20,30,60,.08);}
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);
  font-family:system-ui,-apple-system,"Segoe UI",Tahoma,Arial,sans-serif;
  -webkit-text-size-adjust:100%}
body{padding-bottom:calc(16px + env(safe-area-inset-bottom) + var(--tg-safe-bottom))}
header{position:sticky;top:0;z-index:5;background:var(--bg);
  border-bottom:1px solid var(--line);
  padding:12px 14px 10px;
  padding-inline-start:calc(14px + var(--tg-safe-left));
  padding-inline-end:calc(14px + var(--tg-safe-right));
  padding-top:calc(12px + var(--tg-safe-top) + var(--tg-content-safe-top))}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:8px}
.brand{display:flex;align-items:center;gap:8px;font-size:18px;font-weight:700;min-width:0}
.brand span{font-size:22px}
.tools{display:flex;align-items:center;gap:6px;flex:0 0 auto}
.tool{width:36px;height:36px;display:inline-grid;place-items:center;padding:0;
  border:1px solid var(--line);background:var(--surface-2);color:var(--text);
  border-radius:10px;font-size:16px;line-height:1;cursor:pointer;font-family:inherit}
.tool[aria-pressed="true"]{border-color:var(--accent);color:var(--accent)}
.tool:disabled{opacity:.5;cursor:default}
.search{display:flex;align-items:center;gap:8px;margin-top:10px;
  background:var(--surface-2);border:1px solid var(--line);border-radius:12px;padding:0 10px}
.search input{flex:1;min-width:0;background:transparent;border:0;outline:0;color:var(--text);
  font-size:16px;padding:11px 0}
.search input::placeholder{color:var(--muted)}
.chips-wrap{position:relative}
.chips-wrap::before,.chips-wrap::after{content:"";position:absolute;top:10px;bottom:2px;
  width:24px;z-index:1;pointer-events:none;opacity:0;transition:opacity .15s}
.chips-wrap::before{inset-inline-start:0;background:linear-gradient(to left,var(--bg),transparent)}
.chips-wrap::after{inset-inline-end:0;background:linear-gradient(to right,var(--bg),transparent)}
.chips-wrap.fade-start::before,.chips-wrap.fade-end::after{opacity:1}
.chips{display:flex;gap:8px;overflow-x:auto;padding:10px 0 2px;scrollbar-width:none;
  -webkit-overflow-scrolling:touch}
.chips::-webkit-scrollbar{display:none}
.chip,.view-btn{flex:0 0 auto;border:1px solid var(--line);background:var(--surface);
  color:var(--text);border-radius:999px;padding:7px 13px;font-size:13px;cursor:pointer}
.chip[aria-pressed="true"],.view-btn[aria-pressed="true"]{background:var(--accent);border-color:var(--accent);color:#fff}
.view-switch{display:flex;gap:8px;margin-top:10px}
.view-switch .view-btn{flex:1;font-family:inherit;min-height:40px}
.series-detail{margin-bottom:16px}
.series-detail h1{font-size:20px;line-height:1.5;overflow-wrap:anywhere;margin:12px 0 6px}
.series-detail p{color:var(--muted);font-size:13px;line-height:1.6}
.series-filters{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.series-filters label{font-size:13px;min-width:0;display:grid;gap:6px}
.series-filters select{width:100%;min-width:0;min-height:44px;border:1px solid var(--line);
  border-radius:10px;padding:8px;background:var(--surface);color:var(--text);font:inherit}
button:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.series-detail .btn{display:inline-block;min-height:40px}
main{padding:12px 14px}
.status{padding:26px 8px;text-align:center;color:var(--muted);font-size:15px}
.grid{display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr))}
@media (min-width:700px){.grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (min-width:1024px){.grid{grid-template-columns:repeat(4,minmax(0,1fr))}}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);
  overflow:hidden;box-shadow:var(--shadow);display:flex;flex-direction:column}
.thumb{position:relative;aspect-ratio:16/9;background:var(--surface-2);overflow:hidden}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb .placeholder{position:absolute;inset:0;display:grid;place-items:center;
  font-size:26px;color:var(--muted)}
.badge{position:absolute;bottom:8px;inset-inline-start:8px;background:rgba(0,0,0,.68);
  color:#fff;font-size:12px;padding:3px 8px;border-radius:999px;direction:ltr}
.cat{position:absolute;top:8px;inset-inline-end:8px;background:var(--accent);
  color:#fff;font-size:11px;padding:3px 8px;border-radius:999px;max-width:70%;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.body{padding:10px;display:flex;flex-direction:column;gap:8px;flex:1}
.title{font-size:14px;font-weight:600;line-height:1.45;margin:0;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
  overflow-wrap:anywhere}
.meta{font-size:12px;color:var(--muted);display:flex;gap:10px;flex-wrap:wrap}
.actions{display:flex;gap:6px;margin-top:auto}
.btn{flex:1;border:1px solid var(--line);background:var(--surface-2);color:var(--text);
  border-radius:10px;padding:8px 6px;font-size:13px;cursor:pointer;
  text-align:center;text-decoration:none;font-family:inherit}
.btn.open{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.btn.fav[aria-pressed="true"]{border-color:var(--accent-2);color:var(--accent-2)}
.btn:disabled{opacity:.5;cursor:default}
.pager{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:16px 0}
.pager .btn{flex:0 0 auto;min-width:96px}
.pager .label{font-size:13px;color:var(--muted)}
.btn.retry{display:block;width:100%;margin:4px 0 0}
.toast{position:fixed;inset-inline:0;bottom:18px;margin:auto;max-width:88%;width:max-content;
  background:#222a3a;color:#fff;border-radius:12px;padding:10px 14px;font-size:14px;
  opacity:0;transform:translateY(8px);transition:opacity .18s,transform .18s;pointer-events:none}
.toast.show{opacity:1;transform:none}
.relaunch{display:flex;flex-direction:column;gap:8px;margin:0 0 12px;padding:10px 12px;
  border:1px solid var(--accent);border-radius:12px;background:var(--surface-2);
  color:var(--text);font-size:13px;line-height:1.5}
.relaunch p{margin:0}
.relaunch .btn{flex:0 0 auto;width:100%;background:var(--accent);border-color:var(--accent);
  color:#fff;font-weight:600}
.skeleton{height:170px;border-radius:var(--radius);background:linear-gradient(90deg,
  var(--surface) 25%,var(--surface-2) 50%,var(--surface) 75%);background-size:200% 100%;
  animation:slide 1.2s infinite}
@keyframes slide{0%{background-position:200% 0}100%{background-position:-200% 0}}
[hidden]{display:none!important}
@media (prefers-reduced-motion:reduce){.skeleton{animation:none}.toast{transition:none}}
</style>
</head>
<body>
<header>
  <div class="topbar">
    <div class="brand"><span aria-hidden="true">🎬</span> مكتبة الفيديو</div>
    <div class="tools" id="tools" role="toolbar" aria-label="أدوات المكتبة">
      <button class="tool" id="shareBtn" type="button" aria-label="مشاركة المكتبة">↗</button>
      <button class="tool" id="fullscreenBtn" type="button" aria-label="ملء الشاشة"
              aria-pressed="false" title="ملء الشاشة">⛶</button>
      <button class="tool" id="homeBtn" type="button" aria-label="الإضافة إلى الشاشة الرئيسية"
              title="الإضافة إلى الشاشة الرئيسية" hidden>⌂</button>
    </div>
  </div>
  <div class="search">
    <input id="q" type="search" inputmode="search" autocomplete="off" enterkeyhint="search"
           placeholder="ابحث عن فيلم أو مسلسل…" aria-label="بحث">
  </div>
  <div class="view-switch" role="group" aria-label="عرض المكتبة">
    <button class="view-btn" id="videosView" type="button" aria-pressed="true">الفيديوهات</button>
    <button class="view-btn" id="seriesView" type="button" aria-pressed="false">المسلسلات</button>
  </div>
  <div class="chips-wrap" id="chipsWrap">
    <div class="chips" id="chips" role="group" aria-label="التصنيفات">
      <button class="chip" type="button" data-cat="" aria-pressed="true">الكل</button>
    </div>
  </div>
</header>
<main>
  <div id="relaunchBanner" class="relaunch" hidden>
    <p>بيانات تيليجرام لم تصل عبر هذا الزر، فلا يمكن إرسال الفيديو إلى محادثتك.
    أعد الفتح من الشات لتصل بياناتك:</p>
    <button class="btn" id="relaunchBtn" type="button">📱 إعادة الفتح من الشات</button>
  </div>
  <section id="seriesDetail" class="series-detail" aria-labelledby="seriesTitle" hidden>
    <button class="btn" id="seriesBack" type="button">→ العودة للمسلسلات</button>
    <h1 id="seriesTitle" tabindex="-1"></h1>
    <p id="seriesSummary"></p>
    <div class="series-filters" id="seriesFilters" hidden>
      <label>الموسم<select id="seasonSelect"></select></label>
      <label>الجودة<select id="qualitySelect"></select></label>
    </div>
    <p id="qualitySummary"></p>
  </section>
  <div id="status" class="status" role="status" aria-live="polite">جارٍ التحميل…</div>
  <div id="grid" class="grid" hidden></div>
  <div class="pager" id="pager" hidden>
    <button class="btn" id="prev" type="button">◀ السابق</button>
    <span class="label" id="pageLabel"></span>
    <button class="btn" id="next" type="button">التالي ▶</button>
  </div>
  <button class="btn retry" id="retry" type="button" hidden>إعادة المحاولة</button>
</main>
<div class="toast" id="toast" role="status" aria-live="polite"></div>
<script async src="https://telegram.org/js/telegram-web-app.js"></script>
<script>
(function () {
  "use strict";
  function telegramApp() {
    return (window.Telegram && window.Telegram.WebApp) || null;
  }

  // تيليجرام يضع بيانات الإطلاق الموقّعة في جزء العنوان (#tgWebAppData=...) ويقرأها
  // سكربت telegram-web-app.js. إن حُجب السكربت أو تعذّر تحميله تبقى البيانات في
  // العنوان، فنقرأها محلياً بدل إعلان أن المستخدم خارج تيليجرام.
  function urlSafeDecode(value) {
    try { return decodeURIComponent(String(value).replace(/\\+/g, "%20")); }
    catch (e) { return String(value); }
  }

  function parseQueryString(query) {
    var params = {};
    var parts = String(query == null ? "" : query).replace(/^[?#]/, "").split("&");
    for (var i = 0; i < parts.length; i += 1) {
      if (!parts[i]) continue;
      var cut = parts[i].indexOf("=");
      var name = urlSafeDecode(cut < 0 ? parts[i] : parts[i].slice(0, cut));
      var value = cut < 0 ? "" : urlSafeDecode(parts[i].slice(cut + 1));
      if (!name || name === "__proto__") continue;
      if (!Object.prototype.hasOwnProperty.call(params, name)) params[name] = value;
    }
    return params;
  }

  function launchParams() {
    var params = {};
    try { params = parseQueryString(window.location.hash); } catch (e) { params = {}; }
    // نفس مفتاح SDK: يعيد البيانات لو أزال العميل جزء العنوان بعد الإقلاع
    try {
      var stored = JSON.parse(window.sessionStorage.getItem("__telegram__initParams") || "null");
      if (stored && typeof stored === "object") {
        for (var key in stored) {
          if (!Object.prototype.hasOwnProperty.call(params, key)) params[key] = stored[key];
        }
      }
    } catch (e) {}
    return params;
  }

  function signedInitData() {
    var tg = telegramApp();
    try {
      if (tg && typeof tg.initData === "string" && tg.initData) return tg.initData;
    } catch (e) {}
    var raw = launchParams().tgWebAppData;
    if (typeof raw !== "string" || !raw) return "";
    // التوقيع الحقيقي يحمل دائماً hash=؛ أي قيمة أخرى (مثل {}) ليست بيانات صالحة
    return parseQueryString(raw).hash ? raw : "";
  }

  function launchUser() {
    var tg = telegramApp();
    try {
      if (tg && tg.initDataUnsafe && tg.initDataUnsafe.user) return tg.initDataUnsafe.user;
    } catch (e) {}
    var raw = signedInitData();
    if (!raw) return null;
    var user = parseQueryString(raw).user;
    if (typeof user === "string") {
      try { user = JSON.parse(user); } catch (e) { return null; }
    }
    return user && user.id ? user : null;
  }

  function closeWebApp() {
    var tg = telegramApp();
    try {
      if (tg && typeof tg.close === "function") { tg.close(); return true; }
    } catch (e) {}
    try {
      // العميل يحقن هذا الكائن حتى إن تعذّر تحميل SDK من telegram.org
      var proxy = window.TelegramWebviewProxy;
      if (proxy && typeof proxy.postEvent === "function") {
        proxy.postEvent("web_app_close", "{}");
        return true;
      }
    } catch (e) {}
    return false;
  }

  function openDeepLink() {
    if (!DEEP_LINK) return false;
    try {
      // تحويل لرقم t.me داخل webview تيليجرام يعترضه العميل فيعيد فتح التطبيق
      // في سياق المحادثة مع initData؛ في المتصفح الخارجي تظهر صفحة التوجيه فقط
      window.location.replace(DEEP_LINK);
      return true;
    } catch (e) {}
    return false;
  }

  function setRelaunchBanner(visible) {
    if (relaunchBannerEl) relaunchBannerEl.hidden = !visible;
  }

  function maybeRelaunch() {
    if (!DEEP_LINK || !window.TelegramWebviewProxy) return;
    if (signedInitData()) { setRelaunchBanner(false); return; }
    // لا تحويل تلقائي: بعض العملاء يعيد فتح التطبيق عبر رابط t.me بدون
    // بيانات إطلاق أيضاً، فيتكرر المشهد (حلقة فتح/إغلاق). البانر يبقى يدوياً:
    // يضغط المستخدم الزر فقط عند الحاجة، فيتحول إلى الشات ويُعاد الفتح هناك
    setRelaunchBanner(true);
  }

  var initializedTelegram = null;
  var BOT_URL = __BOT_URL_JSON__;
  // إعادة الفتح من الشات (يدوية عبر بانر «relaunchBanner»): بعض العملاء تفتح
  // التطبيق داخل webview فيها الوسيط (TelegramWebviewProxy) لكن دون بيانات
  // الإطلاق (initData) فلا يمكن إرسال الفيديو. الرابط العميق
  // t.me/?startapp= يعيد فتح التطبيق في سياق المحادثة فتصل البيانات، ولا
  // تُرسَل أي رسالة في الشات. التحويل يدوي فقط (بلا تحويل تلقائي) حتى لا
  // تتكرر حلقات الفتح/الإغلاق على العملاء التي لا تمرر البيانات.
  var DEEP_LINK = __DEEP_LINK_JSON__;
  var PAGE_SIZE = __PAGE_SIZE__;
  var state = { query: "", category: "", page: 0, loading: false, inflight: 0,
                favorites: {}, hasMore: false, opening: false,
                view: "videos", series: null, seriesPage: 0, focusSeries: null };
  // أيقونة تشغيل U+25B6 مع مُحدِّد الصيغة U+FE0E حتى تُرسَم رمزاً لا إيموجي
  var OPEN_LABEL = "\\u25B6\\uFE0E فتح";

  function initTelegram() {
    var tg = telegramApp();
    if (!tg || tg === initializedTelegram) return;
    initializedTelegram = tg;
    try { tg.ready(); } catch (e) {}
    try { tg.expand(); } catch (e) {}
    try {
      if (tg.colorScheme === "light") document.documentElement.style.colorScheme = "light";
    } catch (e) {}
  }
  initTelegram();
  var telegramSdk = document.querySelector("script[src]");
  if (telegramSdk) telegramSdk.addEventListener("load", initTelegram);

  var el = function (id) { return document.getElementById(id); };
  var statusEl = el("status"), gridEl = el("grid"), chipsEl = el("chips"),
      chipsWrapEl = el("chipsWrap"), pagerEl = el("pager"), prevEl = el("prev"), nextEl = el("next"),
      pageLabelEl = el("pageLabel"), searchEl = el("q"), toastEl = el("toast"),
      retryEl = el("retry"), fullscreenBtn = el("fullscreenBtn"), shareBtn = el("shareBtn"),
      homeBtn = el("homeBtn"),
      relaunchBannerEl = el("relaunchBanner"), relaunchBtnEl = el("relaunchBtn");
  var seriesDetailEl = el("seriesDetail"), seriesTitleEl = el("seriesTitle"),
      seasonSelect = el("seasonSelect"), qualitySelect = el("qualitySelect");

  function text(value) { return value == null ? "" : String(value); }

  function toast(message) {
    toastEl.textContent = message;
    toastEl.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { toastEl.classList.remove("show"); }, 2600);
  }

  function initData() {
    try { return signedInitData(); } catch (e) { return ""; }
  }

  function botUser() {
    try { return launchUser(); } catch (e) { return null; }
  }

  function favKey(videoId) {
    var user = botUser();
    return (user && user.id ? user.id : "guest") + ":" + videoId;
  }

  function loadFavorites() {
    try {
      state.favorites = JSON.parse(localStorage.getItem("miniapp_fav") || "{}") || {};
    } catch (e) { state.favorites = {}; }
  }

  function saveFavorites() {
    try { localStorage.setItem("miniapp_fav", JSON.stringify(state.favorites)); } catch (e) {}
  }

  function setStatus(message) {
    statusEl.textContent = message || "";
    statusEl.hidden = !message;
  }

  function showSkeletons() {
    gridEl.hidden = false;
    gridEl.textContent = "";
    for (var i = 0; i < Math.min(PAGE_SIZE, 6); i += 1) {
      var box = document.createElement("div");
      box.className = "skeleton";
      gridEl.appendChild(box);
    }
  }

  function formatViews(count) {
    var n = Number(count) || 0;
    if (n >= 1000000) return (n / 1000000).toFixed(1).replace(/\\.0$/, "") + "M";
    if (n >= 1000) return (n / 1000).toFixed(1).replace(/\\.0$/, "") + "K";
    return String(n);
  }

  function makeCard(item) {
    var card = document.createElement("article");
    card.className = "card";

    var thumb = document.createElement("div");
    thumb.className = "thumb";
    var placeholder = document.createElement("div");
    placeholder.className = "placeholder";
    placeholder.textContent = "🎞️";
    thumb.appendChild(placeholder);
    if (item.thumbnail_url) {
      var img = document.createElement("img");
      img.loading = "lazy";
      img.decoding = "async";
      img.alt = "";
      img.src = item.thumbnail_url;
      img.addEventListener("error", function () { img.remove(); });
      thumb.appendChild(img);
    }
    if (item.duration) {
      var dur = document.createElement("span");
      dur.className = "badge";
      dur.textContent = text(item.duration);
      thumb.appendChild(dur);
    }
    if (item.category) {
      var cat = document.createElement("span");
      cat.className = "cat";
      cat.textContent = text(item.category);
      thumb.appendChild(cat);
    }
    card.appendChild(thumb);

    var body = document.createElement("div");
    body.className = "body";
    var title = document.createElement("h2");
    title.className = "title";
    title.textContent = text(item.title) || "بدون عنوان";
    body.appendChild(title);

    var meta = document.createElement("div");
    meta.className = "meta";
    var views = document.createElement("span");
    views.textContent = item.kind === "series"
      ? item.season_count + " موسم · " + item.episode_count + " حلقة · " + item.quality_count + " جودة"
      : (item.episode_number ? "الحلقة " + item.episode_number + " · " : "") + "👁️ " + formatViews(item.views);
    meta.appendChild(views);
    if (item.kind === "series" && item.edition) {
      var edition = document.createElement("span");
      edition.textContent = text(item.edition);
      meta.appendChild(edition);
    }
    body.appendChild(meta);

    var actions = document.createElement("div");
    actions.className = "actions";

    var openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "btn open";
    openBtn.textContent = item.kind === "series" ? "المواسم والحلقات" : OPEN_LABEL;
    openBtn.setAttribute("aria-label", item.kind === "series"
      ? "عرض مواسم وحلقات " + text(item.title) : "فتح الفيديو وإرساله إلى محادثتك");
    openBtn.setAttribute(item.kind === "series" ? "data-series-id" : "data-video-id", String(item.id));
    openBtn.addEventListener("click", function () {
      if (item.kind === "series") openSeries(item); else openVideo(item, openBtn);
    });
    actions.appendChild(openBtn);

    if (item.kind !== "series") {
      var favBtn = document.createElement("button");
      favBtn.type = "button";
      favBtn.className = "btn fav";
      var key = favKey(item.id);
      var on = !!state.favorites[key];
      favBtn.setAttribute("aria-pressed", on ? "true" : "false");
      favBtn.textContent = on ? "♥ مفضل" : "♡ مفضلة";
      favBtn.addEventListener("click", function () { toggleFavorite(item.id, favBtn); });
      actions.appendChild(favBtn);
    }

    body.appendChild(actions);
    card.appendChild(body);
    return card;
  }

  function syncSeriesView() {
    seriesDetailEl.hidden = !state.series;
    searchEl.parentElement.hidden = !!state.series;
    chipsWrapEl.hidden = !!state.series;
    el("videosView").setAttribute("aria-pressed", state.view === "videos" ? "true" : "false");
    el("seriesView").setAttribute("aria-pressed", state.view === "series" ? "true" : "false");
  }

  function switchView(view) {
    clearTimeout(debounceTimer);
    state.query = searchEl.value.trim().slice(0, 80);
    state.view = view;
    state.series = null;
    state.page = 0;
    syncSeriesView();
    loadLibrary();
  }

  function openSeries(item) {
    if (!initData()) {
      toast("افتح المكتبة داخل تيليجرام لعرض الحلقات، أو استخدم عرض الفيديوهات.");
      return;
    }
    clearTimeout(debounceTimer);
    state.seriesPage = state.page;
    state.series = { id: item.id, season: null, quality: null };
    state.page = 0;
    seriesTitleEl.textContent = text(item.title);
    el("seriesSummary").textContent = "";
    el("qualitySummary").textContent = "";
    el("seriesFilters").hidden = true;
    syncSeriesView();
    seriesTitleEl.focus();
    loadLibrary();
  }

  function closeSeries() {
    if (!state.series) return;
    state.focusSeries = state.series.id;
    state.series = null;
    state.page = state.seriesPage;
    syncSeriesView();
    loadLibrary();
  }

  function addSelectOption(select, key, label) {
    var option = document.createElement("option");
    option.value = String(key);
    option.textContent = label;
    select.appendChild(option);
  }

  function renderSeriesDetail(payload) {
    state.series.season = payload.selected_season;
    state.series.quality = payload.selected_quality;
    seriesTitleEl.textContent = text(payload.title);
    el("seriesSummary").textContent = payload.seasons.length + " موسم في الأرشيف" +
      (payload.edition ? " · " + text(payload.edition) : "");
    seasonSelect.textContent = "";
    qualitySelect.textContent = "";
    payload.seasons.forEach(function (season) {
      addSelectOption(seasonSelect, season.number, season.number ? "الموسم " + season.number : "جميع الحلقات");
      if (season.number !== payload.selected_season) return;
      season.qualities.forEach(function (quality) {
        addSelectOption(qualitySelect, quality.name, (quality.name || "جودة غير محددة") +
          " · " + quality.episode_count + " حلقة");
        if (quality.name === payload.selected_quality) {
          el("qualitySummary").textContent = quality.episode_count + " حلقة بهذه الجودة · " +
            quality.missing_count + " ناقصة مقارنة ببقية جودات الأرشيف. الأعداد لا تثبت اكتمال الموسم.";
        }
      });
    });
    seasonSelect.value = String(payload.selected_season);
    qualitySelect.value = payload.selected_quality;
    el("seriesFilters").hidden = false;
  }

  el("videosView").addEventListener("click", function () { switchView("videos"); });
  el("seriesView").addEventListener("click", function () { switchView("series"); });
  el("seriesBack").addEventListener("click", closeSeries);
  seasonSelect.addEventListener("change", function () {
    state.series.season = Number(seasonSelect.value);
    state.series.quality = null;
    state.page = 0;
    loadLibrary();
  });
  qualitySelect.addEventListener("change", function () {
    state.series.quality = qualitySelect.value;
    state.page = 0;
    loadLibrary();
  });

  function newRequestId() {
    try {
      if (window.crypto && typeof window.crypto.randomUUID === "function") {
        return window.crypto.randomUUID();
      }
    } catch (e) {}
    return "r-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  // الإرسال يعتمد على initData الحقيقي الذي يحقنه التطبيق الرسمي فقط
  function openVideo(item, button) {
    if (state.opening) return;            // نقرة سريعة أثناء طلب جارٍ
    tapFeedback();
    var iData = initData();
    var tg = telegramApp();
    console.log("openVideo called", {
      hasInitData: !!iData,
      initDataLength: iData ? iData.length : 0,
      hasTelegramApp: !!tg,
      hasWebviewProxy: !!window.TelegramWebviewProxy,
      telegramVersion: tg ? tg.version : null,
      platform: tg ? tg.platform : null
    });
    if (!iData) {
      console.warn("Missing initData - cannot send video");
      if (window.TelegramWebviewProxy) {
        if (DEEP_LINK) {
          setRelaunchBanner(true);
          toast("لم تصل بيانات تيليجرام عبر هذا الزر — أعد الفتح من الشات بالزر أعلاه.");
        } else {
          // داخل تيليجرام فعلاً لكن بيانات الإطلاق لم تصل: إعادة الفتح هي الحل
          toast("لم تصل بيانات تيليجرام إلى المكتبة. أغلق النافذة وأعد فتحها من زر المكتبة.");
        }
      } else {
        toast("افتح المكتبة من داخل تيليجرام حتى يصل الفيديو إلى محادثتك.");
      }
      return;
    }
    state.opening = true;
    button.setAttribute("data-busy", "1");
    button.disabled = true;
    button.textContent = "جارٍ الإرسال…";
    toast("جارٍ إرسال الفيديو إلى محادثتك…");
    fetch("__PREFIX__/api/open-video", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ video_id: item.id, initData: initData(), request_id: newRequestId() })
    }).then(function (response) {
      if (response.status === 401) { throw new Error("auth"); }
      if (response.status === 403) { throw new Error("subscription"); }
      if (!response.ok) { throw new Error("http"); }
      return response.json();
    }).then(function () {
      // يبقى الزر معطّلاً حتى تُغلق النافذة (لا إرسال ثانٍ)
      button.textContent = "✓ في المحادثة";
      toast("تم إرسال الفيديو إلى محادثتك مع البوت.");
      doneFeedback();          // نجاح لمسي بعد تأكيد التسليم فقط
      setTimeout(function () { closeWebApp(); }, 900);
    }).catch(function (error) {
      // لا إغلاق عند الفشل: يبقى المستخدم في المكتبة ويستطيع إعادة المحاولة
      state.opening = false;
      button.removeAttribute("data-busy");
      button.disabled = false;
      button.textContent = OPEN_LABEL;
      var reason = error && error.message;
      if (reason === "auth") {
        toast("لم يتم التحقق من حسابك. افتح المكتبة من داخل تيليجرام ثم أعد المحاولة.");
      } else if (reason === "subscription") {
        toast("اشترك في القنوات المطلوبة أولاً، ثم أعد المحاولة.");
      } else {
        toast("تعذر إرسال الفيديو الآن. لم يُرسل شيء، أعد المحاولة.");
      }
    });
  }

  function toggleFavorite(videoId, button) {
    tapFeedback();
    var key = favKey(videoId);
    var adding = !state.favorites[key];
    var previous = !!state.favorites[key];
    state.favorites[key] = adding;
    saveFavorites();
    button.setAttribute("aria-pressed", adding ? "true" : "false");
    button.textContent = adding ? "♥ مفضل" : "♡ مفضلة";

    var data = initData();
    if (!data) {
      toast("سجّل الدخول من داخل تيليجرام لحفظ المفضلة.");
      return;
    }
    fetch("__PREFIX__/api/favorite", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ video_id: videoId, action: adding ? "add" : "remove", initData: data })
    }).then(function (response) {
      if (response.status === 401) { throw new Error("auth"); }
      if (!response.ok) { throw new Error("http"); }
      toast(adding ? "أُضيف إلى المفضلة" : "أُزيل من المفضلة");
    }).catch(function (error) {
      state.favorites[key] = previous;
      saveFavorites();
      button.setAttribute("aria-pressed", previous ? "true" : "false");
      button.textContent = previous ? "♥ مفضل" : "♡ مفضلة";
      toast(error && error.message === "auth"
        ? "لم يتم التحقق من حسابك، سجّل الدخول من تيليجرام."
        : "تعذر حفظ المفضلة الآن.");
    });
  }

  function renderChips(categories) {
    chipsEl.textContent = "";
    var all = document.createElement("button");
    all.className = "chip";
    all.type = "button";
    all.setAttribute("data-cat", "");
    all.textContent = "الكل";
    all.addEventListener("click", function () { selectCategory("", all); });
    chipsEl.appendChild(all);
    categories.forEach(function (category) {
      if (!category || category.id == null) return;
      var chip = document.createElement("button");
      chip.className = "chip";
      chip.type = "button";
      chip.setAttribute("data-cat", String(category.id));
      chip.textContent = text(category.name) +
        (category.count ? " (" + Number(category.count) + ")" : "");
      chip.addEventListener("click", function () {
        selectCategory(String(category.id), chip);
      });
      chipsEl.appendChild(chip);
    });
    syncChips();
    syncChipOverflow();
  }

  function syncChipOverflow() {
    var maxScroll = Math.max(0, chipsEl.scrollWidth - chipsEl.clientWidth);
    var position = chipsEl.scrollLeft;
    var rtl = getComputedStyle(chipsEl).direction === "rtl";
    var fadeStart = maxScroll > 1 && (rtl ? position < -1 : position > 1);
    var fadeEnd = maxScroll > 1 &&
      (rtl ? position > 1 - maxScroll : position < maxScroll - 1);
    chipsWrapEl.classList.toggle("fade-start", fadeStart);
    chipsWrapEl.classList.toggle("fade-end", fadeEnd);
  }

  function chipsWheelDelta(event) {
    var vertical = event.shiftKey || Math.abs(event.deltaY) >= Math.abs(event.deltaX);
    var delta = vertical ? (event.deltaY || event.deltaX) : event.deltaX;
    if (event.deltaMode === 1) delta *= 16;
    if (event.deltaMode === 2) delta *= chipsEl.clientWidth;
    if (vertical && getComputedStyle(chipsEl).direction === "rtl") delta = -delta;
    return delta;
  }

  function chipsCanScroll(delta) {
    var maxScroll = Math.max(0, chipsEl.scrollWidth - chipsEl.clientWidth);
    var position = chipsEl.scrollLeft;
    if (maxScroll <= 1) return false;
    if (getComputedStyle(chipsEl).direction === "rtl") {
      return delta < 0 ? position > 1 - maxScroll : position < -1;
    }
    return delta > 0 ? position < maxScroll - 1 : position > 1;
  }

  function syncChips() {
    var chips = chipsEl.querySelectorAll(".chip");
    for (var i = 0; i < chips.length; i += 1) {
      chips[i].setAttribute("aria-pressed",
        chips[i].getAttribute("data-cat") === state.category ? "true" : "false");
    }
  }

  function selectCategory(value, element) {
    tapFeedback();
    state.category = value || "";
    syncChips();
    state.page = 0;
    loadLibrary();
  }

  function loadCategories() {
    fetch("__PREFIX__/api/categories", { headers: { "Accept": "application/json" } })
      .then(function (response) {
        if (!response.ok) throw new Error("http");
        return response.json();
      })
      .then(function (payload) { renderChips((payload && payload.items) || []); })
      .catch(function () { /* التصنيفات اختيارية: يبقى زر الكل */ });
  }

  function loadLibrary() {
    // كل تحميل يحمل رقمه (ticket)؛ الردود المتأخرة أو خارج الترتيب تتحقق من
    // أنها للمهمة الجارية قبل أن تلمس الشبكة أو حالة التحميل.
    var ticket = ++state.inflight;
    state.loading = true;
    seasonSelect.disabled = true;
    qualitySelect.disabled = true;
    if (state.series) el("qualitySummary").textContent = "";
    gridEl.setAttribute("aria-busy", "true");
    syncPager();
    setStatus("");
    pagerEl.hidden = true;
    retryEl.hidden = true;
    showSkeletons();
    // حجم الصفحة من الخادم دائماً (db_manager)؛ لا نرسل page_size من العميل
    var params = ["page=" + encodeURIComponent(state.page)];
    var endpoint = state.view === "series" ? "/series" : "/library";
    var headers = { "Accept": "application/json" };
    if (state.series) {
      endpoint = "/series/" + encodeURIComponent(state.series.id);
      headers["X-Telegram-Init-Data"] = initData();
      if (state.series.season !== null) params.push("season=" + state.series.season);
      if (state.series.quality !== null) params.push("quality=" + encodeURIComponent(state.series.quality));
    } else {
      if (state.query) params.push("query=" + encodeURIComponent(state.query));
      if (state.category) params.push("category_id=" + encodeURIComponent(state.category));
    }
    fetch("__PREFIX__/api" + endpoint + "?" + params.join("&"),
          { headers: headers, cache: "no-store" })
      .then(function (response) {
        if (ticket !== state.inflight) return null;
        if (!response.ok) throw new Error(String(response.status));
        return response.json();
      })
      .then(function (payload) {
        if (ticket !== state.inflight || !payload) return;
        if (state.series) renderSeriesDetail(payload);
        var items = (payload && payload.items) || [];
        state.hasMore = !!(payload && payload.has_more);
        gridEl.textContent = "";
        if (!items.length) {
          gridEl.hidden = true;
          setStatus(state.query ? "لا توجد نتائج مطابقة لبحثك." : state.view === "series"
            ? "لا توجد حلقات أو مسلسلات مطابقة في الأرشيف." : "لا توجد فيديوهات في هذا التصنيف بعد.");
        } else {
          setStatus("");
          gridEl.hidden = false;
          items.forEach(function (item) { gridEl.appendChild(makeCard(item)); });
          if (state.focusSeries !== null) {
            var restored = gridEl.querySelector('[data-series-id="' + state.focusSeries + '"]');
            if (restored) restored.focus();
            state.focusSeries = null;
          }
        }
        pagerEl.hidden = items.length === 0 && state.page === 0;
        prevEl.disabled = state.page <= 0;
        nextEl.disabled = !state.hasMore;
        pageLabelEl.textContent = "صفحة " + (state.page + 1);
        finishLoad(ticket);
      })
      .catch(function (error) {
        if (ticket !== state.inflight) return;
        gridEl.hidden = true;
        pagerEl.hidden = true;
        setStatus(state.series && error.message === "401"
          ? "انتهت صلاحية بيانات تيليجرام. أعد فتح المكتبة من محادثة البوت."
          : state.series && error.message === "404" ? "لم يعد هذا المسلسل متاحاً. عُد إلى المسلسلات."
          : "تعذر تحميل المكتبة. تحقق من الاتصال ثم أعد المحاولة.");
        retryEl.hidden = false;
        finishLoad(ticket);
      });
  }

  function finishLoad(ticket) {
    // الطلب الأحدث وحده يُنزِل التحميل؛ بقاء حالة تحميل قديمة يجعل الأزرار ميتة
    if (ticket !== state.inflight) return;
    state.loading = false;
    gridEl.setAttribute("aria-busy", "false");
    seasonSelect.disabled = false;
    qualitySelect.disabled = false;
    syncPager();
  }

  function syncPager() {
    prevEl.disabled = state.loading || state.page <= 0;
    nextEl.disabled = state.loading || !state.hasMore;
    nextEl.setAttribute("aria-disabled", nextEl.disabled ? "true" : "false");
  }

  function retryLibrary() {
    retryEl.hidden = true;
    loadLibrary();
  }

  var debounceTimer = null;
  searchEl.addEventListener("input", function () {
    clearTimeout(debounceTimer);
    var value = searchEl.value.trim().slice(0, 80);
    debounceTimer = setTimeout(function () {
      state.query = value;
      state.page = 0;
      loadLibrary();
    }, 350);
  });
  searchEl.addEventListener("search", function () {
    clearTimeout(debounceTimer);
    state.query = searchEl.value.trim().slice(0, 80);
    state.page = 0;
    loadLibrary();
  });

  prevEl.addEventListener("click", function () {
    if (state.loading || state.page <= 0) return;
    state.page -= 1;
    loadLibrary();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  nextEl.addEventListener("click", function () {
    if (state.loading || !state.hasMore) return;
    state.page += 1;
    loadLibrary();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  retryEl.addEventListener("click", retryLibrary);
  chipsEl.addEventListener("scroll", syncChipOverflow, { passive: true });
  chipsEl.addEventListener("wheel", function (event) {
    if (event.ctrlKey) return;
    var delta = chipsWheelDelta(event);
    if (!delta || !chipsCanScroll(delta)) return;
    var previous = chipsEl.scrollLeft;
    chipsEl.scrollLeft = previous + delta;
    // عند الطرف لا نمنع الحدث كي تبقى عجلة الصفحة طبيعية
    if (chipsEl.scrollLeft !== previous) {
      event.preventDefault();
      syncChipOverflow();
    }
  }, { passive: false });
  window.addEventListener("resize", syncChipOverflow);

  // ============================================================================
  // تكاملات Telegram WebApp: كشف وجود كل وسيلة والتدهور الأنيق عند غيابها.
  // لا تفحص هذه الدوال إصدار العميل؛ وجود الطريقة وحده هو المرجع.
  // ============================================================================

  // الصوت اللمسي (HapticFeedback) — لا يمنع أي إجراء عند غيابه أو عند الخطأ
  function haptic(method, value) {
    try {
      var tg = telegramApp();
      var feedback = tg && tg.HapticFeedback;
      if (!feedback || typeof feedback[method] !== "function") return false;
      feedback[method](value);
      return true;
    } catch (e) { return false; }
  }
  function tapFeedback() { haptic("impactOccurred", "light"); }
  function doneFeedback() { haptic("notificationOccurred", "success"); }
  function failedFeedback() { haptic("notificationOccurred", "error"); }

  // المقاسات الآمنة: تُقرأ عند كل حدث، والقيمة غير الصالحة تعود إلى 0
  var SAFE_INSETS = [["safeAreaInset", "--tg-safe-", "safeAreaChanged"],
                     ["contentSafeAreaInset", "--tg-content-safe-", "contentSafeAreaChanged"]];
  function insetPixels(value) {
    var pixels = Math.max(0, Math.round(Number(value) || 0));
    return pixels > 400 ? 0 : pixels;          // قيمة شاذة من العميل لا تحجز الشاشة
  }
  function applySafeArea() {
    var tg = telegramApp();
    if (!tg) return;
    SAFE_INSETS.forEach(function (entry) {
      var inset = null;
      try { inset = tg[entry[0]] || null; } catch (e) { inset = null; }
      ["top", "bottom", "left", "right"].forEach(function (side) {
        document.documentElement.style.setProperty(
          entry[1] + side, insetPixels(inset && inset[side]) + "px");
      });
    });
  }
  function watchSafeArea() {
    var tg = telegramApp();
    if (!tg || typeof tg.onEvent !== "function") return;
    applySafeArea();
    SAFE_INSETS.forEach(function (entry) {
      try { tg.onEvent(entry[2], applySafeArea); } catch (e) {}
    });
  }

  // ملء الشاشة: بزر بنقرة المستخدم فقط (لا طلب تلقائي عند التحميل)
  function fullscreenSupport() {
    try {
      var tg = telegramApp();
      if (!tg) return "none";
      if (typeof tg.requestFullscreen !== "function") {
        // عميل قديم: يبقى الزر ويوسّع المكتبة بدل تخويل غير موجود
        return typeof tg.expand === "function" ? "expand" : "none";
      }
      return "api";
    } catch (e) { return "none"; }
  }
  function syncFullscreen() {
    var mode = fullscreenSupport();
    if (mode === "none") { fullscreenBtn.hidden = true; return; }
    fullscreenBtn.hidden = false;
    if (mode === "expand") {
      fullscreenBtn.setAttribute("aria-pressed", "false");
      fullscreenBtn.setAttribute("aria-label", "توسيع المكتبة");
      fullscreenBtn.title = "ملء الشاشة غير مدعوم في هذا الإصدار، توسيع المكتبة";
      return;
    }
    var active = false;
    try { active = telegramApp().isFullscreen === true; } catch (e) { active = false; }
    fullscreenBtn.setAttribute("aria-pressed", active ? "true" : "false");
    var label = active ? "الخروج من ملء الشاشة" : "ملء الشاشة";
    fullscreenBtn.setAttribute("aria-label", label);
    fullscreenBtn.title = label;
  }
  function toggleFullscreen() {
    tapFeedback();
    var mode = fullscreenSupport();
    var tg = telegramApp();
    if (mode === "none") { toast("ملء الشاشة متاح داخل تيليجرام فقط."); return; }
    if (mode === "expand") {
      try { tg.expand(); } catch (e) {}
      toast("ملء الشاشة غير مدعوم في هذا الإصدار، وسّعنا المكتبة قدر الإمكان.");
      syncFullscreen();
      return;
    }
    var active = false;
    try { active = tg.isFullscreen === true; } catch (e) { active = false; }
    try {
      if (active) {
        if (typeof tg.exitFullscreen === "function") tg.exitFullscreen();
        else throw new Error("unsupported");
      } else {
        tg.requestFullscreen();
      }
    } catch (e) {
      toast("تعذر تبديل ملء الشاشة الآن.");
    }
    syncFullscreen();
  }

  // زر الرجوع داخل تيليجرام: يُسجَّل مرة واحدة لكل كائن BackButton، ويُعرض حين يدعمه العميل
  var backButtonTarget = null;
  function backToPreviousApp() {
    if (state.series) { closeSeries(); return; }
    if (!closeWebApp()) {
      try { window.history.back(); } catch (e) {}
    }
  }
  function setupBackButton() {
    var tg = telegramApp();
    if (!tg) return;
    var button = null;
    try { button = tg.BackButton || null; } catch (e) { button = null; }
    if (!button || typeof button.onClick !== "function") return;
    // العميل قد يستبدل WebApp/BackButton بعد استجابة SDK المتأخرة: الكائن الجديد
    // يُسجَّل مرة واحدة، وإعادة المزامنة على الكائن نفسه لا تكرر التسجيل
    if (button === backButtonTarget) return;
    backButtonTarget = button;
    try { button.onClick(backToPreviousApp); } catch (e) {}
    try { if (typeof button.show === "function") button.show(); } catch (e) {}
  }

  // الإضافة إلى الشاشة الرئيسية: تظهر فقط عندما يوفّرها العميل
  function setupHomeButton() {
    var tg = telegramApp();
    var supported = false;
    try { supported = !!(tg && typeof tg.addToHomeScreen === "function"); } catch (e) {}
    homeBtn.hidden = !supported;
    homeBtn.disabled = !supported;
    homeBtn.setAttribute("aria-disabled", supported ? "false" : "true");
    homeBtn.title = supported ? "الإضافة إلى الشاشة الرئيسية"
                              : "الإضافة إلى الشاشة الرئيسية غير متاحة في هذا الإصدار";
  }
  function addToHome() {
    tapFeedback();
    var tg = telegramApp();
    var supported = false;
    try { supported = !!(tg && typeof tg.addToHomeScreen === "function"); } catch (e) {}
    if (!supported) { toast("الإضافة إلى الشاشة الرئيسية غير مدعومة هنا."); return; }
    try {
      tg.addToHomeScreen();
      doneFeedback();
      toast("طُلب إضافة المكتبة إلى الشاشة الرئيسية.");
    } catch (e) {
      failedFeedback();
      toast("تعذر إضافة المكتبة إلى الشاشة الرئيسية.");
    }
  }

  // المشاركة: رابط التطبيق من origin + pathname فقط، بلا استعلام أو hash أو initData
  function shareUrl() {
    var path = location.pathname || "/";
    return location.origin + path.split("?")[0].split("#")[0];
  }
  function copyText(value) {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(value);
        return true;
      }
    } catch (e) {}
    return false;
  }
  function shareText(url) {
    var bot = BOT_URL || "";
    return ("مكتبة الفيديو على تيليجرام" + (bot ? " " + bot : "")
            + (url ? " " + url : ""));
  }
  function openTelegramShareLink(tg, url) {
    if (!tg || typeof tg.openTelegramLink !== "function") return false;
    try {
      // بديل رسمي للعملاء الأقدم أو عندما لا تصل initData إلى WebApp.
      var link = "http" + "s://t" + ".me/share/url?url=" + encodeURIComponent(url)
                 + "&text=" + encodeURIComponent(shareText(""));
      tg.openTelegramLink(link);
      doneFeedback();
      toast("فُتحت مشاركة المكتبة في تيليجرام.");
      return true;
    } catch (e) { return false; }
  }
  function sharePreparedMessage(tg, initData) {
    return fetch("__PREFIX__/api/share-message", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ initData: initData })
    }).then(function (response) {
      if (!response.ok) throw new Error("share_prepare");
      return response.json();
    }).then(function (payload) {
      var preparedId = payload && payload.prepared_message_id;
      if (typeof preparedId !== "string" || !preparedId) throw new Error("share_prepare");
      return new Promise(function (resolve, reject) {
        try {
          tg.shareMessage(preparedId, function (sent) {
            if (sent === false) {
              var cancelled = new Error("share_cancelled");
              cancelled.userCancelled = true;
              reject(cancelled);
            } else resolve();
          });
        } catch (e) { reject(e); }
      });
    });
  }
  function finishShare(error) {
    if (error) {
      failedFeedback();
      toast("تعذرت مشاركة المكتبة الآن.");
    } else {
      doneFeedback();
      toast("تمت مشاركة المكتبة.");
    }
  }
  function shareLibrary() {
    tapFeedback();
    var url = shareUrl();
    var tg = telegramApp();
    var data = signedInitData();
    if (tg && typeof tg.shareMessage === "function" && data) {
      sharePreparedMessage(tg, data).then(function () {
        doneFeedback();
        toast("تمت مشاركة المكتبة عبر تيليجرام.");
      }).catch(function (error) {
        if (error && error.userCancelled) {
          toast("أُلغيت المشاركة.");
          return;
        }
        // فشل تجهيز الرسالة لا يعني فشل البديل العام.
        if (!openTelegramShareLink(tg, url)) finishShare(true);
      });
      return;
    }
    if (openTelegramShareLink(tg, url)) return;
    if (BOT_URL) {
      // بديل خارج SDK: رابط البوت العام (BOT_URL مصدره الإعداد لا الصفحة)
      window.open(BOT_URL, "_blank", "noopener");
      toast("أرسل هذا الرابط للمشاركة: " + BOT_URL);
      return;
    }
    if (typeof navigator.share === "function") {
      Promise.resolve(navigator.share({ title: "مكتبة الفيديو", url: url }))
        .then(function () { finishShare(false); })
        .catch(function (error) {
          finishShare(!(error && error.name === "AbortError"));
        });
      return;
    }
    if (copyText(url)) {
      toast("نُسخ رابط المكتبة، الصقه للمشاركة.");
      return;
    }
    finishShare(true);
  }

  fullscreenBtn.addEventListener("click", toggleFullscreen);
  shareBtn.addEventListener("click", shareLibrary);
  homeBtn.addEventListener("click", addToHome);
  if (relaunchBtnEl) relaunchBtnEl.addEventListener("click", function () { openDeepLink(); });
  function syncTelegramTools() {
    watchSafeArea();
    syncFullscreen();
    setupBackButton();
    setupHomeButton();
    maybeRelaunch();
  }
  syncTelegramTools();
  if (telegramSdk) telegramSdk.addEventListener("load", syncTelegramTools);

  loadFavorites();
  loadCategories();
  loadLibrary();
})();
</script>
</body>
</html>
"""


def render_page():
    """HTML المكتبة جاهزاً للنشر: بلا أسرار ولا تلقيم من الطلب."""
    safe_bot_url = bot_deep_link(os.getenv("MINIAPP_BOT_USERNAME", ""))
    # رابط إعادة الفتح من الشات عند فتح التطبيق دون بيانات إطلاق (انظر openDeepLink)
    deep_link = f"{safe_bot_url}?startapp={STARTAPP_SLUG}" if safe_bot_url else ""
    page = (_PAGE_TEMPLATE
            .replace("__BOT_URL_JSON__", json.dumps(safe_bot_url))
            .replace("__DEEP_LINK_JSON__", json.dumps(deep_link))
            .replace("__PAGE_SIZE__", str(LIBRARY_PAGE_SIZE))
            .replace("__PREFIX__", URL_PREFIX))
    # الوسوم المرئية أولاً حتى تظهر العربية ونجوم التقييم بشكل صحيح،
    # ثم الأسطر المعلّقة (// ...) التي كانت تُعرض على الصفحة عند A/B فقط
    try:
        from html import unescape
        page = unescape(unescape(page))
    except Exception:  # noqa: BLE001 - الترميز الإضافي لا يجب أن يُسقط الصفحة
        logger.warning("Mini App page unescape failed; serving encoded variants")
    page = "\n".join(
        line for line in page.splitlines() if not line.strip().startswith("// ")
    )
    return page


# ==============================================================================
# المسارات
# ==============================================================================

def _json(payload, status=200, cache=True):
    from flask import jsonify
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = API_CACHE_CONTROL if cache else NO_CACHE_CONTROL
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'self' https://web.telegram.org https://telegram.org;"
    )
    return response


def _error(message, status):
    return _json({"error": message}, status=status, cache=False)


# ==============================================================================
# حارس الإرسال: منع النقرات المتكررة داخل العملية الواحدة
#
# نطاق صريح: القفل داخل العملية فقط (threading.Lock + dict محدود السعة). مع أكثر من
# عامل (gunicorn workers > 1) قد ينفّذ عاملان الطلب نفسه؛ الحارس يمنع التكرار داخل
# العامل الواحد ولا يضمن "مرة واحدة بالضبط" عبر العمال.
# ==============================================================================

# المفتاح (user_id, video_id) -> {"state", "request_id", "reserved_at", "sent_at",
#                                  "until", "counted_at"}
_OPEN_VIDEO_GUARD = {}
_OPEN_VIDEO_GUARD_LOCK = threading.Lock()

_GUARD_PENDING = "pending"
_GUARD_SENT = "sent"


def reset_open_video_guards():
    """مسح الحارس (للاختبار فقط)."""
    with _OPEN_VIDEO_GUARD_LOCK:
        _OPEN_VIDEO_GUARD.clear()


def _open_video_guard_size():
    with _OPEN_VIDEO_GUARD_LOCK:
        return len(_OPEN_VIDEO_GUARD)


def _new_guard_entry(request_id, now):
    return {"state": _GUARD_PENDING, "request_id": request_id,
            "reserved_at": now, "sent_at": 0.0,
            # حجز معلّق يعتبر ميتاً بعد مهلة الإرسال (طلب انهار بلا إفراج)
            "until": now + OPEN_VIDEO_SECONDS + OPEN_VIDEO_COOLDOWN,
            "counted_at": 0.0}


def _guard_retention_key(item):
    """ترتيب الإخلاء مع إبقاء نافذة الاحتساب بعد انتهاء التهدئة."""
    entry = item[1]
    retained_until = max(entry["until"],
                         entry["counted_at"] + OPEN_VIDEO_METRIC_WINDOW)
    return retained_until, entry["reserved_at"]


def _prune_open_video_guard(now):
    """إسقاط المنتهي ثم الأقدم المكتمل عند تجاوز السقف.

    لا يُخلَى حجز معلّق لأن ذلك يسمح بإرسالين متزامنين. ولا يمحو انتهاء التهدئة
    counted_at: نافذة المشاهدة/السجل أطول منها ويجب أن تنجو من الحجز التالي.
    """
    expired = [key for key, entry in _OPEN_VIDEO_GUARD.items()
               if entry["state"] != _GUARD_PENDING
               and _guard_retention_key((key, entry))[0] <= now]
    for key in expired:
        _OPEN_VIDEO_GUARD.pop(key, None)
    overflow = len(_OPEN_VIDEO_GUARD) - OPEN_VIDEO_MAX_ENTRIES
    if overflow > 0:
        completed = [item for item in _OPEN_VIDEO_GUARD.items()
                     if item[1]["state"] != _GUARD_PENDING]
        for key, _entry in sorted(completed, key=_guard_retention_key)[:overflow]:
            _OPEN_VIDEO_GUARD.pop(key, None)


def _make_guard_room():
    """إخلاء مكتملين لإدخال جديد؛ القفل محجوز ولا تُخلَى عملية معلّقة."""
    while len(_OPEN_VIDEO_GUARD) >= OPEN_VIDEO_MAX_ENTRIES:
        completed = [item for item in _OPEN_VIDEO_GUARD.items()
                     if item[1]["state"] != _GUARD_PENDING]
        if not completed:
            return False
        oldest_key, _entry = min(completed, key=_guard_retention_key)
        _OPEN_VIDEO_GUARD.pop(oldest_key, None)
    return True


def _reserve_send(user_id, video_id, request_id, now):
    """حجز الإرسال أو رفضه مع بقاء نافذة الاحتساب عبر الحجوز."""
    key = (user_id, video_id)
    with _OPEN_VIDEO_GUARD_LOCK:
        _prune_open_video_guard(now)
        entry = _OPEN_VIDEO_GUARD.get(key)
        if entry is not None:
            if entry["state"] == _GUARD_PENDING:
                return "in_flight", True
            if request_id and entry["request_id"] == request_id:
                return "duplicate", True
            if now < entry["until"]:
                return "cooldown", True

        # لا يؤدي ضغط السعة إلى إسقاط إرسال جارٍ ومن ثم تكراره.
        if entry is None and not _make_guard_room():
            return "cooldown", True

        reservation = _new_guard_entry(request_id, now)
        if entry is not None:
            reservation["counted_at"] = entry["counted_at"]
        _OPEN_VIDEO_GUARD[key] = reservation
        return "send", True


def _release_send(user_id, video_id, sent, now):
    """تسجيل نتيجة الإرسال: النجاح يفتح نافذة تهدئة، والفشل يسمح بإعادة المحاولة.

    جوهر التهدئة هو لحظة الإرسال الفعلي، لا لحظة الحجز، حتى لا تُحسب مدة انتظار
    تيليجرام البطيئة على العضو كتهدئة جديدة.
    """
    key = (user_id, video_id)
    with _OPEN_VIDEO_GUARD_LOCK:
        entry = _OPEN_VIDEO_GUARD.get(key)
        if sent:
            finished = max(now, (entry or {}).get("reserved_at", now))
            _OPEN_VIDEO_GUARD[key] = {"state": _GUARD_SENT,
                                      "request_id": entry["request_id"] if entry else None,
                                      "reserved_at": entry["reserved_at"] if entry else finished,
                                      "sent_at": finished,
                                      "until": finished + OPEN_VIDEO_COOLDOWN,
                                      "counted_at": entry["counted_at"] if entry else 0.0}
        else:
            # لا مشاهدة/سجل عند الفشل، ولا حظر على إعادة المحاولة
            _OPEN_VIDEO_GUARD[key] = {"state": _GUARD_SENT, "request_id": None,
                                      "reserved_at": entry["reserved_at"] if entry else now,
                                      "sent_at": now, "until": now,
                                      "counted_at": entry["counted_at"] if entry else 0.0}
        _prune_open_video_guard(now)


def _claim_metrics(user_id, video_id, now):
    """هل تُحدَّث المشاهدة/السجل الآن؟ مرة واحدة لكل (مستخدم، فيديو) داخل النافذة.

    الإرسال وحده لا يكفي: نافذة التهدئة (ثوانٍ) أقصر من نافذة الاحتساب (دقائق)،
    فإرسال جديد بعد التهدئة يُرسَل فعلاً دون تكرار عدّ المشاهدة.
    """
    key = (user_id, video_id)
    with _OPEN_VIDEO_GUARD_LOCK:
        entry = _OPEN_VIDEO_GUARD.get(key)
        if (entry is not None and entry["counted_at"] > 0
                and now - entry["counted_at"] < OPEN_VIDEO_METRIC_WINDOW):
            return False
        if entry is None:
            if not _make_guard_room():
                return False
            entry = _new_guard_entry("", now)
            entry["state"] = _GUARD_SENT
            entry["until"] = now
            _OPEN_VIDEO_GUARD[key] = entry
        entry["counted_at"] = now
        _prune_open_video_guard(now)
        return True


def _video_for_delivery(video_id):
    """صف الفيديو الكامل (فقط داخل الخادم: يحوي file_id/chat_id/message_id/content_type)."""
    return _as_mapping(db_manager.get_video_by_id(video_id))


def _as_mapping(row):
    """صف قاعدة البيانات كقاموس (حتّى لو كان row factory مخصّصاً)."""
    if row is None:
        return None
    try:
        return dict(row)
    except (TypeError, ValueError):
        mapping = {}
        for key in ("id", "message_id", "chat_id", "file_id", "content_type",
                    "caption", "display_title", "file_name", "metadata", "view_count"):
            try:
                mapping[key] = row[key]
            except (KeyError, IndexError, TypeError):
                continue
        return mapping


def _subscription_ok(bot, user_id):
    """(True, None) أو (False, ردّ). نفس سياسة البوت؛ أي خطأ = رفض (fail closed).

    تمييز مهم: ``check_subscription`` تعيد ``(False, [])`` حين *تعذّر* التحقق
    (فشل قراءة القنوات من القاعدة أو فشل استدعاء تيليجرام)، و``(False, [قنوات])``
    حين ثبت عدم الاشتراك. الأولى ليست «غير مشترك»: نعيد
    ``subscription_check_failed`` (قابلة لإعادة المحاولة) بلا ادّعاء قناة،
    والثانية فقط تعيد ``subscription_required``.
    """
    # استيراد كسول: handlers.helpers يستورد miniapp نفسه في المستوى الأعلى (دورة)
    try:
        from handlers import helpers
    except Exception as exc:  # noqa: BLE001
        logger.warning("Mini App subscription helper unavailable: %s", type(exc).__name__)
        return False, _error("subscription_check_failed", 403)
    try:
        subscribed, unsubscribed_channels = helpers.check_subscription(bot, user_id)
    except Exception as exc:
        logger.warning("Mini App subscription check failed: %s", type(exc).__name__)
        return False, _error("subscription_check_failed", 403)
    if subscribed:
        return True, None
    if not unsubscribed_channels:
        # «تعذّر التحقق» لا «غير مشترك»: لا نُغلق الباب نهائياً ولا نكشف قناة
        logger.warning("Mini App subscription verification unavailable for user %s", user_id)
        return False, _error("subscription_check_failed", 403)
    return False, _error("subscription_required", 403)


def _field(video, key):
    """قيمة حقل بإرجاع None الحقيقي (لا نُلغي القيمة إن كانت None)."""
    try:
        return video.get(key)
    except (AttributeError, TypeError):
        return None


def _no_delivery_source(video):
    """لا file_id ولا رسالة أصلية في القناة = لا شيء نُرسله (فشل صريح لا نجاح وهمي)."""
    has_file = bool(str(_field(video, "file_id") or "").strip())
    has_message = bool(_field(video, "message_id")) and bool(_field(video, "chat_id"))
    return not (has_file or has_message)


def _deliver(bot, user_id, video, caption):
    """إرسال الفيديو إلى المحادثة الخاصة؛ True فقط بعد تأكيد تيليجرام.

    نفس عرف البوت: copy_message للرسالة الأصلية أولاً (يحفظ التنسيق كما في القناة)،
    ثم send_video/send_document من file_id حسب content_type المخزّن فقط عند غياب
    رسالة أصلية أو رفض تيليجرام للنسخ. لا نجرّب النوع الآخر بعد رفض send_*.
    """
    copy = getattr(bot, "copy_message", None)
    source_message = _field(video, "message_id")
    source_chat = _field(video, "chat_id")
    if callable(copy) and source_message and source_chat:
        try:
            result = copy(user_id, int(source_chat), int(source_message))
            if type(getattr(result, 'message_id', None)) is int and result.message_id > 0:
                return True
        except Exception as exc:  # noqa: BLE001
            # نسجّل النوع فقط: وصف الخطأ قد يحوي معرّفات أو تفاصيل مصادقة
            logger.warning("Mini App copy_message failed: %s", type(exc).__name__)

    api_errors = Exception
    send_video = send_document = None
    try:
        send_video, send_document, api_errors = _manual_delivery(bot)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Mini App delivery methods unavailable: %s", type(exc).__name__)

    file_id = str(_field(video, "file_id") or "").strip()
    content_type = str(_field(video, "content_type") or "").strip().upper() or "VIDEO"
    sender = send_document if content_type == "DOCUMENT" else send_video

    # احتياطي من file_id: يحمل العنوان المحدَّث مع تفسير HTML الآمن.
    if file_id and callable(sender):
        try:
            result = sender(user_id, file_id, caption=caption, parse_mode="HTML")
            if type(getattr(result, 'message_id', None)) is int and result.message_id > 0:
                return True
        except api_errors as exc:
            logger.warning("Mini App file_id delivery failed: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Mini App file_id delivery failed: %s", type(exc).__name__)

    return False  # لا مصدر إرسال متاح: فشل واضح لا نجاح وهمي


def _record_delivery(user_id, video_id):
    """المشاهدة + السجل بعد نجاح الإرسال؛ فشلهما لا يُلغي نجاح الإرسال."""
    for name, args in (("increment_video_view_count", (video_id,)),
                       ("add_to_history", (user_id, video_id))):
        action = getattr(db_manager, name, None)
        if not callable(action):
            continue
        try:
            action(*args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Mini App %s failed after delivery: %s", name, type(exc).__name__)


def _text_error(status):
    """404 بلا JSON وبلا قائمة: نص فارغ فقط (وسيط الصور)."""
    from flask import Response
    response = Response("", status=status, mimetype="text/plain")
    response.headers["Cache-Control"] = NO_CACHE_CONTROL
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _html(body, status=200):
    from flask import Response
    response = Response(body, status=status, mimetype="text/html")
    response.headers["Cache-Control"] = "private, max-age=60"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # X-Frame-Options يُهمَل في الـ modals/webviews؛ frame-ancestors هو المعيار
    # الحديث (ويسمح لتيليجرام بتأطير الواجهة مع منع التأطير من أي طرف آخر).
    response.headers.pop("X-Frame-Options", None)
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'self' https://web.telegram.org https://telegram.org;"
    )
    return response


def _read_lock():
    """قفل قراءة رخيص لكل عميل (بلا حد يضر webview): منع البحث المتوازي المفرط فقط.

    ``hourly_limit_provider`` (اختياري) يقرأ حد فتح المكتبة لكل IP في الساعة من
    إعدادات الأدمن (0 أو غياب المزود = بلا حد).
    """
    from flask import request
    address = (request.remote_addr or "anon")
    path = request.path

    if path in _OPEN_PATHS:
        limit = 0
        try:
            if _HOURLY_LIMIT_PROVIDER is not None:
                limit = int(_HOURLY_LIMIT_PROVIDER() or 0)
        except Exception as exc:
            logger.warning("Mini App hourly limit unavailable: %s", type(exc).__name__)
            limit = 0
        if limit > 0:
            hour = int(_now() // 3600)
            with _LOCK_GUARD:
                counter = _OPEN_COUNTERS.get((address, hour))
                if counter is None:
                    _OPEN_COUNTERS.clear()
                    counter = _OPEN_COUNTERS[(address, hour)] = [0]
                if counter[0] >= limit:
                    return False
                counter[0] += 1

    now = _now()
    with _LOCK_GUARD:
        last, count = _READ_LOCKS.get((address, path), (0.0, 0))
        window = now - last >= 1.0
        current = 1 if window else count + 1
        _READ_LOCKS[(address, path)] = (now if window else last, current)
        if len(_READ_LOCKS) > 2048:
            _READ_LOCKS.clear()
        return current <= READ_BURST


_READ_LOCKS = {}
_OPEN_COUNTERS = {}
_OPEN_PATHS = frozenset({URL_PREFIX})
_HOURLY_LIMIT_PROVIDER = None
_LOCK_GUARD = threading.Lock()
READ_BURST = 45  # طلبات قراءة في الثانية للعميل الواحد


def set_hourly_limit_provider(provider):
    """تحديد مزوّد حد فتح المكتبة لكل IP (يُعاد None لإيقافه)."""
    global _HOURLY_LIMIT_PROVIDER
    _HOURLY_LIMIT_PROVIDER = provider if callable(provider) else None
    return _HOURLY_LIMIT_PROVIDER


def _read_only(func):
    """HTTP GET فقط، بلا عدّاد يضر webview، مع ترويسة منع التخزين الوسيط للأسرار."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        from flask import request
        from werkzeug.exceptions import HTTPException
        if request.method != "GET":
            return _error("method_not_allowed", 405)
        if not _read_lock():
            return _json({"error": "too_many_requests"}, status=429, cache=False)
        try:
            return func(*args, **kwargs)
        except HTTPException:
            raise
        except Exception as exc:
            # لا نص خطأ ولا معرفات حساسة في الردود
            logger.error("Mini App route %s failed: %s", request.path, type(exc).__name__)
            return _error("server_error", 500)
    return wrapper


def _require_init_data(payload):
    """(user_id, None) عند توقيع صالح، أو (None, رد 401). هوية المستخدم من initData فقط."""
    candidate = ""
    if isinstance(payload, dict):
        candidate = payload.get("initData") or payload.get("init_data") or ""
    if not isinstance(candidate, str):
        candidate = ""
    if not candidate.strip():
        return None, _error("missing_init_data", 401)
    verified = validate_init_data(candidate)
    if not verified:
        return None, _error("invalid_init_data", 401)
    user = verified.get("user") or {}
    user_id = user.get("id")
    if not isinstance(user_id, int) or user_id <= 0:
        return None, _error("missing_user", 401)
    return user_id, None


def _share_inline_result(url):
    """إنشاء نتيجة Inline آمنة تحفظها Telegram قبل استدعاء shareMessage."""
    from telebot import types

    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(types.InlineKeyboardButton("📱 فتح مكتبة الفيديو", url=url))
    return types.InlineQueryResultArticle(
        id=f"miniapp-library-{int(_now())}",
        title="مكتبة الفيديو",
        description="مشاركة رابط مكتبة الفيديو",
        input_message_content=types.InputTextMessageContent(
            message_text=f"🎬 مكتبة الفيديو\n{url}"),
        reply_markup=keyboard,
    )


def register_miniapp(app, bot=None, hourly_limit_provider=None):
    """تسجيل مسارات Mini App على تطبيق Flask القائم (إضافي بالكامل)."""
    if app is None:
        return False
    if hourly_limit_provider is not None:
        set_hourly_limit_provider(hourly_limit_provider)
    from flask import redirect, request, url_for
    from werkzeug.exceptions import HTTPException

    rules = {getattr(rule, "rule", "") for rule in app.url_map.iter_rules()}
    if URL_PREFIX in rules:
        return False  # مسجّل مسبقاً

    def thumbnail_endpoint(file_id):
        for name in ("get_thumbnail", "thumbnail"):
            if name in app.view_functions:
                return url_for(name, file_id=file_id)
        # تطبيق بلا المسار القديم (مثلاً اختبار معزول): بناء المسار من الرابط نفسه
        return f"/thumbnail/{quote(file_id, safe='')}"

    @app.route(URL_PREFIX, methods=["GET"])
    @_read_only
    def miniapp_index():
        return _html(render_page())

    @app.route(f"{URL_PREFIX}/api/library", methods=["GET"])
    @_read_only
    def miniapp_library():
        query = (request.args.get("query") or "").strip()[:MAX_QUERY_LENGTH]
        category_id = None
        raw_category = (request.args.get("category_id") or "").strip()
        if raw_category:
            if not raw_category.isdigit():
                return _error("invalid_category", 400)
            category_id = int(raw_category)
        page = _int_value(request.args.get("page"), default=0, minimum=0)
        # حجم الصفحة ثابت من الخادم (db_manager): أي page_size من العميل يُتجاهل
        # والتقطيع يبقى متوافقاً مع LIMIT/OFFSET في قاعدة البيانات.
        page_size = LIBRARY_PAGE_SIZE

        try:
            if query:
                # البحث مع التصنيف معاً (كان التصنيف يُهمَل عند وجود بحث)
                videos, total = db_manager.search_videos(query, page=page,
                                                         category_id=category_id)
            elif category_id is not None:
                videos, total = db_manager.get_videos(category_id, page)
            else:
                videos, total = db_manager.search_videos("", page=page)
        except Exception as exc:
            # خطأ قاعدة البيانات في المسار الكسول يظهر هنا لا في الغلاف
            logger.error("Mini App library query failed: %s", type(exc).__name__)
            return _error("server_error", 500)

        items = [_card_item(row) for row in (videos or [])]
        if not any(item.get('category') for item in items):
            # rows من get_videos لا تحمل اسم تصنيف: لا داعي لقراءة شجرة التصنيفات
            items = [_public_item(item) for item in items]
        else:
            _with_category_names(items)
            items = [_public_item(item) for item in items]
        try:
            total = int(total or 0)
        except (TypeError, ValueError):
            total = 0
        fetched_so_far = page * page_size + len(items)
        has_more = bool(items) and fetched_so_far < total
        # نتائج مقطّعة: لا تُخدَم من كاش وسيط مشترك (تجنّباً لخلط الصفحات)
        return _json({
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": has_more,
        }, cache=False)

    @app.route(f"{URL_PREFIX}/api/categories", methods=["GET"])
    @_read_only
    def miniapp_categories():
        try:
            rows = _categories()
        except AttributeError:
            rows = []
        items = []
        for row in rows or []:
            name = row.get("name") if hasattr(row, "get") else None
            if not name:
                continue
            items.append({"id": row.get("id"), "name": str(name),
                          "count": int(row.get("count") or 0)})
        return _json({"items": items})

    @app.route(f"{URL_PREFIX}/api/series", methods=["GET"])
    @_read_only
    def miniapp_series_list():
        from miniapp_series import list_series
        query = (request.args.get("query") or "").strip()[:MAX_QUERY_LENGTH]
        category = request.args.get("category_id")
        category_id = _int_value(category, default=None, minimum=1, maximum=2**31 - 1)
        if category is not None and category_id is None:
            return _error("invalid_category", 400)
        page = _int_value(request.args.get("page"))
        rows, total = list_series(query, page, category_id)
        items = []
        for row in rows:
            item = _public_item(_card_item(row))
            item.update(title=str(_metadata_dict(row).get('series_name') or '').strip()[:120],
                        edition=str(_metadata_dict(row).get('status') or '')[:80],
                        episode_count=int(row['episode_count']), season_count=int(row['season_count']),
                        quality_count=int(row['quality_count']), kind='series')
            items.append(item)
        return _json(dict(items=items, total=total, page=page, page_size=LIBRARY_PAGE_SIZE,
                          has_more=(page + 1) * LIBRARY_PAGE_SIZE < total), cache=False)

    @app.route(f"{URL_PREFIX}/api/series/<int:video_id>", methods=["GET"])
    @_read_only
    def miniapp_series_detail(video_id):
        from miniapp_series import series_detail
        _, failure = _require_init_data({'initData': request.headers.get('X-Telegram-Init-Data')})
        if failure is not None:
            return failure
        selection = {'page': _int_value(request.args.get('page'))}
        if 'season' in request.args:
            number = _int_value(request.args['season'], default=None, maximum=2**31 - 1)
            if number is None:
                return _error('invalid_selection', 400)
            selection['season'] = number
        if 'quality' in request.args:
            selection['quality'] = request.args['quality']
        try:
            detail = series_detail(video_id, selection)
        except ValueError:
            return _error('invalid_selection', 400)
        if detail is None:
            return _error('not_found', 404)
        detail['items'] = [dict(_public_item(_card_item(row)),
                                episode_number=int(row['metadata']['episode_number']))
                           for row in detail.pop('episodes')]
        return _json(detail, cache=False)

    @app.route(f"{URL_PREFIX}/api/share-message", methods=["POST"])
    def miniapp_share_message():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("invalid_body", 400)
        user_id, failure = _require_init_data(payload)
        if failure is not None:
            return failure
        if bot is None:
            return _error("share_unavailable", 503)
        url = miniapp_url()
        if not url:
            return _error("share_unavailable", 503)
        try:
            prepared = bot.save_prepared_inline_message(
                user_id, _share_inline_result(url),
                allow_user_chats=True, allow_group_chats=True)
        except Exception as exc:  # Telegram clients expose several transport errors here.
            logger.warning("Mini App share preparation failed: %s", type(exc).__name__)
            return _error("share_unavailable", 502)
        prepared_id = getattr(prepared, "id", None)
        if not isinstance(prepared_id, str) or not prepared_id:
            return _error("share_unavailable", 502)
        return _json({"prepared_message_id": prepared_id}, cache=False)

    @app.route(f"{URL_PREFIX}/api/video/<int:video_id>", methods=["GET"])
    @_read_only
    def miniapp_video(video_id):
        if video_id <= 0:
            return _error("not_found", 404)
        lookup = getattr(db_manager, "get_miniapp_video", None)
        video = lookup(video_id) if callable(lookup) else db_manager.get_video_by_id(video_id)
        if not video:
            return _error("not_found", 404)
        metadata = _metadata_dict(video)
        caption = str(video.get("caption") or "").strip()
        excerpt = caption[:400]
        rating = {"avg": 0.0, "count": 0}
        try:
            stats = db_manager.get_video_rating_stats(video_id) or {}
            rating = {"avg": round(float(stats.get("avg") or 0), 2),
                      "count": int(stats.get("count") or 0)}
        except Exception as exc:
            logger.warning("Mini App rating lookup failed: %s", type(exc).__name__)
        category = video.get("category_name") or ""
        if not category and metadata.get("category"):
            category = str(metadata.get("category"))
        return _json({
            "id": video.get("id"),
            "title": _title_for(video),
            "caption": excerpt,
            "category": str(category),
            "duration": _duration_text(video, metadata),
            "rating": rating,
            "views": int(video.get("view_count") or 0),
            "thumbnail_url": _safe_thumbnail_url(video_id),
        })

    @app.route(f"{URL_PREFIX}/api/favorite", methods=["POST"])
    def miniapp_favorite():
        try:
            payload = request.get_json(silent=True)
        except HTTPException:
            payload = None
        if not isinstance(payload, dict):
            return _error("invalid_body", 400)
        video_id = payload.get("video_id")
        if isinstance(video_id, str) and video_id.strip().isdigit():
            video_id = int(video_id.strip())
        if not isinstance(video_id, int) or isinstance(video_id, bool) or video_id <= 0:
            return _error("invalid_video_id", 400)
        action = str(payload.get("action") or "").strip().lower()
        if action not in ("add", "remove"):
            return _error("invalid_action", 400)
        user_id, failure = _require_init_data(payload)
        if failure is not None:
            return failure  # 401: لا كتابة في قاعدة البيانات
        if not _video_exists(video_id):
            return _error("not_found", 404)
        try:
            if action == "add":
                db_manager.add_to_favorites(user_id, video_id)
            else:
                db_manager.remove_from_favorites(user_id, video_id)
        except Exception as exc:
            logger.error("Mini App favorite write failed: %s", type(exc).__name__)
            return _error("server_error", 500)
        return _json({"ok": True, "action": action, "video_id": video_id}, cache=False)

    @app.route(f"{URL_PREFIX}/api/open-video", methods=["POST"])
    def miniapp_open_video():
        """إرسال الفيديو المختار إلى المحادثة الخاصة للمستخدم الموقّع فوراً.

        الوجهة تُشتق من user.id داخل initData الموقّع فقط؛ أي chat_id/user_id من
        العميل يُهمَل. النجاح لا يُعلَن إلا بعد تأكيد تيليجرام للإرسال.
        """
        try:
            payload = request.get_json(silent=True)
        except HTTPException:
            payload = None
        if not isinstance(payload, dict):
            return _error("invalid_body", 400)

        raw_video_id = payload.get("video_id")
        if isinstance(raw_video_id, str) and raw_video_id.strip().isdigit():
            raw_video_id = int(raw_video_id.strip())
        if (not isinstance(raw_video_id, int) or isinstance(raw_video_id, bool)
                or raw_video_id <= 0):
            return _error("invalid_video_id", 400)
        video_id = raw_video_id

        request_id = payload.get("request_id")
        if request_id is None:
            request_id = ""
        if not isinstance(request_id, str):
            return _error("invalid_request_id", 400)
        request_id = request_id.strip()
        if len(request_id) > MAX_REQUEST_ID_LENGTH or \
                not re.fullmatch(r"[A-Za-z0-9\-_.]*", request_id):
            return _error("invalid_request_id", 400)

        # الهوية من التوقيع فقط — يرفض المفقود/المزوّر/المنتهي (401)
        user_id, failure = _require_init_data(payload)
        if failure is not None:
            return failure

        try:
            video = _video_for_delivery(video_id)
        except Exception as exc:
            logger.error("Mini App video lookup failed: %s", type(exc).__name__)
            return _error("server_error", 500)
        if not video:
            return _error("not_found", 404)
        if _no_delivery_source(video):
            return _error("video_unavailable", 409)

        # البوت يُمرَّر من تسجيل webhook؛ غيابه فشل صريح لا نجاح وهمي
        if bot is None:
            logger.error("Mini App open-video unavailable: no bot registered")
            return _error("delivery_unavailable", 503)

        subscribed, failure = _subscription_ok(bot, user_id)
        if not subscribed:
            return failure

        now = _now()
        verdict, _refresh = _reserve_send(user_id, video_id, request_id, now)
        if verdict == "duplicate":
            return _json({"ok": True, "duplicate": True, "video_id": video_id}, cache=False)
        if verdict in ("in_flight", "cooldown"):
            return _error("too_many_requests", 429)

        sent = False
        try:
            caption = _html_caption(_title_for(video))
            sent = bool(_deliver(bot, user_id, video, caption))
        except Exception as exc:  # noqa: BLE001
            logger.error("Mini App delivery failed: %s", type(exc).__name__)
            sent = False
        finally:
            finished = _now()
            _release_send(user_id, video_id, sent, finished)

        if not sent:
            return _error("delivery_unavailable", 502)
        if _claim_metrics(user_id, video_id, finished):
            _record_delivery(user_id, video_id)
        logger.info("Mini App delivered video %s to its authenticated user", video_id)
        return _json({"ok": True, "video_id": video_id}, cache=False)

    @app.route(f"{URL_PREFIX}/thumb/<int:video_id>", methods=["GET"])
    @_read_only
    def miniapp_thumb(video_id):
        if video_id <= 0:
            return _text_error(404)
        file_id = _thumbnail_file_id(video_id)
        if not file_id:
            return _text_error(404)
        response = redirect(thumbnail_endpoint(file_id), code=302)
        # لا يصل file_id إلى العميل ولا إلى وسائط التخزين
        response.headers["Cache-Control"] = API_CACHE_CONTROL
        return response

    logger.info("✅ Mini App registered under %s (page, library, categories, video, favorite, "
                "open-video, thumb; delivery %s)", URL_PREFIX,
                "enabled" if bot is not None else "DISABLED (no bot)")
    return True
