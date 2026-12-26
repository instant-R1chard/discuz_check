# 通用每日签到框架

基于 **GitHub Actions** 的通用签到框架:统一处理北京时间日期复核、签到/补签编排、补签卡自动购买、邮件通知与结果缓存;具体站点的签到协议以**插件**形式接入。当前内置 `sijishe`(四季社 / Discuz `k_misign`)与 `heybox`(小黑盒)插件。

## 功能

- ✅ 插件化架构:核心流程与站点实现解耦,新增签到站点只需添加一个插件
- ✅ 统一 workflow **并行执行插件签到**,单个插件失败不阻塞其他插件
- ✅ **每个工作流只发一封汇总邮件**,涵盖所有插件结果,不按插件数量分别发信
- ✅ 按北京时间复核签到日期(自动校准服务器时钟),拒绝跨日复核
- ✅ 自动检测断签并补签,补签卡不足时可按配置用车票自动购买
- ✅ 邮件通知含账户名、签到域名、连续签到、累计签到、补签操作、补签卡购买

## 目录结构

```
.
├── entry/                      # 入口层(CLI / JSON API / 旧命令兼容)
│   ├── __init__.py
│   ├── sign.py                 # 通用 CLI 入口(支持 --plugin <id>)
│   ├── sign_api.py             # 通用 JSON API(供 GitHub Actions 调用)
│   └── sijishe_api.py          # SJS 旧命令兼容层
├── core/                       # 通用框架层(不依赖具体站点)
│   ├── plugin.py               # SignPlugin 契约与插件注册表
│   ├── runner.py               # 签到/复核/补签/购买/邮件编排
│   ├── timeutil.py             # 北京时间、签到页日期提取与跨日校验
│   ├── notify.py               # 邮件发送与脱敏(+0800 Date 头)
│   ├── report.py               # 报告字段统一管理
│   ├── storage.py              # 签到结果缓存
│   ├── states.py               # 状态常量与最终状态判定
│   └── utils.py                # Cookie 解析等通用工具
├── plugins/                    # 签到插件目录
│   ├── sijishe.py              # SJS(Discuz k_misign)插件
│   ├── sijishe_sign.py         # SJS 底层实现(网络/CF/登录/域名探寻/补签)
│   ├── sijishe_cf.py           # SJS Cloudflare Managed Challenge 求解器(Playwright)
│   ├── heybox.py               # 小黑盒插件
│   ├── heybox_client.py        # 小黑盒 API 客户端(网页/App/原生签名)
│   └── heybox_web_signer.py    # 小黑盒 Web 端本地签名
├── requirements.txt            # 依赖(requests、playwright)
└── .github/workflows/sign.yml  # 定时签到工作流
```

## 插件选择

- **本地单插件运行**:通过环境变量 `SIGN_PLUGIN` 指定(默认 `sijishe`),或 `python -m entry.sign --plugin <id> sign` 临时覆盖
- **GitHub Actions 并行运行**:通过仓库 Variable `SIGN_PLUGINS` 指定要并行执行的插件 ID(逗号分隔,如 `sijishe,heybox`);未配置时自动运行 `plugins/` 下发现的**全部插件**

查看已安装插件:

```bash
python -m entry.sign plugins
```

## 新增签到插件

在 `plugins/` 下新建模块(如 `plugins/myforum.py`),继承 `core.SignPlugin` 并导出 `PLUGIN` 实例:

```python
from core.plugin import SignPlugin
from core.timeutil import annotate_sign_date


class MyForumPlugin(SignPlugin):
    id = "myforum"
    name = "我的论坛"
    env_prefix = "MYFORUM"

    def load_config(self): ...              # 返回 dict(cookie/account/email/domains/...)
    def discover_domains(self, cfg): ...    # 返回可用域名列表
    def authenticate(self, cfg, domains): ...  # 返回 dict(cookie_str, auth_source, auth_username, auth_fallback_reason)
    def get_sign_info(self, domain, cookies):  # 返回标准签到信息(见下)
        ...
        return annotate_sign_date(info, html=html)
    def find_formhash_domain(self, domains, cookies): ...  # (domain, formhash)
    def do_sign(self, cfg, domains, cookies, domain): ...  # (sign_result, used_domain, cookies)
    def find_makeup_targets(self, domain, cookies): ...    # [(bid, desc), ...]
    def do_makeup(self, domain, cookies, formhash, bid): ...  # (ok, msg)
    # 可选: get_formhash / buy_makeup_card / save_action_state / extract_page_date


PLUGIN = MyForumPlugin()
```

