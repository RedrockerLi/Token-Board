# 数据库

两个 SQLite 库都开在 WAL 模式，统一 `busy_timeout=5000`、`foreign_keys=ON`；V1/V2 新库启用 `auto_vacuum=INCREMENTAL`。schema 位于 `schema/<库>/v<major>/<major>-<minor>_*.sql`。

时间字段统一存 UTC(`datetime('now')`),前端按浏览器当地时区显示,峰谷档位边界按 UTC+0 分钟存储(见 [billing-pricing.md](billing-pricing.md))。订阅起始日是例外：所有 `valid_from` 订阅字段只存 `YYYY-MM-DD`，默认含义固定为该日 `00:00Z`；Proxy 审计时间和删除截止时间仍保留时间戳，V2.2 Agent 计费链的状态字段只存日期。

## V1 基础结构（V2.2 继承）

Proxy V1 将历史身份、实时转发与计费拆开：`account_identities` 保存不可删除的历史 ID/UUID/名称，`accounts` 只表示当前实时资源；`upstreams` 是 endpoint/auth/concurrency；`route_sets` 与 `route_rules` 是唯一的路由模型；`client_keys` 只绑定 route set；`upstream_credentials` 保存稳定 UUID、掩码和生命周期，配置的明文位于 `upstream_secrets`。智能体订阅和软件来源分别位于 `agent_subscriptions` / `agent_software`，不再作为上游账户；订阅与实例另有不可删除的 `agent_subscription_identities` / `agent_subscription_instance_identities`，实时订阅图可以物理删除而不影响历史账单。

计费由 `billing_contracts`、`billing_rate_events`、`billing_period_charges`、`pricing_rules/slots`、`fx_rates` 驱动。`request_log` 每请求一行，保存 API 等值口径的 `equivalent_cost` 与按量实付的 `billed_usage_cost`；冻结后的周期账单会产生一条不可变的 `billing_export_events`，供 dashboard 独立增量导出；`request_attempts` 保存每次候选尝试和分段网络耗时。所有时间为 UTC，日志分页索引是 `(requested_at,id)`。

Dashboard 的 V1 基础结构统一使用历史身份、`daily_usage` 和 `monthly_recurring_costs`。`accounts.account_kind='agent'` 表示智能体软件，代理库中的 `agent_software.id` 与它共享同一个整数身份；`daily_usage` 的 grain 为 `UTC date × account × model`，同时保存 token、request、API 等值消费和实际消费，`monthly_recurring_costs` 保存直接归属或历史分摊后的实际周期费用。实时软件配置和 Agent 订阅配置可以物理删除，历史 identity、请求归属和冻结账务继续保留。所有名称字段（账户、路由、软件、订阅、实例标签）都只是展示属性，不能作为关联键、主键、外键或唯一生命周期键；这条规则由 schema 不变量测试逐表强制（name 必须伴随 id 列，不进主键、不进唯一索引、不作外键任一侧）。

以下章节记录 V0.19/V0.6 的旧表，供 transition 审计；新装不会创建这些实体表。

## V2.13 当前增量

V2.13 在 `pricing_rules` 新增可选列 `model_alias`，并在 `request_log` 新增可空列 `original_model`（历史行原样保留不改写），同时重建 `price_usage_event` 与 `reprice_usage_event`（基于 V2.11/V2.12 的 `requested_at` 计价时钟）：

- 规则选定与汇率解耦：先按 `LOWER(model) GLOB LOWER(model_pattern) ORDER BY priority, id LIMIT 1` 选出唯一最高优先级规则。只要该规则设置了非空 `model_alias`，`price_usage_event` 立即将 `request_log.model` 覆写为 `model_alias`，并在实际改名时把原模型名存入 `original_model`（命中的规则未设 `model_alias` 时保持原名，不穿透下方规则）。
- 缺汇率保持 `pending`：若命中规则为非 `CNY` 且 `requested_at` 当日及之前尚无 `<currency> → CNY` 汇率，不再跳过该规则去吃下方 `*` 兜底规则，而是保持 `pricing_status='pending'`、金额为 0，等待 `token-maintenance` 或导出前拉取汇率后经 `reprice_usage_event` 补算；仅在没有任何规则匹配时标 `unrated`。
- `reprice_usage_event` 使用 `COALESCE(NEW.original_model, NEW.model)` 重新匹配 `pricing_rules` 并重算金额，但**保持写入时已固化的 `model` 与 `original_model` 不变**。

