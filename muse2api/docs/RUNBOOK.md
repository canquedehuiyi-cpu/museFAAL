# MUSE2API 运维手册（RUNBOOK）

适用版本：契约 v2 / 账号隔离与出口 IP 治理（v1.6.17 之后，含 M3 观测字段与 M4 网关产物）。
本文只使用占位符（域名 `api.example.com`、密钥 `<INTERNAL_KEY>` / `<FRONT_KEY>`），不含任何真实密钥、域名或账号。

> 交付状态说明：`deploy/Caddyfile.example`、`deploy/nginx.example.conf` 是**静态文本交付**，未在开发机实跑（无公网域名 / 未安装 Caddy、nginx）；上线前必须用 `caddy validate` / `nginx -t` 校验并按「§1.4 首次验证清单」实测。
> `tools/muse2api_backup.py` 与 `tools/muse2api_alert_check.py` 为纯标准库脚本，已在离线环境实跑（见 `tests/test_ops_tools.py`，使用 127.0.0.1 mock 与临时目录）。

相关产物：

| 文件 | 用途 |
|---|---|
| `deploy/Caddyfile.example` | Caddy 前置网关示例（仅 `/v1/*`、前置 key → 内部 key、TLS 自动、64MB 请求体、SSE 不缓冲） |
| `deploy/nginx.example.conf` | Nginx 前置网关示例（同上 + `limit_req` 限流 429/`Retry-After`） |
| `deploy/muse2api.service` | systemd 单元（`--host 127.0.0.1`、`MUSE2API_PUBLIC_MODE=1`、`MUSE2API_REQUIRE_PROXY=1`、单实例） |
| `docker-compose.yml` | 容器部署（宿主端口绑定 `127.0.0.1:18610:18610`、公开模式/强制代理、profile 持久卷） |
| `requirements.lock` | `requirements.txt` 的精确版本闭包（pip 兼容） |
| `tools/muse2api_backup.py` | 备份脚本（zip + manifest 哈希 + 校验 + 保留策略） |
| `tools/muse2api_alert_check.py` | 告警检查脚本（只读 `GET /admin/accounts`） |

## 0. 拓扑与关键约定

```
Internet -> https://api.example.com (Caddy / Nginx, 仅 /v1/*)
         -> http://127.0.0.1:18610 (muse2api, 单实例/单 worker)
管理面：ssh -L 18610:127.0.0.1:18610 <服务器> -> http://127.0.0.1:18610/admin
```

- 网关只放行 `/v1/*`；`/v1/media/*` 的 `GET/HEAD` 免前置 key（README 口径：媒体名不可猜，持有链接即可访问）；其余路径（`/admin*`、`/`、`/docs`、`/healthz` 等）一律 `404`。
- 下游只持有**前置 key（front key）**；网关校验 `Authorization: Bearer <FRONT_KEY>` 后覆盖为**内部 key**（`MUSE2API_KEY` = admin key）再转发。两把 key 必须不同，均为高熵随机串（≥32 字节）。
- 不在 URL 里带 key：管理页直接开 `/admin` 后在页面输入框粘贴 key，不要用 `?key=`（会写进访问日志/浏览器历史）。
- 单实例、禁止多 worker：`GEN_LOCK`、账号租约（`busy_accounts`）、保活协程 `KEEPALIVE_STATE`、代理测试回执都在进程内存里；uvicorn 不要设 `--workers`（默认 1），Docker 只跑一个容器。

## 1. 首次部署

### 1.1 前置条件

- Linux VPS（推荐 4GB+ 内存；2GB 只能并发 1）或 Docker 宿主；域名 A 记录指向服务器；防火墙只开 80/443 + SSH。
- Python 3.11+（或使用容器）；`MUSE2API_CHROMIUM` 指向可用 Chromium/Chrome；`MUSE2API_PROFILE_ROOT` 必须在服务用户的 `$HOME` 下非隐藏目录（snap 版 Chromium 受 AppArmor 限制，只认 `$HOME` 下的路径）。
- 退出代理：对外部署必须 `MUSE2API_HOST=127.0.0.1` + `MUSE2API_REQUIRE_PROXY=1`（或 `MUSE2API_PUBLIC_MODE=1`，会自动联动 `REQUIRE_PROXY=1`）。