`get_sign_info` 标准字段:`formhash`、`already_signed`、`raw_already_signed`、`page_date`、`beijing_date`、`cross_day`、`date_unverified`、`username`、`continuous_days`、`total_days`、`level`、`reward`。`core.timeutil.annotate_sign_date()` 会按北京时间自动完成日期复核标注。

## GitHub 仓库配置

所有配置通过仓库 **Settings → Secrets and variables → Actions** 注入,仓库内不保存任何配置样例。

### 通用 Variables

| Variable | 说明 |
|---|---|
| `SIGN_PLUGINS` | (可选)Actions 并行执行的插件 ID 列表,逗号分隔(如 `sijishe,heybox`);未配置则自动运行全部已安装插件 |
| `SIGN_SMTP_*` | (可选)通用邮件配置,未设置时回退 `SJS_SMTP_*` |

### `sijishe` 插件 Secrets

| Secret | 说明 |
|---|---|
| `SJS_USERNAME` | 论坛账号(主认证) |
| `SJS_PASSWORD` | 论坛密码 |
| `SJS_COOKIE` | 备用 Cookie(Cookie 优先,失效时回退账号密码登录) |
| `SJS_GH_TOKEN` | (可选)GitHub PAT,用于将域名列表写回仓库 Variable |
| `SJS_SMTP_HOST` | SMTP 服务器(默认 smtp.qq.com) |
| `SJS_SMTP_PORT` | SMTP 端口(默认 465) |
| `SJS_SMTP_SSL` | 是否 SSL(true/false) |
| `SJS_SMTP_SENDER` | 发件邮箱 |
| `SJS_SMTP_PASSWORD` | SMTP 授权码 |
| `SJS_SMTP_RECEIVERS` | 收件邮箱(多个用逗号分隔) |

### `sijishe` 插件 Variables

| Variable | 说明 |
|---|---|
| `SJS_DOMAINS` | **必需**。种子域名列表,逗号分隔,供域名自动探寻合并使用。脚本不内置任何硬编码域名 |
| `SJS_AUTO_BUY_MAKEUP_CARD` | 补签卡不足时是否自动用车票购买补签卡(`true`/`false`,默认 `true`) |
| `SJS_MAX_BUY_MAKEUP_CARDS` | 单次运行最多自动购买补签卡张数(默认 `10`,`0` 表示不购买) |
| `SJS_REVIEW_UNDATED_ACCEPT` | (可选)签到页显示"今日已签"但未标注日期时是否采信(`true`/`false`,默认 `false`)。新版页面按北京时间 00:00 更新并已默认采信;此开关仅用于兼容旧版无日期页面 |

### `heybox` 插件配置

在 Actions 并行签到中启用小黑盒:把 `heybox` 加入 Variable `SIGN_PLUGINS`(如 `sijishe,heybox`);仅本地单插件运行时用 `SIGN_PLUGIN=heybox`。

| Secret | 说明 |
|---|---|
| `HEYBOX_CK` | 小黑盒 Cookie,支持**网页 Cookie**与 App Cookie,见下方获取方式 |
| `HEYBOX_IMEI` / `HEYBOX_DEVICE_INFO` / `HEYBOX_OS_VERSION` / `HEYBOX_VERSION` / `HEYBOX_BUILD` | (可选)App 抓包设备参数,也可直接拼入 `HEYBOX_CK` |
| `HEYBOX_SECURITY_CODE` / `HEYBOX_SECURITY_VERSION` | (可选)App `/account/getui/fix` 返回的安全码,原生签名器必需 |
| `SIGN_SMTP_*` 或 `SJS_SMTP_*` | 邮件通知配置(优先读 `SIGN_SMTP_*`,未设置时回退 `SJS_SMTP_*`) |

