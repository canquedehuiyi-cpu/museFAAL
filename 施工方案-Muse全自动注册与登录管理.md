# Muse 全自动注册 → 全自动登录管理 → 逆向 API 外方可用：完整施工方案

> 版本：v1.0（待确认稿）· 2026-12-19
> 基线：注册端 `googlelength025/Muse-Auto-Register` @ `5bd2875`；账号池端 `czg86389-hub/muse2api` @ `3db24a1`（v1.6.17）
> 本地路径：`D:\AI编程库\项目库\进行中的项目\注册类项目研发\`（两仓库均为浅克隆，工作区干净，未改动）
> 状态：**仅方案，尚未修改任何代码**。确认后按第 10 节里程碑施工；文末第 13 节为需要拍板的事项。

证据标签约定：
- 【静】= 静态代码核实过（带文件/行号）；【动】= 上一轮已在本机用 ASGI 内适配器跑通（未连真实 muse.ai）。
- 【未】= 尚未在真实 muse.ai / 真实代理 / 真实外网环境实测，必须进入真实验收里程碑（M5）验证。

---

## 0. 一页摘要

| 目标 | 现状 | 本方案要做的 |
|---|---|---|
| G1 全自动注册 | 主体流程已有（临时邮箱 → Roxy/协议注册 → 2FA → Profile 落库 → 同步 muse2api）；有 1 个会导致「注册成功却丢 Profile」的失败隔离缺陷【静】；同步调用不幂等、无重试；邀请码调用打向不存在的接口（404 被吞）【动】 | 修失败隔离（R1）；加幂等与重试（R2）；代理/出口 IP/指纹快照随注册落库（R3）；批量结果可追溯（R4） |
| G2 全自动登录管理 | muse2api 有保活循环（900s tick）、到期判定、One-Tap/VM 续签、cookie 轮换回写、busy 租约【静】；但「默认不保活」的文档说明是错的（导入后下一轮保活会自动接管）；`/relogin` 只是 `test_account` 的别名，不是真重登【静】；One-Tap 在真实账号上是否可用【未】 | 明确账号状态机与调度（L1/L2）；空档补齐：导入即入队、busy 跳过不记失败、失败退避（L2）；One-Tap/VM 真实链路验收（L3）；失效处置与（可选二期）真重登（L4） |
| G3 接口一致 | 核心导入链路一致【动】；4 个扩展字段被 pydantic 静默丢弃；`invite-sync` 服务端无路由（404）；README 关于共享 Neon 表的说法不成立【动】 | 契约 v2 + 能力发现 `GET /admin/meta`（第 4 节）；以 `profile_id` 为幂等键；客户端按能力调用 invite-sync（D1 二选一） |
| G4 批量登录的每账号隔离与 IP | **已具备**：每次操作独立 `BrowserContext` + 每账号独立 `HTTPProxyRelay`（不回退直连）、账号租约互斥、并发信号量、cookie 不对外【静】。**缺口**：所有账号共用同一个 Chromium 进程与 user-data-dir（同一指纹）；无 WebRTC/QUIC 防泄漏参数；无代理账号会直连（服务器 IP 裸奔）；sticky 代理默认 TTL 仅 30 分钟（登录期出口 IP 连续性无保证）；无出口 IP 台账/巡检；客户端批量允许 `max-per-ip=6`（与「一号一 IP」冲突）【静】 | 见第 7 节（施工项 I，重点章节）：一号一会话、一号一出口 IP 且全生命周期不漂移、强制代理模式、泄漏封堵 + 泄漏自检、指纹一致（context 级模拟；可选一号一进程）、账号-IP 台账与巡检、并发 ≤ 唯一 IP 数 |
| G5 逆向 API 外方可用 | README 已给 Caddy 反代 + 前置 key 拆分模板【静】；`MUSE2API_HOST` 默认 `0.0.0.0`（不设就会全监听）【静】；无 TLS/限流/配额/监控落地 | 第 8 节：仅暴露 `/v1/*`、前置 key ↔ 内部 admin key 分离、TLS、SSE 不缓冲、限流/并发、健康检查、日志与备份、部署与 runbook；`MUSE2API_HOST=127.0.0.1` + `REQUIRE_PROXY` 硬门 |

一句话结论：**核心链路已通，缺口集中在「失败隔离/契约/保活观测/隔离与 IP/对外网关」五处；本方案按 M1–M5 五个里程碑推进，M5 真实联调需要授权与预算。**

---

## 1. 目标、非目标与验收标准

### 1.1 最终目标（Definition of Done）

- **G1 全自动注册**：一条命令可批量注册 muse.ai 账号（N 个、W 并发）；每个成功账号自动完成 Profile 持久化、2FA 信息保存、同步进 muse2api 账号池；任何一步失败不丢已产生的资产（Profile/卡密/账号 ID），失败原因可追溯、可重跑且不重复建号。
- **G2 全自动登录管理**：账号导入账号池后无需人工干预：自动首检 → 自动保活（48h VM 续租 + One-Tap 30d/90d 免密续签）→ 到期前续签 → 有效/失效/代理异常状态可观测；账号失效自动标记并可被运维发现；服务重启后状态与 cookie 不丢。
- **G3 接口契约一致**：注册端 ↔ 账号池端有唯一、书面化、可验证的契约（v2），双方按能力协商；不再有「静默丢弃字段」「404 被吞」「文档与行为相反」。
- **G4 批量登录每账号隔离与 IP**：N 个账号并发登录/保活/生成时：每次操作一个独立浏览器上下文；每个账号绑定唯一且全生命周期稳定（或漂移即停）的出口 IP；账号间出口 IP 不重合；不泄漏服务器真实 IP/本地 IP（WebRTC/QUIC/DNS）；无代理账号在对外模式下不可用。
- **G5 逆向 API 外方可用**：外部客户端经 HTTPS 域名的 `/v1/*` 可用（OpenAI 兼容：/v1/models、/v1/chat/completions、/v1/responses、/v1/messages、/v1/images/*、/v1/videos/*、/v1/media/*）；只暴露 `/v1/*`，`/admin` 绝不外露；前置 key 与内部 key 分离；无 key 401、超限 429；流式（SSE）不缓冲；有部署/备份/升级/轮换 key 的 runbook。

### 1.2 非目标

- 不向外部开放注册能力或账号池管理接口；不做对外 Web 前端/计费系统。
- 不承诺规避平台风控或保证账号不被封；风控风险与合规责任见第 12 节。
- 不在本方案内做多租户配额系统（先由网关限流承担，见 D6）。
- 不主动向两个上游仓库提交 PR / 推送远程（改动只落本地分支，见 D7）；不提交、不推送、不发布任何内容。

### 1.3 验收标准（可执行判据）

| 编号 | 判据 | 验证方式 | 对应 |
|---|---|---|---|
| AC-1 | 同步阶段任何异常（网络/超时/非 JSON/字段类型），Profile 仍落库且 `muse2api_account_id` 在成功重试后写回 | 故障注入单测 | R1 |
| AC-2 | 同一 `profile_id` 重复导入返回同一账号 ID（`deduped=true`），账号数不增 | 集成测试 | R2 / 契约 |
| AC-3 | 客户端不再对 muse2api 发出必然 404 的 invite-sync（或服务端已具备该能力并按能力协商） | 契约测试 | D1 |
| AC-4 | 导入后 ≤ 1 个保活周期（默认 900s，加唤醒后 ≤ 60s）内 `last_keepalive` 被更新；真实账号可见 | M5 观测 | L2 |
| AC-5 | 并发 N 个操作期间，任一时刻任一账号至多 1 个浏览器上下文/操作；忙账号被跳过而非记为失败 | 单测 + 日志 | I-6 / L2 |
| AC-6 | 无代理账号在 strict 模式下被拒绝导入或不可调度（生成/保活/测试全部拒绝） | 单测 | I-5 |
| AC-7 | 泄漏自检：代理下页面实测出口 IP == 绑定 IP；WebRTC 无 host 候选；关闭页面后无残留上下文 | 本地可复现测试 | I-4 / I-7 |
| AC-8 | 两个账号并发使用不同代理时，彼此页面看到的出口 IP 各自等于绑定值，cookie 不串号 | 双本地代理 E2E | I-1..I-4 |
| AC-9 | 出口 IP 台账：重复出口 IP 的第二个账号被拒绝或告警；出口 IP 变化触发 `ip_drift` 并暂停调度 | 单测 + M5 巡检 | I-2 / I-3 |
| AC-10 | 登记指纹生效：登录页 `navigator.userAgent`/`platform`/`language`/时区与 Profile 快照一致 | 单测（CDP 读回）+ M5 | I-4 |
| AC-11 | 外网 HTTPS：`/v1/models`、`/v1/chat/completions`（流式）可用；无 key 401；`/admin/*` 外部 404；限流返回 429 | 外网实测 | A1–A3 |
| AC-12 | 真实账号 T+0/T+1h/T+24h/T+48h/T+7d 观测存活率、`last_keepalive` 更新、IP 未漂移 | M5 观测表 | 验收 |

---

## 2. 现状基线（已核实事实）

### 2.1 已确认可运行的部分

- 【动】真实 `Muse2ApiSync.sync_account()` 经 ASGI 适配器打到真实 `app.py`：`POST /admin/accounts` 200，返回 `added[0].id`、`count=1`、`essential_missing=[]`；`GET /admin/accounts` 可见 `enabled=true`、`essential_ok=true`、`one_tap_ready=true`（带 `__Host-hatch_one_tap` 时）；缺 key / 错 key 401。
- 【动】proxy 负载格式兼容（含特殊字符密码）；cookies 中 9 个临时认证 cookie 被服务端清洗；`invite-sync` → 404 `{"detail":"Not Found"}` 被客户端容忍（打印「邀请码：无」）。
- 【静】muse2api 隔离骨架：`engine._open_page()` 每次 `Target.createBrowserContext`（带 `proxyServer=relay.url`、`proxyBypassList="<-loopback>"`），失败即 `MuseProxyError` 不回退共享页/直连（`engine.py:533-581`）；`proxy.py` 的 `HTTPProxyRelay` 只转发到指定上游；`ACCOUNT_POOL`/`GEN_LOCK`/`_account_operation`（`app.py:154-308`）实现账号租约与并发上限；`store.public_account` 不暴露 cookies/proxy 明文（`store.py:194-198`）。
- 【静】保活：`_startup` 起 `_keepalive_loop`（`app.py:3585-3598`、`3262-3294`）→ `run_keepalive_all`（`3151-3196`）→ `needs_run` 含 `not last_ka`（新账号必被接管）→ `_probe_account_sync`（`3090-3148`）→ `engine.renew_session_http(..., wake_vm=True, proxy=_account_proxy(acc))`。
- 【静】同步元数据：`POST /admin/accounts` 接受 `label/cookies/cookie_header/batch/expires/proxy`（`app.py:728-734`）。

### 2.2 已核实缺口（带出处）

| 编号 | 缺口 | 证据 |
|---|---|---|
| B1 | **失败隔离缺陷（A 级）**：同步块仅捕获 `Muse2ApiSyncError`；`curl_cffi` 网络/超时异常、`r.json()` 非 JSON、`int(v)` 等会穿透，跳过 `profile_store.save(profile)`；协议模式（`roxy_session is None`）下外层 `finally` 也不保存 → 已注册成功的 Profile 丢失 | `example_register.py:558-585`（`except Muse2ApiSyncError` 在 582）、`587`、外层 `finally` 649-664（`if roxy_session is not None:` 653） |
| B2 | **契约漂移**：客户端发送 `registered_at/own_invite_code/profile_id/invite_max_count`，服务端 `AccountRequest` 无这些字段 → 静默丢弃；客户端默认 `muse2api_fill_invite=true` → 每次导入多发一次必 404 的 `POST /admin/accounts/{aid}/invite-sync`；服务端 53 条路由无任何 invite 路由 | `musepy/muse2api_sync.py:65-72,106-122`；`app.py:728-734`；【动】404 |
| B3 | **文档与行为相反**：README 称「默认不保活、不激活」「共享 Neon 表」；实际服务端保活循环会自动接管新导入账号（`not last_ka` 必跑），且服务端无 Neon 相关实现 | `README.md:94-95,114,294`；`app.py:3169-3176`；【动】 |
| B4 | **同步不幂等、无重试**：重复同步会重复建账号；失败只打印不重试、无死信清单 | `musepy/muse2api_sync.py:44-131`；`example_register.py:582-583` |
| B5 | **`relogin` 名不副实**：`/admin/accounts/{aid}/relogin` 与 `/admin/test` 是同一实现（浏览器刷新 + 读额度），不是真正重新登录；两个仓库都没有重登能力 | `app.py:2731-2777`；客户端 `grep relogin` 无结果 |
| B6 | **「默认不保活」风险**：导入即被后台保活接管虽然符合目标，但若运营方以为「不激活」而直接对客对外，会立即消耗账号会话；需文档 + 显式开关说明 | 同 B3；`app.py:3169-3181` |
| B7 | **隔离缺口（详见第 7 节）**：共享 Chromium 指纹 / 无 WebRTC、QUIC 参数 / 无代理直连 / 代理 TTL 30 分钟 / 无出口 IP 台账 / 客户端 `--max-per-ip` 默认 6 | 见 7.1 |

### 2.3 尚未验证、必须进入真实环境的事

- 【未】真实注册得到的 cookie 集合是否包含 `__Host-hatch_one_tap`、`hatch_native_auth_device`（决定 One-Tap 30d/90d 是否可用）。
- 【未】真实 muse.ai 的保活/续签/One-Tap 运行时行为（现有只有离线单测 `tests/test_onetap_renewal.py`、`test_session_health.py` 等）。
- 【未】`curl_cffi` 真传输、Roxy 浏览器真实链路。
- 【未】仅凭 cookies（无 localStorage）在 muse2api 的浏览器里能否稳定登录（`ensure_page` 走 cookie → `/thread/new` 的登录判定）。
- 【未】真实代理的 TTL/会话行为与出口 IP 漂移情况。
- 【未】对外网关的外网可达性与限流效果。

---

## 3. 目标架构

```
                          外部调用方（OpenAI/Anthropic 兼容客户端）
                                        │ HTTPS + 前置 key
                                        ▼
                 ┌──────────────────────────────────────────┐
                 │  Caddy / Nginx 网关（TLS，仅 /v1/*，        │
                 │  前置 key 校验 → 换内部 key，限流，SSE 不缓冲）│
                 └──────────────────┬───────────────────────┘
                                    │ 127.0.0.1:18610（Authorization=内部 MUSE2API_KEY）
                                    ▼
 ┌─────────────────────────────────────────────────────────────────────────────┐
 │ muse2api 单进程（勿多 worker：store 为进程内 JSON 原子写）                      │
 │  app.py  账号池 admin API / OpenAI 兼容 /v1 / 保活调度 / 租约                  │
 │  store.py accounts.json（原子写）+ 新增隔离/IP 台账字段                         │
 │  engine.py 共享 headless Chromium（每操作独立 BrowserContext + 每账号 relay）    │
 │  proxy.py HTTPProxyRelay（只转发、不回退直连）                                  │
 └───────────────────────┬─────────────────────────────────────────────────────┘
                         │ 每账号独立 sticky 代理会话（session_id 唯一、TTL ≥ 账号寿命）
                         ▼
                      muse.ai
                         ▲
                         │
 ┌───────────────────────┴─────────────────────────────────────────────────────┐
 │ 注册机 Muse-Auto-Register（本地/内网，不对外暴露）                              │
 │  example_register.py / batch_runner.py / musepy/*                           │
 │  Roxy 浏览器（随机 OS 指纹）或协议驱动；每账号唯一代理会话；Profile 落 SQLite    │
 └──────────────────────────────┬──────────────────────────────────────────────┘
                                │ 契约 v2：POST /admin/accounts（Bearer，幂等 profile_id）
                                └──────────────────────────────────────────────┘
```

数据流（单账号生命周期）：
注册完成（Profile + 代理 + 指纹快照 + exit_ip）→ 契约 v2 导入（幂等）→ 服务端落库（台账校验：IP 唯一 / 必带代理）→ 保活唤醒 → 首检（`renew_session_http` 走该账号代理）→ 置 healthy → 周期巡检（保活 + 出口 IP 复核）→ 生成/对话（租约 + 独立上下文 + 指纹模拟）→ 到期前 One-Tap/VM 续签 → 失效则 `expired` 告警。

---

## 4. 接口契约 v2（注册端 ↔ 账号池端）

### 4.1 设计原则

1. **向后兼容**：v1 字段不改名、不改义；新字段全部可选，缺省即旧行为。
2. **能力协商**：客户端首次同步前读一次 `GET /admin/meta`（进程内缓存）获取 `contract_version` 与 `capabilities`；旧服务端 404/不可用时按 v1 处理：不发送 5 个 v2 新字段（`contract_version / exit_ip / proxy_country / proxy_session_id / fingerprint`），保留 v1 基线本来就发送的 4 个字段（`profile_id / registered_at / own_invite_code / invite_max_count`，旧服务端忽略未知字段）；`fill_invite=true` 时按旧行为调用 invite-sync 并容忍 404（默认 `muse2api_fill_invite=false` 不调用；新服务端 `capabilities.invite_sync=false` 时跳过）。**（勘误 2026-12-19：原「不发 extras、不调 invite-sync」与实现不符，以本条为准。）**
3. **幂等**：`profile_id` 作为幂等键；重复导入 = 更新会话字段，不新增账号。
4. **显式失败**：客户端只有「成功 / 可重试失败 / 不可重试失败」三类，不再有被静默吞掉的路径。

### 4.2 `POST /admin/accounts` 请求 schema v2

| 字段 | 类型 | 必填 | v2 行为 |
|---|---|---|---|
| `label` | str | 是 | 不变 |
| `cookies` / `cookie_header` | dict / str | 二选一 | 不变（服务端清洗临时 cookie） |
| `expires` | dict<str,int> | 否 | 不变 |
| `proxy` | {server, username?, password?} | **strict 模式必填** | 不变 + 台账校验（见 7.4） |
| `contract_version` | int | 否（默认 1） | 2 时启用扩展语义 |
| `profile_id` | str | 否 | **幂等键**；落库 `profile_id`；已存在 → 更新并返回既有 `id` |
| `registered_at` | int | 否 | 落库 `registered_at` |
| `own_invite_code` | str | 否 | 落库（仅存，不执行邀请） |
| `invite_max_count` | int | 否 | 落库；取值范围 0–1000（越界 422） |
| `exit_ip` | str | 否（strict 建议必填） | 注册时经同一代理实测的出口 IP；落库并参与 IP 唯一性校验 |
| `proxy_country` | str | 否 | 落库；用于时区/语言映射 |
| `proxy_session_id` | str | 否 | 落库；唯一性校验（同 session 不允许绑两个账号） |
| `fingerprint` | object | 否 | `{os, platform, ua, lang, locale, timezone, viewport:{width,height}}`；登录上下文模拟用（7.4 I-4） |

响应（200）：
```json
{
  "added": [{"id": "a64350e4e01e", "label": "user@example.com", "cookie_count": 7, "expires_at": 1768..., "deduped": false}],
  "count": 1, "essential_missing": [], "warning": "",
  "contract_version": 2,
  "isolation": {"ok": true, "exit_ip": "203.0.113.7", "ip_conflict_with": null}
}
```
- `deduped=true` 时 `added[0].id` 为已有账号 ID（客户端 `sync_res["account_id"]` 逻辑不变）。
- `warning` 是 **string**：无告警为 `""`（空串，非 `null`），warn 模式/缺 `exit_ip` 提示时为非空文本（**勘误 2026-12-19**：原示例 `null` 以本条为准）。
- 幂等命中且账号正被占用（busy）→ 409 `{"detail": "账号正在执行任务或检测，请稍后再试"}`，客户端可重试。
- `strict`（`MUSE2API_REQUIRE_PROXY=1`）下：无 `proxy` → 400（或 422 明确错误码）；`exit_ip` 与现有账号冲突 → 409 `ip_conflict`（可由 `MUSE2API_IP_GUARD=warn` 降级为告警）。

### 4.3 `GET /admin/meta`（新增，admin 鉴权）

```json
{
  "name": "muse2api", "version": "1.6.17+", "contract_version": 2,
  "capabilities": {
    "account_extras": true, "idempotent_profile": true, "invite_sync": false,
    "leak_check": true, "require_proxy": true, "fingerprint_emulation": true
  }
}
```
客户端 `sync_account()` 首次调用前读一次（缓存到进程）；`invite_sync=false` 时不再发 `POST .../invite-sync`。

### 4.4 错误语义与重试

| 结果 | 客户端处理 |
|---|---|
| 200 且 `added[0].id` | 成功，写 `profile.muse2api_account_id` |
| 400 / 401 / 403 / 422 | 不可重试：打印明确原因（`muse2api_key` 错、cookies 缺本质 cookie、字段不合法），进死信清单；**不影响 Profile 落库** |
| 409（busy / ip_conflict） | 可重试（退避），ip_conflict 需人工处理 |
| 5xx、超时、连接错误、200 非 JSON | 可重试：3 次（0.5s / 2s / 5s + 抖动）；仍失败 → 死信清单 `data/sync_failed.jsonl`（含 profile_id、原因、时间），Profile 已落库，可用 `scripts/resync_muse2api.py`（新增）按 profile_id 重放（幂等） |

### 4.5 invite-sync 的二选一（D1）

- **方案 1（推荐，M1 执行）**：客户端默认 `muse2api_fill_invite=false`；仅当 `capabilities.invite_sync=true` 才调用；服务端落库 `own_invite_code/invite_max_count` 但暂不执行邀请；README 与注释同步改。
- **方案 2（M1 可选/二期）**：服务端实现 `POST /admin/accounts/{aid}/invite-sync`：复用注册端已逆出的 invite 协议（`musepy/client.py` 的 `invite()/redeem()/get_own_invite_info()/scratch_code()`，`client.py:281-368`），在账号代理下执行「用户码兑换 + 自己账号拉满」。需要确认邀请业务是否仍需要；实现后 `capabilities.invite_sync=true`。

### 4.6 保活触发语义（修正表述）

- 导入后**自动**进入保活队列：`needs_run` 含 `not last_ka`（`app.py:3169-3176`），当前最迟 1 个 tick（900s）被接管；M2 增加 `KEEPALIVE_WAKE` 事件，导入后尽快唤醒（≤ 60s）。
- 客户端 `trigger_keepalive=False` 保持「导入时由服务端调度」，不阻塞注册流程；文档改名为「导入后由账号池自动接管保活」。
- 若要「只入库不保活」：新增 `MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS` 已存在（`config.py`），文档给出明确做法（enabled=false 或配置）而不是写「默认不保活」。

---

## 5. 施工项 R：全自动注册流水线（Muse-Auto-Register）

### R1 失败隔离修复（P0，M1）
- `example_register.py:558-585`：同步块改为 `except Exception as se:`（保留 `Muse2ApiSyncError` 分支做友好文案），任何异常都只影响 `muse2api_account_id` 写回，不中断后续 `profile_store.save(profile)`（587）。
- 外层 `finally`（649-664）：协议模式也要兜底保存 Profile（若 `profile` 已构建且尚未保存）；保存失败也要打印，不静默（`except Exception: pass` 改为打印错误）。
- `try/except` 内先把 `profile.muse2api_sync_error` 写进 `profile.extra`，便于事后重放。
- 单测：mock syncer 抛 `RuntimeError` / `TimeoutError` / 返回非 JSON → 断言 profile 已落库、进程退出码不为 0 且输出含失败原因。

### R2 同步幂等与重试（M1）
- `musepy/muse2api_sync.py`：
  - `_request()` 统一处理超时/连接异常/非 JSON（`ValueError`）→ 抛 `Muse2ApiSyncError(retryable=True/False)`；
  - 重试策略见 4.4（3 次退避，仅 retryable）；
  - 首次 `GET /admin/meta` 能力探测并缓存（404/非 200 → 视为 v1：不发 5 个 v2 新字段、不发 `contract_version`；`fill_invite=true` 时沿用旧行为调用 invite-sync 并容忍 404）——勘误同 §4.1；
  - 传 `profile_id`、`registered_at`、`own_invite_code`、`invite_max_count`、`contract_version=2`、`exit_ip`、`proxy_country`、`proxy_session_id`、`fingerprint`；
  - 幂等结果 `deduped=true` 视为成功。
- 新增 `scripts/resync_muse2api.py`：读 SQLite 中 `muse2api_account_id=''` 但 `cookies` 非空的 profile，逐条重放（幂等、限速、汇总）。

### R3 代理/IP 与指纹快照随注册落库（M1–M2）
- `musepy/profiles.py` 增加列（带迁移）：`exit_ip TEXT`、`exit_proxy_at INTEGER`、`fingerprint_json TEXT`（或复用 `extra`）；`AccountProfile` 增加 `exit_ip`、`fingerprint` 字段。
- 注册成功、同步前：用**同一个代理**探测一次出口 IP（如 `GET https://api.ipify.org?format=json`，走 `profile.proxy_dict`），写入 `exit_ip`；探测失败不阻塞注册，但记 warning 且 `exit_ip=''`（strict 模式下会被服务端拒绝 → 触发重试/换代理）。
- 指纹快照：Roxy 模式从 `roxy_session.snapshot()` 的 `user_agent` + `roxy_os` + `lang`/`country` 组装 `fingerprint`（`os`、`platform`=Win32/MacIntel、`ua`、`lang`、`locale`、`timezone` 由 `country` 映射或配置覆盖、`viewport`）；协议模式用 `impersonate`（如 chrome131）+ `roxy_os` 推导 UA。
- `musepy/proxy_pool.py`：`ttl_minutes` 默认从 30 改为长期值（默认建议 43200 分钟 = 30 天，或按 provider 上限；见 7.5），保留 `{ttl}` 模板；`allocate()` 生成 `session_id` 时检查进程内已分配集合与 SQLite 中历史 `proxy_session_id`，避免重复。
- `batch_runner.py:285` 的 `ttl_minutes=int(cfg.get("proxy_ttl_minutes") or 30)` 同步改用新默认；严格模式默认 `batch_max_per_ip=1`（新增 `strict_proxy: true` 开关；非严格保留 6 供开发）。

### R4 批量调度与结果汇总（M2，轻量）
- `batch_runner.py`：每轮输出结构化 `run_report.json`（成功/失败/跳过、每账号 profile_id、muse2api_account_id、exit_ip、失败阶段）；失败阶段分类（otp_timeout / register_error / sync_error / proxy_error / ip_missing）；不补号。
- 保持 `--max-per-ip` 语义，但在 strict 模式下必须为 1。

### R5 2FA / 云端卡密（保留，小修）
- 2FA 密钥、Neon 卡密/接力库写库失败隔离已有 try/except（589-615），确认异常不阻断 Profile 保存；文档写明 Neon 是客户端侧可选记录，muse2api 不读 Neon（修正 README:294 的说法）。

### R6 文档校正（M1）
- README 94-95、114、294：删「默认不保活」歧义、删「共享 Neon 表」、说明 invite-sync 能力协商。

---

## 6. 施工项 L：全自动登录管理（muse2api）

### L1 账号状态机（M2）
在 `store.py` 账号记录增加（保持旧字段兼容）：`state`（字符串）、`state_reason`、`state_at`、`consecutive_failures`。

| state | 含义 | 进入条件 | 退出条件 |
|---|---|---|---|
| `imported` | 刚导入未验证 | add_account | 首检成功 → healthy；失败 → 按失败类型 |
| `healthy` | 会话有效且余量充足 | 首检/保活成功 | 临期 → renew_due；失败 → degraded；401 → expired |
| `renew_due` | 临期/one_tap_due | `expires_at`/`one_tap_due`（已有计算） | 续签成功 → healthy |
| `degraded` | 临时失败/未确认（5xx、超时、代理错误） | 可重试异常 | 重试成功 → healthy；连续 ≥3 次 → expired/proxy_error |
| `proxy_error` | 代理不可用（407、relay 失败） | `MuseProxyError` | 代理恢复 → 重检 |
| `ip_drift` | 出口 IP 与台账不一致 | 巡检（I-2） | 人工确认/换绑代理 |
| `expired` | 确认失效（MuseAuthError/401） | 认证失败 | 补 cookie（`/cookies`）或重登后回 healthy |
| `disabled` | 人工停用 | admin | 人工启用 |

- `store.pick_account` 只挑 `healthy`（及可调度状态）账号；`ip_drift`/`proxy_error`/`expired`/`disabled` 不参与生成。
- `public_account` 暴露 `state` 及台账摘要（不暴露密码）。

### L2 保活调度加固（M2）
- **导入即唤醒**：`_keepalive_loop` 用 `asyncio.Event`（`KEEPALIVE_WAKE`）替代纯 `sleep(900)`；`POST /admin/accounts` 成功后 `set()`；周期改为 `MUSE2API_KEEPALIVE_INTERVAL`（默认 900）。
- **busy 不记失败**：`run_keepalive_all` 遇 `res.busy==True` → 记 `skipped(busy)`、不计入 `touch_keepalive`、下轮重试（当前 `_probe_account_sync` 已返回 `busy` 字段，`app.py:3137-3138`）。
- **失败退避**：`consecutive_failures` 1→下轮，2→2 个周期，3→4 个周期（封顶 1h），成功清零；认证失败在 `touch_keepalive(False)` 后把 `state` 置 `expired`，不自动禁用。
- **可选并行**：账号数 > 20 时保活可 2–4 路并发（每路 `asyncio.to_thread`，线程本地 proxy snapshot 已隔离）；默认保持串行 + 0.5s 间隔以降低同源突发。
- 单账号互斥沿用 `_account_operation`（409 → busy）；保活永不抢占生成中的账号。

### L3 One-Tap / VM 续签链路观测（M2–M3）
- 保持 `renew_session_http(..., wake_vm=True, proxy=...)`（`app.py:3096-3097`）不变；在其返回中已有 `one_tap_renewed/vm_state/wake_ok`。
- 台账补 `last_renew_type`（`one_tap` / `vm` / `none`）、`last_renew_at`，在 `/admin/accounts` 展示。
- M5 真实账号首要观测 `__Host-hatch_one_tap` 是否存在：无 → One-Tap 不可用，只能 48h VM 维持；备选路径（若实测缺失）：把注册时「记住设备」/One-Tap cookie 的采集补进注册流，或接受 48h 保活频率。此点列为 M5 的 Go/No-Go 检查项。

### L4 失效处置与（可选）真实重登（M3）
- 现状：`/admin/accounts/{aid}/relogin` = `test_account` 别名，只做浏览器刷新 + 额度读取（`app.py:2731-2777`），**不是重登** → 文档必须改名/标注为 «复检»，避免运维误判。
- 失效后路径：
  1. `POST /admin/accounts/{aid}/cookies`（已有，`app.py:2779+`）补 cookie → 复检；
  2. 生效日志/告警（见 A3）；
  3. **真实重登（可选，二期，需 D-确认）**：用注册端保存的邮箱 + 密码 + TOTP 走登录协议（`musepy/client.py` 的 `send_otp/confirm_otp/confirm_two_factor/confirm_password/register_completion` 等）重新拿 `hatch_sess` 后回写。前提：邮箱长期可用（luckmail_outlook 等持久邮箱）且 Profile 有 `totp_secret`。仅对 durable 邮箱账号启用；不做则标记 `expired` 人工处理。

### L5 持久化/重启/备份（M2）
- 已有：JSON 原子写（`store.py`），重启后从 `accounts.json` 恢复；`_startup` 把中断任务标 failed。
- 补：`data/accounts.json`、`data/tasks.json`、`profile_root` 定时备份（每日 + 变更前）；恢复演练写入 runbook；`profile_root/generate` 共享 user-data-dir 的重启清理逻辑保持。

---

## 7. 施工项 I：批量登录的每账号隔离与 IP 治理（重点）

### 7.1 威胁模型与现状对照

| # | 风险 | 现状 | 结论 |
|---|---|---|---|
| T1 | cookie/存储串号（账号 A 的页面拿到 B 的登录态） | 每次操作 `Target.createBrowserContext`，关闭即 `dispose`；每账号独立 page；`_bind_account_proxy` 线程本地快照；`ACCOUNT_POOL` 租约 | **已具备**，加测试锁定（AC-5/AC-8） |
| T2 | 出口 IP 串号/合租（多账号共用 IP 被关联） | 每次 `HTTPProxyRelay` 只指向上游代理；但服务端**不校验**两个账号的出口 IP 是否相同；客户端 `--max-per-ip` 默认 6 / `batch_max_per_ip: 6` | **缺口**（I-2/I-3） |
| T3 | 服务器真实 IP 泄漏（无代理账号或代理失败回落直连） | 代理失败不回退（`engine.py:533-581`）；但**无代理账号**时 `Target.createBrowserContext` 不带 proxy、`request_proxy_context(None)` 直连（`engine.py:549-550`、`proxy.py:68-77`） | **缺口**（I-5 强制代理） |
| T4 | WebRTC/QUIC UDP 绕过 HTTP 代理泄漏本机/服务器 IP | `MuseEngine.start` 参数：`--headless=new`,`--no-sandbox`,`--disable-gpu`,`--disable-dev-shm-usage`,`--disable-background-networking`,`--no-first-run`,`--no-default-browser-check`,`--autoplay-policy=no-user-gesture-required`,`--window-size=1440,2400`,`--remote-debugging-port`,`--remote-allow-origins=*`,`--user-data-dir`,`about:blank`；**无** WebRTC/QUIC 相关参数 | **缺口**（I-4） |
| T5 | 指纹不一致/雷同：注册用 Roxy 随机 OS 指纹，登录用共享无头 Chromium（单 user-data-dir、无 UA/TZ/locale 覆盖）→ 同号跨环境指纹跳变、账号间同指纹 | `config.example.json`: `roxy_random_os_on_create: true`、`roxy_os_choices: Windows,macOS`；muse2api 登录上下文无任何 Emulation 覆盖；`fingerprint` 未上传 | **缺口**（I-4） |
| T6 | 登录期出口 IP 漂移：sticky 代理 TTL 默认 30 分钟，之后会话/IP 可能变化；服务端原样保存并 FOREVER 复用同一代理串 | `proxy_ttl_minutes: 30`（`config.example.json:29`、`proxy_pool.py:127`、`batch_runner.py:285`） | **缺口**（I-1 长 TTL/持久会话 + I-2 巡检） |
| T7 | 同账号并发（两个请求/保活同时操作同号） | `ACCOUNT_POOL.busy_accounts` + `_account_operation` 409；`GEN_LOCK` 并发上限；保活/测试/生成共用租约 | **已具备**（加 busy 跳过，L2） |
| T8 | 共享浏览器进程级状态（缓存/DNS/连接池）跨账号残留 | 单 Chromium + 单 `--user-data-dir=<profile_root>/generate`；context 只隔离 cookie/storage，不隔离磁盘缓存/DNS | **部分缺口**（基线方案可接受；B 方案彻底隔离） |
| T9 | 凭据/代理密码泄漏到日志或接口 | GET 账号脱敏；relay 错误不回显 header（`proxy.py:84-86`）；需检查新增日志/错误路径 | **保持 + 审计** |

### 7.2 目标规则（strict 模式硬约束）

- **R-I1 一号一会话**：每个账号注册时生成唯一 `session_id`（`secrets.token_hex(6)`，现有做法），永久绑定，不跨账号复用；服务端校验 `proxy_session_id` 不重复。
- **R-I2 一号一出口 IP**：每个账号注册时实测 `exit_ip` 并落库；账号间 `exit_ip` 不得相同（重复 → 拒绝导入或告警轮换）；`--max-per-ip` 在 strict 下强制为 1。
- **R-I3 出口 IP 全生命周期不漂移**：代理会话寿命 ≥ 账号预期寿命（默认 TTL 30 天，或供应商的持久/静态住宅会话）；服务端周期巡检出口 IP；变化 → 置 `ip_drift`、暂停该账号调度、告警。
- **R-I4 指纹一致**：登录上下文按注册快照模拟 UA/平台/语言/时区/视口；跨账号不产生相同且与注册矛盾的指纹。
- **R-I5 强制代理**：strict 下无代理账号不可导入/不可调度（生成、保活、测试、复检全部拒绝）；拒绝直连回退。
- **R-I6 防泄漏**：Chromium 参数封堵 WebRTC 非代理 UDP 与 QUIC；每次操作后可运行泄漏自检（页面出口 IP == 绑定 IP、WebRTC 无 host 候选）。
- **R-I7 单账号串行**：同一账号任一时刻 0 或 1 个操作；保活遇忙跳过。
- **R-I8 并发不超 IP 池**：同时进行的账号操作数 ≤ 账号数（每个账号唯一 IP）；`MUSE2API_CONCURRENCY` 默认 8，实际部署按账号数和内存调小（2GB 机器建议 1，见 README）。

### 7.3 I-1 代理会话生命周期与 IP 连续性（M2）

- `proxy_ttl_minutes` 默认值 30 → **43200（30 天）**（`config.example.json`、`proxy_pool.py:127`、`batch_runner.py:285` 三处统一）；`PROXY_TTL_MINUTES` 环境变量仍可覆盖。
- `StickyProxyProvider`：`{ttl}` 模板按供应商字段替换（现支持 `lifetime/sessionduration/sessttl/sesstime`，`proxy_pool.py`）；文档列出各家最大 TTL 与「持久会话」选项；不支持长会话的供应商降级为「把 session 名固定 + 定期续期说明」并标注风险。
- 对 `ProxyAllocation` 新增 `exit_ip`（探测后回填）并在 profile / muse2api 落库。
- 注意：`proxy_url`/`proxy_dict` 里已含 `session-{sid}` 与 `lifetime-{ttl}m`，**导入 muse2api 后不需要也不应该重新分配**；服务端只用存储串。

### 7.4 I-2 / I-3 出口 IP 台账与巡检（M2）

- `store.py` 账号记录新增：`exit_ip`、`exit_ip_checked_at`、`proxy_session_id`、`proxy_bound_at`、`ip_history`（可截断保留最近 N 条）、`ip_drift`（bool）。
- 导入时校验（`POST /admin/accounts`）：`proxy` 存在且 `exit_ip` 与任一其他启用账号的 `exit_ip` 相同 → 409 `ip_conflict`（或 `MUSE2API_IP_GUARD=warn` 仅告警）；`proxy_session_id` 重复同理。
- 新增管理端点（admin 鉴权）：
  - `POST /admin/accounts/{aid}/proxy/check`（或扩展现有 `/proxy/test`）：经该账号代理请求出口 IP 服务（如 `https://api.ipify.org?format=json`），返回 `{ip, country?, checked_at, match: bool}`；`match=false` → 置 `ip_drift` + `state_reason`，并写入 `ip_history`。
  - `GET /admin/ip-audit`：全量账号的 `{id, label, exit_ip, proxy_session_id, state, ip_drift}` 摘要；同类 IP 分组（发现冲突）。
- 定时巡检：随保活循环每 `N` 个周期（或每 6h）抽查全部账号出口 IP；比对不一致 → `ip_drift` + 暂停调度。代理供应商若支持「响应头回显出口 IP」可省一次外部请求。
- 真实 IP 探测 URL 可配置（`MUSE2API_EXIT_IP_URLS`），避免依赖单一服务；探测本身走同代理。
- 操作前提：出口 IP 探测一律走账号代理，**禁止**直连探测（否则等于从服务器 IP 请求，仅影响探测结果不含账号数据，但统一走代理更干净）。

### 7.5 I-4 浏览器指纹一致性（M2 基线 / M3 可选加强）

**基线方案 A（推荐先做，改动小）**：保持单 Chromium，在 `engine._open_page` 创建 page 后、导航前，按账号 `fingerprint` 发送 CDP 覆盖：
- `Emulation.setUserAgentOverride`：`userAgent`（来自注册快照 `browser_snapshot.user_agent`；空则按 `os`+`impersonate` 推导）、`acceptLanguage`（`lang`，如 `ja` 或 `ja-JP`）、`platform`（`Win32` / `MacIntel`）。
- `Emulation.setTimezoneOverride`：`timezone`（按 `country` 映射：jp→Asia/Tokyo、us→America/Los_Angeles、…；或 fingerprint.timezone）。
- `Emulation.setLocaleOverride`：`locale`（`ja-JP` 等）。
- `Emulation.setDeviceMetricsOverride`：`width/height/deviceScaleFactor:1/mobile:false`（取 fingerprint.viewport，默认 1440×900；与 `--window-size=1440,2400` 解耦）。
- 覆盖仅在 page 生命周期内有效，context 销毁即消失；**同一账号每次操作使用同一快照**（一致），不同账号得到与注册一致的不同指纹。
- 另：若 `browser_snapshot.user_agent` 含 "HeadlessChrome"，必须替换为对应正常 UA（registration UA 或 Chrome 版本号推导）；在 M5 实测验证。
- 记录：`fingerprint_hash`（对 ua/os/lang/tz 拼接的 sha256 前 16 位）进账号记录，导出/审计可见。

**加强方案 B（可选，按风控信号决定）**：一号一 `user-data-dir` + 独立 Chromium 进程/端口池。要点：
- `profile_root/accounts/<account_id>`，懒启动、空闲回收；`cdp_port` 池；每进程 `--user-data-dir` 独立；仍保留每次操作的 `BrowserContext` 或直接复用该账号持久 profile；
- 内存：每个 Chromium 约 150–400MB；N 并发账号 → 需 `N × ~300MB` + 余量；2GB VPS 只能 1–2，建议 ≥8GB 或限制并发；
- 迁移：只对标记 `high_risk` 的账号启用，其余走方案 A；由 `MUSE2API_BROWSER_ISOLATION=shared|per_account|hybrid` 控制。
- 推荐：M2 做 A（必做），B 仅在 M5 观测到疑似指纹关联导致登出后启用。

**HTTP 续签路径的 TLS 指纹（可选，I-4b）**：`renew_session_http` / `renew_one_tap_http` 用 `requests`（Python TLS 指纹，与浏览器不一致）。可选：改为 `curl_cffi.requests`（impersonate 与注册 `impersonate` 一致），需在 muse2api `requirements.txt` 增加 `curl_cffi`；不改也不影响功能，仅影响「同号 HTTP 续签与浏览器指纹一致」的风控画像。列为 M3 可选项（需评估依赖体积/离线安装）。

### 7.6 I-5 强制代理模式（M2）

- `config.py` 新增 `MUSE2API_REQUIRE_PROXY`（默认 0，对外部署必须为 1；`MUSE2API_PUBLIC_MODE=1` 时强制打开）。
- 行为：
  - 导入：`POST /admin/accounts` 无有效 `proxy` → 400 `proxy_required`；`PATCH` 清空 proxy 同理。
  - 调度：`pick_account` 跳过无 proxy 账号（并置 `proxy_error`/`state_reason=no_proxy`）。
  - `_open_page(proxy=None)` 在 require_proxy 下直接 `MuseProxyError`，不创建无代理上下文。
  - `request_proxy_context(None)` 在 require_proxy 下不 yield 直连选项（或调用方先拒绝）。
  - 保活/测试/复检：账号无 proxy → 返回 `{ok:false, error:"proxy_required"}`，不发任何 muse.ai 请求。
- 启动日志明确打印 `require_proxy=True`、`ip_guard`、`concurrency` 生效值。

### 7.7 I-6 防泄漏参数与自检（M2）

- `MuseEngine.start` 增加参数：`--force-webrtc-ip-handling-policy=disable_non_proxied_udp`、`--disable-quic`（拒绝 HTTP/3 UDP），并可加 `--webrtc-ip-handling-policy=disable_non_proxied_udp`（旧名兼容）。
- 保持 `proxyBypassList: "<-loopback>"` 与 relay；确认没有任何代码路径直连 muse.ai（全局审计 `engine.py`/`app.py` 的 `requests.*(url)` 是否全部带 `proxies`/relay；`_open_page(None)` 由 I-5 拦住）。
- 新增 `POST /admin/accounts/{aid}/leak-check`（或 `GET` 摘要）：
  1. 经该账号代理与上下文打开 `https://api.ipify.org?format=json`（或可配置 URL）→ 断言 `ip == exit_ip`；
  2. 在同一页面用 `RTCPeerConnection`（stun 列表可空/本地）收集 ICE 候选 → 断言无 host 候选（或仅 relay）；
  3. 返回 `{ok, exit_ip, page_ip, webrtc_host_candidates: 0, checked_at}`；失败 → 记 `state_reason` 并告警。
- DNS：`--disable-features=AsyncDns`? 不需要；Chromium 经 HTTP 代理时 DNS 由代理端解析（`proxyServer` 为 HTTP 时主机名解析发生在代理侧），无需额外修改；可在泄漏自检里确认页面请求未暴露本地解析（读回 `navigator` 无直接信号，以出口 IP 与 WebRTC 作为判据即可）。
- 验收测试见 7.9。

### 7.8 I-7 并发与预算对应（M2，配置 + 文档）

- 硬约束：`MUSE2API_CONCURRENCY ≤ 启用账号数`，且每个账号唯一出口 IP → 并发天然 ≤ 唯一 IP 数。
- `MUSE2API_CONCURRENCY` 默认 8（保持），但对外部署文档要求按「账号数、内存、代理预算」三者最小值设置；2GB VPS 示例 `1`。
- 保活循环与生成共用 `ACCOUNT_POOL`；保活不占 `GEN_LOCK`（纯 HTTP），`check_quota` 才占；`run_keepalive_all` 串行并 0.5s 间隔，避免同一时刻大量请求。
- 客户端：`--workers` 建议 ≤ 可用代理会话数；`--count` 与 `--workers` 的说明写清「每个 worker 独占一个代理会话」。

### 7.9 隔离验证矩阵（测试用例，M2 落地）

| 用例 | 做法 | 断言 |
|---|---|---|
| ISO-1 串号 | 两个账号 + 两个本地 mock 代理（各自回显身份），并发交替操作 | 各自页面只看到自己的 cookie/身份；上下文用完即销毁（`_active_contexts` 空） |
| ISO-2 出口 IP 分离 | 同上，页面访问 `http://<mock>/ip` | 账号 A 拿到代理 A 的 IP，B 拿到 B |
| ISO-3 不回退直连 | 上游代理拒绝连接/407 | 抛 `MuseProxyError`；无直连请求进入 mock 直连端点 |
| ISO-4 无代理拒绝 | `REQUIRE_PROXY=1` 导入无 proxy / 对存量无代理账号发起生成/保活 | 400 / 跳过 / 不发起任何上游请求 |
| ISO-5 WebRTC/QUIC 泄漏 | Chromium 参数启动后在代理上下文页面执行 WebRTC 探测 | host 候选数 0；无 UDP 直连 |
| ISO-6 指纹模拟 | 带 `fingerprint` 账号打开页面读 `navigator.userAgent/platform/language`、`Intl.DateTimeFormat().resolvedOptions().timeZone` | 与入参一致；不带 fingerprint 时走默认 |
| ISO-7 IP 台账冲突 | 第二个账号导入时带相同 `exit_ip` | 409 `ip_conflict`（warn 模式仅告警且 `ip_history` 有记录） |
| ISO-8 IP 漂移 | mock 出口 IP 改为新值后触发 `proxy/check` | `ip_drift=true`，账号不再被 `pick_account` 选中 |
| ISO-9 账号租约 | 账号忙时 `_probe_account_sync` | 返回 `busy=true` 且 `touch_keepalive` 不被调用；不记失败 |
| ISO-10 凭据脱敏 | 构造代理密码/ cookie 后查看日志与 GET 响应 | 日志无密码、无 cookie 值；`public_account` 仅 `public_proxy` |

---

## 8. 施工项 A：对外 API 可用

### A1 拓扑与网关（M4）

- 形态：`Internet → 域名(TLS) → Caddy/Nginx → 127.0.0.1:18610`；仅放行 `/v1/*`；`/admin/*`、`/`、`/admin.html` 等非 `/v1` 一律 404（`/v1/media/*` 按 README 可免 key 或同样要求前置 key——建议两种都测试；若免 key 需接受媒体链接可枚举风险，可按需加签名/临期 token，暂不在本方案展开）。
- 直接沿用 README 的 Caddy 模板（`czg86389-hub-muse2api/README.md` 反代一节）作为起点：
  - `@authed`：`path /v1/*` + `header Authorization "Bearer {$MUSE_FRONT_KEY}"` → `reverse_proxy 127.0.0.1:18610`，`header_up Authorization "Bearer {$MUSE2API_KEY}"`，`flush_interval -1`，`transport http { read_timeout 720s }`；
  - 其他 → `respond 404`。
- 必改项（相对 README 模板的补强）：
  - `MUSE2API_HOST=127.0.0.1` 显式设置（`config.py:68` 默认是 `0.0.0.0`，不设就全监听）；防火墙只开 443/80；
  - 请求体上限（参考图 data URL 可能很大）：`request_body { max_size 64MB }`（或 Nginx `client_max_body_size 64m`），同时设网关超时；
  - `MUSE2API_PUBLIC_MODE=1` 联动 `REQUIRE_PROXY=1` 与 `MUSE2API_MANAGED_DEPLOYMENT=1`（禁止管理页一键升级）；
  - 访问日志不记录 Authorization；`/admin` 仅 SSH 隧道访问（README 已有）。
- 前置 key：使用高熵随机串（≥32 字节），两把 key 均从环境/密钥文件读取，文件里不落明文；定期轮换（轮换时同时更新 Caddy 与 muse2api 侧，双 key 过渡期可配两个 front key（Caddy 用 `or` 匹配））。

### A2 鉴权、限流与配额（M4）

- 网关层：按 key 限流（如 60 req/min + 并发连接数上限），超限 429 + `Retry-After`；单 IP 连接/速率上限（防滥用）。
- 应用层已有：`GEN_LOCK` 并发上限（`MUSE2API_CONCURRENCY`）、`QUEUE_POLICY`（`generation-queue.json`）、video 24h 冷却；错误响应为 OpenAI 风格 JSON（`app.py:310+` 有 `_error` 类助手）。
- 多 key 分发（若 ≥2 个外部使用方）：方案 1（M4）：网关层配多把 front key（Caddy 匹配多个）；方案 2（M5 可选）：muse2api 内新增 `MUSE2API_FRONT_KEYS` 列表与按 key 计数/日配额（需改 auth 依赖 + 配额存储）；默认方案 1，D6 拍板。
- 超时：chat 300s、image 240s、video 600s（`config.py`），网关 read_timeout 需 > 最长（720s 已满足）；SSE 必须不缓冲。

### A3 稳定性与可观测（M4）

- 进程守护：Linux `systemd`（用 `deploy/muse2api.service`）或 Docker（`docker-compose.yml`）；`Restart=always`；单实例（禁用多 worker）。锁版本：`git checkout <commit>` + `MUSE2API_MANAGED_DEPLOYMENT=1`，升级前读 diff、备份数据、重启后验证 `/v1/models` 与一个已有账号复检。
- 健康检查：外部 `GET /v1/models`（带 key）作为探活；内部管理端点（SSH 隧道）查看 `GET /admin/accounts` 的 `state` 分布、`KEEPALIVE_STATE`。
- 日志：uvicorn access log 与业务 log 落 journald/docker logs，配置轮转；**不打印 cookie/Authorization/proxy 密码**（审计一遍新增日志代码）。
- 告警（简单可落地）：每日 cron 脚本（本机/服务器）检查 `GET /admin/accounts`：`expired`/`proxy_error`/`ip_drift` 数量 > 0 或 `last_keepalive` 超 2 个周期 → 输出告警（写到运维看的地方）；可选接入 webhook（不引入重依赖）。
- 数据备份：`data/accounts.json`、`data/tasks.json`、`profile_root` 每日压缩备份并保留 7 份；升级/迁移前手动备份；恢复步骤写 runbook。
- 磁盘：`MEDIA_RETENTION_DAYS`/`DOWNLOAD_TEMP_TTL` 按现有配置；监控 `profile_root/generate` 体积。

### A4 安全基线（M4）

- `MUSE2API_KEY` 必须设置（启动空 key 会自动生成，但对外部署禁止空）；不与 front key 相同。
- TLS 仅 443（HSTS 可选）；关闭目录列表；不暴露 debug。
- 媒体链接（`/v1/media/{name}`）：评估是否可猜（name 随机性）；若外方要求，可保留免 key（与 README 一致）但文档披露「持有链接即可访问」；可选二期加 `?exp=&sig=` 签名。
- 依赖：`requirements.txt` 固定版本（现有为 `>=`，部署锁定 pip freeze 生成 `requirements.lock`）；`python-multipart` 等安全更新。
- 最小权限运行（专用用户/容器非 root，除 `--no-sandbox` 的 Chromium 需要适配）；防火墙只允许 80/443 + SSH。
- 不把 `data/accounts.json`（含 cookies 明文）纳入任何公开备份/仓库；备份文件权限 600。

### A5 部署形态（D4）

| 方案 | 适用 | 优点 | 注意 |
|---|---|---|---|
| Linux VPS（推荐）：Docker Compose 或 systemd + Caddy | 稳定对外 | 公网固定入口、TLS 自动、常驻；README 的反代模板直接可用 | 内存：含 Chromium 建议 ≥4GB（并发 2–4），2GB 只能并发 1；服务器 IP 仅用于反代入站，账号流量全走代理 |
| 本机 Windows（当前 8060S 主机）+ 隧道（Cloudflare Tunnel / frp） | 不额外买机器、方便调试 | 复用本机 GPU/内存 | 本机休眠/断网即不可用；隧道延迟；公网暴露面要小心；`deploy/windows` 脚本已有 |
| 内网测试机 + 内网访问 | 仅验收/内部使用 | 零公网风险 | 不算「外方可用」 |

### A6 运维 runbook 清单（M4 交付 `docs/` 或 README 增补）

1. 首次部署（含必需环境变量清单：`MUSE2API_HOST=127.0.0.1`、`MUSE2API_KEY`、`MUSE2API_REQUIRE_PROXY=1`、`MUSE2API_CONCURRENCY`、`MUSE2API_PROFILE_ROOT`、`MUSE_API_FRONT_KEY` 等）。
2. 启停/重启/升级/回滚。
3. 新增账号（运行注册机 → 校验导入 → 等待首检）。
4. 账号失效/代理异常/IP 漂移处置。
5. key 轮换（内部 key、前置 key）。
6. 备份/恢复。
7. 故障速查（Chromium 起不来 / 代理 407 / 全量 429 / 媒体 404 / `profile_root` 权限）。

---

## 9. 文件级变更清单

### 9.1 注册端 `googlelength025-Muse-Auto-Register`

| 文件 | 变更 | 施工项 |
|---|---|---|
| `example_register.py` | 同步块 `except Exception` + Profile 兜底保存；写 `extra.sync_error`；组装并传 `contract_version/exit_ip/proxy_country/proxy_session_id/fingerprint`；导出 IP 探测 | R1–R3 |
| `musepy/muse2api_sync.py` | `Muse2ApiSyncError(retryable)`；统一超时/非 JSON 处理；重试 3 次；`GET /admin/meta` 能力探测与缓存；按能力传 extras / 调 invite-sync；幂等结果处理 | R2, 契约 |
| `musepy/proxy_pool.py` | 默认 TTL 30 → 43200；`session_id` 唯一性登记（进程内 + 可查存储）；`exit_ip` 回填辅助；`to_muse2api_proxy` 不变 | I-1 / R3 |
| `musepy/profiles.py` | 新增 `exit_ip`、`fingerprint`（列迁移）；Profile 序列化兼容旧行 | R3 |
| `musepy/roxy_session.py` / `roxy_client.py` | 提供 `fingerprint_snapshot()`（UA/platform/OS/locale/viewport）只读辅助（不改 Roxy 创建逻辑） | I-4 |
| `musepy/batch_runner.py` | TTL 默认同步；strict 模式 `max_per_ip=1`；`run_report.json` 与失败阶段分类 | R4 |
| `scripts/resync_muse2api.py`（新） | 按 profile 幂等重放同步 | R2 |
| `README.md` / `config.example.json` | 修正「默认不保活/Neon 共享表」；新增 `strict_proxy`、TTL 说明；示例值改为长期 TTL | R6 |
| `smoke_test.py` | 新增：失败隔离、幂等重放、能力探测（meta 404 → 不发 extras）、重试退避 | R1/R2 |

### 9.2 账号池端 `czg86389-hub/muse2api`

| 文件 | 变更 | 施工项 |
|---|---|---|
| `app.py` | `AccountRequest` v2 字段 + 落库；`profile_id` 幂等 upsert（busy → 409）；`GET /admin/meta`；`REQUIRE_PROXY` 校验；`KEEPALIVE_WAKE` 事件；busy 跳过；失败退避/状态机字段更新；`/proxy/check`、`/ip-audit`、`/leak-check`；`/relogin` 更名/文档说明；导出 `fingerprint` 给 engine | 契约, I-1..I-7, L1–L3 |
| `store.py` | 新字段：`profile_id/registered_at/own_invite_code/invite_max_count/exit_ip/exit_ip_checked_at/proxy_session_id/proxy_bound_at/ip_history/ip_drift/state/state_reason/state_at/consecutive_failures/last_renew_type/last_renew_at/fingerprint/fingerprint_hash`；旧 `accounts.json` 兼容（缺省回填）；`pick_account` 过滤状态；`public_account` 增加摘要字段 | L1, I-2, I-3 |
| `engine.py` | `start()` 增加 WebRTC/QUIC 参数；`_open_page` 按 fingerprint 发 Emulation 覆盖 + 校验 proxy 必填；`leak_check()` 辅助；直连路径审计 | I-4, I-5, I-6 |
| `proxy.py` | `require_proxy` 下拒绝 `request_proxy_context(None)` 直连；日志脱敏审计 | I-5, T9 |
| `config.py` | 新环境变量：`MUSE2API_REQUIRE_PROXY`、`MUSE2API_PUBLIC_MODE`、`MUSE2API_EXIT_IP_URLS`、`MUSE2API_KEEPALIVE_INTERVAL`、`MUSE2API_IP_GUARD`、`MUSE2API_BROWSER_ISOLATION`（可选） | I-1..I-7, L2, A1 |
| `tests/`（新增） | `test_contract_v2.py`、`test_idempotent_import.py`、`test_isolation_guards.py`（require_proxy/ip_conflict/no-direct）、`test_fingerprint_emulation.py`、`test_leak_check.py`、`test_keepalive_wake_and_busy.py`、`test_account_state_machine.py` | 第 10/11 节 |
| `README.md` / `.env.example`（如有） | 反代、`HOST=127.0.0.1`、`REQUIRE_PROXY`、隔离与 IP 规则、`relogin` 更名说明 | A1, L4, R6 |

> 改动只落在本地工作分支（如 `local/spec-v2`），保留 `git diff` 与提交说明；是否推送上游/提 PR 见 D7（默认不推）。

### 9.3 实施落点与清单的差异（2026-12-19 回填）

- 实际分支名为 `local/contract-v2-isolation`。
- 服务端 `test_keepalive_wake_and_busy.py` 未单列：唤醒/忙跳过/退避用例并入 `tests/test_account_state_machine.py`（功能等价）。
- 客户端「`smoke_test.py` 新增用例」实际落在新文件 `test_contract_v2.py`（44 用例）；`smoke_test.py` 仅改 4 处 `run_report_dir` 隔离 + F10 的显式 `fill_invite=True`。
- 客户端 `roxy_session.py / roxy_client.py` 未改：快照 UA 在 `example_register.py` 读取后交 `profiles.build_fingerprint / normalize_user_agent` 处理，无功能缺口。
- 服务端实际新增（§9.2 清单之外的落地文件）：`tests/v2_support.py`、`tests/test_exit_ip_ledger.py`、`tests/test_ops_tools.py`、`tools/muse2api_backup.py`、`tools/muse2api_alert_check.py`、`deploy/Caddyfile.example`、`docs/RUNBOOK.md`、`requirements.lock`；`deploy/nginx.example.conf` 重写为公开网关配置（仅放行 `/v1/*`、`/v1/media/*` 免前置 key、其余 404、限流 60r/m+429+Retry-After）。
- 未做：管理 UI（`admin.html`/`web/`）未更新；`MUSE2API_BROWSER_ISOLATION`（可选方案 B）未实现；`curl_cffi` TLS 指纹（可选 I-4b）未做；`proxy.py` 未改（require_proxy 守卫放在 engine/app 入口）。

### 9.4 里程碑回填

见 §15「实施记录」。

---

## 10. 里程碑与准出条件

依赖关系：M1（契约/失败隔离）→ M2（隔离/IP）→ M3（登录管理）→ M4（对外网关）→ M5（真实验收）。M4 可与 M2/M3 并行（只依赖 M1 的稳定接口与部署）。每阶段结束跑全量测试并打本地 tag。

| 里程碑 | 范围 | 准出条件（全部满足） | 回滚 |
|---|---|---|---|
| **M0 基线**（已完成） | 两仓库只读核查 + 运行验证（ASGI 适配器）+ 缺口清单 | 本方案第 2 节证据齐备 | — |
| **M1 契约与失败隔离**（S） | R1、R2、R6；服务端 v2 字段落库 + `GET /admin/meta` + 幂等 + invite 按能力；D1 决策落地 | 故障注入单测通过（AC-1）；重复导入不增号（AC-2）；无必然 404 请求（AC-3）；离线回归全绿 | 回退到基线 commit；accounts.json 兼容旧格式（新字段缺省） |
| **M2 隔离与 IP 治理**（M） | I-1..I-7；L1、L2、L5；客户端 TTL/指纹/exit_ip | ISO-1..ISO-10 全过（AC-5..AC-10）；strict 模式下无代理不可用；台账冲突被拒；泄漏自检通过 | `REQUIRE_PROXY=0` 可临时降级；回退代码并保留数据字段（不删列） |
| **M3 登录管理耐久**（M） | L3、L4（含可选真重登/可选 curl_cffi）；保活观测字段；备份脚本 | One-Tap/VM 续签离线单测 + 字段在管理页可见；重启恢复演练通过；失效告警脚本可用 | 回退调度参数；状态字段兼容旧值 |
| **M4 对外网关与部署**（M） | A1–A6；部署到目标环境（D4）；`HOST=127.0.0.1`；前置 key；限流；备份；runbook | 外网 HTTPS 验收（AC-11）：/v1 可用、/admin 不可达、无 key 401、限流 429、SSE 正常；备份恢复演练成功 | 网关闭掉即回到内网；muse2api 仍可本机用 |
| **M5 真实端到端验收**（L，需授权） | 真实注册 N=2 → 扩 10；T+0/T+1h/T+24h/T+48h/T+7d 观测；外方客户端实测；泄漏/指纹/IP 漂移巡检 | AC-4、AC-9..AC-12 实测通过；Go/No-Go 检查项（One-Tap cookie 存在、cookie-only 登录、代理 IP 稳定）有结论 | 停用新账号/停对外；保留观测数据 |

---

## 11. 测试与验收计划

### 11.1 离线（无外网）
- 现有 musepy/muse2api 单测全跑（用临时 `MUSE2API_HOME` + `MUSE2API_PROFILE_ROOT`，ASGI `httpx.ASGITransport` 避免启动副作用——上一轮验证已确认该方法可行）。
- 新增单测（见 9.2 与 7.9 的 ISO 矩阵）；mock 上游 HTTP 服务器（本地回显 IP/身份）；CDP 单测验证 Emulation 覆盖（需要 Chromium，若本机有 Chrome/Chromium 可用；否则用 mock CDP 断言命令序列）。

### 11.2 沙箱/本地真实组件
- 两个本地代理（或 mock 代理）+ 真实 Chromium：验证 ISO-1/2/3/5/6。
- 本地 Caddy/nginx：验证仅 `/v1/*` 放行、key 替换、SSE 不缓冲、401/429、`/admin` 404。

### 11.3 真实环境（M5，需用户授权 + 预算）
- 规模：先 2 个账号闭环，再扩到 10 个（不同代理会话）。
- 观测表（每账号列）：注册时间、exit_ip、proxy_session_id、导入时间、首检时间/last_keepalive、state、`hatch_sess` 过期（估算与实际）、One-Tap cookie 名是否存在、续签类型、IP 巡检结果、操作日志有无报错。
- 外方验收：从另一台机器/网络访问域名：`/v1/models`、流式 chat、图片、视频任务、`/admin` 404、无 key 401、高频 429。
- 失败处理：真实账号被登出/封禁即记录原因（IP 漂移？指纹？不可知则写未知），回到方案调整，不重试同一路径。

### 11.4 交付物
- 两份仓库的本地分支 diff + 提交说明；测试报告（离线/沙箱/真实三段，分别列「通过/未验证」）；部署 runbook；M5 观测表；本方案更新为「实施记录」。

---

## 12. 风险登记与合规边界

| 风险 | 影响 | 缓解 |
|---|---|---|
| muse.ai 反自动化策略调整（风控/验证码/接口变更） | 注册/保活/生成失败率上升 | 观测先行（M5）；协议适配层隔离（client.py / engine.py 已有边界）；指标告警；不保证成功率 |
| 账号被登出/封禁（IP 漂移、指纹关联、同 IP 多号） | 资产损失 | 第 7 节硬约束；小规模真实观测验证后再扩 |
| 代理会话 TTL 到期/IP 漂移 | 登录态被踢 | I-1/I-2（长 TTL + 巡检 + 自动暂停） |
| One-Tap cookie 注册时拿不到 → 只能 48h VM 维持 | 保活频率与稳定性 | M5 Go/No-Go；备选：补齐认证流程或接受更频保活 |
| 服务器 IP 泄漏（无代理/直连/WebRTC） | 关联所有账号 | I-5/I-6 强制代理 + 泄漏自检；`REQUIRE_PROXY=1` |
| 对外 key 泄漏 / `/admin` 暴露 | 账号池被控 | 前置 key ≠ 内部 key；`HOST=127.0.0.1`；仅 `/v1/*`；轮换 runbook；限流 |
| 成本（代理/邮箱/账号/服务器） | 预算 | D3/D4/D5 先拍板；先 2 个账号验证再扩 |
| 合规与法律 | 账号服务条款风险 | 本方案仅作协议互通/自动化技术研究用途；使用者自行承担账户封停、服务条款与当地法律合规责任；不得用于违法或侵害他人权益的场景 |

---

## 13. 待用户拍板的决策点（每项带推荐）

| # | 决策 | 选项 | 推荐 |
|---|---|---|---|
| D1 | invite-sync 怎么对齐 | A. 客户端裁掉（默认关 + 能力探测），服务端只收字段<br>B. 服务端实现 `POST /admin/accounts/{aid}/invite-sync`（复用已逆 invite 协议） | **A 先行**；B 若邀请业务确需再排期 |
| D2 | 浏览器隔离等级 | A. 共享 Chromium + 每上下文代理 + 指纹模拟（改动小）<br>B. 一号一 Chromium 进程/user-data-dir（强隔离，内存 ×N）<br>C. 混合（默认 A，高风险号 B） | **A 先行**（M2）；B/C 待 M5 观测 |
| D3 | 代理与 IP 策略 | TTL 拉长到 30 天（按供应商上限）或改静态/持久住宅；strict 下 `max-per-ip=1`；是否接受「账号-IP」预算 | 按推荐执行；需要你确认代理供应商与预算 |
| D4 | 对外部署形态 | A. Linux VPS（Docker + Caddy，推荐）<br>B. 本机 Windows + 隧道<br>C. 内网测试 | **A**（若已有可用机器/域名/服务器请告知；否则先本机 C 做网关离线验收） |
| D5 | 真实联调授权与规模 | 2 个账号 → 10 个；7 天观测；成本（代理/邮箱/手机号如需要） | 授权后执行；M5 之前不做真实注册 |
| D6 | 多使用方 key/配额 | A. 网关层多把 front key + 限流（不改代码）<br>B. 应用内多 key + 日配额 | **A 先行**；有需求再做 B |
| D7 | 改动去向 | 仅本地分支（不推上游/不提 PR） / 或需提交上游 | **仅本地分支** |

---

## 14. 附：关键证据索引（文件:行号/函数）

**注册端**（`googlelength025-Muse-Auto-Register` @ `5bd2875`）
- `example_register.py:552-588` 同步块；`582` 仅捕获 `Muse2ApiSyncError`；`587` 保存 Profile；`649-664` 外层 finally（`653` 仅 Roxy 模式保存）
- `musepy/muse2api_sync.py:44-131`（`65-72` extras；`106-122` invite-sync 与 404 容忍；`124-131` 返回）
- `musepy/proxy_pool.py`：`PROVIDER_PRESETS`、`StickyProxyProvider`（默认 TTL，`127`：`proxy_ttl_minutes or 30`）、`allocate()`（`secrets.token_hex(6)`）、`to_muse2api_proxy()`
- `musepy/profiles.py:69-105` `AccountProfile` 字段；`139-169` SQLite 迁移
- `musepy/roxy_session.py:112-131` 快照字段（`user_agent/local_storage/session_storage`）；`musepy/roxy_client.py:53,93,101`（OS/locale 选项）
- `config.example.json:29`（`proxy_ttl_minutes: 30`）、`32`（`batch_workers`）、`43-53`（muse2api 相关）、`roxy_random_os_on_create`、`roxy_os_choices`
- `musepy/batch_runner.py:205-355`（workers、`--max-per-ip`、`285` TTL 30）
- `smoke_test.py:550-605`（仅本地 mock，不代表真实契约）
- `musepy/client.py:151-368`（OTP/2FA/密码/invite/redeem 等协议函数，供 L4/D1 参考）

**账号池端**（`czg86389-hub/muse2api` @ `3db24a1`）
- `config.py:68` `MUSE2API_HOST` 默认 `0.0.0.0`；`config.py:105` `MUSE2API_CONCURRENCY` 默认 8
- `app.py:150-151` `engine.proxy_resolver`；`154-258` `ConcurrencyLock`/`AccountPoolManager`；`261` `GEN_LOCK`；`268-286` `_bind_account_proxy`/`_account_proxy`；`290-308` `_account_operation`
- `app.py:406-418` `auth`；`423-436` `_persist_session_cookies`
- `app.py:484-580` `safe_chat_stream`；`2065-2199` `chat_completions`（`2096` `pick_account(rotate=True)`）
- `app.py:679-725` `AccountProxy`；`728-734` `AccountRequest`
- `app.py:2586-2728` 账号管理端点；`2669` `test_account_proxy`；`2731-2772` `test_account`；`2775-2777` `relogin_account`（= `test_account`）；`2779+` `/cookies`
- `app.py:3090-3148` `_probe_account_sync`；`3151-3196` `run_keepalive_all`（`3169-3176` `needs_run`）；`3201-3224` `_warmup_browser_sync`；`3262-3294` `_keepalive_loop`；`3297-3308` keepalive 端点；`3585-3598` `_startup`
- `engine.py`: `MuseEngine.start` 启动参数（无 WebRTC/QUIC 参数）；`533-581` `_open_page`（`549-550` 无代理直连分支）；`655-777` `_renew_one_tap_with_proxy`；`780-798` `renew_*_http`
- `proxy.py:68-77` `request_proxy_context`（`proxy=None` 直连）；`80-92` relay 错误不打印 header；`HTTPProxyRelay`
- `store.py:17-32` cookie 名单；`50-82` 清洗/One-Tap 判定；`177-191` `add_account`；`194-198` `public_account`；`200-231` `list_accounts`；`424+` `pick_account`
- `README.md` 反代模板/部署要点（约 190-230 行）；`deploy/`（systemd、nginx 示例、windows 脚本）；`tests/`（既有 50+ 测试文件）

**上一轮运行验证**（ASGI 适配器，不启动 lifespan/Chromium）：`POST /admin/accounts` 200 → `added[0].id`；`GET /admin/accounts` 字段；401 行为；cookies 清洗；proxy 格式兼容；extras 丢弃；`invite-sync` 404。

---

## 15. 实施记录（2026-12-19 回填）

### 15.1 本地分支与提交（仅本地，未 push、未提 PR；D7）

| 仓库 | 分支 | 基线 | 提交（时间顺序） | 内容 |
|---|---|---|---|---|
| `czg86389-hub/muse2api` | `local/contract-v2-isolation` | `3db24a1` | `5133832` | 第 1 批：契约 v2、隔离/IP 治理、状态机与保活、指纹仿真、leak-check（14 文件 +3217/−60） |
| | | | `d529299` | 第 5 批 A：审查缺陷 F1–F9 修复 + 回归测试（10 文件 +434/−26） |
| | | | `6da9f89` | 第 5 批 B：L3 续签观测字段、备份/告警脚本、对外网关与部署产物、RUNBOOK、requirements.lock（12 文件 +1398/−37） |
| `googlelength025/Muse-Auto-Register` | `local/contract-v2-isolation` | `5bd2875` | `feacf9a` | 第 2 批：同步契约 v2 对齐、失败隔离、TTL/指纹/exit_ip、批量报告、resync 脚本、文档（10 文件 +2436/−116） |
| | | | `16f357b` | 第 5 批 C：`fill_invite` 默认值改 `False`（2 文件 +2/−1） |

### 15.2 已交付范围（对照 §5–§8）

- **M1 契约与失败隔离**：完成。服务端契约 v2 字段落库/回显、`GET /admin/meta`、`profile_id` 幂等（busy→409；去重保留运行态）、`invite_max_count` 0–1000、旧 `accounts.json` 回填兼容；客户端能力协商+缓存、`Muse2ApiSyncError(retryable)` 重试分类（3 次 0.5/2/5s）、失败隔离（任何异常不阻断 Profile 落库与 Neon 写入）、`scripts/resync_muse2api.py`、README 校正。
- **M2 隔离与 IP 治理**：完成（离线验证）。`REQUIRE_PROXY`/`PUBLIC_MODE` 全路径守卫（导入 400、PATCH 清代理 400、`_open_page(None)` 抛 `MuseProxyError`、保活/测试/配额/leak-check 拒绝无代理账号）；出口 IP 台账（`find_conflicts` 仅计启用账号）+ `IP_GUARD` enforce/warn/off + `/proxy/check` + `/admin/ip-audit` + 6h 自动巡检 + `ip_history`；指纹仿真（UA/locale/timezone/viewport CDP 覆盖 + `fingerprint_hash`）；Chromium 加 `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`、`--disable-quic`；`/leak-check`（页面出口 IP + WebRTC host 候选）；状态机 8 态 + `KEEPALIVE_WAKE` 唤醒 + busy 跳过 + 失败退避（`max(last_keepalive, checked_at)`，封顶 3600s）；客户端 TTL 43200 分钟、session_id 唯一性、`probe_exit_ip`（只走代理）、`build_fingerprint`、SQLite 迁移、`strict_proxy`、`run_report.json`。
- **M3 登录管理耐久（离线部分）**：L3 已接线——`_probe_account_sync` 成功后写 `last_renew_type`（one_tap/vm/none）+ `last_renew_at`，`/admin/accounts` 回显；L4 文档标注（`relogin` 仅复检，不重新登录）；L5 `tools/muse2api_backup.py`（zip + manifest.json 逐文件 sha256、保留 N 份、排除 `.env`、原子写、0600、回读校验）与恢复步骤进 RUNBOOK；真实数据上的备份→恢复演练未执行。
- **M4 对外可用（离线产物已交付，真实部署未做）**：`deploy/Caddyfile.example` 与重写的 `deploy/nginx.example.conf`（仅放行 `/v1/*`，`/v1/media/*` GET/HEAD 免前置 key，其余 404；前置 key 校验后覆盖为内部 key 转发；`flush_interval -1`；`read_timeout 720s`；请求体 64MB；60 r/m 限流 + 429 + `Retry-After`）；`deploy/muse2api.service`（`--host 127.0.0.1`、`MUSE2API_HOST=127.0.0.1`、`MUSE2API_PUBLIC_MODE=1`、`MUSE2API_REQUIRE_PROXY=1`）；`docker-compose.yml`（`127.0.0.1:18610:18610`、PUBLIC_MODE/REQUIRE_PROXY、profile 卷）；`tools/muse2api_alert_check.py`（每日 cron 告警，退出码 0/2/1）；`docs/RUNBOOK.md`（A6 七项 + M5 观测表模板）；`requirements.lock`。
- **M5 真实端到端**：未开始（需授权 + 真实代理/邮箱/域名/账号）。

### 15.3 独立审查结论与缺陷闭环

- 独立代码审查（针对 `5133832` + `feacf9a`）：**无 Blocker**；REQUIRE_PROXY 无外部可触发绕过、无凭据泄露、跨仓契约一致、向后兼容符合；发现 2 Major + 5 Minor + 3 Nit（F1–F10）及 4 个测试盲区。
- F1–F10 全部修复并配回归测试（`d529299` + 客户端 `16f357b`）：
  - F1 退避取 `max(last_keepalive, checked_at)`（`app.py` run_keepalive_all）；
  - F2 `/proxy/check` 与 leak-check 首次绑定 `exit_ip` 前先过 `_apply_ip_guard`（enforce→409 不写库；warn→放行+告警+`ip_history`）；
  - F3 `find_conflicts` 跳过未启用账号；
  - F4 dedupe 分支先校验后副作用，代理未变不清 `proxy_status`/回执/HTTP 续期缓存；
  - F5 `mark_state` 校验 `VALID_STATES` 且不覆盖 `disabled`；`touch_keepalive(ok=False)` 保留 `disabled`/`ip_drift`；
  - F6 `invite_max_count` `ge=0, le=1000`；
  - F7 leak-check 整段持有 `GEN_LOCK` 的运维提示写入 README（不改行为）；
  - F8 显式保存 `KEEPALIVE_LOOP` + `call_soon_threadsafe` 唤醒；循环改为先 `clear()` 再 `wait_for`；
  - F9 `fingerprint_hash` 统一为 `timezone or tz`（与 `build_emulation_commands` 一致）；
  - F10 客户端 `fill_invite` 签名默认值 `False`（`smoke_test.py` 旧断言处显式传 `True`）。
- 文档勘误（不改代码）：§4.1/§R2 legacy invite-sync 表述、§4.2 `warning` 为 string 空串 `""`、v2 新字段口径（5 新字段 vs 4 个 v1 基线字段）、§9.3 落点差异。

### 15.4 验证证据（离线；项目经理 2026-12-19 复跑）

| 套件 | 结果 |
|---|---|
| 服务端 pytest 9 文件（8 个功能测试 + `test_ops_tools.py`） | **91 passed**（17.27s；4 warnings 为既有 `@app.on_event` deprecation） |
| 客户端 `smoke_test.py --offline` | 21 tests OK（skipped=4，原线上探针） |
| 客户端 `test_contract_v2.py` | 44 tests OK |
| 跨仓联调（第 3 批测试工程师，运行于修复前提交 `5133832`+`feacf9a`）：A1–A2、B1–B9、C、D | 187/187 断言 PASS（8 份脚本日志，0 FAIL） |
| 本地 Chromium 冒烟（实现方；headless about:blank，无外联） | 指纹 Emulation 生效：UA/platform/language/timezone/viewport 与入参一致；无指纹对照为默认值 |
| ops 脚本（实现方实测） | 备份：zip+manifest+sha256、retention、篡改检出、不含 `.env`、0600；告警：退出码 0/2/1、Bearer、忽略 disabled 账号、last_keepalive/created_at 回退 |
| 仓库卫生 | 两仓 `git status --short` 空；分支均为 `local/contract-v2-isolation`；HEAD 服务端 `6da9f89`、客户端 `16f357b`；无 push 痕迹 |

说明：第 5 批三个提交**无独立测试工程师复验轮次**，由实现方自测 + 项目经理复跑上表前 3 项确认（数字一致）；上表 187/187 联调运行于修复前提交，未在 `d529299`/`6da9f89`/`16f357b` 上重跑。

### 15.5 未验证 / 未覆盖（上线前必须补）

- 真实 muse.ai 路径：注册、首检、15 分钟保活、One-Tap/VM 续签、cookie-only 登录、`__Host-hatch_one_tap` 是否落出（M5 Go/No-Go）——均未联网实测。
- 真实代理（DataImpulse 首选 / IPWO 备选）是否接受 30 天 sticky TTL、出口 IP 保持率、经代理探测 ipify/ifconfig.me 的真实结果。
- 真实 Chromium 的 WebRTC 探针（`_WEBRTC_PROBE_JS`）与 `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` / `--disable-quic` 的行为级效果（仅 about:blank 冒烟与参数断言）。
- 网关与部署产物未实跑：无 `caddy validate` / `nginx -t` / `docker compose config` / systemd 实机启动；`requirements.lock` 为 win32/py3.11 解析结果，未在干净 Linux 环境实装。
- 管理 UI（`admin.html`/`web/`）未更新新状态/台账/`last_renew_*` 展示；`web/partials/tab-pool.html:86`「(30m)」文案与 15 分钟不一致未改。
- 备份→恢复演练未在真实数据执行；`MUSE2API_BROWSER_ISOLATION`（可选方案 B）未实现；`curl_cffi` TLS 指纹一致性（可选 I-4b）未做。
- 单 worker 假设：内存态（`ACCOUNT_POOL`/`GEN_LOCK`/`KEEPALIVE_WAKE`/`_PROXY_TEST_RECEIPTS`）要求 uvicorn 单 worker（禁 `--workers>1`），部署文档需保持。
- `leak-check` 全程持有 `GEN_LOCK`（最坏 50s+），高峰期调用会令生成请求排队——已在 README 运维提示披露（F7）。
- `_wake_keepalive` 跨线程唤醒、模块级缓存长稳、`/admin/meta` 10s 超时对首次同步时延等运行时项仅为单元测试级覆盖。

### 15.6 里程碑状态与后续

| 里程碑 | 状态 |
|---|---|
| M0 基线 | 完成 |
| M1 契约与失败隔离 | 完成（离线验证） |
| M2 隔离与 IP 治理 | 完成（离线验证；真实 Chromium/真实代理未验） |
| M3 登录管理耐久 | 离线部分完成（L3 接线 / L4 文档标注 / L5 备份脚本）；真实账号观测与恢复演练未做 |
| M4 对外可用 | 离线产物已交付；**真实部署未做**（待 VPS + 域名 + 两把 key） |
| M5 真实端到端 | 未开始（需授权 + 真实代理凭证 + 邮箱/OTP） |

后续可执行动作（需用户提供/授权）：

1. **部署到目标主机**：先跑 `caddy validate` / `nginx -t` / `docker compose config`，按 `docs/RUNBOOK.md` 部署；环境变量至少设 `MUSE2API_HOST=127.0.0.1`、`MUSE2API_PUBLIC_MODE=1`、`MUSE2API_REQUIRE_PROXY=1`、`MUSE2API_KEY`（内部，m2a_ 开头）、`MUSE_FRONT_KEY`（前置，≥32 字节随机）；完成外网验收（AC-11：`/v1` 可用、`/admin` 404、无 key 401、限流 429、SSE 正常）。
2. **M5 真实端到端**：提供真实代理凭证（DataImpulse 或 IPWO）+ 真实邮箱；先 2 个账号闭环 → 扩 10 个；按 §11.3 观测表在 T+0 / 1h / 24h / 48h / 7d 记录；Go/No-Go：`__Host-hatch_one_tap` 存在、cookie-only 登录可用、代理会话出口 IP 稳定。
3. 若 M5 观测到指纹关联或登出，再启用可选加强（方案 B 一号一 Chromium / `curl_cffi`）。
