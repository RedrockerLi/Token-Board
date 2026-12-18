# 计费与定价

proxy/import 用量都写同一种 `UsageEvent`。数据库在写入 `request_log` 时读取当前模型定价并固化 `equivalent_cost`；metered 合同同时写 `billed_usage_cost=equivalent_cost`，recurring 合同写 0，真实周期费用来自 `billing_period_charges` 或独立的智能体订阅周期表。上游 API 只展示 api/plan 两种类型，智能体配置走独立管理页。

## 定价模型

`pricing_rules` 直接保存 pattern、可选重命名 `model_alias`、显式 priority 和当前价格；不再有 `pricing_rates` 历史表或价格有效期。`model_pattern` 支持 `*` / `?` GLOB 通配，单位为每百万 tokens。

- `model_alias`: 可选归并显示名（入库自动 `trim`，空串转 `NULL`）；禁止设为 `'unknown'`（避免导出过滤丢数），全局兜底规则 `*` 禁止设置重命名
- `input_price`:未命中缓存的输入单价
- `output_price`:输出单价
- `cache_read_price`:缓存命中的输入单价,缺省回落 `input_price`

匹配按 `priority,id` 选定唯一最高优先级规则。命中规则的 `model_alias` 非空时，写入触发器将 `request_log.model` 覆写为 `model_alias` 并把原名记入 `request_log.original_model`（仅实际改名时写入；命中的规则未设 `model_alias` 时按原名保存，不穿透下方规则）。模型定价页通过拖放一次提交完整优先级顺序；改价或改别名原地更新当前规则，只影响之后写入的请求。

### 输入长度条件档

每个定价规则可挂零个或多个 `pricing_length_tiers`。条件使用请求的
`prompt_tokens`（包含缓存输入）判断，门槛按 `prompt_tokens >= threshold_tokens`
命中；低于最小门槛时使用基本价格，命中多档时使用已达到的最高门槛档。
界面用十进制单位输入（`1K=1000`、`1M=1000000`），数据库保存整数 token。

条件档的输入、缓存命中、输出价格可以分别留空；留空字段继承基本价格，至少要
覆盖一个字段。先选择长度档，再把时段倍率乘到该档的三类价格上。新增或编辑条件档
会原地替换当前条件档，已有请求的冻结金额不回溯。

## 峰谷档位

`pricing_slots` 给每个定价挂若干档位,每档是"当日一个时段 × 倍率":

| 字段 | 含义 |
|------|------|
| `start_minute` / `end_minute` | 当日分钟,按 UTC+0 存,范围 `[0,1439]`,`end` 独占 |
| `multiplier` | 该时段倍率,默认 1.0 |

按该行的 `requested_at` 换算成 UTC 当日分钟 `M = CAST(strftime('%s', requested_at) AS INTEGER) % 86400 / 60`,落在档位区间即命中,倍率乘到三档基础价上。`start > end` 表示跨午夜档(如 22:00–06:00),命中条件是 `M >= start OR M < end`。同一 pricing 有多档命中时取 `id` 最小的一档。

界面按浏览器所在时区输入和显示,存入库的仍是 UTC+0 当日分钟。换算使用浏览器当前的 `getTimezoneOffset()`:

- 本地分钟 → UTC 分钟: `local + offset`;
- UTC 分钟 → 本地分钟: `utc - offset`。

因此同一组数据库档位在不同电脑时区会显示为不同的当地时间,但代理后端始终按原 UTC 区间匹配。电脑时区变化不会改数据库值,夏令时只会改变前端看到的当地时刻。

## 写时计价固化

计费载体是 `request_log` 的**单列 `api_cost`**(0007 起 `cost` + `virtual_cost` 合并——api 账户记真实账单,plan 记虚拟口径,统一落这一列)。智能体用量同样进入 request log 以便导出，但订阅实际费用单独记录。

