# Token Board 数据库升级指南

## 责任边界

数据库升级的唯一生产入口是 Python 的
`app.db.schema_upgrade`。C++ 代理不会读取 SQL、创建数据库、执行迁移或运行
数据转换；它只在打开数据库时校验 Python 已经准备好的 V2 schema。

系统升级前由 Python 先执行（唯一入口是 `bash start.sh --all`）：

```bash
PYTHONPATH=. python3 -m app.db.schema_upgrade.cli \
  --token-board-db data/token-board.db \
  --dashboard-db data/dashboard.db \
  --schema-dir schema
```

`--timezone` 为可选参数，默认使用本机当前时区；迁移历史 V0 数据库时可显式传入 IANA 时区名（如 `UTC` 或 `Asia/Shanghai`）。

只有 `start.sh --all` 把这个命令放在服务重启前。普通 `start.sh`、
`scripts/start-proxy.sh` 和生成的 systemd unit 都不执行迁移。`app.db.proxy`、Dashboard writer 等运行时访问层只做只读版本校验；
如果数据库未准备好，会要求先执行上述 Python 边界。C++ 的 `--schema-dir`
参数仍保留用于兼容旧启动器，但已废弃且会被忽略。

调用链固定为：启动脚本 → `schema_upgrade.cli` →
`coordinator.ensure_local_databases` → SQL engine / transition registry。业务 facade
只调用 `verify_current_database`。`app.db.migrations.apply_sql_migrations` 是
供 coordinator 和 transition 使用的底层 SQL 原语；兼容别名 `migrate()` 只保留给
fixture、测试和 V0 历史转换，不是业务代码的升级入口。

## 数据库命名

代理运行库的逻辑数据库名已经从 `proxy` 改为 `token-board`，schema 目录也对应改为
`schema/token-board/`。这是一次不提供前向兼容的破坏性改名：旧的
`schema_version.database_name='proxy'`、`schema/proxy/` 路径和 `--proxy-db` 参数均不再
被识别。现有旧身份数据库不会被静默接受，必须在切换前按新的数据库边界准备好。

## 目录结构

```text
schema/
├── token-board/
│   ├── v0/0-1_initial.sql … 0-19_drop_monthly_price.sql
│   ├── v1/1-0_baseline.sql … 1-21_subscription_effective_dates.sql
│   └── v2/2-1_agent_billing_dates_and_export_keys.sql … 2-13_pricing_model_alias.sql
├── dashboard/
│   ├── v0/0-1_initial.sql … 0-6_drop_account_mirror_cols.sql
│   ├── v1/1-0_baseline.sql … 1-6_remove_account_exclusions.sql
│   └── v2/2-1_day_grained_recurring_costs.sql … 2-2_two_table_dashboard.sql
└── transitions/
    ├── V0-update-to-V1/           # V0 → V1 历史转换插件
    │   ├── transition.json
    │   └── transition.py
    ├── v1-legacy-agent-billing/   # V1 配对数据修复
    │   ├── transition.json
    │   └── transition.py
    ├── v1-agent-identity/         # V1 跨库身份对齐
    │   ├── transition.json
    │   └── transition.py
    └── v1-pricing-current-only/   # 删除模型定价历史并扁平化当前配置
        ├── transition.json
        └── transition.py

app/db/schema_upgrade/
├── cli.py                  # 启动和运维入口
├── coordinator.py          # 本地库及下载 artifact 的编排
├── compound.py             # transition runner、shadow 和发布屏障
├── artifact_runner.py      # 下载 artifact 的同一 transition runner
├── transition_api.py       # 插件上下文接口
├── transition_registry.py  # descriptor、版本 route、checksum 和发现
└── engine_core.py          # shadow、manifest、备份、校验、发布
```

当前仓库的历史 V1 tip 是 Token Board V1.21、Dashboard V1.7；运行时当前 tip 是
Token Board V2.13、Dashboard V2.2。V0/V1 文件保留用于历史库和转换测试；新安装只创建
当前 baseline，不重放旧版本历史。

## 版本与元数据

- SQL 文件名为 `major-minor_description.sql`，按 `(major, minor)` 数字顺序执行。
- `schema_version` 是权威版本；`PRAGMA user_version` 是兼容镜像，值为
  `major * 10000 + minor`。
- `schema_migrations` 保存已执行 SQL 的文件名、SHA-256 checksum 和时间；已发布的迁移文件不可改动（校验会失败，规则见 [development.md](development.md)）。
- `schema_transitions` 保存数据 transition 的 ID、源码 checksum、配对
  `generation_id` 和应用时间。版本 route 决定 transition 是否适用；该表只记录
  已完成的 transition，避免重复执行并保证两个数据库使用同一个 generation。