### 1.2 必需 / 推荐环境变量清单

写入 `/opt/muse2api/.env`（`chmod 600`）或 systemd `EnvironmentFile`；容器写 `docker-compose.yml` 的 `environment` / `.env`。

| 变量 | 建议值 | 说明 |
|---|---|---|
| `MUSE2API_HOST` | `127.0.0.1` | **必填**。默认 `0.0.0.0` 会监听全部网卡。systemd 单元已用 `--host 127.0.0.1` 兜底 |
| `MUSE2API_PORT` | `18610` | 仅本机反代访问 |
| `MUSE2API_KEY` | `<INTERNAL_KEY>`（`m2a_` + 随机） | **必填**。内部 admin key；不得与前置 key 相同。生成：`python -c "import secrets;print('m2a_'+secrets.token_hex(24))"` |
| `MUSE2API_PUBLIC_MODE` | `1` | 公开模式：强制 `REQUIRE_PROXY=1` |
| `MUSE2API_REQUIRE_PROXY` | `1` | 强制代理：无代理账号不可导入/调度/探测，绝不直连 muse.ai |
| `MUSE2API_CONCURRENCY` | `2`（按账号数与内存） | 代码默认 8；只有一个账号时并发设多少都是串行（每次生成独占一个账号） |
| `MUSE2API_PROFILE_ROOT` | `/home/ubuntu/muse2api-profiles` | 生成用浏览器 profile 根目录（必须在 `$HOME` 下非隐藏目录）；Docker 内默认 `/root/muse2api-profiles`（compose 已挂持久卷） |
| `MUSE2API_CDP_PORT` | `19210` | CDP 调试端口，单实例独占 |
| `MUSE2API_CHROMIUM` | `/snap/bin/chromium` 或 `/usr/bin/chromium` | 浏览器路径 |
| `MUSE2API_PUBLIC_BASE` | `https://api.example.com` | 对外基准地址（媒体 URL 拼接用） |
| `MUSE2API_IP_GUARD` | `enforce` | `exit_ip` / `proxy_session_id` 撞车：`enforce` 409、`warn` 放行+告警留痕、`off` 不查 |
| `MUSE2API_KEEPALIVE_INTERVAL` | `900` | 自动保活周期（秒，最小 30）；告警脚本的 2× 窗口也按它算 |
| `MUSE2API_IP_CHECK_INTERVAL` | `21600` | 自动出口 IP 巡检周期（秒；`0` 关闭） |
| `MUSE2API_EXIT_IP_URLS` | 默认值即可 | 出口 IP 探测地址（逗号分隔，按序回退） |
| `MUSE2API_MANAGED_DEPLOYMENT` | `1`（锁定版本部署时） | **注意**：该变量目前只在 `app.py` 启动时直接读 env（不在 `config.py` 的 `Config` 中）；设为 `1` 后管理页一键升级返回 409，强制走人工 `git checkout <commit>` + 重启 |
| `/etc/nginx/muse2api/front_key.map`（Nginx）或 `MUSE_FRONT_KEY`（Caddy） | `<FRONT_KEY>` | **网关侧**前置 key，发给下游；与内部 key 不同 |

`MUSE2API_CDP_PORT` 等其余变量见 `.env.example` 与 README「环境变量配置一览」。

### 1.3 安装步骤（裸机 systemd + Nginx 示例）