- **所有新写入**(`pricing_status='pending'`):由 SQLite 触发器在 INSERT 时按 `priority,id` 选定唯一命中规则：先应用 `model_alias` 归并 `model`（与汇率可用性解耦），再按该行 `requested_at` 当天的规则、该时刻命中的档位和可用汇率计算并固化 `equivalent_cost`；若命中外币规则但当天及之前尚无 `fx_rates`，行不落入下方兜底规则而保持 `pricing_status='pending'`、金额为 0，由 `token-maintenance` 拉取汇率后与收据修复同走 `reprice_usage_event`（基于 `COALESCE(original_model, model)` 匹配回原规则，保持已固化的 `model`/`original_model` 不变）补算；没有任何规则匹配则标 `unrated`。
- 代理、Agent 导入和 spool 重放都走同一触发器；`event_id` 只负责导入/重放幂等。

V1.14 删除了模型定价历史和改价回溯路径,所以:

- 改价、改重命名、增删档位、调整优先级、改汇率,都不再重算历史 `request_log`。
- 历史行的冻结金额和已写入模型名在迁移时原样保留,此后保持冻结。
- `request_log.api_cost` 是唯一可信的记账值,导出到 `dashboard.db` 时直接按它聚合；导出前同步尝试补算 `pending` 行，若仍有 `pending` 行，连续导出高水位线会停在最早 `pending` 行之前，不会把未计价行按 ¥0 提前固化到存档。

## plan 账户与虚拟消费

`account_type = 'plan'` 的账户代表订阅套餐,调用本身不按量收费。计费规则:

- `api_cost` 就是虚拟口径——即"这笔流量不买套餐的话要花多少钱"。真实成本不计入 `api_cost` 聚合(见下)。
- 每把上游密钥独立拥有 `valid_from` 起的行政月周期。`valid_from` 只保存 UTC 日期，默认含义是该日 `00:00Z`；锚点日为起始日的日号，短月取月末；密钥不需要产生用量也会产生每周期一次的订阅费。
- 带用量查询的子分类（`plan/opencode-go`）以观测到的月度重置对齐周期：`token-maintenance` 每 300 秒轮询每把密钥的 `{base_url}/v1/usage` 写入 `usage_json`；滚动以「上一期 `period_end`」为新周期起点、观测到的 monthly reset 为本期期末，既有账目行不可改写；超过 48 小时没有新鲜观测时回退锚点周期计费，端点故障不会让计费停摆。该端点同时是订阅状态传感器：403 + `EntitlementError`（"OpenCode Go subscription required"）记 `subscription:"inactive"`，此后不再开新周期（已冻结行保持，停付空档不补计），停付证据（每次失败刷新 `error_at`）超过 48 小时未刷新即随观测契约一起失效、回到锚点；任一完整观测恢复 `subscription:"active"` 并记录复付时刻 `resumed_at`，新周期自该时刻起算。新增密钥先等首轮观测再计费——保存会立即触发一次查询，已订阅的密钥几秒后按观测周期出账、已停付的密钥不出账；15 分钟内始终没有任何观测结果则回退锚点计费。该端点为未公开路由，响应结构偏离预期（窗口缺失、percent/resetsAt 不可解析、缺 monthly 边界、请求失败）时轮询写 warning 日志并附凭据与响应摘要，形态变化在日志里可见。
- 所有边界使用 UTC+0。删除 plan 密钥或账户时按「删除默认操作」(`plan_billing_config.cancellation_mode`，默认 `immediate`)执行：**本期立即删除**(`immediate`，本期计费)即刻删除账户与密钥图，已冻结的本期月费保留；**到期立即删除**(`end_of_period`，本期计费、下期不计费)把每把密钥的 `ends_at` 设为本期期末−1 秒（带用量查询的子分类在观测新鲜时取观测到的周期期末−1 秒；账户合同的 `ends_at` 取所有仍有效密钥的最大值），到期前仍保持可路由、本期照收、下期不计费，到期后由延迟删除清理任务物理删除。api 账户无订阅生命周期，始终立即删除。智能体订阅只记录订阅事实，删除后不再生成未来费用。消费报表按 `account_identities` 历史身份归属统计：删除账户/软件只停止后续导入与转发、不再生成未来费用，已产生的请求行与冻结周期费仍按原身份计入报表；改名只更新展示名，不改变任何金额。
- 月费修改会写入价格历史。设置页可选择默认从本期或下一期生效；不同锚点日的密钥会在各自对应的周期边界切换价格。
- plan 单把上游密钥收到明确的配额耗尽 429 后进入冷却(时长优先取可信重置,兜底 5 小时),其余失败只留以秒计的短避让;同账户其他密钥仍可回退接管(见 [proxy-internals.md](proxy-internals.md))。冷却期的恢复观察分两条通道:带用量查询的子类型(opencode-go)每 5 分钟读一次用量快照,快照新鲜且耗尽窗口已开始新周期才提前解除;其余 plan 密钥每 1 小时发一条最小的"你好"调用,2xx 即提前解除;两者都不写 request_log、不占并发(见 [proxy-internals.md](proxy-internals.md) 冷却探测小节)。

