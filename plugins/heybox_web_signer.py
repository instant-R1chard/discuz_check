"""小黑盒 Web 端请求签名(纯标准库实现)。

算法来自公开的非官方接口研究(参考 foxlesbiao/xiaoheihe-mcp 的 signer.py),
生成 v15 hkey 与 _rnd,无需外部签名服务。
"""
import hashlib
import hmac
import random
import time

R_CHARSET = "AB45STUVWZEFGJ6CH01D237IXYPQRKLMN89"
RND_KEY = "Z7mFG4tQp9Ws2LxB8H"
NONCE_CHARS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _tw(s, charset, n):
    sub = charset[:n]
    return "".join(sub[ord(char) % len(sub)] for char in s)


def _rw(s, charset):
    return "".join(charset[ord(char) % len(charset)] for char in s)


def _interleave(values):
    max_len = max(len(value) for value in values)
    return "".join(value[i] for i in range(max_len) for value in values if i < len(value))


def _ty(value):
    return ((value << 1) ^ 27) & 255 if value & 128 else value << 1


def _da(value):
    return _ty(value) ^ value


def _vs(value):
    return _da(_ty(value))


def _dol_c(value):
    return _vs(_da(_ty(value)))


def _dl(value):
    return _dol_c(value) ^ _vs(value) ^ _da(value)


def _mix_columns(values):
    result = [
        _dl(values[0]) ^ _dol_c(values[1]) ^ _vs(values[2]) ^ _da(values[3]),
        _da(values[0]) ^ _dl(values[1]) ^ _dol_c(values[2]) ^ _vs(values[3]),
        _vs(values[0]) ^ _da(values[1]) ^ _dl(values[2]) ^ _dol_c(values[3]),
        _dol_c(values[0]) ^ _vs(values[1]) ^ _da(values[2]) ^ _dl(values[3]),
    ]
    values[:4] = result
    return values


def clean_path(path):
    return "/" + "/".join(part for part in path.split("/") if part) + "/"


def calc_hkey(path, timestamp, nonce):
    normalized = clean_path(path)
    part_time = _tw(str(timestamp + 1), R_CHARSET, -2)
    part_path = _rw(normalized, R_CHARSET)
    part_nonce = _rw(nonce, R_CHARSET)
    digest = hashlib.md5(_interleave([part_time, part_path, part_nonce])[:20].encode("utf-8")).hexdigest()
    transformed = _mix_columns([ord(char) for char in digest[-6:]])
    upper = f"{sum(transformed) % 100:02d}"
    lower = _tw(digest[:5], R_CHARSET, -4)
    return lower + upper


def calc_rnd(nonce, timestamp):
    message = (RND_KEY + nonce + f"{timestamp}:{nonce}").encode("utf-8")
    return "15:" + hmac.new(RND_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_web_request(path, timestamp=None, nonce=None):
    now = int(timestamp if timestamp is not None else time.time())
    nonce = nonce or "".join(random.choice(NONCE_CHARS) for _ in range(32))
    return {
        "_time": str(now),
        "nonce": nonce,
        "hkey": calc_hkey(path, now, nonce),
        "_rnd": calc_rnd(nonce, now),
        "version": "999.0.4",
    }