```bash
# 1) 代码与依赖（固定版本）
cd /opt/muse2api
git checkout <commit>
python3 -m venv venv
./venv/bin/pip install -r requirements.lock      # 或 requirements.txt

# 2) 环境变量
cp .env.example .env && chmod 600 .env           # 按 §1.2 填写 MUSE2API_HOST=127.0.0.1 等
mkdir -p /home/ubuntu/muse2api-profiles

# 3) systemd（deploy/muse2api.service 已含 --host 127.0.0.1 与 PUBLIC_MODE/REQUIRE_PROXY）
sudo cp deploy/muse2api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muse2api
systemctl status muse2api
curl -s http://127.0.0.1:18610/healthz          # {"status":"ok",...}（healthz/readyz 不鉴权，仅本机可达）

# 4) 网关（Nginx 示例；Caddy 见 deploy/Caddyfile.example）
sudo mkdir -p /etc/nginx/muse2api
sudo cp deploy/nginx.example.conf /etc/nginx/conf.d/muse2api.conf   # 替换 api.example.com 与证书路径
printf '"Bearer %s" 1;\n' '<FRONT_KEY>'   | sudo tee /etc/nginx/muse2api/front_key.map
printf 'proxy_set_header Authorization "Bearer %s";\n' '<INTERNAL_KEY>' \
  | sudo tee /etc/nginx/muse2api/internal_auth.conf
sudo chmod 600 /etc/nginx/muse2api/front_key.map /etc/nginx/muse2api/internal_auth.conf
sudo nginx -t && sudo systemctl reload nginx
```

Docker 方式：`cp .env.example .env`（`MUSE2API_KEY`、`MUSE2API_PUBLIC_BASE`）→ `docker compose up -d --build`；`docker-compose.yml` 已绑定 `127.0.0.1:18610:18610`、设 `MUSE2API_PUBLIC_MODE=1` / `MUSE2API_REQUIRE_PROXY=1` 并给 `/root/muse2api-profiles` 挂持久卷。容器内 uvicorn 仍监听 `0.0.0.0`（Dockerfile CMD），对外暴露面由宿主端口绑定限制在回环。

### 1.4 首次验证清单

```bash
# 本机（带内部 key）
curl -s http://127.0.0.1:18610/healthz
curl -s -H "Authorization: Bearer <INTERNAL_KEY>" http://127.0.0.1:18610/v1/models
curl -s -H "Authorization: Bearer <INTERNAL_KEY>" http://127.0.0.1:18610/admin/meta

# 经网关（带前置 key）
curl -s -o /dev/null -w '%{http_code}\n' https://api.example.com/v1/models                          # 401（无 key）
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer <FRONT_KEY>" https://api.example.com/v1/models   # 200
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer <INTERNAL_KEY>" https://api.example.com/v1/models # 401（内部 key 不可当 front key 用）
curl -s -o /dev/null -w '%{http_code}\n' https://api.example.com/admin                              # 404
curl -s -o /dev/null -w '%{http_code}\n' https://api.example.com/healthz                            # 404
ss -ltnp | grep 18610    # 只应看到 127.0.0.1:18610
```

- [ ] `GET /admin/meta` 返回 `contract_version: 2`、`capabilities.require_proxy: true`。
- [ ] 非 `/v1/*` 路径全部 404；`/v1/*` 无 key 或错 key 401。
- [ ] 流式接口（SSE）不被缓冲（网关示例已 `proxy_buffering off` / `flush_interval -1`）。
- [ ] 触发限流时返回 429（Nginx 示例带 `Retry-After: 60`；Caddy 标准版无限流，见 `deploy/Caddyfile.example` 注释）。

## 2. 启停 / 重启 / 升级 / 回滚

```bash
# systemd
sudo systemctl start|stop|restart muse2api
journalctl -u muse2api -f
# Docker
docker compose up -d | restart | stop
docker compose logs -f muse2api
```

升级流程（锁版本部署）：

1. 备份数据：`python tools/muse2api_backup.py --home /opt/muse2api --profile-root /home/ubuntu/muse2api-profiles`（见 §6）。
2. `git fetch && git checkout <new-commit>`，读 `git diff <old-commit>..<new-commit>`（关注 `app.py` / `store.py` / `engine.py` 与 `data/accounts.json` 字段变化）。
3. `./venv/bin/pip install -r requirements.lock`（依赖有变化时）。
4. `sudo systemctl restart muse2api`；等 `curl -s http://127.0.0.1:18610/healthz` 返回 ok。
5. 复检：`GET /v1/models`（经网关带前置 key）200；`GET /admin/accounts` 账号数 / `state` / `last_keepalive` 正常；抽一个已有账号 `POST /admin/accounts/{id}/keepalive` 或 `/test` 验证会话仍有效。
6. 若异常，回滚：`git checkout <old-commit>` → 必要时恢复备份（§6）→ `systemctl restart muse2api` → 重复第 5 步。

