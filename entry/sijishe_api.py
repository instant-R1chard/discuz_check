#!/usr/bin/env python3
"""SJS 签到旧入口兼容层。

核心签到流程已迁移至通用框架(entry/sign_api.py + core.SignRunner + plugins/sijishe),
此处保留旧命令接口,便于既有脚本/定时工作流继续调用。
"""
import sys
import json
import traceback
from pathlib import Path
from io import StringIO
from contextlib import redirect_stdout

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import plugins.sijishe_sign as sjs


def cmd_config():
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
    return {
        "success": True,
        "config": {
            "hasCookie": bool(cfg.get("cookie")),
            "hasAccount": bool(cfg.get("account", {}).get("username")),
            "email": cfg.get("email", {}),
        },
    }


def cmd_verify(cookie_str=None):
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
        if not cookie_str:
            cookie_str = cfg.get("cookie", "")
    if not cookie_str:
        return {"success": False, "error": "Cookie 为空"}
    with redirect_stdout(StringIO()):
        cookies = sjs.parse_cookie(cookie_str)
        domain = sjs.pick_fastest_domain()
    if not domain:
        return {"success": False, "error": "所有域名均不可达"}
    with redirect_stdout(StringIO()):
        valid, user_info = sjs.verify_cookie(domain, cookies)
    return {"success": True, "username": user_info} if valid else {"success": False, "error": user_info}


def cmd_info():
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
        cookie_str = cfg.get("cookie", "")
    if not cookie_str:
        return {"success": False, "error": "请先配置 Cookie"}
    with redirect_stdout(StringIO()):
        cookies = sjs.parse_cookie(cookie_str)
        domain = sjs.pick_fastest_domain()
    if not domain:
        return {"success": False, "error": "所有域名均不可达"}
    with redirect_stdout(StringIO()):
        sign_info = sjs.get_sign_info(domain, cookies)
        if not sign_info or not sign_info.get("formhash"):
            new_domain, new_fh = sjs.try_domains_for_formhash(cookies, preferred=domain)
            if new_domain and new_fh:
                domain = new_domain
                sign_info = sjs.get_sign_info(domain, cookies)
            else:
                return {"success": False, "error": "无法获取 formhash，请检查 Cookie 是否有效"}
    return {"success": True, "info": sign_info, "domain": domain}


def cmd_sign():
    """核心签到已由通用框架实现,此处转发"""
    from entry.sign_api import run_command
    return run_command("sign", plugin_id="sijishe")


def cmd_send_cached_mail():
    from entry.sign_api import run_command
    return run_command("send_cached_mail", plugin_id="sijishe")


def cmd_discover_domains(seed_domains=None):
    with redirect_stdout(StringIO()):
        domains = sjs.discover_domains(seed_domains=seed_domains)
    return {
        "success": True,
        "domains": domains,
        "count": len(domains),
        "message": f"域名自动探寻完成，共 {len(domains)} 个可用域名",
    }


def cmd_get_domains():
    with redirect_stdout(StringIO()):
        domains = sjs.load_domains_from_config()
    return {
        "success": True,
        "domains": domains,
        "preferred_domain": sjs.load_config().get("preferred_domain", ""),
    }


def cmd_update_domains(domains_list):
    if not domains_list or not isinstance(domains_list, list):
        return {"success": False, "error": "域名列表格式不正确"}
    with redirect_stdout(StringIO()):
        sjs.save_domains_to_config(domains_list)
    return {"success": True, "domains": domains_list, "message": f"域名列表已更新，共 {len(domains_list)} 个域名"}


def cmd_update_email(email_data):
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
        cfg["email"] = email_data
        sjs.save_config(cfg)
    return {"success": True, "message": "邮箱配置已保存"}


def cmd_delete_email():
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
        cfg["email"] = {}
        sjs.save_config(cfg)
    return {"success": True, "message": "邮箱配置已删除"}


def cmd_login(username=None, password=None):
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
        if not username:
            username = cfg.get("account", {}).get("username", "")
        if not password:
            password = cfg.get("account", {}).get("password", "")
    if not username or not password:
        return {"success": False, "error": "缺少用户名或密码"}
    with redirect_stdout(StringIO()):
        domain = sjs.pick_fastest_domain()
    if not domain:
        return {"success": False, "error": "所有域名均不可达"}
    with redirect_stdout(StringIO()):
        cookie_str, login_err = sjs.discuz_login(domain, username, password)
    if not cookie_str:
        return {"success": False, "error": f"登录失败 ({domain}): {login_err}"}
    with redirect_stdout(StringIO()):
        cfg = sjs.ensure_config(sjs.load_config())
        cfg["cookie"] = cookie_str
        sjs.save_config(cfg)
    return {"success": True, "domain": domain, "username": username}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"success": False, "error": "缺少命令参数"}, ensure_ascii=False))
        sys.exit(1)
    command = sys.argv[1]
    handlers = {
        "config": cmd_config,
        "verify": lambda: cmd_verify(sys.argv[2] if len(sys.argv) > 2 else None),
        "info": cmd_info,
        "sign": cmd_sign,
        "send_cached_mail": cmd_send_cached_mail,
        "update_email": lambda: cmd_update_email(json.loads(sys.argv[2] if len(sys.argv) > 2 else "{}")),
        "delete_email": cmd_delete_email,
        "login": lambda: cmd_login(sys.argv[2] if len(sys.argv) > 2 else None,
                                   sys.argv[3] if len(sys.argv) > 3 else None),
        "discover": lambda: cmd_discover_domains(json.loads(sys.argv[2] if len(sys.argv) > 2 else "[]")),
        "get_domains": cmd_get_domains,
        "update_domains": lambda: cmd_update_domains(json.loads(sys.argv[2] if len(sys.argv) > 2 else "[]")),
    }
    try:
        result = handlers[command]() if command in handlers else {"success": False, "error": f"未知命令: {command}"}
    except Exception as e:
        result = {"success": False, "error": str(e), "traceback": traceback.format_exc()}
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
    if command == "sign" and not result.get("success"):
        sys.exit(1)