## V2.12 历史增量

V2.11 重建 `price_usage_event`，把计价时钟取为该行的 `requested_at`（代理行为请求时刻，智能体导入为事件发生时刻）；V2.12 新增 `reprice_usage_event`，供收据修复后按同一口径重算。价格口径与 V1.14 对齐：

- 时段倍率按 `requested_at` 的 UTC 当日分钟选档：`start_minute <= end_minute` 命中
  `[start_minute, end_minute)`，`start_minute > end_minute` 表示跨零点；同一规则命中多档时
  取 `id` 最小的档位，未命中任何档位为 1.0。
- 成本子查询与 `pricing_status` 判定共用同一套规则可用性：非 CNY 规则要求 `requested_at` 当天存在
  `<currency> → CNY` 汇率，才参与报价。

两个迁移都只重建触发器、只计价触发它的那一行，不改写历史行：已经固化的 `equivalent_cost` 与
`billed_usage_cost` 保持原值；`reprice_usage_event` 只重算收据修复改写了 token 的那一行（`event_id`
唯一，单行 UPDATE），未被修复的历史行不重算。V1 线保持冻结：V1.14 的写时钟触发器在 V1→V2
转换（V2.0）时被 `DROP`，运行期只由这两个 V2 触发器计价。

## V2.9 历史增量

V2.9 删除 V2.1 的 Agent 分摊表 `agent_subscription_charge_allocations`：Agent 周期费用只按
`agent_subscription_period_charges.software_id` 归属。升级时遗留分摊按最大份额折算成该周期费用的
直接归属，已冻结的导出事件改写为以周期费用主键为 `source_key`，因此历史金额和导出高水位不变。

## V2.8 历史增量

V2.8 为 Gemini GenerateContent 增加独立的超时分组：`proxy_timeout_config` 新增一行
`endpoint_kind='generate'`，与 chat / messages / responses 三行并列，仪表盘「通用设置 → 设置」把它作为
`google` 一组呈现，代理按 Gemini 客户端线格式读取。该行沿用表默认值，此后由设置页维护。

## V2.7 历史增量

V2.7 修回导入行里被丢掉的缓存读取份额。落库口径是 `prompt_tokens` 含缓存桶
（`prompt_tokens = 未命中输入 + cache_write + cache_read`，`total_tokens = prompt_tokens + completion_tokens`）；
来源若把 `tokens.input` 写成不含缓存读取的净输入（OpenCode），按该口径导入的行在补上缓存读取份额前
`prompt_tokens` 会小于 `cache_read_tokens`，dashboard 存档 `daily_model_usage` 的
`cache_read_tokens <= input_tokens` 约束会拒绝这类聚合行，使整批导出回滚。迁移把这些行的
`prompt_tokens` 加上 `cache_read_tokens`、按恒等式重算 `total_tokens`；匹配范围是 OpenCode 软件写入的行，
外加任何仍然倒挂两个桶的导入行。`equivalent_cost` 保持写时值（`price_usage_event` 是 INSERT 后触发器），
所以这些行的 token 与金额不再互相自洽，这是「写时固化」的既定取舍。

`data_repairs` 是一次性数据修复的标记表（`id`、`applied_at`），只在本机存在（配置上传按
`V1_CONFIG_TABLES` 白名单，不含该表），标记行使修复文件重复执行时不再改动任何行。

## V2.6 历史增量

V2.6 把全库违反恒等式 `total_tokens = prompt_tokens + completion_tokens` 的行修回该恒等式。
这些行的 `total_tokens` 来自流式解码器的旧口径，少记了缓存命中：
`(prompt_tokens - cache_read_tokens) + completion_tokens`。迁移只写 `total_tokens` 一列，
幂等（重跑影响 0 行），不改变任何已存金额：金额只按 `prompt_tokens - cache_read_tokens`、
`cache_read_tokens` 和 `completion_tokens` 计算。

落库边界（实时写入与 spool 重放共用的 INSERT）同样钳制该恒等式：`total_tokens` 由
`prompt_tokens + completion_tokens` 派生（分量先钳非负），因此异常停机后重放补写的帧也按
恒等式落库，不会把旧口径的 `total_tokens` 写回。