- 运行时要求数据库处于当前 V2.13/V2.2 tip（Token Board/Dashboard）。未知的更高版本不能当作已验证的运行时版本；
  应使用匹配版本的 Python schema-upgrade 工具处理。

### C++ runtime schema contract

Token Board 的 C++ runtime 只接受一个精确的 Proxy V2 Minor 版本：当前要求 Token Board
V2.13（`kRequiredRuntimeSchemaMinor=13`，即 `PRAGMA user_version=20013`）。新增或修改
`schema/token-board/v2/*.sql` 后，必须同步检查
`proxy/src/store/database_lifecycle.cpp` 中的
`kRequiredRuntimeSchemaMinor`，使它等于当前 Token Board V2 tip；否则 Python
会先把数据库升级成功，但 `token-proxy` 随后会拒绝打开数据库，日志会出现
“`<path>` is V<maj>.<min>; run the matching Python schema-upgrade boundary to V2.13
before starting C++”，最终 `start.sh --all` 报告
`proxy health check failed`。

发布前至少运行：

```bash
PYTHONPATH=. python3 proxy/tests/schema_version_test.py schema .
cmake --build proxy/build -j
ctest --test-dir proxy/build -R '^schema_version$' --output-on-failure
```

Python migration tip、C++ 常量和已编译代理必须作为一个版本一起发布。

### Agent 订阅身份迁移

Token Board V1.19 新增 `agent_subscription_identities` 与
`agent_subscription_instance_identities`。`agent_subscriptions`、实例、价格事件和
软件绑定是可删除的实时配置；周期费用和导出事件只保存稳定身份及账单快照，
不再把实时订阅行作为历史账单的父对象。删除已有账单的订阅时，实时图会在本期边界
后物理清理，历史身份和账单保留，因此可以立即重新创建同名订阅。

订阅名和实例标签都是显示属性，不是身份键；SQL 约束和业务逻辑必须使用 `id`/`uuid`
关联，不能用名称建立历史引用或阻止同名重建。

Token Board V1.20 将同一约束扩展到全局实时配置：`accounts`、`route_sets` 和
`agent_software` 的 `name` 都不再有唯一约束。所有业务关联仍使用 `id`/`uuid`；名称
允许重复，只用于显示、排序和用户筛选。

V1.0/V1.6/V1.8 的历史 SQL 仍保留当时的 `UNIQUE(name)` 文本，这是已发布迁移的审计
记录，不能回改；V1.20 会在最终数据库中重建这些表并移除约束。V1.14 的
`pricing_v114_sequence.name` 是迁移期间镜像 SQLite 序列元数据的临时表字段，不是业务
对象名称，也不参与任何运行时身份关联。

### 订阅日期迁移

Token Board V1.21 将所有订阅起始值统一为 UTC 日粒度：`valid_from` 只保存
`YYYY-MM-DD`，其含义固定为该日 `00:00Z`。Agent 订阅、实例、软件绑定、实例历史身份和
Plan recurring 合同都遵守这一规则；V1 仍保留部分审计列，作为历史迁移输入。V2.1
进一步把 Agent 价格事件改为 `effective_on`，把订阅/实例/绑定结束改为 `ends_on`，并删除
Agent 计费链上的操作具体时刻；Proxy 请求、合同审计和性能日志的时间戳不在本次范围内。

### 历史 V2.1 Agent 日粒度与导出修复

V2.1 的历史 Agent 计费字段只表达日粒度业务状态：`valid_from`、`effective_on` 和 `ends_on`
都是 UTC 日期，结束边界为独占的 `[valid_from, ends_on)`；周期费用使用
`is_finalized`/`finalized_on`。同一 UTC 日内多次添加、删除或改价不做时分秒切分，按日终
状态计算；当天新建的周期费用曾延迟到下一 UTC 日再物化。

历史 Agent 导出事件的唯一补发边界是 `(source_table, source_key)`，其中分摊源键为
`period_charge_id:software_id`。导出扫描所有已 finalized 的分摊，重复执行是幂等的，
不再按本次物化时间筛选，因此跨日绑定、删除或延迟物化不会漏导出。Token Board 与
Dashboard 的 V2.0→V2.1 本地升级采用成对 shadow barrier；任一库迁移失败或发现非法日期，
两库都不发布。

### V2.2 Agent 直接归属周期计费

V2.2 在 `agent_subscription_period_charges` 增加 `software_id`。一个订阅同一有效日期
至多有一个当前 Agent；绑定表仍按 UTC 日期保存有效区间，解绑和改绑都允许。业务操作只
调整有效区间：解绑结束当前区间，改绑结束旧 Agent 区间并从同一日期开始新 Agent 区间。

