# 上游账户模型：类型(api/plan)、单上游多密钥与聚合上游

本文把「上游」拆成三层讲清楚：**账户类型**、**单账户的多把密钥**、**聚合账户**，然后沿「代理转发 → 保存入库 → 数据导出」这条全链路，说明每种形态在每个环节的行为。配合阅读 [architecture.md](architecture.md)、[proxy-internals.md](proxy-internals.md)、[billing-pricing.md](billing-pricing.md)、[sync.md](sync.md)。

## 一、一张图看懂

```
 本地密钥 tb-xxxx                代理转发                       真实上游
 local_keys                    (C++ proxy)                 upstream_accounts
 ──────────                    ──────────                 ──────────────────
 客户端拿到的                    认证 → 一级路由 →              account_type:
 一把钥匙,绑定一个               (聚合? 按模型二次解析)         api / plan
 上游账户(或聚合)                → 候选链(账户×密钥)            subtype(如 opencode-go)
                                并发闸门 → 转发 → 记账          is_aggregate=0|1
                                                                upstream_keys(多把密钥)
```

- **账户(account)** 是唯一身份，`id` 永不复用。实时配置没有 tombstone：`immediate` 删除直接物理清理整张 live 图；`end_of_period` 只把结束时刻写进 `billing_contracts.ends_at`（各把密钥的 `upstream_credentials.ends_at` 是各自的本期期末），到期前仍可路由，到期后由删除 finalizer 物理清理，历史身份和冻结账目继续留在 `account_identities` 与计费事实表中。
- **`billing_contracts.ends_at` 是合同的结束边界，不是"合同已关闭"**：在该时刻之前这张合同仍是账户的**当前合同**——可路由、按订阅计费（`request_log` 的 `billing_unit_id` 与 `billing_contract_uuid` 仍归属它、每请求 `billed_usage_cost` 仍为 0）、429 配额冷却仍取它的 `cooldown_policy_json`。因此"取当前合同"的查询一律写成 `ends_at IS NULL OR ends_at > now`，只有"合同已彻底失效"才用 `ends_at IS NULL`。
- **到期删除中的账户**：仍可编辑名称与上游配置（Base URL / 线格式 / 认证 / 路径 / 并发 / 子分类）；但**不能改 `account_type`**（409「账户已进入结束流程，请先撤销结束」）、**不能编辑密钥**（409「账户已进入结束流程，不能编辑密钥」，新增与删除都算），合同已过 `ends_at` 而未及清理时返回 409「账户已到期，等待清理」。想改类型或改密钥，先撤销删除再操作。
- **账户类型 `account_type`**：`api`(按量)或 `plan`(订阅套餐)。它决定**怎么计费**和**能不能路由**；类型下还可以有**子分类 `subtype`**（如 plan 的 `opencode-go`），只影响新建预设与少量类型内特殊行为。Codex 等智能体不再是上游账户。
- **单上游多密钥(`upstream_keys`)**：一个真实上游账户名下可以挂多把上游 Key，每把 Key 是独立的并发槽位、独立的冷却单元、独立的订阅周期。管理页在三处列出同一账户的多把 Key——账户表的密钥列（打码值、×N 提示与名称清单）、名称悬浮的用量卡、编辑弹窗的既有密钥行——一律按密钥名称的字典序排序，无名称的密钥以打码值为名参与同一排序；排序只发生在渲染层，存储的 `position`（入库/调度基序）不因此改变，编辑弹窗保存时 `keep_key_ids` 按存储下标提交。
- **聚合账户(`is_aggregate=1`)**：不是真实上游，只是**按模型名的路由分组**。它把多个真实账户合并成一个模型目录暴露给客户端，同一个模型可以配多个账户自动回退。

## 二、账户类型：api / plan

