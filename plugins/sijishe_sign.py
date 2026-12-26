#!/usr/bin/env python3
import os
import re
import sys
import json
import time
import smtplib
import email.utils
import html as _html
from pathlib import Path
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText

import requests

# 通用时间工具统一由 core 提供(此处保留导入以兼容旧调用)
from core.timeutil import BEIJING_TZ, beijing_now, beijing_today_str, extract_sign_page_date
import plugins.sijishe_cf as sjs_cf

# ============ 配置 ============

# 配置文件路径(仓库根目录,与 workflow cache 保持一致)
ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR
CONFIG_FILE = CONFIG_DIR / "sijishe_config.json"
LOG_FILE = CONFIG_DIR / "sijishe_sign.log"
# 签到结果缓存(当日最近一次结果,供手动调试邮件使用;env 模式下亦落盘以便 workflow 缓存)
CACHE_FILE = CONFIG_DIR / "sijishe_cache.json"

# 日志级别
LOG_LEVELS = {"DEBUG": 0, "INFO": 1, "OK": 2, "WARN": 3, "ERROR": 4}
LOG_LEVEL_ICONS = {"DEBUG": "🔍", "INFO": "ℹ️", "OK": "✅", "WARN": "⚠️", "ERROR": "❌"}

# 签到页面路径
SIGN_PAGE = "/k_misign-sign.html"
SIGN_API = "/plugin.php"
MISC_API = "/plugin.php?id=k_misign:misc&operation=magics"
# 服务器响应 Date 与北京时间一致(签到页显示每日 00:00 更新),以北京时间当天作为页面日期
SIGN_PAGE_DATE_BEIJING = True

# Cloudflare 挑战特征(页面被 CF JS 挑战拦截时含这些标记)
CF_MARKERS = ("__cf_chl", "challenge-platform", "cf_chl_opt", "__cfRLUnblockHandlers")

# 最终状态:以"签到成功 + 连续签到达成"为唯一成功标准
SIGN_FINAL_SUCCESS = "success"      # 签到成功且连续签到正常(含 Cookie 兜底签到成功)
SIGN_FINAL_BREAK = "break"          # 已签到但断签未补(连续签到受损)
SIGN_FINAL_FAILED = "failed"        # 签到动作失败

# ============ 域名管理（基于配置文件）============

# 优选域名有效期（秒）：7 天
PREFERRED_DOMAIN_TTL = 7 * 24 * 3600


def load_domains_from_config():
    """加载域名列表:env 模式来自 SJS_DOMAINS;本地模式来自配置文件。无配置则返回空列表"""
    cfg = load_config()
    cfg = ensure_config(cfg)
    return cfg.get("domains", [])


def save_domains_to_config(domains):
    """将域名列表写入配置文件"""
    cfg = load_config()
    cfg = ensure_config(cfg)
    cfg["domains"] = domains
    save_config(cfg)
    log(f"域名列表已更新: {len(domains)} 个域名", "DEBUG")


# 域名自动探寻来源:论坛首页中提取的镜像域名关键词模式
DOMAIN_HINT_PATTERNS = [
    # 形如 "地址: example.net" 或 "备用: xxx.com"
    r'(?:地址|域名|备用|入口|镜像)\s*[:：]\s*([a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,})',
    # 形如 https://example.net 的链接
    r'https?://([a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,})',
]
# 域名自动探寻时排除的干扰项(图片 CDN、非论坛站点等)
DOMAIN_HINT_BLACKLIST = {
    "urlimage.cc", "comsenz.com", "t.me", "47447.net",
    "www.comsenz.com", "xsijishe.com",
}


def _looks_like_forum(domain):
    """访问域名首页,检查是否具备 Discuz 论坛特征(用于过滤外链/非论坛域名)"""
    try:
        resp = _cf_request(
            "GET", domain, f"https://{domain}/",
            headers={"User-Agent": get_common_headers()["User-Agent"]},
        )
        if resp.status_code != 200:
            return False
        low = resp.text.lower()
        return any(m in low for m in ("formhash", "k_misign", "forum.php", "discuz"))
    except requests.RequestException:
        return False


def discover_domains(seed_domains=None):
    """
    自动探寻可用的镜像分流域名
    策略:
      1. 以 seed_domains（通常来自 GitHub Variables）为种子
      2. 抓取任一可达论坛首页，提取镜像域名线索，与种子合并去重
      3. 延迟探测，仅保留可访问的域名，更新配置文件
    返回最终的域名列表
    """
    seed = [d.strip() for d in (seed_domains or []) if d.strip()]
    if not seed:
        seed = load_domains_from_config()
    if not seed:
        log("域名自动探寻: 未配置种子域名 (SJS_DOMAINS)，无法探寻", "ERROR")
        return []

    # 1) 抓取种子域名首页，收集镜像域名线索
    hints = set(seed)
    fetched = False
    for domain in seed:
        try:
            resp = _cf_request(
                "GET", domain, f"https://{domain}/",
                headers={"User-Agent": get_common_headers()["User-Agent"]},
            )
            if resp.status_code != 200:
                continue
            fetched = True
            for pat in DOMAIN_HINT_PATTERNS:
                for m in re.finditer(pat, resp.text):
                    cand = m.group(1).strip().lower().rstrip("/")
                    # 去掉可能带路径的部分（如 urlimage.cc/attachments/...）
                    if "/" in cand:
                        cand = cand.split("/")[0]
                    if re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}", cand) \
                            and cand not in DOMAIN_HINT_BLACKLIST:
                        hints.add(cand)
            break  # 抓到一个可用首页即可
        except requests.RequestException:
            continue
    if not fetched:
        log("域名自动探寻: 种子域名均不可达，保留原列表", "WARN")
        return seed

    # 2) 延迟探测 + 论坛特征验证，仅保留可访问且像论坛的域名
    #    种子域名信任原列表；新探寻到的域名需具备 Discuz 特征，避免混入外链
    live = []
    for domain in sorted(hints):
        _, status = test_latency(domain, timeout=4)
        if not (status and status < 500):
            continue
        if domain in seed or _looks_like_forum(domain):
            live.append(domain)
    if not live:
        log("域名自动探寻: 探测后无可用域名，保留种子列表", "WARN")
        return seed

    # 3) 更新配置
    log(f"域名自动探寻: 发现 {len(hints)} 个候选，可用 {len(live)} 个", "OK")
    save_domains_to_config(live)
    return live


# ============ 签到状态缓存 ============

# 签到状态常量
SIGN_STATE_NONE = "none"            # 未执行过签到
SIGN_STATE_SIGNED = "signed"        # 今日签到成功
SIGN_STATE_MAKEUP = "makeup"        # 执行了补签
SIGN_STATE_ALREADY = "already"      # 今日已签到（非本次操作）
SIGN_STATE_FAILED = "failed"        # 签到失败


def load_last_sign_state():
    """读取上次签到状态缓存"""
    cfg = load_config()
    cfg = ensure_config(cfg)
    return cfg.get("last_sign", {})


def save_last_sign_state(state: str):
    """写入本次签到状态缓存"""
    cfg = load_config()
    cfg = ensure_config(cfg)
    cfg["last_sign"] = {
        "state": state,
        "date": str(beijing_now().date()),
    }
    save_config(cfg)


def load_sign_cache():
    """读取当日签到结果缓存(统一实现见 core.storage)"""
    from core.storage import load_sign_cache as _impl
    return _impl()


def save_sign_cache(state: str, result: str, report: str, domains=None):
    """保存当日签到结果缓存(统一实现见 core.storage)"""
    from core.storage import save_sign_cache as _impl
    return _impl(state, result, report, domains, logger=log)


def get_preferred_domain():
    """获取有效的优选域名，过期返回 None"""
    cfg = load_config()
    cfg = ensure_config(cfg)
    domain = cfg.get("preferred_domain", "")
    ts = cfg.get("preferred_domain_ts", 0)
    if domain and ts and (time.time() - ts) < PREFERRED_DOMAIN_TTL:
        return domain
    return None


def set_preferred_domain(domain):
    """将优选域名写入配置文件，记录时间戳"""
    cfg = load_config()
    cfg = ensure_config(cfg)
    cfg["preferred_domain"] = domain
    cfg["preferred_domain_ts"] = time.time()
    save_config(cfg)
    log(f"优选域名已记录: {domain}", "DEBUG")


# 邮件默认配置（可被配置文件覆盖）
DEFAULT_MAIL_CONFIG = {
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "smtp_ssl": True,
    "sender": "",
    "password": "",
    "receivers": [],
}

# ============ 日志模块 ============


