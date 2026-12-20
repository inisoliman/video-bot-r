# handlers/group_settings.py
"""إعدادات سلوك رسائل الجروب المحفوظة في جدول ``bot_settings``.

الافتراضي «مفعّل» حتى يبقى السلوك الحالي كما هو لمن لم يغيّر الإعداد.
قراءة الإعداد لا تُسقط /start: أي فشل في قاعدة البيانات يعيد الافتراضي.
"""

import logging

from db_manager import get_bot_setting, get_bot_setting_strict, set_bot_setting

logger = logging.getLogger(__name__)

GROUP_MENU_AUTODELETE_KEY = 'group_menu_autodelete_enabled'
DEFAULT_GROUP_MENU_AUTODELETE = True

_TRUE_VALUES = {'1', 'true', 'yes', 'on', 'enabled'}
_FALSE_VALUES = {'0', 'false', 'no', 'off', 'disabled'}


def _as_bool(value, default):
    text = str(value).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    return default


def group_menu_autodelete_enabled():
    """هل تُحذف رسائل قائمة الجروب مع الإبقاء على لوحة الرد؟ (افتراضياً نعم)."""
    default = 'true' if DEFAULT_GROUP_MENU_AUTODELETE else 'false'
    try:
        value = get_bot_setting(GROUP_MENU_AUTODELETE_KEY, default)
    except Exception as exc:  # noqa: BLE001 - الإعداد لا يعطّل /start
        logger.warning(
            "Group menu autodelete setting unavailable: %s", type(exc).__name__)
        return DEFAULT_GROUP_MENU_AUTODELETE
    return _as_bool(value, DEFAULT_GROUP_MENU_AUTODELETE)


def group_menu_autodelete_state():
    """ tri-state للعمليات المدمرة: True مفعّل، False متوقف، None غير معروف."""
    default = 'true' if DEFAULT_GROUP_MENU_AUTODELETE else 'false'
    try:
        value = get_bot_setting_strict(GROUP_MENU_AUTODELETE_KEY, default)
    except Exception as exc:  # noqa: BLE001 - نمنع الحذف عند عدم معرفة الإعداد
        logger.warning(
            "Group menu autodelete setting unavailable: %s", type(exc).__name__)
        return None
    if str(value).strip().lower() in _TRUE_VALUES:
        return True
    if str(value).strip().lower() in _FALSE_VALUES:
        return False
    return None


def set_group_menu_autodelete(enabled):
    """حفظ الإعداد؛ True فقط عند تأكيد قاعدة البيانات."""
    try:
        saved = set_bot_setting(
            GROUP_MENU_AUTODELETE_KEY, 'true' if enabled else 'false') is True
        if saved:
            from group_cleanup import update_enabled_cache
            update_enabled_cache(enabled)
        return saved
    except Exception as exc:  # noqa: BLE001 - نبلّغ الفشل بدل إسقاط الرد
        logger.error(
            "Group menu autodelete save failed: %s", type(exc).__name__)
        return False
