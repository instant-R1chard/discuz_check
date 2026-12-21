"""小黑盒 API 客户端:支持网页 Cookie(本地 Web 签名)与 App Cookie(hkey 服务签名)。

- Web 模式(默认推荐):只需浏览器登录 www.xiaoheihe.cn 后导出的 Cookie,
  用本地算法生成 hkey/_rnd,无需外部签名服务。
- App 模式:需 App 请求 Cookie + 设备字段,通过可配置的 hkey 服务签名。

参考公开实现 yowiv08/heybox 与 foxlesbiao/xiaoheihe-mcp 的协议字段。
"""
import re
import time
import random
import string
import base64
import email.utils
from urllib.parse import urlencode, unquote

import requests

from core.timeutil import set_clock_offset
from plugins.heybox_web_signer import sign_web_request

API_BASE = "https://api.xiaoheihe.cn"
DEFAULT_HKEY_API = "https://heybox-meta-worker.yowiv08.workers.dev/hkey"
APP_UA = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko) Chrome/41.0.2272.118 Safari/537.36 ApiMaxJia/1.0"
APP_REFERER = "http://api.maxjia.com/"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
WEB_ORIGIN = "https://www.xiaoheihe.cn"

PATH_LIST = "/task/list_v2/"
PATH_SIGN = "/task/sign_v3/sign"
PATH_STATE_V3 = "/task/sign_v3/get_sign_state"
PATH_STATE_V4 = "/task/sign_v4/get_sign_state"

APP_PROFILE = {
    "os_type": "Android",
    "x_os_type": "Android",
    "x_client_type": "mobile",
    "x_app": "heybox",
    "time_zone": "Asia/Shanghai",
}
WEB_PROFILE = {
    "os_type": "web",
    "app": "heybox",
    "x_client_type": "weboutapp",
    "x_client_version": "",
    "x_os_type": "Windows",
    "x_app": "heybox",
}
WEB_COOKIE_KEYS = ("x_xhh_tokenid", "pkey", "user_pkey", "user_heybox_id", "heybox_id",
                   "x_xhh_uid", "x_pkey", "x_heybox_id")


def parse_cookie_map(cookie_str):
    """解析分号分隔的 Cookie 字符串,重复关键字段时报错"""
    result = {}
    for raw in (cookie_str or "").split(";"):
        item = raw.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError("小黑盒 Cookie 字段格式错误，应为 name=value")
        key, value = item.split("=", 1)
        key, value = key.strip(), value.strip()
        if key in result:
            raise ValueError(f"小黑盒 Cookie 包含重复字段 {key}")
        result[key] = value
    return result


def decode_pkey_value(pkey):
    """从 pkey / user_pkey 解码出 heybox_id"""
    if not pkey:
        return ""
    try:
        encoded = unquote(pkey)
    except Exception:
        return ""
    compact = encoded.rstrip("_") or encoded
    if not re.fullmatch(r"[A-Za-z0-9+/_-]+={0,2}", compact):
        return ""
    if len(compact.rstrip("=")) % 4 == 1:
        return ""
    padded = compact + "=" * ((4 - len(compact) % 4) % 4)
    try:
        plain = base64.b64decode(padded.replace("-", "+").replace("_", "/")).decode("utf-8")
    except Exception:
        return ""
    m = re.search(r"_(\d{5,})", plain)
    return m.group(1) if m else ""


def decode_pkey_to_user_id(cookie_str):
    """从 Cookie 字符串中的 pkey/user_pkey 解析 heybox_id"""
    fields = parse_cookie_map(cookie_str)
    return decode_pkey_value(fields.get("pkey") or fields.get("user_pkey") or "")


def make_nonce(length=32):
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choice(alphabet) for _ in range(length))


def sync_server_time_from_api(timeout=10):
    """从 API 响应头 Date 校准全局时钟偏移(秒),无需登录态"""
    try:
        resp = requests.get(f"{API_BASE}{PATH_LIST}", timeout=timeout)
        date_hdr = resp.headers.get("Date")
        if date_hdr:
            offset = int(email.utils.parsedate_to_datetime(date_hdr).timestamp()) - int(time.time())
            set_clock_offset(offset)
            return offset
    except (requests.RequestException, ValueError, TypeError, OSError):
        pass
    return 0


