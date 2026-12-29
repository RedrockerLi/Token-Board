# 总体架构

Token Board 由三个进程边界组成，共享同一份版本化数据库 schema。C++17 代理负责转发与计费，Python/Flask 仪表盘负责配置管理与用量可视化，`token-maintenance` 负责本机运行时维护。代理写 `token-board.db`，仪表盘管理它的配置并把聚合结果写进 `dashboard.db`。

## 三个进程边界，一份 schema

```
                 ┌──────────────────────────────────────────┐
 AI 工具        │  token_proxy  (C++17, 端口 8800)          │
 (Claude Code)  │  认证 → 路由 → 并发闸门 → 转发/格式转换    │
     │  POST    │        │ 写 request_log / request_attempts│
     └─────────▶│        ▼                                 │
                 │    data/token-board.db                  │
                 └──────────────────────────────────────────┘

                 ┌──────────────────────────────────────────┐
                 │  server.py  (Python/Flask, 固定端口 5000) │
                 │  配置 CRUD │ 仪表盘 API │ 删除收尾 │ 同步  │
                 │        │          │          │       │   │
                 │        ▼          ▼          ▼       ▼   │
                 │   data/token-board.db  data/dashboard.db WebDAV│
                 └──────────────────────────────────────────┘

                 ┌──────────────────────────────────────────┐
                 │ token-maintenance (Python, systemd)      │
                 │ FX 预热 │ 账单物化 │ Agent 导入/唤醒       │
                 │ 用量轮询                                  │
                 │ health JSON + Unix datagram socket        │
                 └──────────────────────────────────────────┘
```

schema 的单一来源是 `schema/` 目录下的版本化 SQL 与 transition，见
[database-migrations.md](database-migrations.md)。历史 V1 tip 是 Token Board V1.21、
Dashboard V1.7；当前运行 tip 是 Token Board V2.13、Dashboard V2.2，baseline 位于各自
`v1/1-0_baseline.sql`，V0 文件按原内容归档在各自 `v0/`。所有生产升级由 Python 的
`app.db.schema_upgrade` 负责；C++ 只校验已准备好的 Proxy V2 数据库，不读取 SQL、不执行迁移。

两个库各管一件事：

- `data/token-board.db` 是代理运行库：上游账户、多密钥、本地密钥、模型定价、智能体订阅/软件配置、请求日志、每次上游尝试、计费台账、汇率与导入游标、WebDAV 配置。配置表可同步；请求日志、导入游标、账单物化结果、汇率和性能数据只在本机。
- `data/dashboard.db` 是可视化库：按日×模型×用户/软件聚合后的 Token 用量、请求数、费用，以及 plan/智能体订阅经济账。代理本身不写它，由仪表盘导出流水线写入并同步。

## 目录结构

```
├── server.py               仪表盘入口
├── start.sh                前台仪表盘；--all 执行升级并重启后台服务
├── maintenance.py          FX、账单物化和 Agent 导入维护服务
├── app/                    Flask 应用包
│   ├── __init__.py         应用工厂与配置会话启动
│   ├── routes.py           数据仪表盘蓝图(/、/api/*)
│   ├── routes/proxy/        代理、账单、智能体与同步 API
│   ├── db/proxy/            token-board.db 访问层
│   ├── db/dashboard/        dashboard.db 访问层
│   ├── db/schema_upgrade/   Python 数据库升级边界与原子发布引擎
│   ├── services/agent_usage/     Usage IR、通用游标导入器与逐 agent adapter
│   └── services/sync/       配置与 dashboard WebDAV 同步
├── proxy/                  C++17 代理 CMake 工程
├── schema/token-board/v0,v1,v2/     Token Board 历史迁移与当前 V2
├── schema/dashboard/v0,v1,v2/ Dashboard 历史迁移与当前 V2
├── schema/transitions/     版本 route 驱动的 V0/V1 数据 transition 插件
├── static/                 CSS 与 SPA JavaScript
│   └── brand/              品牌标识 SVG 资产(见 brand.md)
├── templates/index.html    SPA 页面
└── data/                   运行时 SQLite(token-board.db / dashboard.db)
```

`data/` 与 `proxy/build/` 在 `.gitignore` 中，不入库。

## 数据库升级边界

只有 `start.sh --all` 调用 `python3 -m app.db.schema_upgrade.cli`。这个边界负责
初始化数据库、执行同 Major SQL、识别 `schema/transitions/*/transition.json`、
按当前版本 route 选择插件、在 shadow 上执行数据转换、校验并发布 manifest。
本地双库 transition 会在两个数据库中写入相同的 `generation_id`；发布中断时，
下一次 Python 启动会依据 manifest 和备份恢复原始文件。