说明：`data/accounts.json` 旧记录在服务启动时自动回填契约 v2 新字段（`state`、`ip_history`、`last_renew_type` 等），无独立数据库迁移步骤。

## 3. 新增账号

1. 在注册端跑注册流程（生成 profile / 代理 / 指纹快照 / `exit_ip`）。
2. 注册端自动同步到 `POST /admin/accounts`（契约 v2：`contract_version=2`、`profile_id`、`proxy`、`exit_ip`、`proxy_session_id`、`proxy_country`、`registered_at`、`own_invite_code`、`invite_max_count`、`fingerprint`）。
   - 同一 `profile_id` 重复导入是幂等的（`deduped: true`，同一账号 ID，保留 `last_keepalive` / `quota` / `use_count` / `state` 等运行态）；账号忙碌时 409，稍后重试即可。
   - 返回 `isolation.ip_conflict_with` 非空（`MUSE2API_IP_GUARD=warn` 时）说明 `exit_ip` / `proxy_session_id` 撞车，按 §4 处置或换代理。
   - `warning` 含 `exit_ip_missing`：导入时未带 `exit_ip`，随后必须调 `POST /admin/accounts/{id}/proxy/check` 绑定实测出口 IP。
3. 导入成功会自动唤醒保活循环（`_wake_keepalive`）。等待首检：
   - `GET /admin/accounts` 看该账号 `state` 从 `imported` → `healthy`、`last_keepalive` 被刷新（默认 ≤1 个保活周期；加唤醒后通常 ≤60s）。
   - 或手动 `POST /admin/accounts/{id}/keepalive` 立即首检（返回 `ok`、`wake_ok`、`one_tap_renewed`、`expires_at` 等），完成后账号记录写入 `last_renew_type`（`one_tap` / `vm` / `none`）与 `last_renew_at`。
4. `GET /admin/ip-audit` 确认 `duplicate_ips` / `duplicate_sessions` / `missing_exit_ip` 均为空。
5. 抽检出口：`POST /admin/accounts/{id}/proxy/check`（`matched: true` 即出口与台账一致）；必要时 `POST /admin/accounts/{id}/leak-check`（见 §7 的 GEN_LOCK 提示）。

## 4. 账号失效 / 代理异常 / IP 漂移处置

账号状态（`GET /admin/accounts` 的 `state` / `state_reason`）：

| state | 含义 | 是否参与调度 |
|---|---|---|
| `imported` | 刚导入，未首检 | 是 |
| `healthy` | 保活成功 | 是 |
| `degraded` | 会话未确认（网络抖动等，保留原 `ok`） | 是 |
| `expired` | 认证失败（`MuseAuthError`） | 否 |
| `proxy_error` | 代理异常 / 强制代理下缺代理 | 否 |
| `ip_drift` | 出口 IP 与台账不一致 | 否（`ip_drift=true` 也不调度） |
| `disabled` | 管理员禁用（`PATCH enabled=false`）；运行态错误不会覆盖它 | 否 |

### 4.1 `expired`（会话失效）

- `POST /admin/accounts/{id}/relogin` 只是**登录态复检**（等价 `/test`：真实打开 muse.ai 验证现有 cookie 并读额度），**不会重新登录**，也不会新造 cookie。
- 补救路径（二选一）：
  1. 重新注册/重新登录拿到新 cookie → `POST /admin/accounts/{id}/cookies`，body `{"cookies": {"hatch_sess": "...", "hatch_vml": "..."}, "expires": {"hatch_vml": 2000000000}}`（或 `cookie_header`）；随后 `POST /admin/accounts/{id}/test` 或 `/keepalive` 复检。
  2. 注册端用同一 `profile_id` 重新同步（幂等重放），会更新 cookies / `expires_at` / 代理 / 台账 / 指纹并保留运行态。
- 复检成功（`ok=true`）后 `state` 回 `healthy`、`consecutive_failures` 清零。

### 4.2 `proxy_error`（代理异常 / 无代理）