## V2.5 历史增量

V2.5 给上游增加一类子分类标识与密钥级展示/观测字段。`upstreams.subtype` 保存 plan 账户
的子分类（NULL = 普通账户，当前取值 `opencode-go`）；`upstream_credentials.label` 是密钥
名称；`upstream_credentials.usage_json` 是该密钥的用量快照，由用量轮询按子分类的用量查询
路径探测上游后写入本机，不进入配置同步，云端不含这些观测。快照形状为
`{checked_at,error,error_at,subscription,resumed_at,windows{5h,week,month:{percent,resets_at,state}},monthly_period{start,end}}`：
`checked_at` 是最近一次**成功**观测时刻（查询失败只写 `error`/`error_at` 并完整保留旧快照、
旧 `checked_at` 与旧判定，从未成功过的密钥没有 `checked_at` 字段），`windows` 是各窗口的
用量百分比、重置时刻与生命周期 `state`（`started`/`idle`/`unknown`；`resets_at` 原样保留
上游返回的重置时刻，任何 percent 都记——0% 只说明用量不足 1%），`monthly_period` 是观测到
的月度周期边界。`subscription` 是轮询器对订阅本身的判定（`inactive` = 上游以 403 +
EntitlementError 拒绝且尚无成功观测推翻，`active` = 任一完整观测，缺省 = 尚无判定）；
`error_at` 是最近一次失败尝试时刻（判定证据，每次失败刷新），`resumed_at` 是停付后首次
成功观测时刻（复付计费的起点）。结构不完整的响应（任一窗口缺失或 percent 不可用）按查询
失败处理，防止不完整的新观测解除已确认的耗尽。代理按 `checked_at` 判定快照新鲜度
（10 分钟）并据 `state` 区分滚动窗口是否已启动，仪表盘也据 `state` 显示重置倒计时
（idle 的滚动窗口是占位值，显示「未开始」）、按 `subscription` 显示「订阅已停付」，
代理把停付密钥沉到候选末尾；月窗口距可信重置严格小于 7 天且快照新鲜的密钥在同一
`priority` 组内优先（斩杀线）——完整调度语义见
[proxy-internals.md](proxy-internals.md)。计费消费同一判定：停付证据（`error_at`）在
48 小时内有效，期间不开新周期、复付自 `resumed_at` 起算；其余契约不变——快照超过
48 小时、带 `error` 或缺少完整月度周期即视为缺失，回落到锚点日。

## V2.4 历史增量

V2.4 增加本机运行时表 `agent_usage_receipts`，永久保存 Agent 导入事件的去重回执；它与
`request_log` 分离，因此请求日志按 30 天保留策略清理后，Hermes 等全量扫描适配器仍不会
重放已经接受的事件。回执表不进入配置同步，也不会随 Agent 软件删除而级联删除。

## V2.3 历史增量

V2.3 删除 `request_log.project` 与 `request_log.session_id`。Agent adapter 仍可在导入时
读取这些值并用于内存中的事件解析和去重，但它们不再写入本机数据库，也不会进入导出数据。

## V2.2 历史增量

V2.2 保留 V1/V2.1 的身份、请求和高水位结构，并将 Agent 计费链固定为日粒度：订阅、实例和绑定
使用 `valid_from`/`ends_on` 日期区间，价格使用 `(instance_id,effective_on)`，周期费用使用
`is_finalized`/`finalized_on`，并在 `agent_subscription_period_charges.software_id` 保存物化时
有效的 Agent。绑定可以解绑或改绑；物化只读取当时有效状态，已生成费用不回写、不转移，未绑定时
不生成新的实际费用。

`billing_export_events` 以 `(source_table,source_key)` 唯一标识源事实；V2.2 Agent 直接账单的
`source_key` 为 `agent_subscription_period_charges.id`，导出扫描所有已冻结周期费用并按源键补发，
不依赖物化时间。导出事件统一以周期费用主键为源键。源事实重新
比对载荷时 `account_name` 按展示属性跳过——账户改名不构成载荷变更，事件保留首次冻结时的名字。
Dashboard 存档不保留周期费用明细,冻结费用导出后只累加进 `users.actual_cost_micro_cny`。

## V0 token-board.db（历史参考）