Python 运行时 facade 和 Dashboard writer 只做只读的当前版本检查。C++ 代理打开
数据库时只验证 `schema_version` 与 `PRAGMA user_version` 一致，并要求 Proxy
运行时使用的精确 schema 为当前 Token Board V2.13；不满足时直接退出并提示先运行匹配版本的 Python
升级边界。C++ 的 `--schema-dir` 仅为旧启动器保留，不参与升级。

## 数据流

请求进来先走代理。客户端密钥经 `Router::route` 找到上游账户，请求按客户端 URL 路径识别格式，与上游格式不同时经 IR 编解码转换，随后由 `UpstreamClient` 转发。每次请求的结果写进 `token-board.db` 的 `request_log`（计费与性能指标）和 `request_attempts`（每次上游尝试），流式响应实时透传。

仪表盘写配置事务后 `config_state.generation` 自动递增；代理后台最多约 250ms 构建新的不可变 `RoutingSnapshot` 并原子替换，请求线程不查询 SQLite。代理和智能体用量都按日×稳定身份×模型批量导出到 Dashboard V2.2 的 `daily_model_usage`；智能体订阅周期费用在物化时按当日有效绑定直接归属 Agent，累计进 `users.actual_cost_micro_cny`，再以云端权威模型同步到 WebDAV。

智能体用量由 `token-maintenance` 内的 importer worker 采集。服务启动立即执行一次，之后每 1800 秒执行一次；前端页面加载时通过 Unix datagram socket 异步唤醒同一个 worker。worker 串行扫描已登记的软件日志并写入 `token-board.db/request_log`，因此不会因定时任务和浏览器刷新并发扫描而重复计量。`project` 与 `session_id` 可在 adapter 解析期间短暂存在，但不再作为数据库字段保存。同一服务还运行用量轮询 worker：每 300 秒按上游子分类声明的用量查询路径探测密钥用量，把快照写入本机 `upstream_credentials.usage_json`，供账户页的账户名悬浮用量卡与代理的用量感知调度读取；账户页点击账户名时经同一 Unix socket 唤醒它并等待本账户新快照落库（上限 60 秒，超时唤醒仍然有效）。快照的 `checked_at` 是最近一次成功观测时刻，失败只记 `error` 并保留旧值；每个窗口带 `state`（已启动/空闲/未知），代理只在快照新鲜（10 分钟内）时采信窗口压力，已确认耗尽的窗口跨过期持续生效；观测只存本机，不参与配置同步。

`dashboard.db` 是纯存档，Dashboard V2.2 使用 `users`（稳定身份与累计实际消费）和 `daily_model_usage`（用户×日×模型）两张表。它不保存价格表，也不承担重算配置价格的职责。Agent 周期费用的导出事件按不可变的周期费用主键补发，不按物化时间筛选。

## 关键设计决策

**数据库是唯一事实来源。** 计价由 SQLite 触发器按该行 `requested_at` 当天的 `pricing_rules → pricing_slots → fx_rates` 计算并在写入时固化 `equivalent_cost` 与 `billed_usage_cost`（收据修复改写 token 的行按同一口径重算那一行）；周期费用来自 Proxy/Agent 的周期费用事实，冻结后生成不可变的 `billing_export_events`。Agent 绑定只保存 UTC 日期状态，账单物化时读取有效 Agent 并把 owner 快照写入周期费用；解绑或改绑不改写已生成账单，事件按周期费用主键补发；仪表盘直接归档这两个口径与 recurring charge，改价不回溯。

**格式转换收敛到 IR。** 四种线格式的编解码统一到 `ir.h` 的中间表示：`parse → IR → serialize`。同格式走透传快速路径，不经过 IR。

**request_log 明细绝不上传云端。** 多机同步上传普通用户配置、本地代理密钥和智能体配置，但不上传上游 API Key 明文或 WebDAV 密码；另有单独导出的 `dashboard.db` 聚合存档。用量和不可变账单分别由 `sync_state.last_exported_log_id` 与 `sync_state.last_exported_billing_event_id` 跟踪，拉取-导出-上传是一个完整事务，只有 dashboard 提交成功后才确认两个水位线，见 [sync.md](sync.md)。

**schema 单一 DDL 来源。** 结构变化追加到
`schema/<库>/v<major>/<major>-<minor>_*.sql`，由 Python 在事务中执行；数据转换
和跨库协调追加到 `schema/transitions/<transition-id>/`，由 registry 根据当前
版本选择插件，再由统一升级边界在 shadow 上执行。业务 facade、reconcile 和
C++ 请求路径不承担迁移职责。

**计费是合同驱动。** 路由核心只处理 `api/plan` 上游。智能体订阅使用独立的 `agent_subscriptions`、实例、价格历史和周期费用表；软件用量使用独立的 `agent_software`，周期费用在物化时直接写入当时有效的 Agent。绑定可以解绑或改绑；API 等值消费来自软件用量，未绑定时不生成新的实际费用。