两种类型在应用层以 `account_type` 区分，默认为 `api`（兼容视图 `upstream_accounts.account_type` 由合同的 `charge_type` 派生：`recurring` → `plan`，其余 → `api`）。**类型的行为语义（能不能路由、怎么计费、429 冷却、删除语义等）统一收敛在规格表 `app/domain/account_types.py` 的 `ACCOUNT_TYPES`**（[app/domain/account_types.py:67](app/domain/account_types.py#L67)），创建/修改账户的类型校验也以该表为准。智能体订阅与软件来源由“智能体管理”单独维护。

| 维度 | api(按量) | plan(订阅套餐) |
|------|-----------|----------------|
| 计费方式 | 按调用量×单价(`pricing_rules`) | 订阅费：月费 × 每把密钥的订阅周期，与调用量无关 |
| 是否持有上游密钥 | 是 | 是（**每把密钥 = 一个订阅**） |
| 是否可被本地密钥路由 | 是 | 是 |
| 调用量来源 | 代理转发自动记账 | 代理转发自动记账 |
| 子分类 | 无 | 有（如 `opencode-go`）：预设 + 用量查询 + 上游会话头 |
| `request_log.api_cost` 含义 | 真实账单 | 虚拟消费(API 等值,套餐省下的钱) |
| 真实成本存档 | 请求行 `billed_usage_cost` 累加进 dashboard `users.actual_cost_micro_cny` | 冻结周期费用经 `billing_export_events` 累加进同一处 |
| 429 处理 | 本次请求回退到下一候选，不记忆冷却 | 配额耗尽的密钥**冷却 5 小时** |

### api 账户（按量计费）

- 常规形态：`base_url` + `api_format` + 一把或多把上游密钥，`max_concurrency` 控制并发。
- 这三个上游字段**写入口校验并归一化**（[app/db/proxy/accounts_write.py](app/db/proxy/accounts_write.py)）：`api_format` 只接受 `openai` / `openai_responses` / `anthropic` / `google`（`gemini` 归一化为 `google`），`auth_header` 只接受 `auto` / `bearer` / `x-api-key` / `x-goog-api-key`，`max_concurrency` 必须是非负整数；未知值返回 400。读取路径仍保留兜底（未知 `api_format` 按 OpenAI、未知认证按 Bearer），那只服务本次校验之前写入的老数据。
- 每一笔请求按写时固化的单价算出 `api_cost`，这是**真实账单**。
- 消费报告与导出按**按量计费类型**（`account_type` 属于 `usage_billed_types()`，目前仅 `api`）的 `api_cost` 统计真实消费（[app/db/proxy_db.py:183](app/db/proxy_db.py#L183)）。

### plan 账户（订阅套餐）

- 计费与调用量解耦：**每把上游密钥**按 `valid_from`(订阅起始日) 锚定的**行政月周期**收一次月费；同一账户多把密钥 = 多个独立订阅。
- 调用照常被代理转发、照常记 `request_log`，但 `api_cost` 记的是**虚拟消费**（不买套餐按量算要花多少钱），用于衡量套餐划不划算。
- 429 冷却也是**按密钥**：一把 plan 密钥被限流只冷却它自己，同账户其他密钥立即接管（[proxy/src/core/account_gate.h:18-21](proxy/src/core/account_gate.h#L18-L21)）。冷却期的恢复观察分两条通道：带用量查询的子类型（opencode-go）每 5 分钟读一次用量快照，纯本地判断、不发请求；**解除需要重置证据**——标记时记录的窗口在快照里的重置时刻已经改变，或标记之后完成的观测里已无耗尽窗口；快照不新鲜（10 分钟外）或仍存在 `percent ≥ 100` 且重置未到的窗口时维持冷却（否则会重蹈"百分比恰好读到 99% 就解除"的 429 循环）。其余 plan 密钥每 1 小时发一条最小的「你好」调用，2xx 提前解除冷却（没有目录模型名时退回 `GET {base}/models` 探测；auth scheme 按 `api_format` 推导：anthropic 用 x-api-key、google 用 x-goog-api-key、其余 Bearer），见 [proxy-internals.md](proxy-internals.md)「冷却探测」。
- 订阅周期、价格历史、删除默认操作见 [billing-pricing.md](billing-pricing.md)「plan 账户与虚拟消费」。

### 订阅计费与周期滚动（plan）

- 订阅账户在**添加时**就为当前周期计一次费：创建事务内物化当期 `billing_period_charges`；之后由维护服务的**账单物化 worker 每 60 秒**自动滚动，到期即生成下一期费用，不需要人工续订。
- 每把密钥的周期锚点是自己的 `valid_from`（留空 = 创建日）——锚点日为起始日的日号，短月取月末；同一账户的多把密钥各自切周期。
- 带**用量查询**的子分类（`opencode-go`）跟随**观测到的月度重置**：用量轮询写下的 `monthly_period.start/end` 在**新鲜（≤48 小时）**时就是周期边界，滚动出的新周期 `period_start` 接在上一期 `period_end` 上。观测只决定**尚未生成**的周期起点，既有周期费用与冻结账目绝不改写。
- **停付/复付**同样由用量查询判定：上游以 403 + `EntitlementError` 拒绝即记 `subscription:"inactive"`，此后不再生成新周期（已冻结的当期保持，停付空档不补计）；任一完整观测恢复后记下复付时刻 `resumed_at`，新周期自该时刻起算、焊接回观测边界。停付证据超过 **48 小时**未刷新（轮询器停摆）判定失效，回到锚点契约。
- **新增密钥**先等首轮观测再计费：保存会立即触发一次用量查询——已订阅的几秒后按观测周期出账，已停付的不出账；15 分钟内始终没有观测结果则回退锚点周期照常计费。
- 观测缺失或已超过 **48 小时**时，周期回退到 `valid_from` 锚点的行政月；跨过整个周期都没拿到观测时该周期只计一笔，不补缴。
- `end_of_period` 取消也跟随观测：观测新鲜时结束时刻取观测边界 **−1 秒**，否则取锚点周期的期末。

### 智能体管理（统一 IR + 可扩展 adapter registry）

- 智能体不属于上游账户，也不参与本地密钥路由。软件身份使用与上游统一的整数 ID；订阅保存在 `agent_subscriptions`，订阅和实例的 `valid_from` 只保存 UTC 日期并默认从该日 `00:00Z` 生效，可有多个 `agent_subscription_instances`。软件与订阅通过 `agent_subscription_bindings` 保存日期粒度的有效关系：同一有效日期至多归属一个 Agent，但绑定可以解绑或改绑；账单物化时按当时有效状态直接把费用归属到 Agent。订阅/实例的稳定历史身份分别保存在 `agent_subscription_identities` / `agent_subscription_instance_identities`；实时订阅图删除后，冻结账单仍按 `id`/`uuid` 导出。订阅名和实例标签只是用户记忆用的属性，不是主键或历史关联键，同名订阅可以重建。
- 智能体不属于上游账户，也不参与本地密钥路由。软件身份使用与上游统一的整数 ID；订阅保存在 `agent_subscriptions`，订阅和实例的 `valid_from` 只保存 UTC 日期并默认从该日 `00:00Z` 生效，可有多个 `agent_subscription_instances`。软件与订阅通过 `agent_subscription_bindings` 保存日期粒度的有效关系：同一有效日期至多归属一个 Agent，但绑定可以解绑或改绑；账单物化时按当时有效状态直接把费用归属到 Agent。订阅/实例的稳定历史身份分别保存在 `agent_subscription_identities` / `agent_subscription_instance_identities`；实时订阅图删除后，冻结账单仍按 `id`/`uuid` 导出。订阅名、实例标签、软件名、账户名和路由名都只是用户记忆用的属性，不是主键、外键、唯一生命周期键或历史关联键，同名资源可以重建。
- 用量来自**token-maintenance 导入服务**：[maintenance.py](../maintenance.py) 管理唯一 worker，在维护服务启动时立即运行、每 30 分钟运行，浏览器打开仪表盘时通过 Unix datagram socket 异步唤醒；[agent_usage](../app/services/agent_usage/) 按 `agent_kind` 选择独立 adapter，把各来源归一为 Python Usage IR，再写成 `request_log` 行。`event_id` 幂等，`project` 与 `session_id` 只在导入过程的内存中使用。
- dashboard 的条目以软件/智能体为单位：API 等值消费来自导入用量，实际消费来自周期物化时直接归属该软件的订阅费用；未绑定时不生成新的实际费用。没有绑定关系不会自动推断。

## 三、单上游多密钥

一个真实上游账户（api 或 plan）可以在 `upstream_keys` 表挂多把上游 Key（迁移 `0-7`，[schema/token-board/v0/0-7_multi_key.sql](../schema/token-board/v0/0-7_multi_key.sql)）。按当前同步规则，Key 明文只保存在本机；云端只保存掩码元数据用于跨机账单关联，请求日志等本机生成的数据也不上云。

### 多密钥带来的行为

- **每把 Key 一个并发槽位**：`max_concurrency` 按 Key 计数，一把 Key 打满后请求溢流到下一把（[proxy/src/core/account_gate.h:13-16](proxy/src/core/account_gate.h#L13-L16)）。
- **每把 Key 一个故障单元**：plan 的配额冷却与各类失败避让都按 `key_slot_id` 隔离（配额耗尽按可信重置冷却；普通 429 / 401 / 403 / 5xx / 超时各有短避让），兄弟 Key 不受连坐。
- **候选顺序**：同一账户的密钥按 `(position, runtime_id)` 排列，组内排序（[proxy/src/core/candidate_selection.h](proxy/src/core/candidate_selection.h)）：耗尽窗口（≥100% 且重置未到）的 Key 排最后并按最早可信重置排序；订阅已停付（用量查询 403 EntitlementError 判定，`error_at` 在 48 小时内）的 Key 不进入尝试——排序仍把它放到最末，`AttemptExecutor::acquire()` 在取并发槽前直接跳过，全部候选都停付时下游收到 503 `All upstream keys have an inactive subscription`，复付观测翻回 active 后热重载即恢复。其余顺序：月窗口距重置严格小于 7 天且快照新鲜的 Key 优先（斩杀线，压过会话绑定）→ 会话绑定的 Key 最前 → 月/周/5h 窗口压力（剩余额度 ÷ 距重置时间，无容差）逐级 → 累计消耗最少 → 请求轮转兜底。带用量快照的 Key 只在快照新鲜（10 分钟）且窗口已启动时提供压力信号；没有用量数据的 Key 按累计消耗竞争，不因缺数据受损（完整语义见 [proxy-internals.md](proxy-internals.md)）。
- **会话亲和(session affinity)**：同一会话（请求头 `x-session-id` / `x-claude-code-session-id` / `x-conversation-id`，否则取 body 的 OpenAI `user` 或 Anthropic `metadata.user_id`）在成功一次后**绑定到实际服务的 Key**，换取上游 prompt 缓存命中；绑定只在成功后发生，失败的 Key 永远不会成为会话的下一次首选（[proxy/src/core/session_affinity.h](proxy/src/core/session_affinity.h)）。
- **成本平衡**：没有会话绑定（或没有用量信号可比）时，优先选**累计消耗最少**的 Key——`KeyCostLedger` 每 5 分钟从 `request_log` 聚合等价成本（已计价为 0 但消耗了 token 的行按全局单价折算，账单为零不等于消耗为零），排序成本含在途请求的预期花费，重启后由首次聚合恢复（[proxy/src/core/key_cost_ledger.h](proxy/src/core/key_cost_ledger.h)）。
- **上游会话头与 User-Agent**：带 OpenCode-Go 子分类的账户注入 `x-opencode-session`，取值依次为下游透传的该头 → 请求解析出的会话标识 → 稳定会话指纹（`tb-` + SHA-256(system 指令 + 首条 user 消息，去掉 cache_control) 的前 32 位）→ 随机值；这些上游请求另带固定 `User-Agent: token-board/1.0`（代理不转发下游的 User-Agent，普通账户不加这两个头）。
- **每把 Key 一个订阅生命周期**：plan 账户的每把 Key 独立拥有 `valid_from` / `ends_at`，其中 `valid_from` 只保存 UTC 日期并固定从 `00:00Z` 生效，月费按「锚点日」各自切周期。删除密钥/账户按设置页「删除默认操作」执行：`immediate`（本期立即删除，本期计费）或 `end_of_period`（到期立即删除，本期计费、下期不计费——每把 Key 的 `ends_at` 设为自己的本期期末，到期前仍保持可路由；账户合同的 `ends_at` 取所有仍有效 Key 到期时间的最大值）。api 始终立即删除。
- **观测**：会话→密钥的绑定只存在于进程内的 `SessionAffinity`（上限 10 万条、24 小时过期、不落库）；持久记录是 `request_log.upstream_key_id` 与 `request_attempts`。

### 兼容旧形态

没有 `upstream_keys` 行的账户回退到旧单列 `account.upstream_key`，作为一个候选，并发槽位为负的账户 id（`-account_id`），互不冲突（[proxy/src/core/proxy_server.cpp:466-481](proxy/src/core/proxy_server.cpp#L466-L481)）。

## 四、聚合上游

聚合账户（`is_aggregate=1`）在「上游账户聚合」页维护，把多个真实账户合成一个**模型目录**暴露给客户端。它没有自己的 Base URL / Key / 计费。

### 模型映射

`aggregate_entries` 一行一条映射：`pattern`(GLOB 模型名) → `upstream_account_id`(真实账户) → `upstream_model`(转发时改写成的上游模型名)。**同一个 pattern 可以配多个账户**，按 `(sort_order, id)` 排序构成回退链。

### 请求如何走

```
客户端:  model=claude-opus-4   →  本地密钥(绑聚合)  →  聚合账户
                                                       │
                         按 model 在 aggregate_entries 里匹配(可多条)
                                                       ▼
                    候选链 = (匹配的每条 entry × 该账户的每把密钥)
                                                       ▼
        按优先级组逐个尝试: 冷却跳过 → 并发满跳过 → 429/5xx 回退
        (组内起点: 会话亲和 → 成本台账 → 轮转,再按用量快照微调)
```

- **候选展开**：一条 entry 指向一个真实账户，该账户名下每把 Key 又是一个候选；一个模型配了 2 个账户、各 2 把 Key，就是 4 个候选。
- **优先级组**：`priority_group` 来自 `aggregate_entries.id`，组间**严格按 sort_order 顺序**尝试（更便宜/更靠前的先用）；组内多把 Key 按候选顺序轮转，起点为会话亲和 → 成本台账 → 轮转，带用量快照的 Key 再做「月窗口 <7 天重置的斩杀线优先、已耗尽最后」的微调（[proxy/src/core/candidate_selection.h](proxy/src/core/candidate_selection.h)）。
- **模型改写**：转发前把请求体里的模型名替换成 `upstream_model`（`apply_body_model` / 转换路径 `cReq.model`）。
- **回退时机**：候选在**尚未向客户端发出任何数据**时失败（429/5xx/超时/401/403）才回退；流式请求的响应头延迟到首次写出才提交，因此流式也能在首字节前换下一个候选。
- **全部不可用**：返回 429（忙/冷却/全失败）；若最后是超时则 504（[proxy/src/core/proxy_server.cpp:1162-1211](proxy/src/core/proxy_server.cpp#L1162-L1211)）。
- **模型目录**：`GET /v1/models` 是纯本地读——聚合账户返回所有 `pattern`；普通账户返回数据库里保存的目录（仪表盘「更新模型」维护，从未刷新则为空列表）；带 `anthropic-version` 头的 Anthropic 客户端返回空目录（[proxy/src/core/proxy_models.cpp](proxy/src/core/proxy_models.cpp)）。任何情况都不请求上游。

### 关键区别：聚合不是「账户」

- 聚合账户**不能有上游密钥**、**不产生真实用量**、**不参与计费**。
- 它的 `max_concurrency`、冷却等都落在**真实成员账户的密钥**上，聚合自身只是路由表。
- 若请求连一个候选都够不着（全忙/全冷却），`request_log` 会记一行挂在**聚合账户** id 下的零 token 失败行——导出时必须排除（见第六节）。

## 五、代理转发链路行为

一条请求在 C++ 代理里的完整路径（[proxy/src/core/proxy_server.cpp:934-1351](proxy/src/core/proxy_server.cpp#L934-L1351)）：

1. **认证 + 一级路由**：`Authorization: Bearer` 或 `x-api-key` 取本地密钥 → `Router::route` 查出绑定账户（2s 缓存）。聚合账户只到这一步。
2. **模型解析**：从请求体取模型名，剥掉 Claude Code 的 `[1m]`/`[1M]` 后缀 → `resolve_candidates_cached` 按账户形态展开候选链（普通账户=每把 Key 一个候选；聚合=匹配 entry × 每把 Key）。无候选返回 400「模型不可用」。
3. **候选循环**：每个候选先过 `try_acquire_eligible`（冷却检查 + 并发槽），成功才占用槽位转发。
4. **转发**：客户端线格式与账户 `api_format` 相同走直通(passthrough)，不同走 IR 转换；超时按客户端线格式分三档（四种线格式各一组）。
5. **失败处理**：429/5xx/401/403/超时且未向客户端发数据 → 记一次 attempt，并按类落 Key 级状态（配额耗尽 → 冷却到可信重置/5 小时兜底；普通 429 → `Retry-After`/60 秒避让；401/403 → 15 分钟；5xx/超时 → 30 秒）→ 试下一个候选；请求内容错误不换 Key 重试。
6. **成功绑定**：成功后会话亲和绑定到该 Key；记账线程把结果入队写 `request_log`。

## 六、保存入库链路行为

### request_log（每请求一行）

| 字段 | 说明 |
|------|------|
| `account_id` | **实际服务的真实账户** id；聚合全失败时是聚合账户 id（零 token 行） |
| `local_key_id` | 发起请求的本地密钥 |
| `upstream_key_id` | **实际服务的上游 Key** 槽位 id（多密钥归属，无 FK：Key 可删） |
| `model` | 转发后的上游模型名 |
| `prompt/completion/cache_read/total_tokens` | 从上游 usage 解析 |
| `api_cost` | 写时固化的 api 等价价（api=真实账单，plan=虚拟消费），USD 定价按该行 `requested_at` 当天汇率换算为 CNY；智能体导入另有独立订阅成本 |
| `status_code` / `duration_ms` | 结局 |
| `ttft_ms` / `generation_ms` / `output_tps` | 性能观测 |
| `event_id` / `pricing_status` | 智能体导入幂等标识 / 当前写入计价状态 |

计价固化的时点：代理与智能体导入都走 SQLite `price_usage_event` 触发器，先按 `priority, id` 选定唯一规则并应用可选 `model_alias`（改名时原名记入 `original_model`），再按该行 `requested_at` 当天的当前定价与汇率计算并固化；外币规则暂缺汇率时保持 `pending` 待后台补算；改价或改别名不回溯历史行；收据修复或汇率补齐行由 `reprice_usage_event` 按同一口径重算。

### request_attempts（每候选一次尝试一行）

候选循环里**每一次**对真实账户的尝试都记一行（账户、Key 槽、状态码、耗时、TTFT、是否超时、错误信息），聚合回退的「失败了几次、换了几家」在这里可见（[schema/token-board/v0/0-10_request_attempts.sql](../schema/token-board/v0/0-10_request_attempts.sql)）。

### 哪些不上云

`request_log`、`request_attempts`、`session_key_log`、`fx_rates`、`agent_software_runtime.cursor_json` 都在同步时的运行时表清理中被剥离。`client_keys` 会随普通配置上传，但 `upstream_secrets`（真实 API Key）和 WebDAV 密码会从上传副本中剥离，始终只保存在本机。

## 七、数据导出链路行为

「导出数据」（或 WebDAV 同步里的导出步骤）把 `request_log` 中 `(高水位 mark, max_id]` 的用量增量与 `billing_export_events` 中未导出的冻结费用聚合成 `dashboard.db` 存档（[app/db/proxy/export.py](app/db/proxy/export.py)）。

### 用量：日×身份×模型 → 存档

- 按 `(date, COALESCE(account_identity_id, account_id), model)` 聚合：token（输入 / 缓存读 / 输出）与请求数写入 `daily_model_usage`，`SUM(equivalent_cost)` 写入 `api_equivalent_cost_micro_cny`，`SUM(billed_usage_cost)` 累加进 `users.actual_cost_micro_cny`。
- 冻结的周期费用（plan 每把 Key 与智能体订阅）经 `billing_export_events` 同样累加进 `users.actual_cost_micro_cny`。
- **过滤条件**：只导成功请求（`status_code` 200–299），排除 `model='unknown'` / 空模型；失败/中断产生的零 token 行留在 `request_log` 供诊断，不进入存档。
- `equivalent_cost`（即 `api_cost`）是**写时固化**的值，导出直接加总，不再重算——改价不影响已导出金额。
- 存档按稳定身份（`users.id`）分桶，显示名同步自 `account_identities`（账户改名回放见 [sync.md](sync.md)）。
- 已导出的请求行 30 天后清理，历史金额以存档为准。

### plan / 智能体经济账

- **订阅费**是派生状态：plan 每把 Key 与智能体订阅的周期费用在冻结时按**计费周期开始日的汇率**换算并锁定，经 `billing_export_events` 增量导出到 dashboard，过去周期冻结。
- **API 等值消费**是追加式：订阅类型请求行的 `equivalent_cost` 即虚拟口径金额，随用量行汇入 `daily_model_usage.api_equivalent_cost_micro_cny`；日志 30 天后清理，历史金额以存档为准。
- USD 订阅按**计费周期开始日**的 USD→CNY 汇率换算并锁定；缺失时通过 frankfurter 历史接口（`?date=period_start`）补拉，失败则用最近已存汇率作临时值持续重试（[app/db/proxy/billing.py](app/db/proxy/billing.py) `_normalized_charge`）。

### 高水位与云同步

- 用量导出只取 `request_log.id > last_exported_log_id` 的行，账单导出只取
  `billing_export_events.id > last_exported_billing_event_id` 的事件；两个水位线都在**整个 pull-export-upload 事务成功后才推进**，失败则丢弃 shadow、分毫不动（见 [doc/sync.md](sync.md)）。
- 30 天后清理已归档(`id <= mark`)的 `request_log` 行；未导出的行永不清理。

## 八、常见误区速查

| 疑问 | 答案 |
|------|------|
| 聚合账户和 plan/api 是一类吗？ | 不是。聚合是路由分组（`is_aggregate=1`），plan/api 是上游计费类型。智能体由独立的订阅/软件表管理。聚合永远不入账。 |
| 智能体为什么不能发代理请求？ | 智能体软件不是上游账户，不参与本地密钥路由；它只读取本机软件日志并导入用量。 |
| 一把 plan 密钥 429 了，整个 plan 账户停摆？ | 不会。冷却按密钥，同账户其他密钥立即接管。 |
| 一个聚合模型配了 3 个账户，请求先试哪个？ | 先试 `sort_order` 最小的 entry（及其账户的多把 Key）；同一账户内的起点按会话亲和 → 成本台账 → 轮转定，带用量快照的 Key 再按「月窗口 <7 天重置的斩杀线优先、已耗尽最后」微调。该 entry 全不可用才轮到下一个。 |
| 请求日志里 account_id 是谁？ | 实际服务的**真实账户**；只有「全候选都忙/冷却」的零 token 失败行才挂在聚合账户下，导出时会排除。 |
| 真实上游 Key 会上云吗？ | 不会。`upstream_secrets` 和 WebDAV 密码只保存在本机；普通配置、本地代理密钥和请求聚合存档按各自同步规则上传。 |

## 九、添加一种新的上游类型

新版约定：**给上游加一个「类型」不是到处加 if/else，而是加一行规格**。`account_type` 只是身份字符串，它的行为由三处声明式规格共同描述——Python 为主、C++ 镜像、前端经 API 读取。智能体类型不再加入这套上游规格，而是在智能体管理的 `agent_kind` 中扩展：

| 声明位置 | 内容 | 加类型时 |
|---------|------|---------|
| `app/domain/account_types.py` 的 `ACCOUNT_TYPES`（[app/domain/account_types.py:67](app/domain/account_types.py#L67)） | **唯一权威**：`billing` / `routable` / `holds_keys` / `deletion` / `cooldown` / `subscription_unit` / `label`（以及类型下的 `subtypes`） | 加一行 |
| 建账户时的合同写入（[app/db/proxy/accounts_write.py](app/db/proxy/accounts_write.py)） | C++ 不镜像类型表：建账户把规格的 `cooldown` 写进 `billing_contracts.cooldown_policy_json`，代理路由快照只从中读出 `extended_usage_limit_cooldown` | 自动，无需改 C++ |
| `GET /api/proxy/account-types` | 前端拉取整个规格表；账户弹窗左栏的类型选择卡（及其子分类卡片）、徽章、价格字段显隐、删除流全部由它驱动，**前端不再硬编码类型** | 自动，无需改前端 |

### 一个上游类型的 7 个属性

定义一种新类型，就是回答这 7 个问题：

| 属性 | 取值 | 它决定什么 | 现在谁在消费 |
|------|------|-----------|-------------|
| `billing` | `usage` / `subscription` | `api_cost` 是真实账单还是虚拟消费；真实成本统计是否包含它 | proxy_db 的计费/导出查询、`BillingUnitResolver.proxy_units`（按 `billing_contracts.charge_type` 取订阅单元） |
| `routable` | true / false | 本地密钥能否绑它、代理能否转发给它 | `_assert_routable_account`、C++ 路由快照 SQL、前端 `routableAccounts`/并发测试 |
| `holds_keys` | true / false | 建不建上游密钥；编辑弹窗显不显示密钥区 | `create_account`/`update_account` 的 key 分支、前端字段隐藏 |
| `deletion` | `immediate` / `configurable` | 删除是永远立即（api）还是跟随设置页「删除默认操作」 | `_cancellation_end`、`delete_account`、前端删除流 |
| `cooldown` | `subscription_5h` / None | 配额耗尽的 429 是否让该密钥冷却 5 小时 | 建账户时写入合同 `cooldown_policy_json`，C++ 经路由快照读出 `extended_usage_limit_cooldown` |
| `subscription_unit` | `per_key` / `per_account` | 订阅按每把密钥算一个生命周期（plan），还是每账户一条 | `BillingUnitResolver.proxy_units` 按 `billing_contracts.billing_scope`（`credential` / `account`）合成生命周期 |

### 上游子分类（subtypes）

类型之下还可以声明**子分类**：同一种 `account_type` 的预设与少数特殊行为收敛在 `AccountTypeSpec.subtypes`（[app/domain/account_types.py:48](app/domain/account_types.py#L48)），每个子分类是一个 `AccountSubtypeSpec`（[app/domain/account_types.py:18](app/domain/account_types.py#L18)）：

| 字段 | 取值 | 它决定什么 |
|------|------|-----------|
| `label` | 形如 `<名称> — <说明>` | 账户弹窗左栏子卡片文案 |
| `presets` | `base_url` / `monthly_price` / `currency` / `api_format` | 选中该子分类时新建表单的预填值 |
| `session_header` | true / false | 转发时是否注入 `x-opencode-session`（每对话稳定） |
| `usage_path` | 相对路径 / null | 用量查询路径（`GET` + Bearer 认证）；null = 无用量查询 |
| `models_path` | 相对路径 / null | 模型目录路径（仪表盘"更新模型"用）；null = 默认 `{base}/models` |

当前只有 `plan` 带子分类，仅一项 `opencode-go`：`label` 为 `OpenCode Go — $10/月 · 含用量查询`，预设 `base_url=https://opencode.ai/zen/go`、月费 $10（USD）、`anthropic` 线格式，用量查询 `/v1/usage`、模型目录 `/v1/models`。子分类写在账户上游行的 `upstreams.subtype`（NULL = 普通账户），只影响预设、上游会话头、仪表盘"更新模型"、用量轮询及其派生的用量感知调度与冷却恢复：计费、路由分组、删除语义继续跟随 `plan` 类型，类型徽章也仍是类型的 `short_label`（opencode-go 账户显示 `Plan`）。

前端据此渲染账户弹窗左栏：类型卡片来自 `ACCOUNT_TYPES` 的 `label` / `short_label`，选中带子分类的类型后再在其下渲染子分类卡片，子分类名不硬编码在前端；轮询写入的用量快照在账户页以账户名悬浮卡展示（逐把密钥列出 5小时/本周/本月 用量与重置倒计时；未开始计时的滚动窗口显示「未开始」，不拿占位值当截止；点击账户名经同一 socket 唤醒轮询器并原地刷新卡片，「刷新中…」→ 新观测）。代理的用量感知调度按同一份快照工作：`state=started` 的窗口提供"重置前把额度用掉"的压力信号，`state=idle` 的滚动窗口（重置为占位值）不提供信号，过期快照不参与——任一窗口 100% 且重置未到的密钥排到最后；月窗口距重置严格小于 7 天且快照新鲜的密钥，在同一 priority 组内排到最前（斩杀线，压过会话绑定）。完整语义见 [proxy-internals.md](proxy-internals.md)。

### 添加步骤（三步 + 两个按需）

1. **`ACCOUNT_TYPES` 加一行**：把上面 7 个属性取值填好；`label`（形如 `<type> — <说明>`，破折号后的说明进左栏卡片正文）是账户弹窗左栏类型选择卡文案、`short_label` 是类型徽章文案（账户列表与左栏卡片共用）。
2. **需要子分类就加一个 `subtypes` 条目**：预设、`session_header`、`usage_path`、`models_path` 填进 `AccountSubtypeSpec`；左栏子卡片、仪表盘"更新模型"和用量轮询都从它派生。代理侧对应一张 `UpstreamProfile` 表（[proxy/src/core/upstream_profile.h](proxy/src/core/upstream_profile.h)）：SQL 只读 `upstreams.subtype` 原文，路由快照与冷却探测目标各解析一次指针，运行时按 `needs_session`、`cooldown_recovery` 与头部装饰函数分派，不再比较子类型字符串。新增需要代理行为的子分类 = 该表加一行 + 这里的 spec 一行；声明侧 `session_header=true` 与表里 `needs_session` 必须一致，`usage_path` 非空时才应选择 `kUsageSnapshot` 冷却恢复通道——这两条由 `app/tests/test_account_type_parity.py` 直接读取该头文件校验，任一侧新增或删除子分类都会让测试失败。类型层的派生量另只有合同里的 `cooldown_policy_json`（`subscription_5h` → `extended_usage_limit_cooldown`），建账户时按规格自动写入。
3. **智能体扩展另走智能体管理**：在 `agent_software` 增加 `agent_kind`，为该类型注册一个返回统一 UsageEvent 的解析器；订阅继续保存在独立的 `agent_subscriptions`，通过绑定表连接到软件，不把订阅误当成代理上游。

两个按需的 if：
- **schema**：类型本身不落列（由合同的 `charge_type` 派生），加类型**一般不需要迁移**；只有子分类需要新字段时才加迁移（如 V2.5 的 `upstreams.subtype`、`upstream_credentials.label` 与 `usage_json`）。智能体新增字段应在智能体管理迁移中维护。
- **前端徽章配色**：`badge--type-<type>` 的 CSS 类缺省落到默认样式，想要专属配色就在 `static/css/dashboard.css` 加一个类。

前端账户弹窗左栏的类型选择卡与子分类卡片、价格字段显隐、删除提示、并发测试守卫都经 `/api/proxy/account-types` 读规格自动适配。校验也以规格表为准：`create_account` / `update_account` 拒绝未知类型；智能体软件类型则经 `/api/proxy/agent-types` 校验。