代理的运行库，表定义在 `schema/token-board/v0/0-*.sql`（0-1–0-19），`user_version` 当前为 19。

### upstream_accounts — 上游账户

一个上游账户对应一个真实 API 服务端(或一个聚合账户)。**`id` 是账户身份(自增主键、永不回收),`name` 只是可改属性**——改名不破坏任何引用,一切按 `id` 关联。

| 字段 | 说明 |
|------|------|
| `id` | 主键,递增身份,永不回收 |
| `name` | 账户名,唯一,可随意改 |
| `upstream_key` | 上游 API Key |
| `deleted_at` | 到期删除的临时截止时间；生效后实时 `accounts` 行可物理删除，历史身份由 `account_identities` 保留 |
| `base_url` | 上游 Base URL,如 `https://uni-api.cstcloud.cn/v1` |
| `api_format` | `openai` / `openai_responses` / `anthropic` / `google`,上游线格式(读入时也接受 `gemini`) |
| `is_aggregate` | 是否聚合账户(聚合的模型映射在 `aggregate_entries`) |
| `endpoint_path` | 自定义上游路径;为空则按 `api_format` 推导(`/chat/completions`、`/responses`、`/v1/messages`、`models/{model}:generateContent`)。Gemini 的覆盖路径可含 `{model}` / `{method}` 占位符 |
| `auth_header` | `bearer` / `x-api-key` / `x-goog-api-key` / `auto`(auto 按格式推导:anthropic 用 x-api-key、google 用 x-goog-api-key,其余用 Bearer) |
| `account_type` | `api`(按量计费)或 `plan`(订阅套餐,调用免费)。智能体不再是上游账户类型 |
| `currency` | 订阅价原生币种 `CNY` / `USD`,默认 CNY |
| `max_concurrency` | 并发限额,NULL=不限;达到限额的请求返回 429(聚合链内自动切下一个) |
| `valid_from` | UTC 日期,plan 订阅的订阅起始日，`00:00Z` 隐含；NULL 回落 `created_at` 的日期 |

`upstream_key` 列保留作为"legacy 单密钥"的退路(0007 起密钥改为存 `upstream_keys` 子表,见下)。

### local_keys — 本地密钥

客户端用 `tb-` + 32 位 hex 的密钥访问代理,一把密钥绑定一个上游账户。`account_id` 可空:删除账户时选「仅解绑」会让密钥的 `account_id` 置 NULL(前端显示"未分配",需重新选择);选「级联删除」则密钥随账户删除。删除密钥时 `request_log.local_key_id` 经 `ON DELETE SET NULL` 保留,历史计费不丢。密钥只在此表存明文,仪表盘 API 返回时打码(前 6 后 4)。

### upstream_keys — 本地上游密钥生命周期

一行代表一把本机上游密钥。`valid_from` 是 UTC 日期（NULL 回落 `created_at` 的日期）；`deleted_at` 是 UTC 时间（`immediate` 删除=删除时刻，`end_of_period` 删除=本期期末，未来时间，到期前仍可路由）。移除密钥不会物理删除该行，而是写入 `deleted_at`，因此已归档账单能够稳定重算。上游密钥明文保留在本机，不随配置云端文件上传；云端只同步 `key_masked` 等元数据。

`upstream_keys_cloud` 只保存 `key_masked`、起始日、位置、删除标记，供多机把同一物理密钥的账单归并；不含可用密钥材料。

每把密钥是一个独立的**并发槽位**(`max_concurrency` 按密钥计数,一把打满可溢出到同账户下一把)与独立**plan 订阅**——plan 月费 = 单价 × 本机密钥数。密钥收到 429 只冷却自己这把,同账户其他密钥可立即接管(见 [proxy-internals.md](proxy-internals.md))。

### plan_billing_config 与 plan_price_history — plan 计费设置

`plan_billing_config` 单行全局设置:`price_change_effective`(改价默认从本期还是下期生效)、`cancellation_mode`(删除 plan 的默认操作:`immediate` 本期立即删除(本期计费) / `end_of_period` 到期立即删除(本期计费、下期不计费),默认 `immediate`)。`upstream_accounts.deferred_cleanup_mode` 记录 end_of_period 账户删除的延迟清理意图(detach/cascade)，由删除 finalizer 在 `deleted_at` 到期后执行。`plan_price_history` 记录每次月费变更:`account_id`、`monthly_price`、`changed_at`、`effective_mode`;订阅费由生命周期 + 价格历史重建,历史月份冻结、当月按当前设置刷新。

