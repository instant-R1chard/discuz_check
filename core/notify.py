"""通用邮件通知与报告脱敏。"""
import re
import smtplib
import email.utils
from email.mime.text import MIMEText

from core.timeutil import beijing_now


def sanitize_report_for_mail(report):
    """邮件内容脱敏:仅移除 formhash 与认证回退原因中的域名。

    账户名、签到域名、连续签到、累计签到、补签操作需完整展示。
    """
    lines = []
    for line in report.split("\n"):
        stripped = line.strip()
        if stripped.startswith("formhash:"):
            continue
        if stripped.startswith("认证回退原因:"):
            line = re.sub(r"[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-z]{2,}", "***", line)
        lines.append(line)
    return "\n".join(lines)


def send_mail(cfg, subject, content, logger=None):
    """通过 SMTP 发送邮件通知;logger 为可选 (msg, level) 回调。"""
    def _log(msg, level="INFO"):
        if logger:
            logger(msg, level)

    mail_cfg = cfg.get("email", {}) or {}
    sender = mail_cfg.get("sender", "")
    password = mail_cfg.get("password", "")
    receivers = mail_cfg.get("receivers", [])

    if not sender or not password or not receivers:
        _log("邮件配置不完整，跳过邮件通知", "WARN")
        return False

    msg = MIMEText(content, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = email.utils.formataddr(("Daily Sign", sender))
    msg["To"] = ", ".join(receivers)
    # 显式带 +0800 偏移:避免 runner UTC 导致邮件客户端按非北京时间显示,出现跨日错觉
    msg["Date"] = email.utils.format_datetime(beijing_now())

    try:
        smtp_host = mail_cfg.get("smtp_host", "smtp.qq.com")
        smtp_port = mail_cfg.get("smtp_port", 465)
        use_ssl = mail_cfg.get("smtp_ssl", True)

        if use_ssl:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as server:
                server.login(sender, password)
                server.sendmail(sender, receivers, msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                server.starttls()
                server.login(sender, password)
                server.sendmail(sender, receivers, msg.as_string())
        _log(f"邮件通知已发送至 {', '.join(receivers)}", "OK")
        return True
    except smtplib.SMTPAuthenticationError:
        _log("邮件发送失败: SMTP 认证失败，请检查授权码", "ERROR")
        return False
    except smtplib.SMTPException as e:
        _log(f"邮件发送失败: {e}", "ERROR")
        return False
    except OSError as e:
        _log(f"邮件发送失败 (网络): {e}", "ERROR")
        return False
