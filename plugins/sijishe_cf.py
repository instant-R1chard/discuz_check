"""Cloudflare Managed Challenge 求解器(Playwright)。

SJS 镜像已升级为 CF Managed Challenge(HTTP 403 + `cf-mitigated: challenge`),
纯 requests 无法执行 JS 挑战。本模块在**同一进程、同一出口 IP** 下用无头 Chromium
访问签到页等待挑战通过,提取 `cf_clearance` 等 Cookie 与浏览器真实 UA,
供 requests Session 复用。

关键约束:`cf_clearance` 绑定出口 IP + User-Agent,必须让 requests 使用与
浏览器完全一致的 UA,且浏览器与请求必须来自同一个 runner/出口 IP。
"""
import threading
import time

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# cf_clearance 有效期通常 30 分钟,提前 5 分钟刷新
SOLVE_TTL = 25 * 60
CHALLENGE_TITLE_MARKERS = ("just a moment", "attention required", "checking your browser")
CHALLENGE_BODY_MARKERS = (
    "enable javascript and cookies",
    "checking if the site connection is secure",
    "cf-browser-verification",
)

_lock = threading.Lock()
_solved = {}            # domain -> {"cookies": {...}, "user_agent": str, "ts": float}
_active_user_agent = ""


def get_active_user_agent():
    """返回当前已通过 CF 挑战的浏览器 UA(未求解时返回空串)"""
    return _active_user_agent


def set_active_user_agent(ua):
    global _active_user_agent
    if ua:
        _active_user_agent = ua


def get_solved(domain):
    """读取未过期的 CF 求解结果"""
    with _lock:
        entry = _solved.get(domain)
    if entry and time.time() - entry["ts"] < SOLVE_TTL:
        return entry
    return None


def _launch_browser(playwright):
    """优先用完整 Chromium 的新 headless 模式(UA 不含 HeadlessChrome),
    依次回退默认 headless shell 与系统 Chrome"""
    launch_kwargs = {
        "headless": True,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
        ],
    }
    attempts = (
        {"channel": "chromium", **launch_kwargs},
        launch_kwargs,
        {"channel": "chrome", **launch_kwargs},
    )
    last_err = None
    for kw in attempts:
        try:
            return playwright.chromium.launch(**kw)
        except Exception as e:
            last_err = e
    raise last_err


def _challenge_pending(title, body):
    if any(m in title for m in CHALLENGE_TITLE_MARKERS):
        return True
    return any(m in body for m in CHALLENGE_BODY_MARKERS)


def solve_challenge(domain, url=None, timeout=45, force=False):
    """访问签到页并通过 CF 挑战。

    返回 {"ok": bool, "cookies": dict, "user_agent": str, "error": str}
    """
    if not force:
        cached = get_solved(domain)
        if cached:
            return {"ok": True, "cookies": cached["cookies"],
                    "user_agent": cached["user_agent"], "error": ""}

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "ok": False, "cookies": {}, "user_agent": "",
            "error": "Playwright 未安装，需 pip install playwright 并 python -m playwright install chromium",
        }

    target = url or f"https://{domain}/k_misign-sign.html"
    browser = None
    try:
        with sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="zh-CN",
                ignore_https_errors=True,
            )
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            page = context.new_page()
            page.goto(target, wait_until="domcontentloaded", timeout=min(timeout * 1000, 45000))

            ua = ""
            cookies = {}
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    ua = ua or page.evaluate("navigator.userAgent") or ""
                    cookies = {c["name"]: c["value"] for c in context.cookies()}
                    title = (page.title() or "").lower()
                    body = (page.evaluate("document.body ? document.body.innerText : ''") or "").lower()
                    if cookies.get("cf_clearance") and not _challenge_pending(title, body):
                        break
                except Exception:
                    pass
                page.wait_for_timeout(500)

            if not cookies.get("cf_clearance"):
                return {
                    "ok": False, "cookies": {}, "user_agent": "",
                    "error": f"CF 挑战未通过({domain})：未获得 cf_clearance（可能被 CF 持续拦截或超时）",
                }

            entry = {"cookies": cookies, "user_agent": ua, "ts": time.time()}
            with _lock:
                _solved[domain] = entry
            if ua:
                set_active_user_agent(ua)
            return {"ok": True, "cookies": cookies, "user_agent": ua, "error": ""}
    except Exception as e:
        return {
            "ok": False, "cookies": {}, "user_agent": "",
            "error": f"Playwright 过 CF 挑战失败({domain}): {type(e).__name__}: {str(e)[:160]}",
        }
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def solve_for_session(domain, session, force=False, logger=None):
    """求解 CF 挑战并把 Cookie + 一致的 UA 注入 requests Session。

    返回 (ok, error)
    """
    res = solve_challenge(domain, force=force)
    if not res["ok"]:
        return False, res["error"]
    ua = res.get("user_agent")
    if ua:
        session.headers["User-Agent"] = ua
        set_active_user_agent(ua)
    for name, value in res["cookies"].items():
        session.cookies.set(name, value)
    if logger:
        logger(f"CF 挑战已通过 ({domain})，已注入 cf_clearance 与浏览器 UA", "OK")
    return True, ""
