"""通用签到报告字段管理,保证所有路径(成功/复核/早退)邮件字段完整。"""
from core.timeutil import beijing_now, beijing_today_str

REPORT_KEYS = ("账户名", "签到域名", "连续签到", "累计签到", "本月签到", "补签操作", "补签卡购买")


def set_report_field(report_lines, key, value):
    """更新或追加报告字段,避免出现多条相互矛盾的同类字段"""
    prefix = f"{key}:"
    for i, line in enumerate(report_lines):
        if line.startswith(prefix):
            report_lines[i] = f"{key}: {value}"
            return
    report_lines.append(f"{key}: {value}")


def build_report_header(cfg, domain="", sign_info=None, username=""):
    """构造统一报告头,所有路径(正常签到/复核确认/早退失败)共用"""
    sign_info = sign_info or {}
    account_name = (
        sign_info.get("username")
        or username
        or (cfg.get("account", {}) or {}).get("username", "")
        or "未获取"
    )
    lines = [
        "每日签到报告",
        f"时间: {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"北京时间日期: {beijing_today_str()}",
    ]
    set_report_field(lines, "账户名", account_name)
    set_report_field(lines, "签到域名", domain or "未确定")
    set_report_field(lines, "连续签到", _days_text(sign_info, "continuous_days", "lxdays"))
    set_report_field(lines, "累计签到", _days_text(sign_info, "total_days", "lxtdays"))
    set_report_field(lines, "本月签到", _days_text(sign_info, "month_days", "lxmdays"))
    set_report_field(lines, "补签操作", "未执行")
    set_report_field(lines, "补签卡购买", "未购买")
    return lines


def ensure_report_fields(report_lines, cfg, domain="", sign_info=None, username=""):
    """兜底补齐邮件必备字段,确保任何早退/失败路径邮件内容完整"""
    base = build_report_header(cfg, domain, sign_info, username)
    for line in base[3:]:
        key = line.split(":", 1)[0]
        if not any(l.startswith(key + ":") for l in report_lines):
            report_lines.append(line)
    return report_lines


def _days_text(info, *keys):
    for k in keys:
        if info.get(k):
            return f"{info[k]} 天"
    return "未获取"


def apply_sign_info_to_report(report_lines, sign_info, domain=""):
    """将签到信息同步到报告字段(账户名/域名/连续签到/累计签到)"""
    if not sign_info:
        return
    if sign_info.get("username"):
        set_report_field(report_lines, "账户名", sign_info["username"])
    if domain:
        set_report_field(report_lines, "签到域名", domain)
    cont = _days_text(sign_info, "continuous_days", "lxdays")
    if cont != "未获取":
        set_report_field(report_lines, "连续签到", cont)
    total = _days_text(sign_info, "total_days", "lxtdays")
    if total != "未获取":
        set_report_field(report_lines, "累计签到", total)
    month = _days_text(sign_info, "month_days", "lxmdays")
    if month != "未获取":
        set_report_field(report_lines, "本月签到", month)
    level = sign_info.get("level") or sign_info.get("lxlevel")
    if level:
        level_text = level if str(level).startswith(("Lv.", "称号")) else f"Lv.{level}"
        set_report_field(report_lines, "签到等级", level_text)
    reward = sign_info.get("reward") or sign_info.get("lxreward")
    if reward:
        reward_text = str(reward) if "积分" in str(reward) else f"{reward} 积分"
        set_report_field(report_lines, "签到奖励", reward_text)
    rank = sign_info.get("rank")
    if rank and str(rank) != "0":
        set_report_field(report_lines, "今日排名", f"第 {rank} 名")