def log(msg, level="INFO", end="\n"):
    """统一日志输出：GitHub Actions 环境变量模式仅输出控制台；本地模式同时写文件"""
    icon = LOG_LEVEL_ICONS.get(level, "")
    timestamp = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] [{level}] {icon} {msg}"

    # 控制台输出
    print(f"{icon} {msg}", end=end)

    # 文件输出（带完整时间戳）——env 模式下不落盘，仅随 Actions 控制台输出
    if is_env_mode():
        return
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def log_separator(title=None):
    """输出分隔线"""
    if title:
        sep = f"\n{'=' * 55}\n  {title}\n{'=' * 55}"
    else:
        sep = "-" * 55
    print(sep)
    if is_env_mode():
        return
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(sep + "\n")
    except OSError:
        pass


# ============ 配置管理 ============

# GitHub Actions Secrets / Variables 环境变量前缀
ENV_PREFIX = "SJS_"


def is_env_mode():
    """是否运行在 GitHub Actions 环境变量配置模式(检测到 SJS_* 环境变量)"""
    return any(k.startswith(ENV_PREFIX) for k in os.environ)


def load_config_from_env():
    """从 GitHub Actions Secrets / Variables 环境变量构建配置(内存,不落盘)"""
    def _env(name, default=""):
        # GitHub Actions 未设置 Variable 时会注入空字符串,按默认值处理
        return os.environ.get(ENV_PREFIX + name, default) or default

    return {
        "cookie": _env("COOKIE"),
        "account": {
            "username": _env("USERNAME"),
            "password": _env("PASSWORD"),
        },
        "email": {
            "smtp_host": _env("SMTP_HOST", "smtp.qq.com"),
            "smtp_port": int(_env("SMTP_PORT", "465") or 465),
            "smtp_ssl": _env("SMTP_SSL", "true").lower() in ("true", "1", "yes"),
            "sender": _env("SMTP_SENDER"),
            "password": _env("SMTP_PASSWORD"),
            "receivers": [r.strip() for r in _env("SMTP_RECEIVERS").split(",") if r.strip()],
        },
        "domains": [d.strip() for d in _env("DOMAINS").split(",") if d.strip()],
        "auto_buy_makeup_card": _env("AUTO_BUY_MAKEUP_CARD", "true").lower() in ("true", "1", "yes"),
        "max_buy_makeup_cards": max(0, int(_env("MAX_BUY_MAKEUP_CARDS", "10") or 10)),
        "preferred_domain": "",
        "preferred_domain_ts": 0,
        "last_sign": {"state": SIGN_STATE_NONE, "date": ""},
    }


def load_config():
    """加载配置:环境变量模式(GitHub Actions)直接由 env 构建;否则读本地文件"""
    if is_env_mode():
        return load_config_from_env()
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            log("配置文件损坏，使用默认配置", "WARN")
    return {"cookie": "", "email": dict(DEFAULT_MAIL_CONFIG)}


def save_config(cfg):
    """保存配置:环境变量模式下不落盘(GitHub Actions 每次运行全新环境)"""
    if is_env_mode():
        return
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass
    log("配置已保存", "OK")


def ensure_config(cfg):
    """确保配置文件包含所有必需字段"""
    changed = False
    if "cookie" not in cfg:
        cfg["cookie"] = ""
        changed = True
    if "email" not in cfg:
        cfg["email"] = dict(DEFAULT_MAIL_CONFIG)
        changed = True
    else:
        for k, v in DEFAULT_MAIL_CONFIG.items():
            if k not in cfg["email"]:
                cfg["email"][k] = v
                changed = True
    if "domains" not in cfg:
        cfg["domains"] = []
        changed = True
    if "auto_buy_makeup_card" not in cfg:
        cfg["auto_buy_makeup_card"] = True
        changed = True
    if "max_buy_makeup_cards" not in cfg:
        cfg["max_buy_makeup_cards"] = 10
        changed = True
    if "preferred_domain" not in cfg:
        cfg["preferred_domain"] = ""
        changed = True
    if "account" not in cfg:
        cfg["account"] = {"username": "", "password": ""}
        changed = True
    if changed:
        save_config(cfg)
    return cfg


def read_multiline(prompt="请输入（多行输入，空行结束）:"):
    """读取多行输入，直到空行或 EOF"""
    print(prompt)
    print("  (直接按 Enter 跳过)")
    print("-" * 50)
    lines = []
    try:
        while True:
            line = input()
            # 首次输入即为空 → 直接跳过
            if line.strip() == "" and not lines:
                return ""
            # 后续输入遇到空行 → 结束
            if line.strip() == "" and lines:
                break
            lines.append(line)
    except EOFError:
        pass
    return " ".join(lines).strip()


def update_cookie_interactive(cfg):
    """交互式更新 Cookie"""
    log("请输入 Cookie (登录论坛后，从浏览器开发者工具复制):", "INFO")
    log("  提示: F12 -> 应用/Application -> Cookies -> 复制完整 Cookie 字符串", "INFO")
    cookie_str = read_multiline()
    if not cookie_str:
        log("Cookie 不能为空！", "ERROR")
        return False
    cfg["cookie"] = cookie_str
    save_config(cfg)
    log("Cookie 已保存", "OK")
    return True


def delete_cookie(cfg):
    """删除 Cookie"""
    if not cfg.get("cookie"):
        log("当前没有保存的 Cookie", "WARN")
        return False
    cfg["cookie"] = ""
    save_config(cfg)
    log("Cookie 已删除", "OK")
    return True


def verify_saved_cookie(cfg):
    """验证已保存的 Cookie 是否有效"""
    cookie_str = cfg.get("cookie", "")
    if not cookie_str:
        log("未找到已保存的 Cookie，请先添加", "WARN")
        return False

    cookies = parse_cookie(cookie_str)
    has_auth = any("auth" in k for k in cookies)
    has_saltkey = any("saltkey" in k for k in cookies)
    log(f"Cookie 字段: auth={has_auth}, saltkey={has_saltkey}", "DEBUG")

    if not has_auth or not has_saltkey:
        log("Cookie 缺少关键字段 (auth/saltkey)，可能已失效", "WARN")

    log("正在测试域名延迟...", "INFO")
    domain = pick_fastest_domain()
    if not domain:
        return False

    log(f"正在验证 Cookie (域名: {domain})...", "INFO")
    valid, info = verify_cookie(domain, cookies)
    if valid:
        log(f"Cookie 有效 (用户: {info})", "OK")
        return True
    else:
        log(f"Cookie 无效: {info}", "ERROR")
        return False


def update_email_interactive(cfg):
    """交互式更新邮件配置"""
    log("请输入邮件配置（留空跳过）：", "INFO")
    smtp_host = input(f"  SMTP 服务器 [{cfg['email']['smtp_host']}]: ").strip()
    if smtp_host:
        cfg["email"]["smtp_host"] = smtp_host

    port_str = input(f"  SMTP 端口 [{cfg['email']['smtp_port']}]: ").strip()
    if port_str:
        cfg["email"]["smtp_port"] = int(port_str)

    ssl_str = input(f"  SSL (yes/no) [{'yes' if cfg['email']['smtp_ssl'] else 'no'}]: ").strip().lower()
    if ssl_str in ("yes", "y"):
        cfg["email"]["smtp_ssl"] = True
    elif ssl_str in ("no", "n"):
        cfg["email"]["smtp_ssl"] = False

    sender = input(f"  发件邮箱 [{cfg['email']['sender']}]: ").strip()
    if sender:
        cfg["email"]["sender"] = sender

    pwd_mask = cfg['email']['password'][:4] + "****" if cfg['email']['password'] else ""
    pwd = input(f"  SMTP 授权码 [{pwd_mask}]: ").strip()
    if pwd:
        cfg["email"]["password"] = pwd

    recv_str = input(f"  收件邮箱 (多个用逗号分隔) [{','.join(cfg['email']['receivers'])}]: ").strip()
    if recv_str:
        cfg["email"]["receivers"] = [r.strip() for r in recv_str.split(",")]

    save_config(cfg)
    log("邮件配置已保存", "OK")
    return True


def delete_email(cfg):
    """删除邮件配置"""
    if not cfg.get("email") or not cfg["email"].get("sender"):
        log("当前没有保存的邮件配置", "WARN")
        return False
    cfg["email"] = dict(DEFAULT_MAIL_CONFIG)
    save_config(cfg)
    log("邮件配置已删除", "OK")
    return True