新的周期费用在物化时读取该时点的有效绑定，把 Agent 直接写入周期费用行并立即冻结；已
冻结的费用不会因为之后解绑或改绑而迁移。首次绑定当前周期会在同一事务中触发物化，后续
周期则在周期物化时按当时状态归属；没有有效绑定就不生成新的 Agent 实际费用。计费链不
保存绑定/物化操作的时分秒，只保存 UTC 日期状态和周期冻结日期。

导出事件直接以 `agent_subscription_period_charges.id` 为 `source_key`，补发逻辑按
不可变周期费用主键扫描所有 finalized 行，不依赖本次物化日期，因此解绑、改绑或跨日重试都
不会漏导出。

### V2.9 移除 Agent 分摊表

Agent 周期费用只按 `agent_subscription_period_charges.software_id` 归属，分摊表
`agent_subscription_charge_allocations` 已删除。升级 V2.9 时，V2.1 遗留的分摊按最大份额
折算成该周期费用的直接归属（同一周期的多份分账合并为一笔），已冻结的导出事件改用周期费用
主键作 `source_key`，保持载荷一致与高水位不重复导出。

### V2.11–V2.13 计价时钟、模型归并重命名与缺汇率补算

`price_usage_event` 在 V2.11 重建：时段倍率按 `requested_at` 的
UTC 当日分钟在 `[start_minute, end_minute)` 内选档（`start_minute > end_minute` 表示跨零点，
同一规则命中多档时取 `id` 最小者，未命中任何档位为 1.0）。
V2.12 增加 `reprice_usage_event`（`AFTER UPDATE OF
prompt_tokens,completion_tokens,cache_read_tokens,total_tokens`，`WHEN NEW.pricing_status='pending'`）
供收据修复按同一 `requested_at` 时钟重算单行。
V2.13 新增 `pricing_rules.model_alias` 与 `request_log.original_model`，并将规则选定与 FX 可用性解耦：
`price_usage_event` 先按 `priority, id` 选出唯一命中规则并立即应用 `model_alias`（实际改名时保留 `original_model`）；
命中外币规则但缺失 `requested_at` 当日及之前汇率时不再跳过规则，而保持 `pending` 等候后台补齐汇率并经
`reprice_usage_event`（用 `COALESCE(original_model, model)` 匹配回原规则，保持 `model`/`original_model` 不变）完成计价；仅无规则匹配时标 `unrated`。
这些迁移都不改写已有历史行；V1 线冻结。

## 同 Major 的 SQL 升级

普通的同 Major Minor 变化由 Python SQL 引擎执行。每个 SQL 文件、迁移记录、
`schema_version` 和 `user_version` 在同一个 SQLite 事务中提交；SQL 失败会回滚
该数据库的这一步。SQL 引擎使用 `<db>.migrate.lock`，本地双库编排还会使用
数据目录下的 `schema-upgrade.lock`。

同 Major 并不等于“永远只需要 SQL”。如果版本变化会改变两个数据库之间的数据
关系，必须同时注册一个 `schema/transitions/<transition-id>/` transition。启动
边界会先检测 pending transition，再决定是否执行普通 SQL。

## Transition 插件与版本 route

每个 `schema/transitions/<id>/transition.json` 声明插件的 `strategy`、`order`、
适用 `scope` 和当前版本 route。版本 route 中的 `current` 使用 Major 与 Minor
闭区间；`prepare` 是插件要求的中间 SQL 版本，`target` 是插件完成后要到达的
版本，`latest` 表示当前 schema tip，`same` 表示保持当前版本。

registry 根据当前版本向量选择 route，不调用业务数据查询。插件 entrypoint 只实现：

```python
apply(context: TransitionContext) -> None
verify(context: TransitionContext) -> dict
```

`TransitionContext` 提供只读 source/staged 文件、可写 shadow 文件、当前版本、
prepare/target 版本和 scope。插件只能修改 shadow。选择逻辑集中在
`app.db.schema_upgrade.transition_registry`，执行逻辑集中在 runner。

当前 route 顺序为：

- `order: 0` `V0-update-to-V1`：V0 source → V1，使用 `rebuild-shadow`；
- `order: 1` `v1-legacy-agent-billing`：Token Board V1.6/V1.7 billing barrier；
- `order: 2` `v1-agent-identity`：Token Board V1.8 与 Dashboard V1.3/V1.4 identity barrier。
- `order: 3` `v1-pricing-current-only`：模型定价历史到当前配置的扁平化。
- `order: 4` `v1-live-resource-hard-delete`：一次性清理已终态软删除的代理实时资源，保留历史身份、请求日志和冻结账单。

已发布 transition 的 descriptor、源码和附属数据都会进入 checksum。行为变化应
创建新的 transition ID，不应原地修改已发布插件。

## Transition 的原子发布

本地 transition 使用双 shadow 和持久 manifest，流程如下：