plan 账户的 `api_cost`(虚拟口径)的意义是衡量套餐划不划算:实际花的钱是月费,虚拟消费是省下来的按量金额。

## 仪表盘上的消费口径

数据来源:代理导出的数据按 `request_log.api_cost`(写时固化)聚合写入 dashboard 存档的 `daily_model_usage`(每日 × 稳定身份 × 模型);`billed_usage_cost` 与冻结的账单导出事件累加进 `users.actual_cost_micro_cny`。

- **总消费(真实)**:api 账户按量费用 + plan/智能体月费。主仪表盘为存档全量口径;代理账单页为**近 30 天滚动、按历史身份归属**口径
  (近 30 天请求行按 `COALESCE(account_identity_id, account_id)` 归属的按量费用 + 窗口内已冻结的周期费用事实——每把 plan 密钥月费与智能体周期费用;USD 订阅费按冻结时锁定的汇率折 CNY)。归属不要求实时账户/密钥/软件存在，删除或改名不改变历史金额。
- **今日消费**:今日全部 `SUM(api_cost)`(api 真实账单 + plan 虚拟口径,`get_stats` 限今日)。
- **API 等值消费**:api 按量 + plan 虚拟消费,即完全不买 plan、全部按 api 计价应花的金额；智能体按 API 计价折算的用量可在独立软件用量存档查看。主仪表盘展示存档全量口径,代理账单页展示**近 30 天滚动**口径。

存档只有 `users` 与 `daily_model_usage` 两张表,没有独立的 plan-summary 账本:plan 的虚拟金额随请求行一并汇入 `daily_model_usage.api_equivalent_cost_micro_cny`,订阅月费由冻结的账单导出事件累加进 `users.actual_cost_micro_cny`,两条路径各记一处,plan 成本不会重复计入。`/api/summary` 返回 `actual_cost` 与 `api_equivalent_total_cost`,前端把前者作为总消费、后者显示为"API 等值消费"。日志导出 30 天后清理,历史金额以存档为准。

## 智能体订阅与软件用量

智能体已从上游账户模型中独立出来。**订阅**记录名称、开始日期和币种，开始日期固定按 UTC `00:00Z` 生效，并可包含多个独立计费实例；实例记录自己的开始日期和价格，价格历史与周期物化存于 `agent_subscription_rate_events` / `agent_subscription_period_charges`。**软件**记录名称、类型和数据目录，类型由 Python agent adapter registry 提供（当前包含 28 种本地 agent）。一个 Agent 可以拥有多个订阅，但一个订阅在同一有效日期至多归属一个 Agent；绑定关系可以解绑或改绑，按账单物化时的有效状态生效。新周期费用直接把当时的 Agent 写入 `agent_subscription_period_charges.software_id`；分摊表已删除，V2.1 遗留分摊在升级时折算为直接归属。V2.2 不保存 Agent 订阅计费链的操作时分秒：`valid_from`、`effective_on`、`ends_on` 以及 `finalized_on` 只保存 UTC 日期。