def verify_saved_email(cfg):
    """验证邮件配置：发送一封测试邮件"""
    mail_cfg = cfg.get("email", {})
    sender = mail_cfg.get("sender", "")
    password = mail_cfg.get("password", "")
    receivers = mail_cfg.get("receivers", [])

    if not sender:
        log("未配置发件邮箱", "ERROR")
        return False
    if not password:
        log("未配置 SMTP 授权码", "ERROR")
        return False
    if not receivers:
        log("未配置收件邮箱", "ERROR")
        return False

    log(f"正在测试邮件服务 ({sender} -> {', '.join(receivers)})...", "INFO")
    test_content = (
        f"每日签到 — 邮件服务测试\n"
        f"时间: {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"SMTP: {mail_cfg.get('smtp_host', 'smtp.qq.com')}:{mail_cfg.get('smtp_port', 465)}\n"
        f"此邮件表示邮件服务配置正确，可正常接收签到通知。"
    )
    result = send_mail(cfg, "每日签到 - 邮件测试", test_content)
    if result:
        log("邮件服务正常 ✅", "OK")
    else:
        log("邮件服务异常，请检查配置", "ERROR")
    return result


# ============ 邮件发送(统一由 core.notify 提供) ============


def sanitize_report_for_mail(report):
    from core.notify import sanitize_report_for_mail as _impl
    return _impl(report)


def send_mail(cfg, subject, content):
    from core.notify import send_mail as _impl
    return _impl(cfg, subject, content, logger=log)


# ============ Cookie 管理 ============


def parse_cookie(cookie_str):
    """解析 Cookie 字符串为字典(统一实现见 core.utils)"""
    from core.utils import parse_cookie as _impl
    return _impl(cookie_str)


def get_common_headers():
    """返回通用的请求头(UA 与 CF 挑战通过的浏览器保持一致)"""
    return {
        "User-Agent": sjs_cf.get_active_user_agent() or sjs_cf.DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


# ============ 全局 Session 池(自动过 Cloudflare cookie 挑战) ============
#
# 论坛开启了 Cloudflare cookie 挑战:首次请求返回 403 + Set-Cookie + JS 自重定向,
# 同一 TCP 连接/Session 带上 cookie 重访即放行(实测二次访问必 200)。
# 该挑战 cookie 绑定 Session 连接状态,无法跨独立 requests 调用复用,故为每个域名
# 维护一个长连接 Session,所有请求经此池发出,遇 403 时在同一 Session 内重访。

_domain_sessions = {}          # domain -> requests.Session
_domain_cf_ready = set()       # 已通过挑战预热的域名


def get_domain_session(domain, cookies=None):
    """取域名的共享 Session;首次创建时合并用户 Cookie 并预热过 CF 挑战。

    cookies: 用户会话 Cookie(dict)。每次调用都同步最新值(账号登录后 Cookie 会刷新)。
    """
    session = _domain_sessions.get(domain)
    if session is None:
        session = requests.Session()
        session.headers.update(get_common_headers())
        _domain_sessions[domain] = session

    # 同步用户会话 Cookie(不覆盖 CF 下发的 server_session 等挑战 cookie)
    if cookies:
        for k, v in cookies.items():
            session.cookies.set(k, v)

    # 预热:首次使用时访问签到页触发并消化 CF 挑战(403→同 Session 重访 200)
    if domain not in _domain_cf_ready:
        _warmup_cf(domain, session)
        _domain_cf_ready.add(domain)
    return session


def _warmup_cf(domain, session):
    """预热签到页:403 时用 Playwright 过 CF Managed Challenge 并注入 Cookie/UA"""
    url = f"https://{domain}{SIGN_PAGE}"
    solved_here = False
    for attempt in range(2):
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code == 403 and any(m in resp.text.lower() for m in CF_MARKERS):
                if solved_here:
                    return resp
                solved_here = True
                log(f"CF 挑战 ({domain})，启动 Playwright 求解", "DEBUG")
                ok, err = sjs_cf.solve_for_session(
                    domain, session, force=not sjs_cf.get_solved(domain), logger=log,
                )
                if not ok:
                    log(err, "WARN")
                    return resp
                continue
            return resp
        except requests.RequestException:
            return None
    return None


def _cf_request(method, domain, url, cookies=None, **kwargs):
    """经域名共享 Session 发请求;403 且疑似 CF 挑战时求解后重访一次。

    返回 requests.Response(失败时返回最后一次响应或抛出的异常由调用方处理)。
    """
    session = get_domain_session(domain, cookies)
    req_timeout = kwargs.pop("timeout", 15)
    cf_retried = False
    for attempt in range(2):
        try:
            resp = session.request(method, url, timeout=req_timeout, **kwargs)
            if resp.status_code == 403 and any(m in resp.text.lower() for m in CF_MARKERS):
                if cf_retried:
                    return resp
                cf_retried = True
                log(f"请求遇 CF 挑战 ({domain}),Playwright 求解后重访: {url[:80]}", "DEBUG")
                ok, err = sjs_cf.solve_for_session(domain, session, force=True, logger=log)
                if not ok:
                    log(err, "WARN")
                    return resp
                # cf_clearance 绑定 UA:同步显式传入的 headers,避免用旧 UA 重访
                ua = sjs_cf.get_active_user_agent()
                if ua and isinstance(kwargs.get("headers"), dict):
                    kwargs["headers"] = dict(kwargs["headers"])
                    kwargs["headers"]["User-Agent"] = ua
                continue
            return resp
        except requests.RequestException:
            if attempt == 0:
                continue
            raise
    return resp


def verify_cookie(domain, cookies):
    """
    验证 Cookie 是否有效（能正常访问签到页面）
    返回 (有效, 用户名或提示)
    """
    url = f"https://{domain}{SIGN_PAGE}"
    try:
        resp = _cf_request("GET", domain, url, cookies=cookies, headers=get_common_headers())
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}"

        if "formhash" in resp.text or "k_misign" in resp.text:
            m = re.search(r'<div class="xsj-sign-info">\s*<h2>([^<]+)</h2>', resp.text)
            if m and m.group(1).strip() != "欢迎来到签到中心":
                return True, m.group(1).strip()
            m = re.search(r'<a[^>]*title="([^"]+)"[^>]*>\s*<img[^>]*avatar', resp.text)
            if m:
                return True, m.group(1)
            m = re.search(r'欢迎\s*([^<]+)\s*</', resp.text)
            if m:
                return True, m.group(1).strip()
            return True, "已登录"
        elif "请先登录" in resp.text or "您需要先登录" in resp.text:
            return False, "Cookie 已过期，请重新登录"
        else:
            return False, "无法确认登录状态"
    except requests.RequestException as e:
        return False, f"网络错误: {e}"


# ============ 账号密码登录 ============