1. `POST /admin/accounts/{id}/proxy/test`（或浏览器打开代理面板）确认代理是否可达；常见为 407 认证失败、代理过期、白名单限制。
2. 更换代理：`PATCH /admin/accounts/{id}`，body `{"proxy": {"server": "http://host:port", "username": "u", "password": "p"}}`；强制代理模式下清空代理返回 400 `proxy_required`。
3. 改完代理后：`POST /admin/accounts/{id}/test` 复检会话；`POST /admin/accounts/{id}/proxy/check` 核对出口 IP（若换了出口，台账 `exit_ip` 仍是旧值会显示漂移，见 4.3）。

### 4.3 `ip_drift`（出口 IP 漂移）

- 触发：`/proxy/check` 或自动巡检（`MUSE2API_IP_CHECK_INTERVAL`）实测出口 ≠ 台账 `exit_ip`，同时写入 `ip_history` 与 `state_reason`（期望/实测）。
- 处置：
  1. `POST /admin/accounts/{id}/proxy/check` 复检。若 IP 已回到台账值：自动清除 `ip_drift`，`state` 从 `ip_drift` 恢复 `healthy`。
  2. 若确认新出口 IP 是预期的新代理/新会话：用同一 `profile_id` 重放导入更新 `exit_ip` / `proxy_session_id` / `proxy`（`PATCH` 只支持 `label` / `enabled` / `proxy`，不能改台账 `exit_ip`），或 `PATCH` 换回原代理。
  3. 出口泄漏自检：`POST /admin/accounts/{id}/leak-check`（隔离上下文实测出口 IP + WebRTC host 候选探测；无代理 400 `proxy_required`）。**该操作全程持有 `GEN_LOCK` 与账号租约，最坏 50s+，期间生成请求排队，请在低峰执行。**
  4. 多账号撞车排查：`GET /admin/ip-audit`（`duplicate_ips` / `duplicate_sessions` / `missing_exit_ip`）。
- 首次绑定空台账同样受 `MUSE2API_IP_GUARD` 约束：`enforce` 下与已有账号冲突返回 409 `ip_conflict`（不写 `exit_ip`、不改状态）；`warn` 下放行绑定并在结果里带 `warning`，同时写入一条 `ip_history` 的 `ip_conflict_warn` 记录。

### 4.4 `disabled`（管理员禁用）

- `PATCH /admin/accounts/{id}` `{"enabled": false}` → `state=disabled`；禁用期间保活失败 / 代理异常不会覆盖（`disabled` 是管理员意图）。
- 重新启用：`PATCH /admin/accounts/{id}` `{"enabled": true}` → `state` 回到 `healthy`（`ok=true`）或 `imported`（`ok` 未知），恢复调度。

## 5. key 轮换

### 5.1 内部 key（`MUSE2API_KEY`，admin key）

方式 A（在线，立即生效）：

1. 用当前内部 key 调 `POST /admin/apikey/rotate`（本机 `curl -H "Authorization: Bearer <当前内部 key>" -X POST http://127.0.0.1:18610/admin/apikey/rotate`）。
2. 响应含 `api_key`（新）与 `previous`（旧）；**旧 key 立即失效**；新 key 已写回 `<home>/.env`。响应里的新 key 不要粘贴到聊天/工单/日志。
3. 同步更新网关的内部 key 并 reload：
   - Nginx：把 `/etc/nginx/muse2api/internal_auth.conf` 改成 `proxy_set_header Authorization "Bearer <新内部 key>";` → `nginx -t && systemctl reload nginx`。
   - Caddy：更新 systemd `EnvironmentFile` / 环境变量里的 `MUSE2API_KEY=<新内部 key>` → `systemctl restart caddy`。
4. 管理页 / 管理脚本使用的 key 一并换成新 key。验证：旧内部 key 调 `/v1/models` 经网关应 401，新 key 200。

方式 B（离线）：编辑 `<home>/.env` 的 `MUSE2API_KEY=` → 同步网关内部 key → `systemctl restart muse2api` 并 reload 网关。

注意：`/admin/apikey/rotate` 只换 muse2api 内部 key；下游持有的前置 key 不受影响，还是照常走网关校验。

### 5.2 前置 key（front key，下游持有）

