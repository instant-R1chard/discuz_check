"""签到插件接口与注册表。

新增签到站点时,在 plugins/ 下新建模块并实现 SignPlugin,导出 PLUGIN 实例即可;
通过环境变量 SIGN_PLUGIN=<id> 选择启用的插件(默认 sijishe)。
"""
import os
import importlib
import pkgutil
from abc import ABC, abstractmethod

from core.timeutil import extract_sign_page_date


class SignPlugin(ABC):
    """通用签到插件契约。

    签到信息统一使用标准化字段:
      formhash, already_signed, raw_already_signed, page_date, beijing_date,
      cross_day, date_unverified, username, continuous_days, total_days, level, reward
    """

    id = ""
    name = ""
    env_prefix = ""

    @abstractmethod
    def load_config(self):
        """返回插件配置 dict(含 cookie/account/email/domains 等通用字段)"""

    def ensure_config(self, cfg):
        return cfg

    @abstractmethod
    def discover_domains(self, cfg):
        """返回可用域名列表"""

    @abstractmethod
    def authenticate(self, cfg, domains):
        """认证,返回 dict(cookie_str, auth_source, auth_username, auth_fallback_reason)"""

    @abstractmethod
    def get_sign_info(self, domain, cookies):
        """获取标准化签到信息"""

    @abstractmethod
    def find_formhash_domain(self, domains, cookies):
        """返回 (domain, formhash) 或 (None, None)"""

    def get_formhash(self, domain, cookies):
        """获取指定域名的 formhash;不支持时返回 None"""
        return None

    def save_action_state(self, action_state):
        """持久化本次动作状态(可选)"""

    @abstractmethod
    def do_sign(self, cfg, domains, cookies, domain):
        """执行签到,返回 (sign_result, used_domain, cookies)"""

    @abstractmethod
    def find_makeup_targets(self, domain, cookies):
        """返回 [(bid, desc), ...] 或 None"""

    @abstractmethod
    def do_makeup(self, domain, cookies, formhash, bid):
        """执行补签,返回 (ok, msg)"""

    def buy_makeup_card(self, domain, cookies, formhash):
        """补签卡不足时购买补签卡;不支持的插件返回 (False, 说明)"""
        return False, "该插件不支持自动购买补签卡"

    def resolve_final_state(self, sign_result, need_makeup=False, makeup_ok=True):
        """返回 (final_state, final_result, action_state)"""
        from core.states import resolve_final_state
        return resolve_final_state(sign_result, need_makeup, makeup_ok)

    def extract_page_date(self, html):
        """从签到页提取“今日”对应的日期,插件可覆盖"""
        return extract_sign_page_date(html)

    def need_makeup(self, info):
        """是否已断签需补签"""
        if not info:
            return False
        cont = info.get("continuous_days") or info.get("lxdays")
        total = info.get("total_days") or info.get("lxtdays")
        try:
            return bool(cont and total and int(cont) == 1 and int(total) > 1)
        except (TypeError, ValueError):
            return False

    def makeup_recovered(self, info):
        """补签后连续签到是否恢复"""
        if not info:
            return False
        try:
            cont = int(info.get("continuous_days") or info.get("lxdays") or 0)
            total = int(info.get("total_days") or info.get("lxtdays") or 0)
        except (TypeError, ValueError):
            return False
        return cont > 1 or total <= 1


def load_plugins():
    """自动发现 plugins/ 下所有插件模块"""
    import plugins as plugins_pkg
    registry = {}
    for mod in pkgutil.iter_modules(plugins_pkg.__path__):
        if mod.name.startswith("_"):
            continue
        module = importlib.import_module(f"plugins.{mod.name}")
        plugin = getattr(module, "PLUGIN", None)
        if isinstance(plugin, SignPlugin) and plugin.id:
            registry[plugin.id] = plugin
    return registry


def get_plugin(plugin_id=None):
    """按 SIGN_PLUGIN 或指定 id 获取插件实例"""
    pid = (plugin_id or os.environ.get("SIGN_PLUGIN", "sijishe") or "sijishe").strip().lower()
    registry = load_plugins()
    if pid not in registry:
        raise ValueError(f"未找到签到插件: {pid} (可用: {', '.join(sorted(registry))})")
    return registry[pid]
