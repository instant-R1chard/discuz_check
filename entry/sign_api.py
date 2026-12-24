#!/usr/bin/env python3
"""通用签到 JSON API 入口(供 GitHub Actions 调用)。

通过环境变量 SIGN_PLUGIN 选择插件(默认 sijishe),所有核心签到流程由 core.SignRunner 编排。
"""
import sys
import json
import os
import traceback
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.plugin import get_plugin, load_plugins
from core.runner import SignRunner
from core.notify import send_mail
from core.timeutil import beijing_now
from core.storage import load_sign_cache


def _smtp_config():
    """通用 SMTP 配置:优先 SIGN_SMTP_*,未配置回退 SJS_SMTP_*"""
    def _g(name, default=""):
        return os.environ.get("SIGN_" + name) or os.environ.get("SJS_" + name) or default

    return {
        "smtp_host": _g("SMTP_HOST", "smtp.qq.com"),
        "smtp_port": int(_g("SMTP_PORT", "465") or 465),
        "smtp_ssl": _g("SMTP_SSL", "true").lower() in ("true", "1", "yes"),
        "sender": _g("SMTP_SENDER"),
        "password": _g("SMTP_PASSWORD"),
        "receivers": [r.strip() for r in _g("SMTP_RECEIVERS").split(",") if r.strip()],
    }


def _clean_plugin_report(report, result=""):
    """剔除汇总邮件中的重复结论、邮件通知状态行、冗余分隔线与连续空行"""
    lines = str(report or "").strip().splitlines()
    if lines and result and lines[0].strip() == str(result).strip():
        lines = lines[1:]
    cleaned = []
    for line in lines:
        s = line.strip()
        if s.startswith(("邮件通知:", "邮件通知(告警):", "结果:", "formhash:")):
            continue
        if s and set(s) == {"-"}:
            continue
        if not s and cleaned and not cleaned[-1]:
            continue
        cleaned.append(line.rstrip())
    while cleaned and not cleaned[0]:
        cleaned.pop(0)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return "\n".join(cleaned)


def cmd_send_summary_mail(reports_dir=None):
    """汇总所有插件的签到报告,发送一封邮件(而非每个插件各发一封)。"""
    reports_dir = Path(reports_dir or os.environ.get("SIGN_SUMMARY_DIR") or "reports")
    items = []
    if reports_dir.exists():
        for path in sorted(reports_dir.glob("report-*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    items.append(data)
            except (ValueError, OSError):
                continue

    # 无产物时回退读取当日缓存(适配 debug send_mail 模式)
    if not items:
        cache = load_sign_cache()
        if cache and cache.get("report"):
            items = [{
                "plugin": cache.get("plugin") or "sijishe",
                "success": cache.get("state") == "success",
                "state": cache.get("state", ""),
                "result": cache.get("result", ""),
                "report": cache.get("report", ""),
                "skipped": False,
            }]

    if not items:
        return {"success": False, "error": "无插件签到报告，无法发送汇总邮件"}

    # 全部为"当日已成功且重复触发跳过"时不发邮件,避免打扰
    if all(bool(i.get("skipped")) for i in items):
        return {"success": True, "mail_sent": False, "skipped": True,
                "message": "所有插件当日已成功且无新动作，跳过汇总邮件"}

    plugin_names = {p.id: p.name for p in load_plugins().values()}
    ok_count = sum(1 for i in items if i.get("success") or i.get("state") == "success")
    fail_count = sum(1 for i in items if not (i.get("success") or i.get("state") == "success"))
    skipped_count = sum(1 for i in items if i.get("skipped"))

    lines = [
        f"每日签到汇总 - {beijing_now().strftime('%Y-%m-%d %H:%M:%S')} (北京时间)",
        f"插件总数: {len(items)} | 成功: {ok_count} | 失败: {fail_count} | 跳过: {skipped_count}",
    ]
    for i in items:
        pid = str(i.get("plugin") or "unknown")
        pname = plugin_names.get(pid, pid)
        result_text = str(i.get("result") or "")
        lines.append("")
        lines.append("=" * 36)
        lines.append(f"【{pname} ({pid})】{result_text}" if result_text else f"【{pname} ({pid})】")
        lines.append(_clean_plugin_report(i.get("report"), result_text))

    content = "\n".join(lines)
    subject = f"每日签到汇总{'（含失败）' if fail_count else ''} - {beijing_now().strftime('%m/%d')}"
    cfg = {"email": _smtp_config()}
    mail_cfg = cfg["email"]
    if not (mail_cfg.get("sender") and mail_cfg.get("password") and mail_cfg.get("receivers")):
        return {"success": False, "error": "邮件通知: 未配置 SMTP，已跳过", "content": content}

    if not send_mail(cfg, subject, content, logger=_logger):
        return {"success": False, "error": "邮件发送失败(请检查 SMTP 配置/授权码/网络)", "content": content}

    return {
        "success": True,
        "mail_sent": True,
        "subject": subject,
        "plugins": [
            {"plugin": i.get("plugin"), "success": bool(i.get("success") or i.get("state") == "success"),
             "skipped": bool(i.get("skipped"))}
            for i in items
        ],
    }


def _logger(msg, level="INFO"):
    print(f"[{level}] {msg}", file=sys.stderr)


def run_command(command, args=None, plugin_id=None):
    """执行命令并返回 JSON 结果 dict"""
    if command == "send_summary_mail":
        return cmd_send_summary_mail(args[0] if args else None)

    plugin = get_plugin(plugin_id)

    if command == "plugins":
        return {
            "success": True,
            "active": plugin.id,
            "plugins": [
                {"id": p.id, "name": p.name, "env_prefix": p.env_prefix}
                for p in load_plugins().values()
            ],
        }

    runner = SignRunner(plugin, logger=_logger)
    if command == "sign":
        return runner.cmd_sign()
    if command == "send_cached_mail":
        return runner.cmd_send_cached_mail()

    # 旧版辅助命令(config/info/verify/login/domains/email 等)由 SJS 插件兼容提供
    if plugin.id == "sijishe":
        import entry.sijishe_api as legacy
        fn = getattr(legacy, "cmd_" + command, None)
        if fn:
            return fn(*(args or []))

    return {"success": False, "error": f"未知命令: {command} (插件 {plugin.id} 不支持)"}


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        print(json.dumps({"success": False, "error": "缺少命令参数"}, ensure_ascii=False))
        return 1
    command = argv[0]
    try:
        result = run_command(command, argv[1:])
    except Exception as e:
        result = {"success": False, "error": str(e), "traceback": traceback.format_exc()}
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
    if command == "sign" and not result.get("success"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