- Nginx：在 `/etc/nginx/muse2api/front_key.map` **追加**一行新 key（`"Bearer <新 FRONT_KEY>" 1;`，旧行保留）→ `nginx -t && systemctl reload nginx` → 分发新 key 给下游并切换 → 过渡期结束删除旧行 → 再次 reload。过渡期两张 key 同时有效。
- Caddy：加一个 `@authed_next` 命名匹配器 + 同样的 `handle @authed_next { reverse_proxy ... }` 转发块（`header_up Authorization "Bearer {$MUSE2API_KEY}"` 不变）→ reload/restart Caddy；下游切换完成后删掉旧块。
- 前置 key 轮换不需要重启 muse2api，不影响 `/admin/apikey/rotate` 得到的内部 key。
- 验证：旧 front key 经网关 401；新 front key 200；内部 key 经网关仍 401。

## 6. 备份 / 恢复 / 告警

### 6.1 备份脚本

```bash
python tools/muse2api_backup.py \
  --home /opt/muse2api \
  --profile-root /home/ubuntu/muse2api-profiles \
  --out /var/backups/muse2api \
  --keep 7
```

- 默认值：`--home` 取 `MUSE2API_HOME` 或当前目录；`--profile-root` 取 `MUSE2API_PROFILE_ROOT`（未设置/目录不存在则只备份 data 文件）；`--out` 默认 `<home>/backups`；`--keep` 默认 7（最小 1）。
- 产物：`muse2api-backup-YYYYmmdd-HHMMSS.zip`（UTC 时间戳），包含 `manifest.json`（生成时间、源路径、每个文件的 `path`/`size`/`sha256`）、`data/accounts.json`、`data/tasks.json`（存在时）、`profiles/**`（`--profile-root` 存在时全量）。**不包含 `.env`、密钥文件或其他配置。**
- 写入流程：先写 `<name>.zip.tmp` 再原子 rename；POSIX 下权限 `0600`；完成后回读 zip 校验 `manifest.json` 里的 size/sha256 与条目集合，校验失败自动删除并 exit 1。校验通过后按 `--keep` 删除最旧备份。
- 无备份目标（没有 `data/accounts.json` / `data/tasks.json`，也没有 profile 文件）→ exit 1。
- stdout 输出 JSON 摘要：`path`、`bytes`、`sha256`、`files`、`removed`，另含 `kept`、`generated_at`。请记录 `sha256` 供恢复前比对。
- 注意：`data/accounts.json` 含 cookies 明文，备份 zip 等同敏感凭据——只落本机/受控存储，权限 600，不进仓库和公开网盘。

cron 示例（每日 03:30，保留 7 份）：

```cron
30 3 * * * cd /opt/muse2api && /usr/bin/python3 tools/muse2api_backup.py --home /opt/muse2api --profile-root /home/ubuntu/muse2api-profiles --out /var/backups/muse2api --keep 7 >> /var/log/muse2api-backup.log 2>&1
```

升级/迁移前手动再跑一次备份。

### 6.2 告警脚本

```bash
MUSE2API_URL=http://127.0.0.1:18610 MUSE2API_KEY='<INTERNAL_KEY>' MUSE2API_KEEPALIVE_INTERVAL=900 \
  python tools/muse2api_alert_check.py
```

- 环境变量：`MUSE2API_URL`（默认 `http://127.0.0.1:18610`）、`MUSE2API_KEY`（必填）、`MUSE2API_KEEPALIVE_INTERVAL`（默认 900）、`MUSE2API_HTTP_TIMEOUT`（默认 15 秒）。
- 只读 `GET /admin/accounts`，只看启用账号，两类告警：
  1. `state` ∈ {`expired`, `proxy_error`, `ip_drift`}；
  2. `last_keepalive` 距现在 > 2×`MUSE2API_KEEPALIVE_INTERVAL`；从未保活成功（无 `last_keepalive`）的账号按 `created_at` 同一窗口判定，并在告警行写明 `(rule: created_at fallback)`。
- 每行一条人类可读告警（`[state]` / `[keepalive]` 前缀，账号 id、label、state、reason/时长）；全部正常输出 `OK muse2api: N enabled account(s), no alerts ...`。
- 退出码：`0` 正常；`2` 有告警；`1` 请求/解析失败（401、连接失败、非 JSON、响应缺 `accounts` 等）。
- 绝不打印 key、cookies、代理密码。建议把 `MUSE2API_KEY` 放进 cron 的 EnvironmentFile / 受保护的 env 文件，不要写在命令行（`ps` 可见）。

