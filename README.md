# museFAAL — Muse 全自动注册与登录管理

本仓库是「Muse 全自动注册与登录管理」项目的线上总仓：把两个改造后的仓库快照、施工方案与实施记录放在一处，便于查阅、备份与部署。

> 状态（2026-12-19）：两仓代码与离线交付物已完成并通过离线测试；**真实部署（M4）与真实环境验收（M5）尚未执行**，详见 `施工方案-Muse全自动注册与登录管理.md` §15。

## 仓库结构（`main` 分支 = 快照）

| 路径 | 内容 | 对应提交 |
|---|---|---|
| `muse2api/` | 账号池服务端（FastAPI）：契约 v2、出口 IP 台账与隔离守卫、保活/状态机、指纹仿真、leak-check、续签观测字段、备份/告警脚本、部署示例与 RUNBOOK | `6da9f89` |
| `register/` | 注册端（Muse-Auto-Register）：契约 v2 对齐、同步失败隔离与重试、长 TTL/指纹/exit_ip、批量报告、resync 脚本 | `16f357b` |
| `施工方案-Muse全自动注册与登录管理.md` | 完整施工方案（含 §15 实施记录与勘误） | — |

## 分支

| 分支 | 说明 |
|---|---|
| `main` | 项目快照（`muse2api/` + `register/` + 方案文档），不保留两边完整 git 历史 |
| `muse2api` | 服务端完整工作树与提交历史：基线 `3db24a1` → `5133832` → `d529299` → `6da9f89`（根目录即 `muse2api/` 内容） |
| `register` | 注册端工作树快照（根目录即注册端内容，由 `main` 的 `register/` 目录生成，单提交）；上游 `googlelength025/Muse-Auto-Register` 当前不可访问，本地提交历史 `5bd2875 → feacf9a → 16f357b` 未能迁移 |

上游基线：`czg86389-hub/muse2api` @ `3db24a1`。服务端历史来自上游浅克隆，已补全后推送；注册端上游仓库当前不可访问，仅保留 `16f357b` 时点快照。

## 快速入口

- 部署与运维：`muse2api/docs/RUNBOOK.md`、`muse2api/deploy/`（Caddyfile / nginx / systemd / docker-compose 示例）
- 配置示例：`muse2api/.env.example`、`register/config.example.json`
- 离线测试（在共享 venv 中，`MUSE2API_HOME` / `MUSE2API_PROFILE_ROOT` 指向临时目录）：
  - 服务端：`cd muse2api && python -m pytest tests/test_account_state_machine.py tests/test_contract_v2.py tests/test_exit_ip_ledger.py tests/test_fingerprint_emulation.py tests/test_idempotent_import.py tests/test_isolation_guards.py tests/test_leak_check.py tests/test_keepalive_scheduling.py tests/test_ops_tools.py -q`
  - 注册端：`cd register && python smoke_test.py --offline && python test_contract_v2.py`

## 安全须知（本仓库为公开仓库）

- 仓库内**不含**任何密钥、Cookie、代理凭据或账号数据；`.env`、`data/accounts.json` 等运行时文件由 `.gitignore` 排除，请勿提交。
- 部署时自行设置 `MUSE2API_KEY`（内部）、`MUSE_FRONT_KEY`（对外前置）、`MUSE2API_HOST=127.0.0.1`、`MUSE2API_PUBLIC_MODE=1`、`MUSE2API_REQUIRE_PROXY=1` 等环境变量。
- 本项目仅用于协议互通与自动化技术研究；账号服务条款与当地法律合规由使用者自行承担。
