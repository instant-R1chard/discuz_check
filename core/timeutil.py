"""通用时间工具:统一北京时间、签到页日期提取与跨日校验。

GitHub Actions runner 默认 UTC,所有报告/邮件/缓存日期均以北京时间(UTC+8)为准。
"""
import re
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))
_CLOCK_OFFSET = 0  # 由插件按服务器 Date 校准,避免本机时钟偏差影响北京时间日期


def set_clock_offset(seconds):
    """设置全局时钟偏移(秒):服务器时间 - 本机时间"""
    global _CLOCK_OFFSET
    _CLOCK_OFFSET = int(seconds or 0)


def get_clock_offset():
    return _CLOCK_OFFSET


def beijing_now():
    """返回当前北京时间(UTC+8)"""
    return datetime.now(BEIJING_TZ) + timedelta(seconds=_CLOCK_OFFSET)


def beijing_today_str():
    """返回北京时间当天日期 YYYY-MM-DD"""
    return beijing_now().date().isoformat()


def extract_sign_page_date(html):
    """从签到页 HTML 中提取该页面“今日”所指的日期(YYYY-MM-DD)。

    论坛服务器时区可能不是 UTC+8,页面上的“今日已签”可能对应北京时间的前一天/后一天。
    只采信与"今日/今天/today"或日历当前格绑定的日期,避免误抓日历中的其他日期。
    无法可靠识别时返回 None(插件可覆盖以适配特定站点)。
    """
    if not html:
        return None
    bj_year = beijing_now().year

    def _norm(y, m, d):
        try:
            return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        except (TypeError, ValueError):
            return None

    # 1) 与"今日已签 / 今日签到 / 今天 / today"紧邻的日期(优先取同一单元格内)
    for kw in ("今日已签", "今日签到", "今天", "today"):
        for m in re.finditer(kw, html, re.IGNORECASE):
            starts = [html.rfind(tag, 0, m.start()) for tag in ("<td", "<div", "<li", "<span")]
            cell_start = max(starts)
            ends = [html.find(tag, m.end()) for tag in ("</td>", "</div>", "</li>", "</span>")]
            valid_ends = [e for e in ends if e != -1]
            cell_end = min(valid_ends) if valid_ends else m.end() + 200
            window = html[cell_start: cell_end + 1] if cell_start != -1 else html[max(0, m.start() - 400): m.end() + 400]
            dm = re.search(r'(20\d{2})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})', window)
            if dm:
                return _norm(dm.group(1), dm.group(2), dm.group(3))
            dm = re.search(r'(\d{1,2})\s*月\s*(\d{1,2})\s*日', window)
            if dm:
                return _norm(bj_year, dm.group(1), dm.group(2))
            # 日历单元格常见形式: <td class="today">23</td>
            dm = re.search(r'>\s*(\d{1,2})\s*<', window)
            if dm and 1 <= int(dm.group(1)) <= 31:
                ym = re.search(r'(20\d{2})\s*[-/年]\s*(\d{1,2})\s*月?', html[:m.start()])
                if ym:
                    return _norm(ym.group(1), ym.group(2), dm.group(1))
            # 单元格内无日期时,放宽到周边 400 字符查找完整日期
            wider = html[max(0, m.start() - 400): m.end() + 400]
            dm = re.search(r'(20\d{2})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})', wider)
            if dm:
                return _norm(dm.group(1), dm.group(2), dm.group(3))

    # 2) 带 today/current 标记元素上的日期属性
    m = re.search(
        r'class="[^"]*(?:today|current)[^"]*"[^>]*\bdata-date="(20\d{2}-\d{2}-\d{2})"',
        html, re.IGNORECASE,
    )
    if m:
        return _norm(*m.group(1).split("-"))

    # 3) JS 中的当前日期变量
    m = re.search(
        r'(?:var|let)\s+(?:today|nowdate|curdate|sign_date)\s*=\s*["\'](20\d{2}-\d{2}-\d{2})["\']',
        html, re.IGNORECASE,
    )
    if m:
        return _norm(*m.group(1).split("-"))

    return None


def annotate_sign_date(info, html=None, extractor=None):
    """按北京时间给签到信息补充日期复核字段(原地修改并返回 info)。"""
    bj_today = beijing_today_str()
    raw_already = bool(info.get("raw_already_signed", info.get("already_signed")))
    page_date = (extractor or extract_sign_page_date)(html or "") if html else info.get("page_date")
    info["raw_already_signed"] = raw_already
    info["page_date"] = page_date
    info["beijing_date"] = bj_today
    info["cross_day"] = bool(raw_already and page_date and page_date != bj_today)
    info["date_unverified"] = bool(raw_already and not page_date)
    info["already_signed"] = bool(raw_already and page_date == bj_today)
    return info
