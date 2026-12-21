"""通用签到结果缓存(默认沿用 sijishe_cache.json 以兼容现有 workflow cache)。"""
import os
import json
from pathlib import Path

from core.timeutil import beijing_now
from core.states import SIGN_FINAL_BREAK, SIGN_FINAL_FAILED, SIGN_FINAL_SUCCESS


def cache_path():
    return Path(os.environ.get("SIGN_CACHE_FILE") or (Path(__file__).parent.parent / "sijishe_cache.json"))


def load_sign_cache():
    """读取当日签到结果缓存(JSON),不存在或损坏返回 None"""
    path = cache_path()
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def save_sign_cache(state, result, report, domains=None, logger=None):
    """保存当日签到结果缓存;失败不覆盖当日已有成功缓存。"""
    today = str(beijing_now().date())
    old = load_sign_cache()
    if state in (SIGN_FINAL_BREAK, SIGN_FINAL_FAILED) and old and old.get("date") == today \
            and old.get("state") == SIGN_FINAL_SUCCESS:
        if logger:
            logger("签到失败，保留当日已成功的缓存结果", "WARN")
        return
    cache = {
        "date": today,
        "plugin": os.environ.get("SIGN_PLUGIN", "sijishe") or "sijishe",
        "state": state,
        "result": result,
        "report": report,
        "domains": domains or [],
        "saved_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        path = cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except OSError:
        pass