def discuz_login(domain, username, password):
    """
    使用账号密码登录论坛 (Discuz!)
    返回 (cookie字符串, 失败原因):
      成功 → (cookie_str, None)
      失败 → (None, 具体原因字符串)
    """
    import html as _html

    # 用共享 Session(已预热过 CF 挑战),登录态 cookie 直接落在该 Session
    session = get_domain_session(domain)

    # 该模板的登录表单由 JS 弹窗动态加载(showWindow('login', href)),
    # 普通 GET 登录页只有触发按钮、无完整表单。优先请求弹窗路径:
    #   member.php?mod=logging&action=login&infloat=yes&handlekey=login&inajax=1&ajaxtarget=fwin_login
    login_urls = [
        f"https://{domain}/member.php?mod=logging&action=login"
        f"&infloat=yes&handlekey=login&inajax=1&ajaxtarget=fwin_login",
        f"https://{domain}/member.php?mod=logging&action=login",
    ]
    form_html = None
    used_url = None
    for url in login_urls:
        # 网络类失败重试一次(2s 间隔),超时/抖动多发生在此环节
        resp = None
        for attempt in range(2):
            try:
                resp = _cf_request("GET", domain, url)
                break
            except requests.RequestException as e:
                log(f"登录页请求失败 ({url}) 第{attempt + 1}次: {e}", "ERROR")
                if attempt == 0:
                    time.sleep(2)
        if resp is None:
            continue
        if resp.status_code != 200:
            if resp.status_code == 403 and any(m in resp.text for m in CF_MARKERS):
                reason = f"登录页被 Cloudflare 挑战拦截 (HTTP 403, {domain})，无法自动登录，需改用 Cookie"
                log(reason, "WARN")
                return None, reason
            log(f"登录页 HTTP {resp.status_code} ({url})", "WARN")
            continue
        if 'name="username"' in resp.text:
            form_html = resp.text
            used_url = url
            break
    if not form_html:
        reason = f"登录页均无法获取登录表单 ({domain})"
        log(reason, "ERROR")
        return None, reason

    # 提取 formhash
    m = re.search(r'name="formhash"\s+value="([a-zA-Z0-9]+)"', form_html)
    if not m:
        if any(mk in form_html for mk in CF_MARKERS):
            reason = f"登录页被 Cloudflare 挑战拦截 ({domain})，未获取到 formhash，需改用 Cookie"
            log(reason, "ERROR")
            return None, reason
        reason = f"登录页未找到 formhash ({domain})"
        log(reason, "ERROR")
        return None, reason
    formhash = m.group(1)

    # 从登录表单 action 提取完整查询串(含 loginhash / handlekey,顺序不定,HTML 实体需反转义)
    m = re.search(r'name="login"[^>]*action="([^"]+)"', form_html, re.IGNORECASE)
    action_query = _html.unescape(m.group(1)) if m else ""
    loginhash_m = re.search(r'loginhash=([a-zA-Z0-9]+)', action_query)
    loginhash = loginhash_m.group(1) if loginhash_m else ""
    handlekey_m = re.search(r'handlekey=([a-zA-Z0-9]+)', action_query)
    handlekey = handlekey_m.group(1) if handlekey_m else "login"

    # POST URL:优先使用表单 action 提取的完整路径(含 handlekey 等参数)
    if action_query.startswith("member.php"):
        post_url = f"https://{domain}/{action_query}"
    else:
        post_url = (
            f"https://{domain}/member.php?mod=logging&action=login&loginsubmit=yes"
            f"&handlekey={handlekey}"
            + (f"&loginhash={loginhash}" if loginhash else "")
        )
    data = {
        "formhash": formhash,
        "referer": f"https://{domain}/",
        "loginfield": "username",
        "username": username,
        # 新版 Discuz 前端直接提交明文密码,不再做 JS MD5
        "password": password,
        "questionid": "0",
        "answer": "",
        "cookietime": "2592000",
    }
    if "&inajax=1" not in post_url:
        post_url += "&inajax=1"
    resp = None
    last_err = ""
    for attempt in range(2):
        try:
            resp = session.post(
                post_url, data=data, timeout=15,
                headers={
                    **get_common_headers(),
                    "Referer": used_url,
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            break
        except requests.RequestException as e:
            last_err = str(e)
            log(f"登录请求失败 ({domain}) 第{attempt + 1}次: {e}", "ERROR")
            if attempt == 0:
                time.sleep(2)
    if resp is None:
        return None, f"登录请求失败: {last_err}"

    # 登录 POST 若遇 CF 挑战(请求未到达论坛),求解后重发一次
    if resp.status_code == 403 and any(m in resp.text for m in CF_MARKERS):
        ok, err = sjs_cf.solve_for_session(domain, session, force=True, logger=log)
        if not ok:
            log(err, "WARN")
        else:
            try:
                resp = session.post(
                    post_url, data=data, timeout=15,
                    headers={
                        **get_common_headers(),
                        "Referer": used_url,
                        "X-Requested-With": "XMLHttpRequest",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
            except requests.RequestException as e:
                return None, f"登录请求失败: {e}"

    # 登录失败提示优先于 auth cookie 检查,及时识别风控限流避免继续重试加重封禁
    if "密码错误次数过多" in resp.text or "分钟后重新登录" in resp.text:
        reason = "登录被限流: 密码错误次数过多，请 15 分钟后重试（停止本次登录尝试）"
        log(reason, "ERROR")
        return None, reason
    if "验证码" in resp.text:
        reason = "登录需要验证码，暂不支持自动登录"
        log(reason, "ERROR")
        return None, reason
    if "密码错误" in resp.text or "用户名不存在" in resp.text:
        reason = "登录失败: 用户名或密码错误"
        log(reason, "ERROR")
        return None, reason

    # 登录成功与否：检查 session 中是否出现 auth cookie
    cookies = session.cookies
    auth_cookie = [c for c in cookies if "auth" in c.name.lower()]
    if not auth_cookie:
        if resp.status_code == 403 and any(m in resp.text for m in CF_MARKERS):
            reason = f"登录被 Cloudflare 挑战拦截 (HTTP 403, {domain})，需改用 Cookie"
            log(reason, "WARN")
        elif "验证码" in resp.text:
            reason = "登录需要验证码，暂不支持自动登录"
            log(reason, "ERROR")
        else:
            reason = f"登录失败 (HTTP {resp.status_code})，未获取到 auth cookie"
            log(reason, "ERROR")
        return None, reason

    cookie_str = "; ".join(f"{c.name}={c.value}" for c in cookies)
    log(f"账号密码登录成功 (用户: {username})", "OK")
    return cookie_str, None


# ============ 域名管理 ============


def test_latency(domain, timeout=5):
    """测试域名的响应延迟"""
    url = f"https://{domain}/"
    start = time.time()
    try:
        resp = _cf_request(
            "GET", domain, url,
            headers={"User-Agent": get_common_headers()["User-Agent"]},
            allow_redirects=False, timeout=timeout,
        )
        elapsed = (time.time() - start) * 1000
        return int(elapsed), resp.status_code
    except requests.RequestException:
        elapsed = (time.time() - start) * 1000
        return int(elapsed), None


def pick_fastest_domain():
    """测试所有域名并返回最快的可用域名，7 天内复用优选域名"""
    # 检查是否有有效期内的优选域名
    preferred = get_preferred_domain()
    if preferred:
        log(f"使用优选域名: {preferred}（7 天有效期内）", "DEBUG")
        return preferred

    domains = load_domains_from_config()  # 从配置文件加载域名列表
    log("正在测试分流域名延迟...", "INFO")
    results = []
    for domain in domains:
        latency, status = test_latency(domain)
        status_str = str(status) if status else "超时"
        log(f"  {domain} -> {latency}ms (HTTP {status_str})", "DEBUG")
        if status and status < 500:
            # 优先权重: HTTP 200 (实际论坛) > 其他 (重定向/拦截)
            priority = 0 if status == 200 else 1
            results.append((priority, latency, domain))

    if not results:
        log("所有域名均不可达！请更新域名列表后重试", "ERROR")
        return None

    # 按优先级排序，同优先级按延迟排序
    results.sort()
    best = results[0][2]
    log(f"优选域名: {best} ({results[0][1]}ms)", "OK")
    # 将优选域名写入配置文件，记录时间戳
    set_preferred_domain(best)
    return best


def try_domains_for_formhash(cookies, preferred=None):
    """依次尝试各域名获取 formhash，返回 (domain, formhash)"""
    domains = load_domains_from_config()  # 从配置文件加载域名列表
    trial_order = list(domains)
    if preferred and preferred in trial_order:
        trial_order.remove(preferred)
        trial_order.insert(0, preferred)

    for domain in trial_order:
        log(f"  尝试 {domain} ...", "DEBUG")
        formhash = get_formhash(domain, cookies)
        if formhash:
            return domain, formhash
    return None, None


# ============ 签到核心功能 ============


def get_formhash(domain, cookies):
    """从签到页面获取 formhash"""
    url = f"https://{domain}{SIGN_PAGE}"
    try:
        resp = _cf_request("GET", domain, url, cookies=cookies, headers=get_common_headers())
    except requests.RequestException as e:
        log(f"请求失败: {e}", "ERROR")
        return None

    if resp.status_code != 200:
        log(f"获取签到页面失败: HTTP {resp.status_code}", "WARN")
        return None

    pattern = r'<input\s+[^>]*name="formhash"[^>]*value="([a-zA-Z0-9]+)"'
    match = re.search(pattern, resp.text, re.IGNORECASE)
    if match:
        return match.group(1)

    url2 = f"https://{domain}/plugin.php?id=k_misign:sign"
    try:
        resp2 = _cf_request("GET", domain, url2, cookies=cookies, headers=get_common_headers())
        if resp2.status_code == 200:
            match2 = re.search(pattern, resp2.text, re.IGNORECASE)
            if match2:
                return match2.group(1)
    except requests.RequestException:
        pass

    return None


def _extract_sign_page_fields(html):
    """解析新版 k_misign 签到页 DOM(兼容旧版隐藏字段)。"""
    fields = {}
    # 新版:<input name="formhash" value="..."> 或 data-sign-token
    m = re.search(r'<input\s+[^>]*name="formhash"[^>]*value="([a-zA-Z0-9]+)"', html, re.IGNORECASE)
    if not m:
        m = re.search(r'<input\s+[^>]*value="([a-zA-Z0-9]+)"[^>]*name="formhash"', html, re.IGNORECASE)
    if m:
        fields["formhash"] = m.group(1)

    # 脸部/卡片中的登录用户名(排除游客占位标题)
    m = re.search(r'<div class="xsj-sign-info">\s*<h2>([^<]+)</h2>', html)
    if m and m.group(1).strip() != "欢迎来到签到中心":
        fields["username"] = m.group(1).strip()
    else:
        m = re.search(r'<a[^>]*title="([^"]+)"[^>]*>\s*<img[^>]*avatar', html)
        if m:
            fields["username"] = m.group(1)

    for src, dst in (
        ("data-sign-lasted", "lxdays"),
        ("data-sign-days", "lxtdays"),
        ("data-sign-mdays", "lxmdays"),
        ("data-sign-today", "todayq"),
        ("data-sign-high", "highestq"),
    ):
        m = re.search(rf'{src}[^>]*>([^<]*)</\w+>', html)
        if m:
            fields[dst] = m.group(1).strip()
    m = re.search(r'<progress\b[^>]*data-sign-progress[^>]*value="([^"]+)"', html)
    if m:
        fields["lxprogress"] = m.group(1).strip()
    m = re.search(r'data-sign-level[^>]*>([^<]+)<', html)
    if m:
        fields["lxlevel"] = m.group(1).strip()
    m = re.search(r'data-sign-hint[^>]*>([^<]+)<', html)
    if m:
        fields["lxhint"] = m.group(1).strip()

    # 个人已签状态仅取 data-sign-action 区域,避开全站统计中的“今日已签”
    action_m = re.search(r'<div class="xsj-sign-action"[^>]*data-sign-action[^>]*>(.*?)</div>', html, re.S)
    fields["personal_action"] = action_m.group(1) if action_m else ""
    fields["raw_already_signed"] = "今日已签" in fields["personal_action"]

    m = re.search(r'<span[^>]*>([^<]*今日已签[^<]*)</span>', fields["personal_action"])
    text = m.group(1) if m else fields["personal_action"]
    rank_m = re.search(r'第\s*(\d+)\s*名', text)
    if rank_m:
        fields["rank"] = rank_m.group(1)
    reward_m = re.search(r'\+\s*(\d+)\s*积分', text)
    if reward_m:
        fields["lxreward"] = reward_m.group(1)

    # 新版签到页无日期,但明确标注“每日 00:00 更新”(北京时间),按北京时间当天采信
    bj_today = beijing_today_str()
    fields["page_date"] = bj_today if SIGN_PAGE_DATE_BEIJING else extract_sign_page_date(html)
    fields["beijing_date"] = bj_today
    accept_undated = os.environ.get("SJS_REVIEW_UNDATED_ACCEPT", "").strip().lower() in ("1", "true", "yes")
    fields["cross_day"] = bool(
        fields["raw_already_signed"] and fields["page_date"] and fields["page_date"] != bj_today
    )
    fields["date_unverified"] = bool(fields["raw_already_signed"] and not fields["page_date"])
    fields["already_signed"] = bool(
        fields["raw_already_signed"]
        and (fields["page_date"] == bj_today or (accept_undated and not fields["page_date"]))
    )
    return fields


def get_sign_info(domain, cookies):
    """
    获取签到信息
    返回 dict: {formhash, already_signed, username, lxdays, lxtdays, lxmdays,
                lxlevel, lxreward, page_date, beijing_date, ...} 或 None
    """
    url = f"https://{domain}{SIGN_PAGE}"
    try:
        resp = _cf_request("GET", domain, url, cookies=cookies, headers=get_common_headers())
    except requests.RequestException as e:
        log(f"获取签到信息失败: {e}", "ERROR")
        return None

    if resp.status_code != 200:
        return None

    info = _extract_sign_page_fields(resp.text)
    info.setdefault("formhash", None)
    info.setdefault("already_signed", False)
    info["server_utc_date"] = ""
    date_hdr = resp.headers.get("Date")
    if date_hdr:
        try:
            info["server_utc_date"] = email.utils.parsedate_to_datetime(date_hdr).date().isoformat()
        except (ValueError, TypeError):
            pass
    return info


def _parse_sign_response(text):
    """解析 k_misign 签到响应(新版 JSON 或旧版 HTML/CDATA)"""
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict):
                code = str(payload.get("code") or "")
                msg = str(payload.get("message") or "")
                signed = payload.get("signed") is True
                if code == "denied":
                    return f"❌ 签到被拒绝: {msg or '请求无效或无签到权限，请刷新后重试'}"
                if code == "already" or ("已签" in msg and signed):
                    return "⏭️ 今日已签到"
                if code == "ok" or (signed and code in ("ok", "success")):
                    reward = payload.get("reward") or 0
                    suffix = f" · +{reward} 积分" if reward else ""
                    return f"✅ 签到成功{suffix}"
                if msg:
                    return f"❌ 签到失败: {msg}"
        except (ValueError, TypeError):
            pass

    if "签到成功" in text or "获得随机奖励" in text:
        return "✅ 签到成功"
    if "今日已签" in text or "已签到" in text:
        return "⏭️ 今日已签到"
    if "请先登录" in text:
        return "❌ Cookie 已过期，请重新登录"
    if "非法字符" in text:
        return "❌ 请求包含非法字符"
    cdata_match = re.search(r'<!\[CDATA\[(.*?)\]\]>', text, re.DOTALL)
    if cdata_match:
        content = cdata_match.group(1).strip()
        if not content:
            return "✅ 签到成功"
        return f"签到结果: {content}"
    return f"未知响应: {text[:200]}"


def do_sign(domain, cookies, formhash):
    """执行签到请求(新版 POST plugin.php?id=k_misign:sign&operation=qiandao)。"""
    url = f"https://{domain}{SIGN_API}?id=k_misign:sign&operation=qiandao"
    referer = f"https://{domain}{SIGN_PAGE}"
    try:
        resp = _cf_request(
            "POST", domain, url, cookies=cookies,
            data={"formhash": formhash},
            headers={
                **get_common_headers(),
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
        )
    except requests.RequestException as e:
        return f"签到请求失败: {e}"
    if resp.status_code == 403:
        detail = "（疑似 Cloudflare 拦截）" if any(m in resp.text for m in CF_MARKERS) else ""
        return f"❌ 签到请求被拦截 (HTTP 403){detail}"
    if resp.status_code != 200:
        return f"签到请求失败: HTTP {resp.status_code}"
    return _parse_sign_response(resp.text)


# ============ 失败分类与最终状态 ============

def classify_sign_result(result: str) -> str:
    """
    对签到结果字符串分类,决定失败后的可重试性:
      success  : 签到成功
      already  : 今日已签(非本次操作)
      retryable: 网络/服务器瞬时失败,值得短时退避重试
      auth     : Cookie 失效,需重新登录后再试
      blocked  : 风控拦截(CF/403),当日大概率无解,重试无意义
      permanent: 参数或资源问题(非法字符/积分不足等),重试无意义
    """
    if "签到成功" in result:
        return "success"
    if "⏭️" in result or "今日已签" in result:
        return "already"
    if result.startswith("签到请求失败"):
        return "retryable"
    if "被拦截" in result or "Cloudflare" in result or "拦截" in result:
        return "blocked"
    if "Cookie 已过期" in result or "请先登录" in result:
        return "auth"
    if "签到被拒绝" in result or "无签到权限" in result or "请刷新后重试" in result:
        # formhash/会话失效导致的 denied,需要重新登录刷新 Cookie 与 formhash
        return "auth"
    if "非法字符" in result:
        return "permanent"
    if result.startswith("未知响应"):
        # 未知响应多为 CDN/CF 抖动:含 CF 特征按风控处理,否则可重试
        return "blocked" if "__cf" in result.lower() else "retryable"
    return "permanent"


def resolve_final_state(sign_result, need_makeup=False, makeup_ok=True):
    """最终状态判定(统一实现见 core.states,此处保留导出兼容)"""
    from core.states import resolve_final_state as _impl
    return _impl(sign_result, need_makeup, makeup_ok)


def summarize_login_failures(errors):
    """
    把各域名登录失败原因压缩为人类可读摘要(域名留待邮件脱敏层打码),
    避免把 HTTPSConnectionPool 等原始异常文本直接展示给用户。
    errors: [(domain, err_str), ...]
    """
    parts = []
    for domain, err in errors:
        if "timed out" in err or "超时" in err:
            label = "超时"
        elif "Cloudflare" in err or "403" in err:
            label = "被拦截(403)"
        elif "被限流" in err:
            label = "被限流(密码错误次数过多，请稍后重试)"
        elif "用户名或密码错误" in err:
            label = "密码错误"
        elif "验证码" in err:
            label = "需要验证码"
        else:
            label = "失败"
        parts.append(f"{domain} {label}")
    return "、".join(parts)


def login_with_account(cfg, domains):
    """
    用账号密码依次尝试各域名登录(内部已含网络重试)。
    返回 (cookie_str or None, [(domain, err), ...])
    """
    account = cfg.get("account", {}) or {}
    username, password = account.get("username", ""), account.get("password", "")
    if not (username and password):
        return None, []
    errors = []
    for d in domains:
        cookie_str, err = discuz_login(d, username, password)
        if cookie_str:
            return cookie_str, errors
        errors.append((d, err))
        # 风控限流/验证码时立即止损,不再换域名重复登录(会加重封禁)
        if err and any(k in err for k in ("被限流", "验证码", "用户名或密码错误")):
            break
    return None, errors


def retry_sign(cfg, domains, cookies, domain=None):
    """
    签到多级重试(基于失败分类):
      retryable : 退避重试最多 3 次(2s/5s/8s), 期间刷新 formhash
      auth      : 有账号密码则重新登录刷新 Cookie 后重签一次
      blocked/permanent: 换其他可取 formhash 的域名重签一次
    返回 (sign_result, used_domain, used_cookies)
    """
    def _fresh_formhash(d):
        return get_formhash(d, cookies)

    if not domain:
        for d in domains:
            if _fresh_formhash(d):
                domain = d
                break
    if not domain:
        return "❌ 无法获取 formhash", None, cookies

    formhash = _fresh_formhash(domain)
    if not formhash:
        return "❌ 无法获取 formhash", domain, cookies

    result = ""
    switched_domain = False
    for attempt in range(3):
        if not formhash:
            formhash = _fresh_formhash(domain)
        if not formhash:
            return "❌ 无法获取 formhash", domain, cookies
        result = do_sign(domain, cookies, formhash)
        cat = classify_sign_result(result)
        if cat in ("success", "already"):
            return result, domain, cookies
        if cat == "retryable":
            log(f"签到网络失败,第 {attempt + 1} 次退避重试: {result}", "WARN")
            time.sleep(2 + 3 * attempt)  # 2s/5s/8s
            formhash = None  # 重试前刷新
            continue
        if cat == "auth":
            log("Cookie 失效,尝试账号密码重新登录后重签", "WARN")
            new_cookie, login_errors = login_with_account(cfg, domains)
            if new_cookie:
                cookies = parse_cookie(new_cookie)
                formhash = None
                continue
            if login_errors and any("被限流" in (e[1] or "") for e in login_errors):
                return f"❌ 签到失败: {login_errors[-1][1]}", domain, cookies
            return result, domain, cookies
        # blocked / permanent:换域名重签一次,仍失败即放弃(重试无意义)
        if not switched_domain:
            alt = next((d for d in domains if d != domain), None)
            if alt:
                log(f"当前域名签到受阻({cat}),切换域名 {alt} 重试", "WARN")
                domain = alt
                formhash = None
                switched_domain = True
                continue
        return result, domain, cookies
    return result, domain, cookies


def _ticket_center_html(domain, cookies):
    """获取新版补签中心 HTML(登录态下包含补签卡表单与最近 30 天漏签列表)。"""
    url = f"https://{domain}{MISC_API}&format=ticket"
    try:
        resp = _cf_request("GET", domain, url, cookies=cookies, headers=get_common_headers())
    except requests.RequestException as e:
        log(f"补签中心请求失败 ({domain}): {e}", "ERROR")
        return None
    if resp.status_code != 200:
        log(f"补签中心返回 HTTP {resp.status_code} ({domain})", "WARN")
        return None
    text = resp.text.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict) and isinstance(payload.get("html"), str):
                return payload["html"]
        except (ValueError, TypeError):
            pass
    return text


def _is_ticket_shortage(text):
    return any(k in text for k in ("道具不足", "补签卡不足", "没有补签卡", "持有 0 张"))


def do_makeup_sign(domain, cookies, formhash, bid):
    """执行补签(新版 k_misign:misc 补签中心表单)。

    bid: 补签卡片标识(如 data-makeup / act=makeup 表单中的日期或 bid)
    返回 (成功: bool, 消息: str)
    """
    center_html = _ticket_center_html(domain, cookies)
    if not center_html:
        return False, "补签失败: 无法获取补签中心"

    # 优先复用补签中心中与 bid 对应的表单 action 与字段
    form_m = re.search(
        rf'<form\b[^>]*data-ticket-form="makeup"[^>]*action="([^"]+)"[^>]*>(.*?)</form>',
        center_html, re.S | re.IGNORECASE,
    )
    if not form_m:
        form_m = re.search(
            rf'<form\b[^>]*action="([^"]*bid={re.escape(str(bid))}[^"]*)"[^>]*>(.*?)</form>',
            center_html, re.S | re.IGNORECASE,
        )
    if form_m:
        action = _html.unescape(form_m.group(1))
        url = action if action.startswith("http") else f"https://{domain}/{action.lstrip('/')}"
        data = {}
        for name, value in re.findall(r'<input\b[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form_m.group(2)):
            data[name] = _html.unescape(value)
        data.setdefault("formhash", formhash)
        data.setdefault("bid", str(bid))
    else:
        url = f"https://{domain}{SIGN_API}?id=k_misign:misc&operation=magics&act=makeup"
        data = {"formhash": formhash, "bid": str(bid)}

    try:
        resp = _cf_request(
            "POST", domain, url, cookies=cookies, data=data,
            headers={
                **get_common_headers(),
                "Referer": f"https://{domain}{MISC_API}",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
        )
    except requests.RequestException as e:
        return False, f"补签请求失败: {e}"

    text = resp.text.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
            msg = str(payload.get("message") or "")
            if payload.get("code") == "ok":
                return True, f"✅ 补签成功{(' (' + msg + ')') if msg else ''}"
            if _is_ticket_shortage(msg):
                return False, "❌ 补签卡不足"
            return False, f"补签失败: {msg or text[:200]}"
        except (ValueError, TypeError):
            pass
    if "操作成功" in text or "补签成功" in text:
        return True, "✅ 补签成功"
    if _is_ticket_shortage(text):
        return False, "❌ 补签卡不足"
    if "积分不足" in text or "余额不足" in text:
        return False, "❌ 积分不足，无法购买补签卡"
    return False, f"补签失败: {text[:200]}"


def buy_makeup_card(domain, cookies, formhash):
    """购买 1 张补签卡(新版 k_misign:misc&act=buy,单价 300 车票)。

    返回 (成功: bool, 消息: str)
    """
    center_html = _ticket_center_html(domain, cookies)
    if not center_html:
        return False, "购买补签卡失败: 无法获取补签中心"
    form_m = re.search(
        r'<form\b[^>]*data-ticket-form="buy"[^>]*action="([^"]+)"[^>]*>(.*?)</form>',
        center_html, re.S | re.IGNORECASE,
    )
    if not form_m:
        return False, "购买补签卡失败: 补签中心未提供购买表单"
    action = _html.unescape(form_m.group(1))
    url = action if action.startswith("http") else f"https://{domain}/{action.lstrip('/')}"
    data = {}
    for name, value in re.findall(r'<input\b[^>]*name="([^"]+)"[^>]*value="([^"]*)"', form_m.group(2)):
        data[name] = _html.unescape(value)
    data.setdefault("formhash", formhash)
    data["num"] = "1"

    try:
        resp = _cf_request(
            "POST", domain, url, cookies=cookies, data=data,
            headers={
                **get_common_headers(),
                "Referer": f"https://{domain}{MISC_API}",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
        )
    except requests.RequestException as e:
        return False, f"购买补签卡请求失败: {e}"

    text = resp.text.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
            msg = str(payload.get("message") or "")
            if payload.get("code") == "ok":
                return True, f"✅ 自动购买补签卡 1 张{(' (' + msg + ')') if msg else ''}"
            if any(k in msg for k in ("积分不足", "余额不足", "车票不足")):
                return False, "❌ 积分不足，无法购买补签卡"
            if any(k in msg for k in ("库存不足", "道具不足")):
                return False, "❌ 补签卡库存不足，无法购买"
            return False, f"购买补签卡失败: {msg or text[:200]}"
        except (ValueError, TypeError):
            pass
    if any(k in text for k in ("购买成功", "成功购买", "已购买")):
        return True, "✅ 自动购买补签卡 1 张"
    if any(k in text for k in ("积分不足", "余额不足", "车票不足")):
        return False, "❌ 积分不足，无法购买补签卡"
    if any(k in text for k in ("库存不足", "道具不足")):
        return False, "❌ 补签卡库存不足，无法购买"
    return False, f"购买补签卡失败: {text[:200]}"


def check_makeup_needed(sign_info):
    """
    检查是否需要补签
    如果连续签到天数 = 1 且总签到天数 > 1，说明断签了，需要补签
    返回 (需要补签: bool, 建议: str)
    """
    if not sign_info:
        return False, "无法获取签到信息"

    if sign_info.get("already_signed"):
        lxdays = sign_info.get("lxdays")
        lxtdays = sign_info.get("lxtdays")
        if lxdays and lxtdays:
            lxdays = int(lxdays)
            lxtdays = int(lxtdays)
            if lxdays == 1 and lxtdays > 1:
                return True, f"连续签到仅 {lxdays} 天，总签到 {lxtdays} 天，可能断签，需要补签"
    return False, "无需补签"


def find_bid_list(domain, cookies):
    """
    获取可补签的日期列表
    从新版补签中心提取补签目标(兼容旧版签到页 bid 链接)
    返回 [(bid, 日期描述), ...] 或 None
    """
    center_html = _ticket_center_html(domain, cookies)
    if center_html:
        # 新版:补签中心表单/链接中的 act=makeup 或 data-makeup
        targets = []
        for m in re.finditer(
            r'<form\b[^>]*data-ticket-form="makeup"[^>]*>(.*?)</form>|<a\b[^>]*href="([^"]*act=makeup[^"]*)"[^>]*>(.*?)</a>',
            center_html, re.S | re.IGNORECASE,
        ):
            block = m.group(0)
            bid_m = re.search(r'(?:bid|day|date)=([0-9-]+)', block)
            bid = bid_m.group(1) if bid_m else ""
            desc_m = re.search(r'>([^<>]*\d{1,2}[-月]\d{1,2}[^<>]*)<', block)
            desc = desc_m.group(1).strip() if desc_m else f"补签 {bid}"
            targets.append((bid, desc))
        if targets:
            log(f"找到 {len(targets)} 个可补签日期 ({domain})", "DEBUG")
            return targets
        log(f"补签中心未找到可补签日期 ({domain})", "INFO")
        return None

    url = f"https://{domain}{SIGN_PAGE}"
    try:
        resp = _cf_request("GET", domain, url, cookies=cookies, headers=get_common_headers())
    except requests.RequestException as e:
        log(f"签到页请求失败 ({domain}): {e}", "ERROR")
        return None

    if resp.status_code != 200:
        log(f"签到页返回 HTTP {resp.status_code} ({domain})", "WARN")
        return None

    # 旧版兼容:签到页中含 bid 参数的链接
    bids = re.findall(r'bid=(\d+)(?:[^>]*>([^<]+))?', resp.text)
    valid = [(b, d.strip() if d.strip() else f"bid={b}") for b, d in bids if b.isdigit() and len(b) >= 4]
    if not valid:
        log(f"签到页未找到可补签的日期 ({domain})", "INFO")
        return None
    log(f"找到 {len(valid)} 个可补签日期 ({domain})", "DEBUG")
    return valid


# ============ 主流程 ============


def cli_commands():
    """处理 CLI 命令，返回 True 表示已处理并退出"""
    if len(sys.argv) < 2:
        return False

    cfg = load_config()
    cfg = ensure_config(cfg)

    cmd = sys.argv[1]

    if cmd == "--update-cookie":
        log_separator("更新 Cookie")
        update_cookie_interactive(cfg)
        return True

    if cmd == "--verify-cookie":
        log_separator("验证 Cookie")
        verify_saved_cookie(cfg)
        return True

    if cmd == "--delete-cookie":
        log_separator("删除 Cookie")
        delete_cookie(cfg)
        return True

    if cmd == "--update-email":
        log_separator("配置邮箱")
        update_email_interactive(cfg)
        return True

    if cmd == "--verify-email":
        log_separator("验证邮箱")
        verify_saved_email(cfg)
        return True

    if cmd == "--delete-email":
        log_separator("删除邮箱")
        delete_email(cfg)
        return True

    if cmd == "--menu":
        show_menu()
        return True

    log(f"未知参数: {cmd}", "ERROR")
    log("用法: python -m entry.sijishe_api [--menu | --update-cookie | --verify-cookie | --delete-cookie | --update-email | --verify-email | --delete-email]", "INFO")
    return True


def show_menu():
    """交互式菜单"""
    cfg = load_config()
    cfg = ensure_config(cfg)

    while True:
        print()
        print("=" * 55)
        print("  Discuz 论坛每日签到")
        print(f"  {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("=" * 55)
        print()
        print("  请选择操作:")
        print()
        print("    1. 自动签到")
        cookie_status = "已配置" if cfg.get("cookie") else "未配置"
        print(f"    2. 添加/更新 Cookie  [当前: {cookie_status}]")
        print(f"    3. 验证 Cookie")
        print(f"    4. 删除 Cookie")
        email_status = "已配置" if cfg.get("email", {}).get("sender") else "未配置"
        print(f"    5. 配置邮箱        [当前: {email_status}]")
        print(f"    6. 验证邮箱")
        print(f"    7. 删除邮箱")
        print("    0. 退出")
        print()
        print("=" * 55)

        choice = input("请输入数字 (0-7): ").strip()

        if choice == "1":
            print()
            main()
            input("\n按 Enter 键返回菜单...")

        elif choice == "2":
            log_separator("添加/更新 Cookie")
            update_cookie_interactive(cfg)
            cfg = load_config()
            cfg = ensure_config(cfg)
            input("\n按 Enter 键返回菜单...")

        elif choice == "3":
            log_separator("验证 Cookie")
            verify_saved_cookie(cfg)
            input("\n按 Enter 键返回菜单...")

        elif choice == "4":
            log_separator("删除 Cookie")
            delete_cookie(cfg)
            cfg = load_config()
            cfg = ensure_config(cfg)
            input("\n按 Enter 键返回菜单...")

        elif choice == "5":
            log_separator("配置邮箱")
            update_email_interactive(cfg)
            cfg = load_config()
            cfg = ensure_config(cfg)
            input("\n按 Enter 键返回菜单...")

        elif choice == "6":
            log_separator("验证邮箱")
            verify_saved_email(cfg)
            input("\n按 Enter 键返回菜单...")

        elif choice == "7":
            log_separator("删除邮箱")
            delete_email(cfg)
            cfg = load_config()
            cfg = ensure_config(cfg)
            input("\n按 Enter 键返回菜单...")

        elif choice == "0":
            print("再见！")
            break

        else:
            print("无效输入，请重新选择")


def main():
    log_separator(f"每日签到 - {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")

    # ---------- 加载配置 ----------
    cfg = load_config()
    cfg = ensure_config(cfg)

    # ---------- 认证：账号密码优先，Cookie 兜底 ----------
    cookie_str = cfg.get("cookie", "")
    account = cfg.get("account", {}) or {}
    username = account.get("username", "")
    password = account.get("password", "")

    if username and password:
        log("检测到账号密码，优先尝试登录刷新 Cookie...", "INFO")
        login_domain = get_preferred_domain()
        if not login_domain:
            domains = load_domains_from_config()
            login_domain = domains[0] if domains else None
        if login_domain:
            new_cookie, login_err = discuz_login(login_domain, username, password)
        else:
            new_cookie, login_err = None, "无可用域名"
        if new_cookie:
            cookie_str = new_cookie
            cfg["cookie"] = new_cookie
            save_config(cfg)
        else:
            log(f"账号密码登录失败({login_err})，回退使用已保存的 Cookie", "WARN")

    if not cookie_str:
        log("首次运行，请先配置 Cookie 或账号密码", "INFO")
        if not update_cookie_interactive(cfg):
            return
        cookie_str = cfg["cookie"]

    cookies = parse_cookie(cookie_str)

    has_auth = any("auth" in k for k in cookies)
    has_saltkey = any("saltkey" in k for k in cookies)
    if not has_auth:
        log("Cookie 中未找到 auth 字段，可能无法正常登录", "WARN")
    if not has_saltkey:
        log("Cookie 中未找到 saltkey 字段", "WARN")

    # ---------- 优选域名 ----------
    domain = pick_fastest_domain()
    if not domain:
        return

    # ---------- 验证 Cookie 有效性（支持即时更新） ----------
    username = None
    for cookie_retry in range(3):
        log("正在验证 Cookie 有效性...", "INFO")
        valid, user_info = verify_cookie(domain, cookies)
        if valid:
            log(f"Cookie 有效 (用户: {user_info})", "OK")
            username = user_info
            break
        log(f"Cookie 无效: {user_info}", "ERROR")
        if cookie_retry < 2:
            log(f"请打开 https://{domain} 在浏览器中登录论坛，然后复制新 Cookie 粘贴到下方：", "INFO")
            log("提示: F12 -> 应用/Application -> Cookies -> 复制完整 Cookie 字符串", "INFO")
            log("直接按 Enter 跳过可继续使用旧 Cookie 尝试签到", "INFO")
            new_cookie = read_multiline()
            if new_cookie:
                cfg["cookie"] = new_cookie
                save_config(cfg)
                cookie_str = new_cookie
                cookies = parse_cookie(cookie_str)
                log("Cookie 已更新并保存", "OK")
                continue
            else:
                log("已跳过 Cookie 更新，将使用旧 Cookie 继续尝试签到", "WARN")
                break
    if not valid:
        log("Cookie 已过期，但仍尝试使用旧 Cookie 进行签到（可能失败）", "WARN")

    # ---------- 获取签到信息 ----------
    log("正在获取签到信息...", "INFO")
    sign_info = get_sign_info(domain, cookies)
    if not sign_info or not sign_info.get("formhash"):
        log("当前域名获取失败，尝试其他域名...", "INFO")
        new_domain, new_formhash = try_domains_for_formhash(cookies, preferred=domain)
        if new_domain and new_formhash:
            domain = new_domain
            sign_info = get_sign_info(domain, cookies)
        else:
            log("所有域名均无法获取签到信息", "ERROR")
            return

    formhash = sign_info.get("formhash")
    log(f"formhash: {formhash}", "DEBUG")

    if sign_info.get("lxdays"):
        log(f"连续签到: {sign_info['lxdays']} 天", "INFO")
    if sign_info.get("lxtdays"):
        log(f"总签到: {sign_info['lxtdays']} 天", "INFO")
    if sign_info.get("lxlevel"):
        log(f"签到等级: Lv.{sign_info['lxlevel']}", "INFO")
    if sign_info.get("lxreward"):
        log(f"签到奖励: {sign_info['lxreward']}", "INFO")

    # ---------- 收集报告 ----------
    report_lines = []
    report_lines.append(f"每日签到报告")
    report_lines.append(f"时间: {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")
    if username:
        report_lines.append(f"账户名: {username}")
    report_lines.append(f"签到域名: {domain}")
    if sign_info.get("lxdays"):
        report_lines.append(f"连续签到: {sign_info['lxdays']} 天")
    if sign_info.get("lxtdays"):
        report_lines.append(f"累计签到: {sign_info['lxtdays']} 天")
    if sign_info.get("lxlevel"):
        report_lines.append(f"签到等级: Lv.{sign_info['lxlevel']}")
    if sign_info.get("lxreward"):
        report_lines.append(f"签到奖励: {sign_info['lxreward']}")
    report_lines.append("-" * 30)

    # ---------- 补签循环验证 ----------
    need_makeup, makeup_reason = check_makeup_needed(sign_info)
    makeup_total = 0
    auto_buy = bool(cfg.get("auto_buy_makeup_card", True))
    max_buy = max(0, int(cfg.get("max_buy_makeup_cards", 1) or 0))
    buy_count = 0
    if need_makeup:
        log(f"检测到可能需要补签: {makeup_reason}", "INFO")

        max_rounds = 30
        for round_i in range(1, max_rounds + 1):
            sign_info = get_sign_info(domain, cookies)
            if not sign_info:
                log("无法获取签到信息，终止补签", "WARN")
                break

            need_makeup, _ = check_makeup_needed(sign_info)
            if not need_makeup:
                if sign_info.get("lxdays"):
                    log(f"连续签到已恢复至 {sign_info['lxdays']} 天，补签完成", "OK")
                    report_lines.append(f"补签操作: 成功补签 {makeup_total} 天 ✅")
                    report_lines.append(f"连续签到: {sign_info['lxdays']} 天")
                break

            if sign_info.get("formhash"):
                formhash = sign_info["formhash"]

            log(f"第 {round_i} 轮补签: 查找可补签日期...", "INFO")
            bids = find_bid_list(domain, cookies)
            if not bids:
                log("未找到可补签的日期，补签结束", "WARN")
                if makeup_total > 0:
                    report_lines.append(f"补签操作: 成功补签 {makeup_total} 天 ✅")
                else:
                    report_lines.append("补签操作: 未找到可补签日期")
                break

            bid, desc = bids[0]
            log(f"补签日期: {desc} (bid={bid})", "INFO")

            ok, msg = do_makeup_sign(domain, cookies, formhash, bid)
            log(msg, "OK" if ok else "ERROR")
            if ok:
                makeup_total += 1
                new_fh = get_formhash(domain, cookies)
                if new_fh:
                    formhash = new_fh
            else:
                if "补签卡不足" in msg and auto_buy and buy_count < max_buy:
                    log(f"{msg}，尝试自动购买补签卡...", "INFO")
                    buy_ok, buy_msg = buy_makeup_card(domain, cookies, formhash)
                    log(buy_msg, "OK" if buy_ok else "ERROR")
                    report_lines.append(f"补签卡购买: {buy_msg}")
                    if buy_ok:
                        buy_count += 1
                        new_fh = get_formhash(domain, cookies)
                        if new_fh:
                            formhash = new_fh
                        ok2, msg2 = do_makeup_sign(domain, cookies, formhash, bid)
                        log(msg2, "OK" if ok2 else "ERROR")
                        if ok2:
                            makeup_total += 1
                            new_fh = get_formhash(domain, cookies)
                            if new_fh:
                                formhash = new_fh
                            continue
                        report_lines.append(f"补签操作: 第 {round_i} 轮失败 - {msg2}")
                        break
                    report_lines.append(f"补签操作: 第 {round_i} 轮失败 - {buy_msg}")
                    break
                report_lines.append(f"补签操作: 第 {round_i} 轮失败 - {msg}")
                if makeup_total > 0:
                    report_lines.insert(-1, f"补签: 成功补签 {makeup_total} 天 ✅")
                break
        else:
            log(f"达到补签上限 {max_rounds} 轮，停止", "WARN")
            if makeup_total > 0:
                report_lines.append(f"补签操作: 成功补签 {makeup_total} 天 ✅")

        sign_info = get_sign_info(domain, cookies)
        if sign_info and sign_info.get("lxdays"):
            report_lines.append(f"连续签到: {sign_info['lxdays']} 天")
        if sign_info and sign_info.get("lxtdays"):
            report_lines.append(f"累计签到: {sign_info['lxtdays']} 天")
    else:
        log(makeup_reason, "INFO")

    # 断签是否已补完(供最终状态判定:成功 = 签到成功 + 连续签到达成)
    makeup_ok = True
    if need_makeup:
        lx_after = int(sign_info.get("lxdays", 0)) if sign_info else 0
        lxt_after = int(sign_info.get("lxtdays", 0)) if sign_info else 0
        makeup_ok = lx_after > 1 or lxt_after <= 1

    # ---------- 执行签到 ----------
    log("正在执行签到...", "INFO")
    sign_result = do_sign(domain, cookies, formhash)
    log(sign_result, "OK" if "✅" in sign_result else "INFO")

    report_lines.append("-" * 30)
    report_lines.append(f"完成时间: {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")

    # ---------- 状态界定 ----------
    # 成功 = 签到成功(含 Cookie 兜底)且连续签到达成(无断签或断签已补)
    # 认证方式不影响结果:账号密码登录失败、Cookie 兜底签到成功同样是"签到成功"
    final_state, conclusion, _action_state = resolve_final_state(sign_result, need_makeup, makeup_ok)
    final_result = conclusion

    # 结论先行:插入报告标题之后,让邮件/控制台第一眼看到是否成功
    report_lines.insert(1, conclusion + "\n")
    report_lines.append(f"结果: {final_result}")
    report_content = "\n".join(report_lines)
    print()  # 空行
    for line in report_lines:
        log(line, "INFO")
    print()

    # ---------- 邮件通知 ----------
    # 成功(success):发送签到成功报告;失败(break/failed):发送失败告警
    email_cfg = cfg.get("email", {}) or {}
    mail_configured = bool(email_cfg.get("sender") and email_cfg.get("password") and email_cfg.get("receivers"))
    if final_state == SIGN_FINAL_SUCCESS:
        if not mail_configured:
            log("邮件通知: 未配置 SMTP，已跳过", "WARN")
        else:
            log("正在发送邮件通知...", "INFO")
            mail_ok = send_mail(
                cfg,
                f"每日签到 - {beijing_now().strftime('%m/%d')}",
                sanitize_report_for_mail(report_content),
            )
            log("邮件通知: 已发送" if mail_ok else "邮件通知: 发送失败（请检查 SMTP 配置/授权码/网络）",
                "OK" if mail_ok else "ERROR")
    else:
        if not mail_configured:
            log("邮件通知: 未配置 SMTP，已跳过（签到失败，请及时处理）", "WARN")
        else:
            log("正在发送失败告警邮件...", "WARN")
            mail_ok = send_mail(
                cfg,
                f"签到失败告警 - {beijing_now().strftime('%m/%d')}",
                sanitize_report_for_mail(report_content),
            )
            log("告警邮件: 已发送" if mail_ok else "告警邮件: 发送失败（请检查 SMTP 配置/授权码/网络）",
                "OK" if mail_ok else "ERROR")

    log(f"签到完成 - {final_result}", "OK" if final_state == SIGN_FINAL_SUCCESS else "ERROR")


if __name__ == "__main__":
    # 先检查是否是 CLI 命令
    if not cli_commands():
        main()