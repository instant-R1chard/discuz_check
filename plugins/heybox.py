"""小黑盒(xiaoheihe)每日签到插件。

配置:
  HEYBOX_CK         网页 Cookie 或 App Cookie(自动识别)
  HEYBOX_MODE       auto(默认)/web/app,可强制指定签名模式
  HEYBOX_HKEY_API   (可选)App 模式 hkey 签名服务地址,默认公开服务
  HEYBOX_NATIVE_SIGNER (可选)App 原生签名器:HTTP 服务地址或命令行路径
  HEYBOX_IMEI / HEYBOX_DEVICE_INFO / HEYBOX_OS_VERSION / HEYBOX_VERSION / HEYBOX_BUILD
  HEYBOX_SECURITY_CODE / HEYBOX_SECURITY_VERSION  App 抓包设备与安全参数
  SIGN_SMTP_*       通用邮件配置;未设置时回退 SJS_SMTP_*

网页 Cookie: 浏览器登录 www.xiaoheihe.cn 后导出,需含 pkey/user_pkey 与 x_xhh_tokenid;
本地 Web 签名,无需外部签名服务,适合只读接口;签到需 App 原生签名。
App Cookie: 抓包 App 请求,需含 pkey、x_xhh_tokenid、imei、device_info、os_version、dw;
通过 hkey 服务或原生签名器生成签名。
签到接口: GET /task/sign_v3/sign,状态查询: GET /task/sign_v4/get_sign_state|/task/sign_list/
"""
import os
import time
from datetime import datetime, timedelta

from core.plugin import SignPlugin
from core.timeutil import beijing_now, beijing_today_str, BEIJING_TZ
from plugins.heybox_client import (
    HeyboxClient, sync_server_time_from_api, PATH_SIGN, PATH_STATE_V3, PATH_STATE_V4, PATH_LIST,
    PATH_SIGN_LIST, NATIVE_SIGNER_KEYS,
)


def _smtp_config():
    def _g(name, default=""):
        return os.environ.get("SIGN_" + name) or os.environ.get("SJS_" + name) or default

    return {
        "smtp_host": _g("SMTP_HOST", "smtp.qq.com"),
        "smtp_port": int(_g("SMTP_PORT", "465") or 465),
        "smtp_ssl": _g("SMTP_SSL", "true").lower() in ("true", "1", "yes"),
        "sender": _g("SMTP_SENDER"),
        "password": _g("SMTP_PASSWORD"),
        "receivers": [r.strip() for r in _g("SMTP_RECEIVERS").split(",") if r.strip()],
    }


def _sign_date_from_result(result):
    """优先用接口返回的签到时间戳换算北京时间日期;无时间戳时按北京时间当天判定"""
    for key in ("sign_in_time", "sign_time", "sign_timestamp", "last_sign_time"):
        val = (result or {}).get(key)
        if val and str(val).isdigit():
            ts = int(val)
            if ts > 10 ** 11:  # 毫秒
                ts //= 1000
            try:
                return datetime.fromtimestamp(ts, BEIJING_TZ).date().isoformat()
            except (OverflowError, OSError, ValueError):
                break
    return beijing_today_str()


def _cookie_str(value):
    """兼容 runner 传入的 dict 或原始 Cookie 字符串"""
    if isinstance(value, dict):
        return ";".join(f"{k}={v}" for k, v in value.items())
    return value or ""