cron 示例（每 30 分钟）：

```cron
*/30 * * * * . /etc/muse2api-alert.env && cd /opt/muse2api && /usr/bin/python3 tools/muse2api_alert_check.py >> /var/log/muse2api-alert.log 2>&1
```

### 6.3 恢复步骤（含恢复演练）

演练建议在低峰或维护窗口执行；每季度至少一次。

1. **停服**：`sudo systemctl stop muse2api`（或 `docker compose stop`）。
2. **取备份并校验**：
   ```bash
   sha256sum /var/backups/muse2api/muse2api-backup-YYYYmmdd-HHMMSS.zip   # 与备份时的 stdout sha256 比对
   rm -rf /tmp/muse2api-restore && mkdir -p /tmp/muse2api-restore
   cd /tmp/muse2api-restore && unzip /var/backups/muse2api/muse2api-backup-YYYYmmdd-HHMMSS.zip
   python3 - <<'PY'
   import hashlib, json
   m = json.load(open("manifest.json", encoding="utf-8"))
   bad = [e["path"] for e in m["files"]
          if hashlib.sha256(open(e["path"], "rb").read()).hexdigest() != e["sha256"]]
   print("checked:", len(m["files"]), "bad:", bad)
   raise SystemExit(1 if bad else 0)
   PY
   ```
3. **留底再覆盖**：先把现网 `data/` 与 profile_root 另存（或再跑一次备份），再复制：
   ```bash
   cp -a /tmp/muse2api-restore/data/accounts.json /opt/muse2api/data/accounts.json
   cp -a /tmp/muse2api-restore/data/tasks.json    /opt/muse2api/data/tasks.json
   cp -a /tmp/muse2api-restore/profiles/. /home/ubuntu/muse2api-profiles/   # 备份含 profiles/ 时
   sudo chown -R ubuntu:ubuntu /opt/muse2api/data /home/ubuntu/muse2api-profiles
   ```
4. **起服**：`sudo systemctl start muse2api`；`curl -s http://127.0.0.1:18610/healthz` 直到 ok。
5. **复检**：
   - `curl -s -H "Authorization: Bearer <INTERNAL_KEY>" http://127.0.0.1:18610/v1/models` → 200 + 模型列表；
   - 经网关 `curl -s -H "Authorization: Bearer <FRONT_KEY>" https://api.example.com/v1/models` → 200；
   - `curl -s -H "Authorization: Bearer <INTERNAL_KEY>" http://127.0.0.1:18610/admin/accounts` → 账号数量、`state` 分布、`last_keepalive` 与备份时点一致（备份后新增的账号会缺失，属预期）；
   - 抽一个账号 `POST /admin/accounts/{id}/keepalive` → `ok: true`；`GET /admin/keepalive/status` 保活循环在跑。
6. 若第 5 步失败：停服，换用上一份备份（或留底数据）重复 2–5；仍失败则先把服务恢复回停服前状态，再定位。

## 7. 故障速查

