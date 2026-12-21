"""通用 Cookie 字符串解析。"""


def parse_cookie(cookie_str):
    """解析 Cookie 字符串为字典"""
    cookies = {}
    for item in (cookie_str or "").split(";"):
        item = item.strip()
        if "=" in item:
            key, value = item.split("=", 1)
            cookies[key.strip()] = value.strip()
    return cookies