class HeyboxPlugin(SignPlugin):
    id = "heybox"
    name = "小黑盒每日签到"
    env_prefix = "HEYBOX"

    def _make_client(self, cfg):
        return HeyboxClient(
            _cookie_str(cfg.get("cookie", "")),
            hkey_api=cfg.get("hkey_api"),
            native_signer=cfg.get("native_signer"),
            mode=cfg.get("mode") or os.environ.get("HEYBOX_MODE", "auto"),
        )

    def load_config(self):
        # 先校准服务器时钟,保证报告时间/北京时间日期复核不受本机时钟偏差影响
        sync_server_time_from_api()
        cookie = os.environ.get("HEYBOX_CK", "")
        # App 抓包设备与安全参数可作为独立 Secrets 注入,也可直接附加在 HEYBOX_CK 中
        extras = ";".join(f"{k}={os.environ['HEYBOX_' + k.upper()]}" for k in NATIVE_SIGNER_KEYS
                          if os.environ.get("HEYBOX_" + k.upper()))
        if extras:
            cookie = (cookie.rstrip("; ") + "; " + extras) if cookie else extras
        return {
            "cookie": cookie,
            "mode": os.environ.get("HEYBOX_MODE", "auto"),
            "hkey_api": os.environ.get("HEYBOX_HKEY_API", ""),
            "native_signer": os.environ.get("HEYBOX_NATIVE_SIGNER", ""),
            "account": {},
            "email": _smtp_config(),
            "domains": ["api.xiaoheihe.cn"],
            "auto_buy_makeup_card": False,
            "max_buy_makeup_cards": 0,
        }

    def discover_domains(self, cfg):
        return ["api.xiaoheihe.cn"]

    def authenticate(self, cfg, domains):
        try:
            client = self._make_client(cfg)
        except Exception as e:
            return {
                "cookie_str": "",
                "auth_source": "未认证",
                "auth_username": "",
                "auth_fallback_reason": f"HEYBOX_CK 配置无效: {e}",
            }
        mode_label = "App 原生签名" if client.native_signer else ("网页 Cookie" if client.mode == "web" else "App Cookie")
        return {
            "cookie_str": cfg.get("cookie", ""),
            "auth_source": f"{mode_label} (heybox_id={client.heybox_id})",
            "auth_username": client.heybox_id,
            "auth_fallback_reason": "",
        }

    def _read_sign_state(self, client):
        """读取签到状态与任务列表,返回标准化签到信息"""
        primary = PATH_STATE_V4 if client.mode == "web" else PATH_STATE_V3
        fallback = PATH_STATE_V3 if client.mode == "web" else PATH_STATE_V4
        state_resp = client.get_json(primary)
        if state_resp.get("status") not in ("ok", "ignore"):
            state_resp = client.get_json(fallback)
        list_resp = client.get_json(PATH_LIST)
        sign_list_resp = client.get_json(PATH_SIGN_LIST)
        state_result = state_resp.get("result") if state_resp.get("status") == "ok" else {}
        state_result = state_result if isinstance(state_result, dict) else {}
        list_result = list_resp.get("result") if list_resp.get("status") == "ok" else {}
        list_result = list_result if isinstance(list_result, dict) else {}
        sign_list_result = sign_list_resp.get("result") if sign_list_resp.get("status") == "ok" else {}
        sign_list_result = sign_list_result if isinstance(sign_list_result, dict) else {}

        # 任务列表中的签到任务状态
        sign_task_finished = False
        for group in list_result.get("task_list") or []:
            if not isinstance(group, dict):
                continue
            for task in group.get("tasks") or []:
                if isinstance(task, dict) and task.get("type") == "sign":
                    if task.get("state") == "finish":
                        sign_task_finished = True
                    break

        # sign_list 给出真实按日签到日历(北京时间 00:00 时间戳),作为日期复核依据
        sign_list = sign_list_result.get("sign_list") or []
        today = beijing_today_str()
        today_signed = None
        for item in sign_list:
            if not isinstance(item, dict) or not str(item.get("date", "")).isdigit():
                continue
            day = datetime.fromtimestamp(int(item["date"]), BEIJING_TZ).date().isoformat()
            if day == today:
                today_signed = bool(item.get("is_sign"))
                break

        state_val = str(state_result.get("state") or "")
        raw_already = sign_task_finished or state_val in ("ok", "ignore") or today_signed is True
        user = list_result.get("user") if isinstance(list_result.get("user"), dict) else {}
        level_info = user.get("level_info") if isinstance(user.get("level_info"), dict) else {}
        streak = state_result.get("sign_in_streak")
        if streak is None:
            sign_task = next(
                (t for g in (list_result.get("task_list") or []) if isinstance(g, dict)
                 for t in (g.get("tasks") or []) if isinstance(t, dict) and t.get("type") == "sign"),
                None,
            )
            streak = (sign_task or {}).get("sign_in_streak")
        coin = state_result.get("sign_in_coin")
        exp = state_result.get("sign_in_exp")
        reward_parts = []
        if coin:
            reward_parts.append(f"+{coin}H币")
        if exp:
            reward_parts.append(f"+{exp}经验")

        info = {
            "formhash": "heybox",  # 小黑盒无 formhash,占位以使通用编排器执行签到
            "raw_already_signed": raw_already,
            "username": str(user.get("username") or user.get("nickname") or "") or client.heybox_id,
            "heybox_id": client.heybox_id,
            "continuous_days": str(streak) if streak not in (None, "") else None,
            "total_days": sum(1 for item in sign_list if isinstance(item, dict) and item.get("is_sign")) or None,
            "level": level_info.get("level") or user.get("level"),
            "reward": " ".join(reward_parts) if reward_parts else None,
            "h_coin": level_info.get("coin") or user.get("battery"),
            "api_status": state_resp.get("status") or list_resp.get("status") or sign_list_resp.get("status") or "error",
            "api_msg": state_resp.get("msg") or list_resp.get("msg") or sign_list_resp.get("msg") or "",
            "today_signed_from_calendar": today_signed,
        }
        page_date = _sign_date_from_result(state_result)
        info["page_date"] = page_date
        info["beijing_date"] = today
        info["cross_day"] = bool(raw_already and page_date != today)
        info["date_unverified"] = False
        info["already_signed"] = bool(raw_already and page_date == today)
        return info

    def get_sign_info(self, domain, cookies):
        return self._read_sign_state(self._make_client({"cookie": cookies}))

    def find_formhash_domain(self, domains, cookies):
        client = self._make_client({"cookie": cookies})
        info = self._read_sign_state(client)
        if info.get("api_status") == "error":
            return None, None
        return "api.xiaoheihe.cn", "heybox"

    def get_formhash(self, domain, cookies):
        return "heybox"

    def do_sign(self, cfg, domains, cookies, domain):
        client = self._make_client({"cookie": cookies})
        resp = client.get_json(PATH_SIGN)
        if resp.get("status") not in ("ok", "ignore"):
            msg = resp.get("msg") or resp.get("status") or "未知错误"
            if client.mode == "web" and (
                "非法" in msg or "重新登录" in msg or resp.get("status") == "relogin"
            ):
                return (
                    "❌ 签到失败: 网页 Cookie 无签到接口权限，需配置 HEYBOX_NATIVE_SIGNER 与 App 抓包参数",
                    "api.xiaoheihe.cn", cookies,
                )
            return f"❌ 签到失败: {msg}", "api.xiaoheihe.cn", cookies
        if str((resp.get("result") or {}).get("state")) == "ignore" or resp.get("status") == "ignore":
            return "⏭️ 今日已签到", "api.xiaoheihe.cn", cookies
        time.sleep(0.8)
        state = self._read_sign_state(client)
        if state.get("already_signed"):
            reward = f"（{state['reward']}）" if state.get("reward") else ""
            return f"✅ 签到成功{reward}", "api.xiaoheihe.cn", cookies
        if state.get("today_signed_from_calendar") is True:
            return "⏭️ 今日已签到", "api.xiaoheihe.cn", cookies
        return "❌ 签到失败: 签到后状态未确认", "api.xiaoheihe.cn", cookies

    def find_makeup_targets(self, domain, cookies):
        return None

    def do_makeup(self, domain, cookies, formhash, bid):
        return False, "小黑盒不支持补签"

    def buy_makeup_card(self, domain, cookies, formhash):
        return False, "小黑盒不支持补签卡购买"

    def need_makeup(self, info):
        return False

    def makeup_recovered(self, info):
        return True

    def save_action_state(self, action_state):
        pass


PLUGIN = HeyboxPlugin()