**`plan_price_history` 是月费唯一事实源**:`upstream_accounts.monthly_price` 列已在 0019 删除,当前价由最新 `current_period` 事件派生(`get_accounts` 的子查询,输出键仍叫 `monthly_price`,前端无感知)。改价写入新历史事件,不更新任何列。智能体订阅价格由 `agent_subscription_rate_events` 独立维护。

### request_log — 请求日志与计费载体

每次请求写一行,是计费、消费报告、性能监控的共同数据源。

| 字段 | 说明 |
|------|------|
| `account_id` / `account_identity_id` / `local_key_id` | 实时请求可使用 `account_id`；删除后保留 `account_identity_id` 与 billing 快照；显示与消费报表都按 `COALESCE(account_identity_id, account_id)` JOIN `account_identities` 归属，删除或改名不改变历史金额 |
| `model` | 实际调用的模型名（若命中的定价规则配置了 `model_alias`，写时已归并为别名） |
| `original_model` | V2.13 起：仅当 `model_alias` 实际改写了 `model` 时保存原模型名，供 `reprice_usage_event` 重算匹配用（默认 `NULL`） |
| `prompt_tokens` | 总输入,含缓存命中 |
| `completion_tokens` | 输出 |
| `cache_read_tokens` | 输入缓存命中部分 |
| `total_tokens` | 输入 + 输出 |
| `api_cost` | `equivalent_cost` 的生成列(只读):api 账户 = 真实账单,plan/agent = 虚拟口径(买套餐省下的金额);由数据库触发器按当前配置固化 |
| `upstream_key_id` | 实际转发用的上游密钥(0007 起)。无外键,密钥删除后保留 NULL |
| `event_id` | 幂等键(0012):事件日志重放(COMMIT 结果不确定)时保证同一事件只记一行。代理写入时生成 32 位十六进制随机值，重放沿用 spool 中的同一值；journal 的终态 `[ProxyError]` 行带 `event_id=`，可直接定位该行 |
| `pricing_status` | 新写入先为 `pending`；规则和汇率可用时写为 `rated`，无规则匹配写为 `unrated`，外币规则暂缺汇率保持 `pending` 等待补算；历史导入行可保留 `frozen` |
| `ttft_ms` / `generation_ms` / `output_tps` | 首字节延迟、生成耗时、输出速度(token/s),0009 起 |
| `upstream_ttft_ms` / `upstream_duration_ms` | 上游侧首字节延迟与总耗时 |
| `attempt_count` / `fallback_count` | 本请求尝试的上游次数 / 回退次数(0010) |
| `is_streaming` / `status_code` / `duration_ms` | 流式与否、状态码、耗时 |
| `requested_at` | UTC 时间 |

### request_attempts — 每次上游尝试的明细

一次客户端请求对应 `request_log` 一行、`request_attempts` 多行(每尝试一个上游密钥一次)。回退链上失败的上游不会从监控里消失:每个尝试记 `account_id`(账户删除后 `ON DELETE SET NULL` 解绑显示身份)、`upstream_key_id`、`status_code`、`duration_ms`、`ttft_ms`、`is_timeout`、`error`,`UNIQUE(request_log_id, attempt_index)`。这就是"每个上游成功率"与回退诊断的数据源(0010/0011)。

索引:`idx_rl_account`、`idx_rl_time`、`idx_rl_key`(upstream_key_id)、`idx_rl_ttft_time`(requested_at, ttft_ms)、`idx_request_log_event_id`(event_id,唯一)。

计费触发器 `price_usage_event`(V2.13)与重算触发器 `reprice_usage_event`(V2.13)只处理 `pricing_status='pending'` 的行,按"`requested_at` 当天的当前定价 × 该时刻命中档位的倍率 × 该天可用汇率"计算并固化 `equivalent_cost`。代理和 Agent 导入共用这一条数据库计价路径；后者在收据修复或补齐汇率后按 `COALESCE(original_model, model)` 重算单行金额。公式:

