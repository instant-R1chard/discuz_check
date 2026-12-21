"""通用签到框架核心层。"""
from core.plugin import SignPlugin, get_plugin, load_plugins
from core.runner import SignRunner
from core.timeutil import beijing_now, beijing_today_str, extract_sign_page_date
from core.states import (
    SIGN_FINAL_SUCCESS, SIGN_FINAL_BREAK, SIGN_FINAL_FAILED,
    SIGN_STATE_NONE, SIGN_STATE_SIGNED, SIGN_STATE_MAKEUP,
    SIGN_STATE_ALREADY, SIGN_STATE_FAILED, resolve_final_state,
)

__all__ = [
    "SignPlugin", "SignRunner", "get_plugin", "load_plugins",
    "beijing_now", "beijing_today_str", "extract_sign_page_date",
    "SIGN_FINAL_SUCCESS", "SIGN_FINAL_BREAK", "SIGN_FINAL_FAILED",
    "SIGN_STATE_NONE", "SIGN_STATE_SIGNED", "SIGN_STATE_MAKEUP",
    "SIGN_STATE_ALREADY", "SIGN_STATE_FAILED", "resolve_final_state",
]
