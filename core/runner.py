"""通用签到编排器:认证→北京时间复核→签到→补签/购买→报告→邮件→缓存。

站点差异全部通过 SignPlugin 钩子注入,本模块不依赖任何具体论坛实现。
"""
from io import StringIO
import os
from contextlib import redirect_stdout

from core.notify import send_mail, sanitize_report_for_mail
from core.report import (
    REPORT_KEYS, set_report_field, build_report_header,
    ensure_report_fields, apply_sign_info_to_report,
)
from core.storage import load_sign_cache, save_sign_cache
from core.timeutil import beijing_now, beijing_today_str
from core.states import SIGN_FINAL_SUCCESS, SIGN_FINAL_BREAK, SIGN_FINAL_FAILED
from core.utils import parse_cookie


class SignRunner:
    def __init__(self, plugin, logger=None):
        self.plugin = plugin
        self.log = logger or (lambda msg, level="INFO": None)

    # ---------- 按北京时间复核签到状态 ----------
    def _check_already_signed(self, domains, cookies):
        """仅当签到页显示"今日已签"且页面日期 == 北京时间当天才采信。
        返回 (domain, info, diagnostics)
        """
        diag = []
        cross_day_domains = []
        undated_domains = []
        undated_utc = ""
        for d in domains:
            try:
                with redirect_stdout(StringIO()):
                    info = self.plugin.get_sign_info(d, cookies)
            except Exception:
                continue
            if not info:
                continue
            if info.get("already_signed"):
                return d, info, []
            if info.get("cross_day"):
                cross_day_domains.append(d)
            elif info.get("date_unverified"):
                undated_domains.append(d)
                undated_utc = undated_utc or info.get("server_utc_date") or ""

        today = beijing_today_str()
        if cross_day_domains:
            diag.append(
                f"复核跨日: {', '.join(cross_day_domains)} 签到页日期与北京时间 {today} 不一致，不采信"
            )
        if undated_domains:
            utc_note = f"，服务器 UTC 日期 {undated_utc}" if undated_utc else ""
            diag.append(
                f"复核未核验: {len(undated_domains)} 个域名签到页显示今日已签但未标注日期{utc_note}，"
                f"无法确认是否为北京时间 {today} 的签到，不采信"
                f"（如确认论坛按北京时间重置，可设 SJS_REVIEW_UNDATED_ACCEPT=true）"
            )
        return None, None, diag

    # ---------- 补签与补签卡自动购买 ----------
    def perform_makeup(self, domain, cookies, report_lines, first_info=None, cfg=None):
        """检查断签并执行补签;补签卡不足时按配置自动购买并重试。
        返回 (need_makeup, makeup_ok, latest_info)
        """
        cfg = cfg or {}
        auto_buy = bool(cfg.get("auto_buy_makeup_card", True))
        max_buy = max(0, int(cfg.get("max_buy_makeup_cards", 10) or 0))
        buy_count = 0

        def _refresh():
            with redirect_stdout(StringIO()):
                return self.plugin.get_sign_info(domain, cookies)

        info = first_info or _refresh()
        if not info:
            set_report_field(report_lines, "补签操作", "未执行(无法获取签到信息)")
            return False, True, None

        apply_sign_info_to_report(report_lines, info, domain)
        need_makeup = self.plugin.need_makeup(info)
        if not need_makeup:
            set_report_field(report_lines, "补签操作", "无需补签")
            return False, True, info

        cont = info.get("continuous_days") or info.get("lxdays")
        total = info.get("total_days") or info.get("lxtdays")
        with redirect_stdout(StringIO()):
            self.log(f"检测到可能断签（连续 {cont} 天 / 累计 {total} 天），尝试补签...", "INFO")
        report_lines.append(f"检测到可能断签（连续 {cont} 天 / 累计 {total} 天），尝试补签...")

        formhash = info.get("formhash")
        makeup_total = 0
        failed_msg = ""
        for round_i in range(1, 31):
            bids = []
            with redirect_stdout(StringIO()):
                bids = self.plugin.find_makeup_targets(domain, cookies)
            if not bids:
                failed_msg = "未找到可补签日期"
                break
            info = _refresh()
            if not info:
                failed_msg = "无法获取签到信息"
                break
            if not self.plugin.need_makeup(info):
                break
            if info.get("formhash"):
                formhash = info["formhash"]
            if not formhash:
                with redirect_stdout(StringIO()):
                    formhash = self.plugin.get_formhash(domain, cookies)
            bid, desc = bids[0]
            report_lines.append(f"第 {round_i} 轮补签: {desc} (bid={bid})")
            with redirect_stdout(StringIO()):
                ok, mmsg = self.plugin.do_makeup(domain, cookies, formhash, bid)
            if ok:
                makeup_total += 1
                report_lines.append(f"✅ 补签成功 ({desc})")
                with redirect_stdout(StringIO()):
                    new_fh = self.plugin.get_formhash(domain, cookies)
                if new_fh:
                    formhash = new_fh
            else:
                if "补签卡不足" in mmsg and auto_buy and buy_count < max_buy:
                    report_lines.append(f"{mmsg}，尝试自动购买补签卡...")
                    with redirect_stdout(StringIO()):
                        buy_ok, buy_msg = self.plugin.buy_makeup_card(domain, cookies, formhash)
                    report_lines.append(buy_msg)
                    if buy_ok:
                        buy_count += 1
                        set_report_field(report_lines, "补签卡购买", f"自动购买 {buy_count} 张")
                        with redirect_stdout(StringIO()):
                            new_fh = self.plugin.get_formhash(domain, cookies)
                        if new_fh:
                            formhash = new_fh
                        with redirect_stdout(StringIO()):
                            ok2, mmsg2 = self.plugin.do_makeup(domain, cookies, formhash, bid)
                        if ok2:
                            makeup_total += 1
                            report_lines.append(f"✅ 补签成功 ({desc})")
                            with redirect_stdout(StringIO()):
                                new_fh = self.plugin.get_formhash(domain, cookies)
                            if new_fh:
                                formhash = new_fh
                            continue
                        failed_msg = mmsg2
                        report_lines.append(mmsg2)
                        break
                    set_report_field(report_lines, "补签卡购买", f"购买失败({buy_msg})")
                    failed_msg = buy_msg
                    break
                failed_msg = mmsg
                report_lines.append(mmsg)
                break

        latest = _refresh() or info
        if makeup_total > 0:
            suffix = f"（含自动购买补签卡 {buy_count} 张）" if buy_count else ""
            set_report_field(report_lines, "补签操作", f"成功补签 {makeup_total} 天{suffix}")
        else:
            set_report_field(report_lines, "补签操作", f"补签失败({failed_msg or '未找到可补签日期'})")
        if latest:
            apply_sign_info_to_report(report_lines, latest, domain)
        makeup_ok = self.plugin.makeup_recovered(latest)
        return True, makeup_ok, latest

    # ---------- 统一收尾 ----------
    def _finish_sign(self, cfg, report_lines, domains, final_state, final_result,
                     action_state="failed", need_makeup=False,
                     early_error="", sign_info=None, username=""):
        ensure_report_fields(
            report_lines, cfg,
            domain=domains[0] if domains else "",
            sign_info=sign_info, username=username,
        )
        if domains and "签到域名: 未确定" in report_lines:
            set_report_field(report_lines, "签到域名", domains[0])
        if early_error:
            report_lines.append(f"❌ 失败原因: {early_error}")
        report_lines.append(f"完成时间: {beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")

        report_lines.insert(0, final_result + "\n")
        report_content = "\n".join(report_lines)

        with redirect_stdout(StringIO()):
            self.plugin.save_action_state(action_state)

        today = beijing_now().strftime("%Y-%m-%d")
        cache = load_sign_cache()
        cache_success_today = bool(cache and cache.get("date") == today and cache.get("state") == SIGN_FINAL_SUCCESS)
        acted = action_state == "signed" or (action_state == "already" and need_makeup)
        email_cfg = cfg.get("email", {}) or {}
        mail_configured = bool(email_cfg.get("sender") and email_cfg.get("password") and email_cfg.get("receivers"))
        mail_note = ""
        if os.environ.get("SIGN_DISABLE_MAIL", "").strip().lower() in ("1", "true", "yes"):
            mail_note = "邮件通知: 由统一工作流汇总发送"
        elif final_state == SIGN_FINAL_SUCCESS:
            if acted or not cache_success_today:
                if not mail_configured:
                    mail_note = "邮件通知: 未配置 SMTP，已跳过"
                else:
                    with redirect_stdout(StringIO()):
                        mail_ok = send_mail(
                            cfg, f"每日签到 - {beijing_now().strftime('%m/%d')}",
                            sanitize_report_for_mail(report_content), logger=self.log,
                        )
                    mail_note = "邮件通知: 已发送" if mail_ok else "邮件通知: 发送失败（请检查 SMTP 配置/授权码/网络）"
            else:
                mail_note = "邮件通知: 重复触发且当日已成功，未发送"
        else:
            if cache_success_today:
                mail_note = "邮件通知: 当日已签到成功，失败不打扰"
            else:
                if not mail_configured:
                    mail_note = "邮件通知(告警): 未配置 SMTP，已跳过（签到失败，请及时处理）"
                else:
                    with redirect_stdout(StringIO()):
                        mail_ok = send_mail(
                            cfg, f"签到失败告警 - {beijing_now().strftime('%m/%d')}",
                            sanitize_report_for_mail(report_content), logger=self.log,
                        )
                    mail_note = "邮件通知(告警): 已发送" if mail_ok else "邮件通知(告警): 发送失败（请检查 SMTP 配置）"
        report_lines.append(mail_note)
        report_lines.append(f"结果: {final_result}")
        report_content = "\n".join(report_lines)

        with redirect_stdout(StringIO()):
            save_sign_cache(final_state, final_result, report_content, domains, logger=self.log)

        return {
            "success": final_state == SIGN_FINAL_SUCCESS,
            "state": final_state,
            "result": final_result,
            "report": report_content,
            "domains": domains,
        }

    def _review_confirmed_finish(self, cfg, report_lines, domains, cookies, signed_domain, signed_info):
        """按北京时间复核确认后的统一收尾:补签检查 + 完整报告 + 邮件"""
        report_lines.append(
            f"复核: {signed_domain} 签到页显示 {signed_info.get('page_date')} 已签"
            f"（北京时间 {signed_info.get('beijing_date')}）"
        )
        apply_sign_info_to_report(report_lines, signed_info, signed_domain)
        need_makeup, makeup_ok, _ = self.perform_makeup(
            signed_domain, cookies, report_lines, signed_info, cfg=cfg,
        )
        if need_makeup and not makeup_ok:
            final_state = SIGN_FINAL_BREAK
            final_result = "❌ 断签未补：连续签到受损，请手动补签"
        else:
            final_state = SIGN_FINAL_SUCCESS
            final_result = "✅ 今日已签到（复核确认）" + ("（含补签）" if need_makeup else "")
        return self._finish_sign(
            cfg, report_lines, domains, final_state, final_result,
            action_state="already", need_makeup=need_makeup, sign_info=signed_info,
        )

    # ---------- 主签到流程 ----------
    def cmd_sign(self):
        with redirect_stdout(StringIO()):
            cfg = self.plugin.load_config()
            cfg = self.plugin.ensure_config(cfg)
        report_lines = build_report_header(cfg)
        auth_username = ""

        with redirect_stdout(StringIO()):
            domains = self.plugin.discover_domains(cfg)
        if not domains:
            return self._finish_sign(
                cfg, report_lines, [], SIGN_FINAL_FAILED,
                "❌ 签到失败：未配置域名或所有域名均不可达",
                early_error="未配置域名或所有域名均不可达", username=auth_username,
            )

        with redirect_stdout(StringIO()):
            auth = self.plugin.authenticate(cfg, domains)
        cookie_str = auth.get("cookie_str", "")
        auth_source = auth.get("auth_source", "未认证")
        auth_username = auth.get("auth_username", "")
        auth_fallback_reason = auth.get("auth_fallback_reason", "")
        if not cookie_str:
            if auth_fallback_reason:
                report_lines.append(f"认证回退原因: {auth_fallback_reason}")
            return self._finish_sign(
                cfg, report_lines, domains, SIGN_FINAL_FAILED,
                "❌ 签到失败：无可用 Cookie 且账号密码登录失败",
                early_error="无可用 Cookie 且账号密码登录失败", username=auth_username,
            )
        report_lines.append(f"认证方式: {auth_source}")
        if auth_fallback_reason:
            report_lines.append(f"认证回退原因: {auth_fallback_reason}")
        cookies = parse_cookie(cookie_str)

        with redirect_stdout(StringIO()):
            domain, formhash = self.plugin.find_formhash_domain(domains, cookies)
        if not domain or not formhash:
            signed_domain, signed_info, diags = self._check_already_signed(domains, cookies)
            for d in diags:
                report_lines.append(d)
            if signed_domain:
                return self._review_confirmed_finish(cfg, report_lines, domains, cookies, signed_domain, signed_info)
            return self._finish_sign(
                cfg, report_lines, domains, SIGN_FINAL_FAILED,
                "❌ 签到失败：无法获取 formhash（Cookie 可能已失效）",
                early_error="无法获取 formhash（Cookie 可能已失效）", username=auth_username,
            )
        set_report_field(report_lines, "签到域名", domain)
        report_lines.append(f"formhash: {formhash}")

        with redirect_stdout(StringIO()):
            sign_info = self.plugin.get_sign_info(domain, cookies)
        apply_sign_info_to_report(report_lines, sign_info, domain)
        report_lines.append("-" * 30)

        with redirect_stdout(StringIO()):
            sign_result, used_domain, cookies = self.plugin.do_sign(cfg, domains, cookies, domain=domain)
        if used_domain and used_domain != domain:
            domain = used_domain
            set_report_field(report_lines, "签到域名", domain)
            report_lines.append(f"切换域名: {domain}")
        if "无法获取 formhash" in sign_result:
            signed_domain, signed_info, diags = self._check_already_signed(domains, cookies)
            for d in diags:
                report_lines.append(d)
            if signed_domain:
                return self._review_confirmed_finish(cfg, report_lines, domains, cookies, signed_domain, signed_info)
            return self._finish_sign(
                cfg, report_lines, domains, SIGN_FINAL_FAILED,
                f"❌ 签到失败：{sign_result}", early_error=sign_result, username=auth_username,
            )

        with redirect_stdout(StringIO()):
            post_sign_info = self.plugin.get_sign_info(domain, cookies)
        need_makeup, makeup_ok, _ = self.perform_makeup(domain, cookies, report_lines, post_sign_info, cfg=cfg)
        report_lines.append("-" * 30)

        final_state, final_result, action_state = self.plugin.resolve_final_state(
            sign_result, need_makeup, makeup_ok,
        )

        # 论坛响应“今日已签”时,必须按北京时间复核页面日期,防止跨日误判成功
        if action_state == "already":
            signed_domain, signed_info, diags = self._check_already_signed(domains, cookies)
            for d in diags:
                report_lines.append(d)
            if not signed_domain:
                final_state = SIGN_FINAL_FAILED
                final_result = "❌ 签到失败：论坛“今日已签”非北京时间今日（跨日），未确认今日签到"
                report_lines.append("复核: 签到页“今日已签”未通过北京时间日期校验，不认定为今日签到")
            else:
                apply_sign_info_to_report(report_lines, signed_info, signed_domain)
                need_makeup, makeup_ok, _ = self.perform_makeup(
                    signed_domain, cookies, report_lines, signed_info, cfg=cfg,
                )
                if need_makeup and not makeup_ok:
                    final_state = SIGN_FINAL_BREAK
                    final_result = "❌ 断签未补：连续签到受损，请手动补签"
                else:
                    final_state = SIGN_FINAL_SUCCESS
                    final_result = "✅ 今日已签到（复核确认）" + ("（含补签）" if need_makeup else "")
        elif final_state != SIGN_FINAL_SUCCESS:
            signed_domain, signed_info, diags = self._check_already_signed(domains, cookies)
            for d in diags:
                report_lines.append(d)
            if signed_domain:
                return self._review_confirmed_finish(cfg, report_lines, domains, cookies, signed_domain, signed_info)

        return self._finish_sign(
            cfg, report_lines, domains, final_state, final_result,
            action_state=action_state, need_makeup=need_makeup, username=auth_username,
        )

    def cmd_send_cached_mail(self):
        """(调试)读取当日缓存签到结果发送邮件,注明来源为缓存"""
        with redirect_stdout(StringIO()):
            cfg = self.plugin.load_config()
            cfg = self.plugin.ensure_config(cfg)
            cache = load_sign_cache()
        if not cache:
            return {"success": False, "error": "无缓存签到结果,请先运行 sign"}

        report = cache.get("report", "")
        header = (
            f"【调试】邮件内容来自签到结果缓存(非本次实时签到)\n"
            f"缓存日期: {cache.get('date', '')}\n"
            f"缓存状态: {cache.get('state', '')} | {cache.get('result', '')}\n"
            f"{'=' * 30}\n"
        )
        content = header + sanitize_report_for_mail(report)
        subject = f"每日签到(缓存) - {beijing_now().strftime('%m/%d')}"
        email_cfg = cfg.get("email", {}) or {}
        if not (email_cfg.get("sender") and email_cfg.get("password") and email_cfg.get("receivers")):
            return {"success": False, "error": "邮件通知: 未配置 SMTP，已跳过", "cache": cache}
        with redirect_stdout(StringIO()):
            mail_ok = send_mail(cfg, subject, content, logger=self.log)
        if not mail_ok:
            return {"success": False, "error": "邮件发送失败(请检查 SMTP 配置/授权码/网络)", "cache": cache}
        return {
            "success": True,
            "message": f"已发送缓存签到结果邮件 (缓存日期 {cache.get('date', '')})",
            "cache_state": cache.get("state", ""),
            "cache_result": cache.get("result", ""),
        }