```
api_cost = (miss/1e6) × input_price
         + (cache_read/1e6) × COALESCE(cache_read_price, input_price)
         + (completion/1e6) × output_price
         ,再乘以 `requested_at` 所在 UTC 分钟命中 pricing_slots 档位的 multiplier(无命中=1.0)
         ;若当前定价的 currency='USD',再乘以 `requested_at` 当天最近一条 USD→CNY 汇率(缺失则保持 pending 待补算)
```

模型匹配是 `LOWER(COALESCE(original_model, model)) GLOB LOWER(model_pattern) ORDER BY priority,id`,即第一条匹配生效,`reorder_pricing` 修改 `priority` 来改变匹配优先级。所有账户统一记 `equivalent_cost`(api = 真实账单,plan/agent = 虚拟口径)。`prompt_tokens + completion_tokens = 0` 的行只记日志、不计价。写时固化的含义与改价行为见 [billing-pricing.md](billing-pricing.md)。

清理规则:用量同步进度由 `sync_state.last_exported_log_id`、账单同步进度由
`sync_state.last_exported_billing_event_id` 分别记录；账单事件本身不可变，不在财务事实表上写逐行 exported 标记。
`cleanup_exported_logs` 只删 `id ≤ 检查点 且 请求时间超过 30 天` 的行;未计入存档的行永久保留。
该清理只属于成功的普通 Dashboard 导出提交；用户归档和 Agent 导入都不会删除
`request_log`。`agent_usage_receipts` 永久保留，不随该清理删除。
检查点只在上传成功后推进,失败即回滚——见 [sync.md](sync.md)。

### sync_state — 同步检查点

key/value 表。`last_exported_log_id` 是最近一次**完整成功**事务导出的最大
`request_log.id`；`last_exported_billing_event_id` 是同一事务确认的最大账单事件 ID。
两个水位线都在 dashboard shadow 成功提交后推进。

### data_repairs — 一次性数据修复标记

`id` 是修复标识，`applied_at` 是 UTC 时间戳。标记只在本机存在：配置上传按
`V1_CONFIG_TABLES` 白名单，不含该表；配置快照剥离的运行时表（`RUNTIME_TABLE_DELETE_ORDER`）
也不含它，因此标记不会随快照回滚丢失。版本化 SQL 用它把不可重复执行的整列修复
做成重复执行无变化的语句。

### pricing_rules 与 pricing_slots — 定价

`pricing_rules` 每行一个 `model_pattern`(支持 `*` / `?` GLOB 通配)、可选 `model_alias`(归并重命名；空串转 NULL，禁止 `'unknown'`，全局兜底 `*` 禁止设置)、当前 `input_price` / `output_price` / `cache_read_price`(缺省回落 input_price)与 `currency`(`CNY` / `USD`,默认 CNY),单位为原生币种 / 百万 tokens。`pricing_slots` 给每个定价挂若干"当日时段×倍率"档位,`start_minute` / `end_minute` 是 UTC+0 当日分钟 `[0,1439]`,end 独占,`start > end` 表示跨午夜。档位删除随定价 `ON DELETE CASCADE`。价格表只存当前值,改价或改别名只影响之后写入的请求与当月 plan 订阅。

### account_models — 账户模型目录

`(account_id, model_id)` 唯一。仪表盘"更新模型"从上游模型目录端点拉取后整体替换(路径默认 `{base}/models`;opencode-go 子类型声明为 `{base}/v1/models`)。代理对普通账户的 `GET /v1/models` 直接返回这份目录(纯本地读,不请求上游;从未刷新则为空列表),模型映射界面同样读它。复制账户时,已缓存的目录一并复制到新账户的上游。

### aggregate_entries — 聚合账户映射

每行:聚合账户 `account_id`、`sort_order`、暴露的 `pattern`(精确模型名,无通配)、目标 `upstream_account_id`、`upstream_model`。同一模型可配多条,按 `sort_order, id` 顺序尝试,构成多账户回退链。

### perf_events 与 in_flight_requests — 遗留监控表

`perf_events` 与 `in_flight_requests` 是早期版本的监控表,**当前代理已不再写入**——性能数据改走 `request_log` 的 ttft/generation/output_tps 列 + `request_attempts` 明细;实时并发来自代理**进程内**计数器(经 `GET /health` 的 `concurrency` 字段暴露)。两张表仍保留在 schema 中作兼容:启动时清空 `in_flight_requests` 残留,主循环每 5 分钟清理超过 10 分钟的僵死记录(老版本代理可能还在写)。

