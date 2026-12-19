# muse-auto-register

muse.ai 全自动注册 + 邀请码兑换工具。纯 HTTP 实现，不依赖浏览器。

## Table of contents

- [为什么接 chat-tempmail.com](#为什么接-chat-tempmailcom)
- [快速开始](#快速开始)
- [目录结构](#目录结构)
- [全自动流程](#全自动流程)
- [契约 v2 与 muse2api 联调](#契约-v2-与-muse2api-联调)
- [验证码提取规则](#验证码提取规则)
- [Webhook 秒级收码（可选）](#webhook-秒级收码可选)
- [几个容易踩的坑（muse.ai 协议）](#几个容易踩的坑museai-协议)
- [1. `confirm-otp` 必须带 `supports_muse_link_transparency: true`](#1-confirm-otp-必须带-supportsmuselinktransparency-true)
- [2. `register-completion` 的姓名字段语义](#2-register-completion-的姓名字段语义)
- [3. `restart` 的 body 不是空对象](#3-restart-的-body-不是空对象)
- [4. `accept-tos` 是会话激活开关](#4-accept-tos-是会话激活开关)
- [5. `vm/wake` 缺失会让兑换误报](#5-vmwake-缺失会让兑换误报)
- [6. 兑换失败原因的含义](#6-兑换失败原因的含义)
- [Cookie](#cookie)
- [埋点说明](#埋点说明)
- [说明](#说明)

---

muse.ai 全自动注册 + 邀请码兑换工具。纯 HTTP 实现，不依赖浏览器。

**邮箱能力由 [chat-tempmail.com](https://chat-tempmail.com) 提供** —— 临时邮箱自动生成、验证码邮件自动收取，全程无需人工干预。

也支持用 [cdk.veilimage.com](https://cdk.veilimage.com/api-docs) 的身份密钥实时提取邮箱：在 `config.json` 填 `cdk_identity_key`（`IDK-...`）后优先走该渠道，每次注册现取 1 个邮箱，按 `cdk_category` 从账户余额扣费（`fast_food` / `mixed` / `premium` / `custom`）。返回的收件 API 直接轮询取验证码。

## 为什么接 chat-tempmail.com

- **全自动闭环**：API 创建邮箱 → muse.ai 发验证码 → 轮询收件箱 → 正则提取验证码 → 完成注册，一条命令跑完。
- **多域名可选**：`GET /api/email/domains` 返回多个可用域名，降低单域名被风控的概率。
- **可分享收件箱**：`POST /api/emails/{id}/share` 生成公开只读链接，方便把收件箱甩给团队/客户看信。
- **Webhook 推送**：新邮件即时 POST 到你的服务器，验证码可以做到秒级到达（见下方说明）。

👉 先去 <https://chat-tempmail.com> 注册，在 Profile 页创建 API Key。

## 快速开始

```bash
pip install -r requirements.txt
cp config.example.json config.json   # 填入 tempmail_api_key 与可选代理
python example_register.py
```

批量/多开（线程池 + 任务队列）：

```bash
# 4 个账号、2 个并发 worker，每个 Roxy 环境独立
python example_register.py --count 4 --workers 2

# 使用代理池文件（每行 http://user:pass@host:port、host:port 或 host:port:user:pass）
# 每条代理同时只归一个 worker，成功 max_per_ip 个账号后换下一条；发送 OTP 前传输失败会换代理重试
python example_register.py --count 10 --workers 3 --max-per-ip 5 --proxy-file proxies.txt
```

调度行为：
- `--workers` 个线程共用任务队列，逐个领取注册任务；每个任务有独立日志 `data/logs/batch-<时间>/job-XX.log`，汇总在 `summary.json`。每轮结束另写结构化 `run_report.json`（默认 `data/run_reports/run_report.json`，可用 `run_report_dir` 配置）：含本轮汇总与每账号的 `profile_id` / `email` / `status` / `failure_stage`（`proxy` / `register` / `otp` / `sync` / `other`）/ `muse2api_account_id` / `exit_ip` / `error`。
- 有代理池时：worker 独占一条代理；`--max-per-ip` 按成功账号数计，达到后释放并轮换；发 OTP 前的超时/连接错误会把该代理标记为本轮不可用并换代理重试（最多 3 次）；OTP 已发出后的失败不重试。无代理池时，发 OTP 前的超时/503 也会重建 Roxy 会话与代理分配后重试（最多 3 次）。
- 严格模式 `strict_proxy=true`（模板默认）：未显式传 `--max-per-ip` 时强制 `max_per_ip=1`（一条代理只成功一个账号，不轮换复用）；显式 `--max-per-ip` 优先。非严格模式才使用 `batch_max_per_ip`（默认 6）。
- 未提供代理池时：沿用 `proxy` / `proxy_provider` 配置；`proxy_provider` 模板会为每个账号分配独立 Sticky Session。静态单一 `proxy` 在多 worker 下会被共享，建议并发时提供代理池或 Sticky 模板。
- 不补号：本轮领取 `count` 个任务，失败不自动追加。

`config.json` 关键字段：

| 字段 | 说明 |
| --- | --- |
| `tempmail_api_key` | chat-tempmail.com 的 API Key（必填，也可用环境变量 `TEMPMAIL_API_KEY`） |
| `cdk_identity_key` | cdk.veilimage.com 的身份密钥（可选，`IDK-...`，也可用 `CDK_IDENTITY_KEY`；填了就优先用 CDK，不再需要 chat-tempmail） |
| `cdk_category` | CDK 邮箱种类：`fast_food` / `mixed`（默认）/ `premium` / `custom` |
| `cdk_alias_filter` | CDK 可选别名过滤参数（如 `two_consecutive_digits`），留空不传 |
| `cdk_use_split` | 是否使用 `POST /api/v1/open/claim` 返回的分裂邮箱 `split_email` / `split_api`，默认 `false` |
| `cdk_base_url` | CDK API 基础地址，默认 `https://cdk.veilimage.com`（测试环境可指向 Mock 地址） |
| `proxy_provider` | Sticky 住宅代理预设：`iproyal` / `decodo` / `dataimpulse` / `oxylabs` / `custom`（留空则回退 `proxy`） |
| `proxy_country` | 代理出口国家（如 `jp` / `us`），同时用于自动匹配随机人物画像与语言 |
| `proxy_username` / `proxy_password` | 住宅代理服务商账号与密码 |
| `proxy_ttl_minutes` | 单个账号 Sticky Session 保活分钟数，默认 `43200`（**30 天长 TTL**，尽量让一个账号在整个使用周期内保持同一出口 IP）；环境变量 `PROXY_TTL_MINUTES` 可覆盖 |
| `profile_db_path` | 账号隔离 Profile 的 SQLite 持久化路径，默认 `data/profiles.sqlite3` |
| `batch_workers` | 线程池并发数，默认 1；命令行 `--workers` 优先 |
| `batch_max_per_ip` | 每条代理最多成功注册数，默认 6（仅非严格模式生效）；命令行 `--max-per-ip` 优先 |
| `strict_proxy` | 严格代理模式，默认 `true`：未显式给 `--max-per-ip` 时强制 `max_per_ip=1`（一条代理只成功一个账号） |
| `run_report_dir` | 批量运行报告目录，默认 `data/run_reports`（每轮写 `run_report.json`） |
| `proxy_file` / `proxy_pool` | 代理池文件路径或代理列表；提供后启用独占认领与轮换 |
| `registration_driver` | `roxy`（默认，Roxy 环境内协议 fetch）或 `protocol`（纯 HTTP，回退对照用） |
| `email_provider` | 邮箱渠道：`tempmaillol`（tempmail.lol）/ `cdk` / `tempmail`（chat-tempmail.com）；留空按已填 Key 自动选择 |
| `tempmaillol_api_key` | tempmail.lol 免费账号 API Key（`tempmail.xxx`，也可用 `TEMPMAIL_LOL_API_KEY`） |
| `roxy_mode` | `official`（官方 API :50100，默认）或 `local`（roxy-unlimited-windows 本地 API :50001，无需官方登录/窗口额度） |
| `roxy_api_base` / `roxy_api_token` | RoxyBrowser 本地 API 地址与 Token（先启动 Roxy 客户端） |
| `roxy_workspace_id` / `roxy_project_id` | Roxy 工作区与项目 ID；留空时自动从 `/browser/workspace` 解析 |
| `roxy_open_headless` | 是否无头打开 Roxy 窗口，默认 `false` |
| `roxy_low_traffic` | 低流量启动，默认 `true`：关闭图片、远程字体、后台联网、组件更新/同步和遥测；可设 `false` 关闭 |
| `roxy_random_os_on_create` / `roxy_os_choices` | 创建环境时随机系统指纹，默认 `Windows,macOS` |
| `roxy_keep_profile` | 注册结束只关窗口、保留 Roxy 环境供恢复，默认 `true` |
| `muse2api_url` / `muse2api_key` | 注册完成后按契约 v2 同步账号到 muse2api 的地址与密钥（如 `http://127.0.0.1:18610`）。**客户端导入时不调用 keepalive**；服务端后台保活循环会自动接管（导入唤醒约 ≤60s，最迟 1 个保活周期，默认 900s） |
| `muse2api_fill_invite` | 默认 `false`：不主动调用 invite-sync。仅当 `GET /admin/meta` 返回 `capabilities.invite_sync=true` 且本项为 `true` 时才调用 `POST /admin/accounts/{aid}/invite-sync`（旧服务端无 `/admin/meta` 时保留原行为：调用并容忍 404） |
| `sync_proxy_to_muse2api` | 同步账号时是否携带账号的 proxy（`server`/`username`/`password`），默认 `true` |
| `tempmail_domain` | 指定邮箱域名；留空自动取第一个可用域名 |
| `tempmail_expiry` | 邮箱有效期 ms：3600000=1小时 / 86400000=1天 / 259200000=3天 / 0=永久 |
| `otp_timeout` | 等验证码的最长秒数，默认 180 |
| `otp_sender_contains` / `otp_subject_contains` | 过滤发件人/主题，防止抓错邮件 |
| `invite_code` | 要兑换的邀请码，留空则只注册不兑换 |
| `proxy` | HTTP(S) 代理，注册与收信共用 |

## 目录结构

```
musepy/
  tempmail.py          chat-tempmail.com API 封装（域名/建箱/收信/验证码提取/分享）
  cdkmail.py           cdk.veilimage.com API 封装（按身份密钥提取邮箱/轮询收件 API 取码）
  proxy_pool.py        Sticky 住宅代理适配层（IPRoyal/Decodo/DataImpulse/Oxylabs/自定义模板）+ 出口 IP 探测
  roxy_client.py       RoxyBrowser 本地 API 封装（workspace/create/open/close/delete + proxyInfo）
  roxy_session.py      Roxy 环境生命周期、Selenium 挂接、快照导出/写回与恢复
  browser_transport.py 浏览器页面内 fetch 传输层（替代 curl_cffi，协议流程/埋点不变）
  profiles.py          一号一隔离 Profile 上下文 + SQLite 持久化（含 Roxy 环境、快照、exit_ip、fingerprint）与恢复
  muse2api_sync.py     注册完按契约 v2 同步账号/代理/指纹/出口 IP 到 muse2api（能力协商 + 幂等 + 重试；
                       客户端导入时不调 keepalive，服务端后台保活循环自动接管）
  client.py            muse.ai 注册 + 兑换的完整协议客户端
  falco.py             行为埋点上报（可选）
  caa.py               注册漏斗事件上报（可选）
example_register.py    端到端示例：建箱 → 注册 → 收码 → 兑换 → 契约 v2 同步
smoke_test.py          测试环境冒烟测试（Mock /api/v1/open/claim + 线上非提取探针，不实际取号）
test_contract_v2.py    契约 v2 本地单测（失败隔离 / 重试 / 能力协商 / exit_ip / 长 TTL / 迁移 / 批量报告 / resync）
scripts/
  roxy_local_probe.py  Roxy 本地 API + 页面内协议 fetch 探测脚本
  resync_muse2api.py   把 muse2api_account_id 为空的已注册 Profile 补同步到 muse2api
config.example.json    配置模板

注册成功后按 `邮箱-密码-2fa` 卡密格式直接写入云端 `registered_emails.card_key`（同时保存
`email` / `password` / `totp_secret`），不再写本地 `data/registered_accounts.txt`。
云端字段 `invite_received_count` / `invite_max_count` / `invite_full` / `invite_state` 用来区分
0 次邀请额度账号与已拉满（通常 3 次）账号。
```

## 全自动流程

```
chat-tempmail.com API                muse.ai
─────────────────────                ─────────────────────────────
POST /api/emails/generate   ──►  GET  /                            拿初始 cookie
                            ──►  POST /api/auth/native/restart     → 201 {csrf_token}
                            ──►  POST /api/auth/native/send-otp    → 201
GET  /api/emails/{id}       ◄──  (验证码邮件到达)
GET  /api/emails/{id}/{msg} ──►  正则提取 4-8 位验证码
                            ──►  POST /api/auth/native/confirm-otp → 200
                            ──►  POST /api/auth/native/register-completion → 200
                            ──►  POST /api/hatch/accept-tos        → 200（激活会话，必须）
                            ──►  GET  /api/hatch/invite            → 200 表示账号有效
                            ──►  POST /api/hatch/vm/wake           → 200（必须，否则兑换误报 invalid）
                            ──►  POST /api/hatch/stateful-sharing  → 200
                            ──►  POST /api/hatch/invite-code/redeem→ 200 {redemptionStatus:"redeemed"}
                            ──►  POST /api/hatch/invite            → 200 {code}（刮出自己的码）
```

## 测试环境冒烟测试（不实际获取邮箱）

验证 `POST /api/v1/open/claim` 对接逻辑与测试环境连通性，全程**不实际提取邮箱、不扣费**：

```bash
# 完整冒烟：本地测试环境 Mock 服务 E2E + 线上 /api-docs 与 /api/v1/open/claim 无效密钥鉴权探针 + muse.ai 协议探针
python smoke_test.py

# 纯离线本地 Mock 冒烟
python smoke_test.py --offline

# 契约 v2 本地单测（全离线：本地 mock muse2api / 临时 SQLite，不联网、不真注册）
python test_contract_v2.py

# 查看 / 导出已保存到数据库的账号 Profile
python -m musepy.profiles list
python -m musepy.profiles export <profile_id_or_email> profile.json

# 恢复 Roxy 环境并检查账号（默认关闭窗口、保留环境）
python -m musepy.profiles open <profile_id_or_email>

# 显式删除该账号的 Roxy 环境
python -m musepy.profiles purge <profile_id_or_email>
```

## 契约 v2 与 muse2api 联调

注册端（本仓库）与 muse2api 的账号导入契约 v2。实现见 `musepy/muse2api_sync.py` 与 `example_register.py` 的 `_sync_profile_to_muse2api()`。

### 能力协商（`GET /admin/meta`）

- 首次同步前调用 `GET /admin/meta`（带 `Authorization: Bearer <muse2api_key>`，timeout 10s），结果缓存在 `Muse2ApiSync` 实例上。
- 返回 200 且为 JSON → 按 `capabilities` 协商；**失败 / 超时 / 404 / 非 200 → 视为旧服务端（v1）**：只发 v1 字段、不传 `contract_version` 等扩展字段，并保留旧的 invite-sync 调用（容忍 404）。
- `contract_version >= 2` 或 `capabilities.account_extras=true` → 账号 payload 追加契约 v2 字段。

### 账号同步（`POST /admin/accounts`）

v1 基础字段：`label`、`cookies`、`expires`、`proxy`、`registered_at`、`own_invite_code`、`profile_id`、`invite_max_count`。

契约 v2 追加字段（仅服务端声明支持时发送，空值不传）：

| 字段 | 来源 | 说明 |
| --- | --- | --- |
| `contract_version` | 固定 `2` | 契约版本 |
| `profile_id` | `profile.profile_id` | 幂等键：命中既有账号返回同一 `id` 且 `deduped=true`，并写回 `profile.muse2api_account_id` |
| `exit_ip` | `profile.exit_ip` | 经该账号同一代理探测的出口 IP（`probe_exit_ip`，`api.ipify.org` → `ifconfig.me`；失败留空不阻断） |
| `proxy_country` | `profile.proxy_country` | 代理国家 |
| `proxy_session_id` | `profile.proxy_session_id` | Sticky Session ID |
| `fingerprint` | `profile.fingerprint` | `{os, platform, ua, lang, locale, timezone, viewport:{width:1440,height:900}}`，服务端据此下发 CDP Emulation |

指纹快照在注册成功后组装（`musepy.profiles.build_fingerprint`）：`os` 取 Roxy 系统（协议模式默认 `Windows`）；`platform` 按 OS 映射 `Win32` / `MacIntel`；`ua` 优先用 Roxy 快照抓到的 `user_agent`（含 `HeadlessChrome` 则替换为正常 Chrome），否则按 `impersonate` + OS 推导；`lang` 取 `profile.lang`；`locale` 按语言映射（ja→ja-JP、en→en-US、zh→zh-CN…）；`timezone` 按 `proxy_country` 映射（jp→Asia/Tokyo、us→America/Los_Angeles、gb→Europe/London…，未知→Asia/Tokyo）。

### 重试与错误分类

- 可重试（最多重试 3 次，退避 0.5s / 2s / 5s + 小抖动，最终失败抛 `Muse2ApiSyncError(retryable=True)`）：传输异常/超时/DNS、5xx、409（账号忙或 `ip_conflict`）、429、200 非 JSON。
- 不重试（`retryable=False`，文案带状态码与响应摘要，不含密钥）：400（如 `proxy_required`）、401、403、422。
- 服务端 `capabilities.require_proxy=true` 而本次未带 proxy → 打印明确警告（同步大概率 400 `proxy_required`）。
- `expires` 里个别非法值（无法 `int()`）跳过该条而不是整次失败。
- 客户端导入时**不调用 keepalive**（`trigger_keepalive=False`）；服务端后台保活循环会自动接管（导入唤醒约 ≤60s，最迟 1 个周期，默认 900s）。

### 失败隔离

- `_sync_profile_to_muse2api()` 捕获所有异常：`Muse2ApiSyncError` 打印友好文案，其它异常同样打印并写入 `profile.extra["muse2api_sync_error"]`（≤300 字符），返回 `(ok, info)`，**绝不阻断**后续 `profile_store.save(profile)` 与 Neon 写入。
- 外层 `finally` 在协议模式（`roxy_session is None`）下也会兜底保存已构建但尚未落库的 Profile；保存失败会打印错误而不是静默忽略。

### 长 TTL 与 Session 唯一性

- Sticky 代理 `proxy_ttl_minutes` 默认 `43200`（30 天）；`batch_runner` 的代理分配默认 TTL 同为 43200。
- `StickyProxyProvider.allocate()` 维护进程内已发 `session_id` 集合（`secrets.token_hex(6)` 重试直到不重复），并支持 `avoid` 集合；`example_register.main()` 把数据库里已用过的 `proxy_session_id`（`ProfileStore.used_proxy_session_ids()`）作为 `avoid` 传入，换号不复用同一 Session。

### 补同步脚本 `scripts/resync_muse2api.py`

注册时 muse2api 不可达 / 首次未配置 / 同步失败的账号，可用脚本补同步（`muse2api_account_id == ""` 且 `cookies` 非空；`fill_invite=False`，不调用 keepalive）：

```bash
python scripts/resync_muse2api.py --config config.json --dry-run          # 只列出待同步账号
python scripts/resync_muse2api.py --config config.json --delay 1.0        # 逐条补同步并写回 muse2api_account_id
python scripts/resync_muse2api.py --config config.json --limit 5 --delay 1.0
```

### 批量运行报告 `run_report.json`

`run_batch()` 每轮结束在 `run_report_dir`（默认 `data/run_reports`）写 `run_report.json`：

```json
{
  "started_at": "...", "finished_at": "...", "count": 2, "workers": 1,
  "max_per_ip": 1, "strict_proxy": true,
  "stats": {"total": 2, "ok": 1, "failed": 1, "proxy_retries": 0, "ip_switches": 0},
  "accounts": [
    {"index": 1, "status": "success", "failure_stage": "", "profile_id": "...", "email": "...",
     "muse2api_account_id": "...", "exit_ip": "...", "sync_ok": true, "sync_error": "",
     "error": "", "attempts": 1, "duration": 12.3, "log_file": "...", "started_at": "...", "finished_at": "..."},
    {"index": 2, "status": "failed", "failure_stage": "otp", "...": "..."}
  ]
}
```

`failure_stage` 取值：`proxy`（传输/代理类失败）/ `register`（pre_send、confirm-otp、register-completion）/ `otp`（send-otp、等验证码）/ `sync`（注册成功但 muse2api 同步失败，或同步阶段异常）/ `other`。既有控制台输出与 `summary.json` 语义不变。

## Roxy 环境 + 协议注册

Roxy 页面内 fetch 只在首次请求前加载一次同源轻量页 `https://muse.ai/robots.txt` 来建立上下文，不再整页加载首页（可用环境变量 `MUSE_PREPARE_PATH` 修改）；启动参数默认带低流量 Chrome flags，避免图片/字体/后台更新占用代理流量。

`registration_driver=roxy` 时，每个账号在 RoxyBrowser 里创建独立 Profile（写入该账号的 Sticky 代理与随机系统指纹），注册协议仍由 `musepy/client.py` 发送，只是在 Roxy 页面内用 `fetch` 执行，不写任何 DOM 操作：

```
create_profile(proxyInfo) → open_profile → Selenium 挂接 → 页面内 fetch 走协议
  → 导出 Cookie/localStorage 快照 → 关闭窗口（保留 Roxy 环境）→ 保存数据库
```

数据库保存 `roxy_profile_id`、`roxy_workspace_id`、`roxy_os`、`roxy_proxy_info`、`browser_snapshot`（Cookie + 存储）。之后用 `python -m musepy.profiles open <email>` 即可重新打开同一环境；若环境已不存在，会按保存的 OS/代理重建环境并写回 Cookie 与存储。

### Windows GitHub Actions（Roxy 4.0.5 + 本地 API）

`.github/workflows/win-roxy-register.yml` 在 `windows-latest` 上完成：

1. 安装 **RoxyBrowser 4.0.5**（x64，校验 SHA256）
2. 从 Roxy 官方接口下载 **RoxyChrome 152** 内核到 `%APPDATA%\RoxyBrowser\chrome-bin\152`（`roxy-unlimited-windows` 支持版本）
3. 启动 `roxy-unlimited-windows` 本地 API（:50001，无头），运行 `scripts/roxy_local_probe.py` 验证“Roxy 环境 + 页面内协议 fetch”
4. 若仓库配置了 secret `TEMPMAIL_LOL_API_KEY`，用 tempmail.lol 跑完整注册（可选 secret `PROXY`）

在仓库 Settings → Secrets 添加 `TEMPMAIL_LOL_API_KEY`（在 <https://tempmail.lol/account> 免费注册获取），然后手动运行该 workflow。

## 验证码提取规则

`musepy/tempmail.py` 的 `extract_otp` 挂两级正则，按优先级尝试：

1. 带关键词上下文的 4-8 位数字（`code` / `verify` / `otp` / `認証` / `인증` 等中英日韩关键词）
2. 兜底：正文第一组 4-8 位数字

验证码邮件迟迟没到时，登录 <https://chat-tempmail.com> 可直接看该邮箱的网页版收件箱。

## Webhook 秒级收码（可选）

轮询之外，chat-tempmail.com 还支持 Webhook 推送：通过
`POST /api/webhook` 配置（`url` + `enabled`），新邮件会立刻 POST 到你的服务器，
Header 为 `X-Webhook-Event: new_message`，Body 含 `content`/`html`/`subject`，
可直接复用 `extract_otp` 提取验证码。适合批量并发注册的场景。

## 几个容易踩的坑（muse.ai 协议）

### 1. `confirm-otp` 必须带 `supports_muse_link_transparency: true`

```json
{"otp_code":"123456","remember_device":true,"supports_muse_link_transparency":true}
```

### 2. `register-completion` 的姓名字段语义

```json
{
  "date_of_birth": "1993-11-14",
  "first_name": "三郎",
  "last_name": "近藤",
  "tos_content_version": "ntm_create_account:default_v1_meta_account_v3+docs_v2",
  "remember_device": true
}
```

`first_name` 是名、`last_name` 是姓，与直觉相反。生日早于约 18 年前会返回 403——同一会话同一份姓名，只把生日从 2013 改成 1993 就能从 403 变 200。

### 3. `restart` 的 body 不是空对象

```json
{"resume": false}
```

### 4. `accept-tos` 是会话激活开关

注册完成后 `GET /api/hatch/invite` 会是 403。必须先调 `accept-tos`，且 `disclosure_text` 要填完整日文文案（不是随便一个字符串），之后 invite 才返回 200。

### 5. `vm/wake` 缺失会让兑换误报

不调 `vm/wake` 直接兑换，即使是有效码也会返回：

```json
{"success":false,"reason":"invalid","detail":"この招待コードは存在しません"}
```

需要先从已登录页面提取 `vmId`：

```python
re.search(r'vmId[\\"]*:[\\"]*([0-9a-fA-F-]{36})', html)
```

### 6. 兑换失败原因的含义

| reason | 含义 |
|---|---|
| `redeemed` | 成功 |
| `already_redeemed` | 本账号已经兑换过一个码 |
| `used_up` | 该码达到 30 次使用上限 |
| `invalid` | 码不存在，或没调 `vm/wake` |

## Cookie

注册成功后 `hatch_sess` 由 `register-completion` 的响应头下发（约 886 字符），这是后续所有 hatch 接口的凭证。`hatch_vml` 在注册阶段一直是被清空状态（`Max-Age=0`），不属于必需项。

## 埋点说明

站点前端会上报两类遥测：

- **falco**（`POST /api/falco`）—— 性能指标与业务交互事件，`machineId` 固定为 `not_set`
- **caa-events**（`POST /api/auth/caa-events`）—— 注册漏斗，通过 `navigator.sendBeacon` 逐步骤上报，同一 `waterfall_id` 贯穿全程

两者都不参与注册判定，缺省不影响流程能跑通。`musepy/falco.py` 与 `musepy/caa.py` 保留了完整实现，可通过配置关闭。

## 说明

本项目用于协议研究与学习。实际使用时请遵守目标站点与 chat-tempmail.com 的服务条款及当地法律法规。

## Contributing

Open an issue before a large change.

## License

`MIT` — see [LICENSE](LICENSE), which is the original licence and has not been modified.

## 远端数据库与 2FA（可选）

- `NEON_DATABASE_URL` / `DATABASE_URL`：远端 PostgreSQL 连接串（也可写入 `config.json` 的 `neon_database_url` 或 `database_url`）。
  注册成功后邮箱、临时邮箱收件 token（tempmaillol）、Profile 与 2FA secret 写入 `registered_emails`，`status=muse_registered`，供 GPT 项目接力注册。
  muse2api 使用自身数据目录下的 JSON 文件存储（`data/accounts.json` / `data/tasks.json`），不读取 Neon / PostgreSQL；Neon 仅是客户端侧的可选记录，与 muse2api 的存储无关。注册端只通过 `muse2api_url` 的 HTTP 接口（契约 v2）把账号推给 muse2api。
- `enable_2fa`：默认 `true`。用协议对 Meta Accounts Center GraphQL 开启 TOTP 2FA（`bootstrap` + `generate` + `enable`），Base32 secret 存入 `totp_secret`；Roxy 模式复用浏览器 Profile 的 Cookie/指纹/代理，不点击页面。
- 导出已有本地 Profile 到 Neon：`python -m musepy.neon_db export --db data/profiles.sqlite3`
- 查看 Neon 记录：`python -m musepy.neon_db list`
- 按账号类型批量提取卡密（直接读远端数据库，数据库连接串只留在本机）：
  ```bash
  # 导出 0 次邀请额度账号（发卡侧可用另一个商品区分已拉满账号）
  python -m musepy.neon_db cards --state empty --status muse_registered --format csv --out empty.csv
  # 已拉满账号
  python -m musepy.neon_db cards --state full --status muse_registered --format csv --out full.csv
  # 未拉满（empty + partial）或全部类型
  python -m musepy.neon_db cards --state unfilled --format json --out unfilled.json
  python -m musepy.neon_db cards --state all --limit 0 --format txt --out all.txt
  # 直接推送到 dujiao-next 卡密库存（需要非超管管理员创建的 dj_admin_ 令牌，
  # 令牌需有 card-secrets/batch 权限；建议给「满额度」和「0 次」各建一个商品）
  DUJIAO_BASE_URL=https://你的发卡站 DUJIAO_ADMIN_TOKEN=dj_admin_xxx \
    python -m musepy.neon_db cards --state full --status muse_registered --product-id 1 --note full
  ```
  对接方式：本机脚本用 `NEON_DATABASE_URL` 直连远端数据库筛选并生成卡密，只通过 HTTPS 调用 dujiao-next 的
  `POST /api/v1/admin/card-secrets/batch`（`Authorization: Bearer dj_admin_...`）把卡密推入库存；
  发卡站不直连、也不需要远端数据库凭据，数据库地址不会暴露给外部。`--state` 支持 `all` / `empty` /
  `partial` / `full` / `unfilled`，`--format` 支持 `txt` / `csv`（dujiao-next 导入模板 `secret` 列）/ `json`，
  `--limit 0` 表示全部提取，不填 `--product-id` 时只导出文件或输出到终端。
- 需要 GitHub secret：`NEON_DATABASE_URL`（workflow 已自动导出并上传 `data/profiles.sqlite3`）。
- 需要依赖：`psycopg2-binary`（已加入 `requirements.txt`）。