| Variable | 说明 |
|---|---|
| `HEYBOX_MODE` | `auto`(默认,按 Cookie 字段自动识别)/`web`/`app`;签到接口需 App 原生签名 |
| `HEYBOX_HKEY_API` | (可选)仅 App 模式使用的旧版 hkey 签名服务地址 |
| `HEYBOX_NATIVE_SIGNER` | (可选)App 原生签名器:HTTP 服务地址或命令行路径,签到接口需要 |

**网页 Cookie**:浏览器登录 `www.xiaoheihe.cn`,F12 → Network 中复制任意 `api.xiaoheihe.cn` 请求的 `Cookie`,需含 `pkey` 或 `user_pkey` 与 `x_xhh_tokenid`。插件用本地 Web 签名算法生成 `hkey`/`_rnd`,可读任务列表与签到日历,但**签到接口 `/task/sign_v3/sign` 会返回「非法的请求」**,需配置原生签名器。

**App 原生签名(签到必需)**:手机抓包登录小黑盒 App 后,从请求 query 与 Cookie 中提取 `pkey`、`x_xhh_tokenid`、`imei`、`device_info`、`os_version`、`dw`、`version`、`build`,并从 `/account/getui/fix` 响应提取 `result.code`(`security_code`)与 `result.version`(`security_version`)。配置 `HEYBOX_MODE=app` 与 `HEYBOX_NATIVE_SIGNER`:

- HTTP 服务:插件 `GET <native_signer>?path=...&time=...&identity=...&device=...&os_version=...&version=...&imei=...&security_code=...&security_version=...`,返回 `{"status":"ok","result":{"_time","nonce","hkey","_rnd","version","build"}}`
- 命令行:按 `signer <path> <timestamp> <identity> <device> <os-version> <app-version> <imei> <security-code> <security-version>` 调用,stdout 最后一行输出上述 JSON(参考 `foxlesbiao/xiaoheihe-mcp` 的原生签名器接口)

风险提示:
- 网页 Cookie 可通过账号认证,但签到/状态接口要求 App 原生签名;缺少原生签名器时签到会失败并提示配置 `HEYBOX_NATIVE_SIGNER`
- Cookie 会过期,失效时报错 `relogin`/`无法从 Cookie 解析 heybox_id`,需重新获取更新
- 小黑盒无补签机制,补签与补签卡购买自动跳过;签到日期优先取接口返回的时间戳换算北京时间,无时间戳时按北京时间当天判定，`/task/sign_list/` 日历作为复核依据

### 域名列表自动更新(写回)

每次运行 `sign` 后,工作流会把本次探寻到的可用域名列表写回仓库 Variable `SJS_DOMAINS`:

- 种子域名只需配置一次,后续自动用最新探寻结果作为下一轮种子
- **公开仓库中 `GITHUB_TOKEN` 无法写 repository variables**,需配置 Secret `SJS_GH_TOKEN` 写回才能生效;未配置仅告警跳过,**不影响签到**
- `SJS_GH_TOKEN` 权限:**fine-grained PAT** 勾选 Actions(Read and write) 且仓库访问包含本仓库;或 **classic PAT** 勾选 `repo` scope
- 变量不存在时工作流会自动创建;写回失败不阻断签到结果

## 运行方式

### GitHub Actions(默认)

工作流 `sign.yml` 已配置多段定时(北京时间 00:00 / 06:00 / 12:00 / 18:00,互为兜底)及手动触发 `workflow_dispatch`:

| mode | 行为 |
|---|---|
| `sign`(默认) | 并行执行所有插件并发送**一封汇总邮件** |
| `send_mail` | (调试)跳过签到,用本次报告产物或当日缓存发送一封汇总邮件 |

每次运行流程:

