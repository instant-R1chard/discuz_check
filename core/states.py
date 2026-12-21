"""通用签到状态常量与最终状态判定。"""

SIGN_FINAL_SUCCESS = "success"      # 签到成功且连续签到正常
SIGN_FINAL_BREAK = "break"          # 已签到但断签未补(连续签到受损)
SIGN_FINAL_FAILED = "failed"        # 签到动作失败

SIGN_STATE_NONE = "none"            # 未执行过签到
SIGN_STATE_SIGNED = "signed"        # 今日签到成功
SIGN_STATE_MAKEUP = "makeup"        # 执行了补签
SIGN_STATE_ALREADY = "already"      # 今日已签到(非本次操作)
SIGN_STATE_FAILED = "failed"        # 签到失败


def resolve_final_state(sign_result, need_makeup=False, makeup_ok=True):
    """以"签到成功 + 连续签到达成"为唯一成功标准。
    返回 (final_state, 结论文案, action_state)
    """
    if "✅ 签到成功" in sign_result:
        action_state = SIGN_STATE_SIGNED
    elif "⏭️" in sign_result or "今日已签" in sign_result:
        action_state = SIGN_STATE_ALREADY
    else:
        action_state = SIGN_STATE_FAILED

    if action_state == SIGN_STATE_FAILED:
        detail = sign_result
        if detail.startswith("❌ "):
            detail = detail[2:]
        return SIGN_FINAL_FAILED, f"❌ 签到失败：{detail}", action_state
    if need_makeup and not makeup_ok:
        return SIGN_FINAL_BREAK, "❌ 断签未补：连续签到受损，请手动补签", action_state
    if action_state == SIGN_STATE_ALREADY:
        text = "✅ 已签到（含补签，连续签到正常）" if need_makeup else "✅ 今日已签到"
        return SIGN_FINAL_SUCCESS, text, action_state
    return SIGN_FINAL_SUCCESS, "✅ 签到成功" + ("（含补签）" if need_makeup else ""), action_state