### sync_config — WebDAV 配置

key/value 表,存同步服务器 `url` / `folder` / `username` / `password`。`url` / `folder` / `username` 可随普通配置同步，WebDAV `password` 只保存在本机。

### fx_rates 与 account_importers — 仅本机的运行时数据

`fx_rates` 按 `(base, quote, date)` 存 USD→CNY 当日汇率(0013),Python 侧 `app/services/fx.py` 按 UTC 日拉取一次并落库,写入触发器按该行 `requested_at` 当天取最近一条;没有可用汇率时外币规则行保持 `pending` 等待 `token-maintenance` 补齐汇率后重算，仅无规则匹配时标记 `unrated`。`agent_software_runtime.cursor_json` 是统一 agent adapter 用量导入的增量游标,保证幂等续传。请求日志、导入游标和汇率缓存都**仅存本机**,配置上传时被剔除(见 [sync.md](sync.md))。

## dashboard.db

可视化**存档**库,历史结构表定义在 `schema/dashboard/v0/0-*.sql` 与 `schema/dashboard/v1/1-*.sql`(V1.0–V1.7),当前运行结构为 `users` 与 `daily_model_usage` 两张表(由 `schema/dashboard/v2/2-*.sql` 升级到 V2.2)。**纯存档**:只有用量与总价及不可见的账单导出状态,无价格表、无任何重算能力。写入是**增量**的(`ON CONFLICT DO UPDATE … +=`),每批导出只加一次,永不双计、永不被改价回溯。

存档分桶键统一为稳定账户身份(V2.2 落为 `users.id`,迁移把无法归属的既有聚合归入 id=0 的`归档`),显示名字来自 `account_identities` 镜像；实时账户删除后仍可继续导出历史请求和冻结费用。Dashboard 侧不再使用账单回执表，导出事件在 Token Board 以 `(source_table,source_key)` 去重后按高水位导入；仪表盘按用户筛选即按账户筛选，费用直接汇总该账户名下已归属的 ledger 行。

以下三节是已被迁移删除的 V0/V1 旧存档表,仅作迁移审计参考;当前结构只有 `users` 与 `daily_model_usage`。

### token_usage / request_usage

`token_usage` 每行一天某账户某模型某 token 类型的量,`token_type` 取值 `output` / `input_cache_hit` / `input_cache_miss`,唯一键 `(date, model, account_id, token_type)`。`request_usage` 同理记请求数,唯一键 `(date, model, account_id)`。V1 的 `daily_usage` 同时保存 `equivalent_cost`（API 等值成本）和 `billed_usage_cost`（实际用量成本），报表不再按 token 占比分摊。

### cost_entry

`(date, model, cost, account_id)`,唯一键 `(date, model, account_id)`。代理导出的费用在这里按 `request_log.api_cost` 聚合固化,一旦写入不再重算。CSV 导入已弃用,存量 CSV 数据已并入 DeepSeek 账户。

### proxy_plan_summary

每个”行政月 × 账户 × masked 上游密钥”一行:`subscription_cost` 是该密钥无论使用与否都产生的周期月费,`virtual_cost` 是该密钥所承载请求的 api 口径金额。订阅费由 `valid_from`、`deleted_at`(删除默认操作)和 `plan_price_history` 重建;虚拟消费仍按导出批次增量持久化。

### legacy model_pricing / account_types

旧版 `model_pricing` 与 `account_types` 已删除；当前模型定价使用
`pricing_rules`、`pricing_slots` 和 `pricing_length_tiers`。dashboard 不保留任何价格镜像。

## 连接约定

- 两进程都设 WAL、`busy_timeout=5000`、`foreign_keys=ON`。
- C++ 用预编译语句 + 内部 mutex 串行写;Python 每方法独立连接(SQLite 支持多读单写)。
- 数据库升级只在 Python `app.db.schema_upgrade` 边界执行：本地双库先获取
  `schema-upgrade.lock`，单库 SQL 再使用 `<库>.migrate.lock`。C++ 不参与迁移，
  只校验已准备好的 Proxy V2 schema；详见
  [database-migrations.md](database-migrations.md)。