1. 获取 `schema-upgrade.lock`，并备份两个数据库、WAL/SHM、请求 spool、配置 snapshot 等
   附属文件。
2. 按 route 的 strategy 创建 source/target shadow；所有 `apply/verify` 操作只对
   shadow 执行。
3. 先把 shadow 准备到 route 要求的版本，执行 descriptor 排序后的 transition，
   再补齐目标 SQL，并执行 `quick_check`、`foreign_key_check` 和版本校验。
4. 在两个 shadow 写入相同的 `generation_id` 和 transition checksum。
5. 记录 manifest 后发布两个数据库；如果发布过程被中断，下次 Python 启动会
   根据 `auto-*.manifest.json` 和备份自动恢复原始数据库，再重新尝试。

这不是把两个 SQLite 文件放进一个跨文件事务，而是用 shadow、发布屏障、持久
manifest 和备份恢复保证：服务不会在未完成的数据转换状态下启动。

当前注册的 V1 transition：

- `v1-legacy-agent-billing`：清理 V1.6 智能体拆分遗留的重复 recurring charge。
- `v1-agent-identity`：把旧 Dashboard 智能体归档 ID 对齐到 Token Board 的共享身份
  ID；必要时在 Token Board SQL 变更与 Dashboard SQL 变更之间执行跨库修复。
- `v1-pricing-current-only`：把模型定价历史转换为单一当前配置，适用于本地 pair
  与下载的 Token Board 配置工件。

## V0 → V1

V0 → V1 是 `V0-update-to-V1` 插件负责的跨 Major 历史转换，不由 C++ 执行。正常本地启动
时，Python coordinator 会把 V0/V0 数据库对交给统一 runner，在服务启动前完成
shadow 转换和发布。

如需单独操作旧 V0 库，可使用历史工具：

```bash
python3 schema/transitions/V0-update-to-V1/migrate.py \
  --token-board-db data/token-board.db \
  --dashboard-db data/dashboard.db
```

兼容 CLI 的默认行为只构建并校验 shadow。确认 manifest 和统计后，使用
`--apply --confirm-timezone <timezone>` 才替换源数据库。工具会检查服务是否停止、WAL
是否可 checkpoint、spool 是否排空，备份数据库和附属文件，并在失败时支持
`--resume-manifest` 或 `--rollback-manifest`。

下载的配置或 Dashboard artifact 也必须通过
`app.db.schema_upgrade.upgrade_downloaded_artifact` 的同一 shadow 路径升级；同步
合并代码不得自行执行 SQL 或数据转换。

云端没有远程 migration service。云端 artifact 被下载到本地临时文件后，才由
Python runner 按版本 route 升级；原云端文件保持不变。配置 V0 artifact 合并后
可以上传当前 tip（V2.13）的配置 artifact，Dashboard artifact 则在导出事务中升级、导出并在
上传成功后提交本地状态。

## 新增升级的规则

### 只有结构变化

只追加对应数据库当前 major 目录中的 SQL 文件，例如：

```text
schema/token-board/v2/2-2_add_request_queue.sql
```

SQL 不得包含 `BEGIN`、`COMMIT` 或 `PRAGMA user_version`，也不得修改已经写入
`schema_migrations` 的文件。提交前需要在副本上验证重复执行无变化、checksum
稳定、`PRAGMA foreign_key_check` 为空。

### 需要数据转换或跨库协调

新增独立目录：

```text
schema/transitions/<transition-id>/transition.json
schema/transitions/<transition-id>/transition.py
```

descriptor 至少声明 `id`、`databases`、`strategy`、`entrypoint`、`order` 和
非空 `routes`；其中 `databases` 必须明确写为 `["token-board", "dashboard"]`。
Python entrypoint 实现 `apply(context)` 和 `verify(context)`。源码、descriptor
和附属数据会计算 checksum；已经发布的 transition 不应原地修改，行为变化应
创建新的 transition ID。

数据转换代码只能操作 shadow，不能从业务 facade、reconcile、C++ 请求路径或
启动后的后台任务中偷偷补数据。普通业务代码只调用统一的
`ensure_local_databases`、`upgrade_shadow` 或 `verify_current_database`。

## 故障处理与验证

升级失败时，CLI 会打印最近的 manifest 和 backup 路径；原始数据库会被恢复，
再次启动会自动处理未完成的 `auto-*.manifest.json`。不要手工删除 manifest 或
backup 后继续启动，除非已经确认数据库和附属文件可从其他备份恢复。

发布前至少验证：

```bash
python3 -m unittest discover -s app/tests
cmake -S proxy -B proxy/build
cmake --build proxy/build -j2
ctest --test-dir proxy/build --output-on-failure
```

还应在生产库副本上演练一次普通 SQL 升级、一次 transition、一次发布中断后的
自动恢复，并保留 manifest 和备份 checksum。