| 现象 | 排查 | 处置 |
|---|---|---|
| Chromium 起不来 / 生成全失败 | `journalctl -u muse2api -n 200 \| grep -iE 'chromium\|cdp\|browser'`；`MUSE2API_CHROMIUM` 路径是否存在（`which chromium`）；`ss -ltnp \| grep 19210` 端口占用；`MUSE2API_PROFILE_ROOT` 是否在 `$HOME` 下非隐藏目录（snap 版 AppArmor 限制）；内存/`dmesg -T \| grep -i oom` | 修正 `MUSE2API_CHROMIUM` / 释放 CDP 端口 / 换到 `$HOME` 下目录 / 加 swap 或降 `MUSE2API_CONCURRENCY`；重启服务 |
| 代理 407 | `POST /admin/accounts/{id}/proxy/test`；账号 `state` 变 `proxy_error`，`state_reason` 记代理错误 | 检查代理用户名/密码/白名单/到期时间；`PATCH /admin/accounts/{id}` 更新 `proxy` → `POST .../test` + `/proxy/check` |
| 全量 429 | 先区分来源：网关限流 429 带 `Retry-After: 60`（Nginx `limit_req`）；muse.ai 上游限流/额度冷却看账号 `quota`、`video_cooldown_until`、`GET /admin/generation-queue`、`GET /admin/status` | 网关限流：调大 `rate`/`burst` 或换独立 front key；上游限流：加账号、降 `MUSE2API_CONCURRENCY`、等冷却（视频 24h 窗口） |
| 媒体 404 | `GET /admin/media` 看文件是否还在（`MUSE2API_MEDIA_RETENTION_DAYS` 会清理历史媒体）；核对 `MUSE2API_PUBLIC_BASE` 与 URL 前缀；网关是否放行 `GET /v1/media/*` | 修正 `MUSE2API_PUBLIC_BASE` 或网关规则；被清理的媒体需重新生成 |
| `profile_root` 权限 / 浏览器无法启动 | `ls -ld <profile_root>` 属主是否为服务用户；是否在 `$HOME` 下且非隐藏目录；容器内为 `/root/muse2api-profiles` 持久卷 | `chown -R <user>:<user> <profile_root>`；移动目录并同步 `MUSE2API_PROFILE_ROOT`；重建容器卷权限 |
| 生成排队久 / 卡在队列 | `GET /admin/generation-queue`、`GET /admin/keepalive/status`；`GEN_LOCK` 被长任务占用：生成、`/test`、`/quota`、`/relogin`、`leak-check` 都会持锁，`leak-check` 最坏 50s+ | 等待；低峰执行 `leak-check`/`quota`；按账号数调 `MUSE2API_CONCURRENCY`；不要并发手动 `test`/`quota` |
| 保活不更新 / 状态长期 `imported` | `GET /admin/keepalive/status`；`MUSE2API_KEEPALIVE_INTERVAL` 是否过大；账号是否 busy 或处于退避（连续失败按 `interval × 2^(fail-1)` 封顶 3600s） | `POST /admin/accounts/{id}/keepalive` 手动首检；排查会话/代理；`force` 全量：`POST /admin/accounts/keepalive` |
| 告警脚本 exit 1 | `MUSE2API_KEY` 未设置 / key 已轮换 / URL 不通 / 401 | 更新 key 与 `MUSE2API_URL`；本机直连 `127.0.0.1:18610` 验证 `/admin/accounts` |

## 8. M5 观测表模板

每账号一行，按 T+0 / T+1h / T+24h / T+48h / T+7d 各记一次（数据来源：`GET /admin/accounts` + 巡检记录）。

| 账号 ID | 注册时间 (`registered_at`) | `exit_ip` | `proxy_session_id` | 导入时间 (`created_at` / 导入日志) | 首检 / `last_keepalive` | `state`（`state_reason`） | `hatch_sess` 过期（`sess_expires_at`，估算/实际） | One-Tap cookie 是否存在（`one_tap_ready` / `onetap_expires_at`） | `last_renew_type` / `last_renew_at` | IP 巡检结果（`exit_ip_checked_at` / `ip_history` 末条） | 操作日志（有无报错） |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `<account-id>` | `<YYYY-MM-DD HH:MM>` | `<IP>` | `<session-id>` | `<YYYY-MM-DD HH:MM>` | `<时间>` | `healthy` / `expired` / `proxy_error` / `ip_drift` + 原因 | `<时间>`（`expires_estimated`=true 表示按 2 天估算） | 是/否 | `one_tap` / `vm` / `none` / `<时间>` | `matched=true` 或 漂移（期望→实测） | 有/无 |

补充列可选：`use_count`、`quota.weekly_used_pct`、`video_cooldown_until`、`consecutive_failures`、对应 `profile_id`、`fingerprint_hash`、`registered_at` 与 `created_at` 的时间差。

M5 Go/No-Go 观察项（摘自施工方案）：`__Host-hatch_one_tap` cookie 是否在注册后可观测到（无 → One-Tap 不可用，只能 48h VM 维持）；cookie-only 登录是否可行；代理出口 IP 在 T+7d 内是否未漂移。