1. `discover` job:发现 `plugins/` 下所有插件,按 `SIGN_PLUGINS` 过滤输出插件矩阵
2. `sign` job 矩阵并行:每个插件一个独立 job(`fail-fast: false`),单个插件失败**不阻塞其他插件**;各自恢复/保存 `sijishe_cache.json` 缓存并上传 `report-<plugin>.json` 产物
3. `summary` job:下载所有插件报告,调用 `python -m entry.sign_api send_summary_mail` **发一封汇总邮件**(含各插件账户名、签到域名、连续/累计签到、补签操作、补签卡购买);所有插件均为"当日已成功且无新动作"时跳过发信
4. `summary` job 集中写回 `docs/sign_records.md` 并 commit(避免并行写冲突),以及将 SJS 插件探寻到的域名写回 `SJS_DOMAINS`

插件执行时由 `SIGN_DISABLE_MAIL=true` 关闭单插件邮件,邮件只由汇总 job 统一发送。

### 本地运行

```bash
pip install -r requirements.txt
python -m playwright install chromium   # SJS 过 Cloudflare 挑战所需(或复用本机 Chrome)
python -m entry.sign plugins
python -m entry.sign --plugin sijishe sign
python -m entry.sign --plugin sijishe info
```

旧入口 `entry/sijishe_api.py` 仍保留兼容,等价于 `entry/sign_api.py` 指定 `sijishe` 插件。

## 北京时间日期复核

论坛服务器时区可能不是 UTC+8,签到页上的"今日已签"可能对应北京时间的前一天/后一天。复核时会提取"今日"对应的日期并与北京时间当天比对:

- 日期一致 → 采信"今日已签到（复核确认）"
- 日期不一致 → 判定为**跨日复核**,拒绝采信,改发失败告警并在报告中注明页面日期与北京时间
- 签到页未标注可识别日期 → 默认同样不采信,避免误判;若确认论坛按北京时间重置签到,可设 `SJS_REVIEW_UNDATED_ACCEPT=true` 允许采信无日期的"今日已签"。新版 SJS 签到页标注"每日 00:00 更新"且个人已签状态在 `[data-sign-action]` 内,已按北京时间当天采信,并区分全站统计"今日已签"人数
- 签到接口返回 JSON `code=denied`(请求无效或无签到权限)→ 归类为登录态失效,自动重新登录刷新 Cookie/formhash 后重试

复核确认路径同样会执行断签检测与补签。

## 补签卡自动购买(SJS 插件)

补签时若补签卡不足,按配置自动调用新版补签中心 `plugin.php?id=k_misign:misc&operation=magics&act=buy` 购买补签卡并重试当前补签:

- 默认开启,单次运行最多购买 `SJS_MAX_BUY_MAKEUP_CARDS` 张(默认 `10`);购买后仍失败即停止,不会循环消耗车票
- 车票不足、库存不足或购买失败时立即停止补签,报告与邮件中写明 `补签卡购买` 结果
- 如不希望自动消耗车票,将 `SJS_AUTO_BUY_MAKEUP_CARD` 设为 `false`,或 `SJS_MAX_BUY_MAKEUP_CARDS` 设为 `0`
- 购买会实际消耗论坛车票(当前单价 300 车票/张),请确认账号余额与补签中心表单参数兼容

## 说明与注意事项

- **缓存覆盖规则**:签到成功总是覆盖旧缓存;签到失败不覆盖当日已有的成功缓存
- **状态持久化**:GitHub Actions runner 每次运行是全新环境,`last_sign` / `preferred_domain` 缓存每次重建;每个工作流只发一封汇总邮件,且所有插件当日已成功无新动作时跳过发信
- **境外网络与 Cloudflare Managed Challenge**:GitHub runner 位于境外,若论坛对境外 IP 触发 CF 挑战,工作流会在同一 runner 内用 Playwright Chromium 打开签到页完成 JS 挑战,提取 `cf_clearance` 及浏览器 UA 后注入 requests 会话(UA 与出口 IP 必须一致,否则挑战不生效)。`cf_clearance` 有有效期(进程内缓存 25 分钟),失效时自动重新求解;挑战持续不通过时需在 Actions 中手动查看失败日志或更换镜像域名 `SJS_DOMAINS`