class HeyboxClient:
    def __init__(self, cookie_str, hkey_api=None, mode="auto", timeout=15):
        fields = parse_cookie_map(cookie_str)
        self.fields = fields
        self.hkey_api = hkey_api or DEFAULT_HKEY_API
        self.timeout = timeout
        self.runtime = {"version": "", "build": ""}
        self.clock_offset = 0
        self._synced = False

        app_device_keys = ("imei", "device_info", "os_version", "dw")
        app_identity = bool(fields.get("pkey") and fields.get("x_xhh_tokenid"))
        web_identity = bool((fields.get("user_pkey") or fields.get("pkey")) and fields.get("x_xhh_tokenid"))
        if mode == "app":
            self.mode = "app"
        elif mode == "web":
            self.mode = "web"
        else:
            # 带 App 设备字段走 App 模式,否则走网页 Cookie 模式
            self.mode = "app" if (app_identity and all(fields.get(k) for k in app_device_keys)) else "web"

        if self.mode == "app":
            for key in ("pkey", "x_xhh_tokenid", *app_device_keys):
                if not fields.get(key):
                    raise ValueError(f"小黑盒 App Cookie 缺少必需字段 {key}")
            self.app_cookie = f"pkey={fields['pkey']};x_xhh_tokenid={fields['x_xhh_tokenid']}"
        else:
            if not web_identity:
                raise ValueError("小黑盒网页 Cookie 需包含 pkey/user_pkey 与 x_xhh_tokenid")
            self.app_cookie = ";".join(f"{k}={fields[k]}" for k in WEB_COOKIE_KEYS if fields.get(k))

        self.heybox_id = (
            fields.get("user_heybox_id") or fields.get("heybox_id") or ""
        )
        if not str(self.heybox_id).isdigit() or str(self.heybox_id) == "0":
            self.heybox_id = decode_pkey_value(fields.get("pkey") or fields.get("user_pkey") or "")
        if not self.heybox_id:
            raise ValueError("无法从 Cookie 解析 heybox_id，请检查 Cookie 是否完整")
        self.heybox_id = str(self.heybox_id)

    def _headers(self):
        if self.mode == "web":
            return {
                "User-Agent": WEB_UA,
                "Referer": WEB_ORIGIN + "/",
                "Origin": WEB_ORIGIN,
                "Cookie": self.app_cookie,
                "Accept": "application/json, text/plain, */*",
            }
        return {
            "User-Agent": APP_UA,
            "Referer": APP_REFERER,
            "Cookie": self.app_cookie,
            "Accept": "application/json",
        }

    def _request_hkey(self, path, time_sec):
        """App 模式:向签名服务请求 hkey / _rnd / version / build"""
        query = urlencode({
            "mode": "request",
            "path": path,
            "time": str(time_sec),
            "imei": self.fields["imei"],
            "heybox_id": self.heybox_id,
            "os_version": self.fields["os_version"],
        })
        resp = requests.get(f"{self.hkey_api}?{query}", timeout=self.timeout)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != "ok" or not isinstance(payload.get("result"), dict):
            raise RuntimeError(f"hkey 签名服务返回异常: status={payload.get('status')}")
        result = payload["result"]
        for key in ("hkey", "_rnd", "version", "build", "time"):
            if not result.get(key):
                raise RuntimeError(f"hkey 签名服务缺少字段 {key}")
        if str(result["time"]) != str(time_sec):
            raise RuntimeError("hkey 签名服务返回时间与请求时间不一致")
        return result

    def sync_server_time(self):
        """从 API 响应头 Date 校准服务器时间,避免本机时钟偏差导致签名时间校验失败"""
        self.clock_offset = sync_server_time_from_api(self.timeout)
        return self.clock_offset

    def _signed_now(self):
        return int(time.time()) + self.clock_offset

    def _build_query(self, path, extra_query=None):
        extra_query = extra_query or {}
        if self.mode == "web":
            return {
                **WEB_PROFILE,
                "heybox_id": self.heybox_id,
                **extra_query,
                **sign_web_request(path, timestamp=self._signed_now()),
            }
        time_sec = self._signed_now()
        hk = self._request_hkey(path, time_sec)
        self.runtime["version"] = hk["version"]
        self.runtime["build"] = hk["build"]
        query = {
            **extra_query,
            "heybox_id": self.heybox_id,
            "imei": self.fields["imei"],
            "device_info": self.fields["device_info"],
            "nonce": make_nonce(),
            "hkey": hk["hkey"],
            "_rnd": hk["_rnd"],
            **APP_PROFILE,
            "os_version": self.fields["os_version"],
            "dw": self.fields["dw"],
            "version": hk["version"],
            "build": hk["build"],
            "_time": str(hk["time"]),
        }
        if self.fields.get("channel"):
            query["channel"] = self.fields["channel"]
        return query

    def get_json(self, path, extra_query=None, retries=1):
        """用当前模式的签名调用 api.xiaoheihe.cn 的 GET 接口"""
        if not self._synced:
            self.sync_server_time()
            self._synced = True
        paths = path if isinstance(path, (list, tuple)) else [path]
        last_err = None
        for p in paths:
            resynced = False
            for attempt in range(retries + 1):
                try:
                    url = f"{API_BASE}{p}?{urlencode(self._build_query(p, extra_query))}"
                    resp = requests.get(url, headers=self._headers(), timeout=self.timeout)
                    resp.raise_for_status()
                    payload = resp.json()
                    if not resynced and isinstance(payload, dict) and "系统时间不正确" in str(payload.get("msg") or ""):
                        self.sync_server_time()
                        resynced = True
                        continue
                    return payload
                except (requests.RequestException, ValueError, RuntimeError) as e:
                    last_err = e
                    if attempt < retries:
                        time.sleep(1)
        return {"status": "error", "msg": f"请求失败: {last_err}"}