- 用量由**token-maintenance 进程内的单一 worker** 导入:维护服务启动时立即运行一次,之后每 30 分钟运行一次;浏览器每次打开仪表盘还会通过本地 Unix datagram socket 异步唤醒同一个 worker。启动、定时和浏览器触发串行执行,不会并发争抢 SQLite 游标。
- 各 agent adapter 读取自己的本地 JSONL、SQLite、JSON 或云端导出源，统一输出 `UsageEvent`；通用 importer 按 `event_id` 幂等，把用量写入 `request_log` 的统一智能体身份。`project` 与 `session_id` 只在导入过程的内存中使用，不持久化。
- 智能体用量和代理用量统一进入 dashboard 的 `daily_model_usage`；绑定变更不按操作时刻切分费用，账单物化时读取当日有效 Agent 并把归属直接固化到周期费用；已生成的费用不会因之后解绑或改绑而迁移。首次绑定当前周期时会在同一事务中触发物化，导出无需等待 UTC 日切换；之后按周期开始日生成后续费用，不做 intraday/proration。Dashboard 条目仍以软件为单位：实际消费来自周期费用，API 等值消费来自软件用量；没有绑定时不生成新的实际费用。订阅与实例的历史身份独立保存在 `agent_subscription_identities` / `agent_subscription_instance_identities`，删除实时订阅不会删除已冻结账单；名称只是展示属性，同名订阅可以重建。导出事件以 `agent_subscription_period_charges` 的 `period_charge_id` 为源键补发，重复导出幂等。

## 币种与汇率(CNY / USD)

- 模型定价与 plan/智能体订阅价都可选币种,默认 CNY,可选 USD。输入的单价/月费是**原生币种**金额。
- 模型 USD 计费按**该行 `requested_at` 当天（UTC 日）的 USD→CNY 汇率**换算成 CNY 后再进 `request_log.api_cost`；订阅周期费用仍按其独立的周期锁定规则处理。
- 订阅费换算到 CNY 按**计费周期开始日(period_start,UTC)汇率**,首次确定后**永久锁定**:USD 行一旦 `fx_rate_date == date(period_start)` 即锁定,汇率只从 `fx_rates` 的该日精确行读取,永不重新拉取、不随当天汇率漂移;`immediate` 改价时金额按「新价 × 锁定汇率」重算,汇率本身不变。已冻结(finalized)周期金额永远不变,改价也不生效。
- 周期开始日无精确汇率时,按 `?date=period_start` 从 frankfurter **历史接口**拉取并落库后锁定(1999-01-04 起支持,早于此日期不发请求);拉取失败则用最近一条已存汇率作**临时值(provisional,不锁定)**,每轮物化重试;未锁定的 USD 行在周期结束后也**不会冻结**,直到锁定成功(网络恢复后同一次物化内完成锁定并冻结)。
- 汇率来源 `GET https://api.frankfurter.dev/v2/rate/USD/CNY`(带 `?date=` 支持历史日期;v2 对周末请求回显请求日期、汇率为最近交易日值)。仪表盘启动与首次使用时按 UTC 日拉取一次并存入本机 `fx_rate` 表;当天已有则直接用;拉取失败(或仍为旧数据)则用最近一条已存汇率。请求日期早于所有已存记录(如过去月份早于首次拉取)时用**最早一条已存汇率**,避免 USD 订阅被按 1.0 低估;只有该币种对从未存储过任何记录才按 1.0(等价不换算)。
- 锁定承诺的是"不重新拉取、不随当天漂移";手工修改 `fx_rates` 行会被锁定行读到,不做防护。
- `fx_rates`、`agent_software_runtime.cursor_json`、`agent_usage_receipts` 与请求日志均**仅存本机**,同步到云时被剔除(`sync._RUNTIME_TABLES`)。订阅、软件配置和普通用户配置会随配置快照上传；上游 API Key 明文与 WebDAV 密码留在本机。
