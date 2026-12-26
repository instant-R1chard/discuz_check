"""四季社(Discuz k_misign)签到插件。

底层网络/登录/域名探寻/补签实现复用 plugins/sijishe_sign.py,本模块负责将其适配为
core.SignPlugin 契约,使 SJS 签到成为通用签到框架的一个插件。
"""
from io import StringIO
from contextlib import redirect_stdout

import plugins.sijishe_sign as sjs
from core.plugin import SignPlugin


class SijishePlugin(SignPlugin):
    id = "sijishe"
    name = "四季社签到 (Discuz k_misign)"
    env_prefix = "SJS"

    def load_config(self):
        return sjs.ensure_config(sjs.load_config())

    def discover_domains(self, cfg):
        return sjs.discover_domains(seed_domains=cfg.get("domains") or None)

    def authenticate(self, cfg, domains):
        """存量 Cookie 优先,失效回退账号密码登录"""
        account = cfg.get("account", {}) or {}
        cookie_str = cfg.get("cookie", "")
        auth_source = "未认证"
        auth_username = ""
        auth_fallback_reason = ""

        with redirect_stdout(StringIO()):
            cookie_valid = False
            valid_info = None
            if cookie_str:
                cookie_cookies = sjs.parse_cookie(cookie_str)
                for d in domains:
                    info = sjs.get_sign_info(d, cookie_cookies)
                    if info and (info.get("username") or info.get("qiandaobtnnum")):
                        cookie_valid = True
                        valid_info = info
                        break

            if cookie_valid:
                auth_source = "存量 Cookie"
                auth_username = (valid_info or {}).get("username", "")
            else:
                cookie_hint = "存量 Cookie 失效，" if cookie_str else ""
                if account.get("username") and account.get("password"):
                    new_cookie, login_errors = sjs.login_with_account(cfg, domains)
                    if new_cookie:
                        cookie_str = new_cookie
                        cfg["cookie"] = new_cookie  # env 模式不落盘,仅内存
                        auth_username = account["username"]
                        auth_source = f"账号密码 ({account['username']})"
                    else:
                        # 存量 Cookie 已判定失效且重新登录也失败:清空失效 Cookie,
                        # 避免后续拿它继续找 formhash 而误报"Cookie 可能已失效"
                        cookie_str = ""
                        if login_errors:
                            auth_fallback_reason = cookie_hint + "账号密码登录失败: " + sjs.summarize_login_failures(login_errors)
                        else:
                            auth_fallback_reason = cookie_hint + "账号密码登录失败: 无可用域名"
                elif cookie_str:
                    cookie_str = ""
                    auth_fallback_reason = cookie_hint + "未配置账号密码，无法兜底登录"

        return {
            "cookie_str": cookie_str,
            "auth_source": auth_source,
            "auth_username": auth_username,
            "auth_fallback_reason": auth_fallback_reason,
        }

    def get_sign_info(self, domain, cookies):
        with redirect_stdout(StringIO()):
            raw = sjs.get_sign_info(domain, cookies)
        if not raw:
            return raw
        info = dict(raw)
        info["continuous_days"] = raw.get("lxdays")
        info["total_days"] = raw.get("lxtdays")
        info["month_days"] = raw.get("lxmdays")
        info["level"] = raw.get("lxlevel")
        info["reward"] = raw.get("lxreward")
        info["rank"] = raw.get("rank")
        info["today_count"] = raw.get("todayq")
        return info

    def find_formhash_domain(self, domains, cookies):
        with redirect_stdout(StringIO()):
            for d in domains:
                fh = sjs.get_formhash(d, cookies)
                if fh:
                    return d, fh
        return None, None

    def get_formhash(self, domain, cookies):
        with redirect_stdout(StringIO()):
            return sjs.get_formhash(domain, cookies)

    def do_sign(self, cfg, domains, cookies, domain):
        with redirect_stdout(StringIO()):
            return sjs.retry_sign(cfg, domains, cookies, domain=domain)

    def find_makeup_targets(self, domain, cookies):
        return sjs.find_bid_list(domain, cookies)

    def do_makeup(self, domain, cookies, formhash, bid):
        return sjs.do_makeup_sign(domain, cookies, formhash, bid)

    def buy_makeup_card(self, domain, cookies, formhash):
        return sjs.buy_makeup_card(domain, cookies, formhash)

    def save_action_state(self, action_state):
        sjs.save_last_sign_state(action_state)

    def extract_page_date(self, html):
        return sjs.extract_sign_page_date(html)


PLUGIN = SijishePlugin()
