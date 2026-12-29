<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="static/brand/token-board-banner-dark.svg">
    <img src="static/brand/token-board-banner.svg" alt="Token Board — 高性能 AI API 代理与用量可视化" width="720">
  </picture>
</p>

# Token Board — AI API 代理 + 用量可视化

一个集**高性能 API 代理**与**用量数据可视化**于一体的工具。代理把 AI 工具的请求按不同 API Key 路由到不同的上游账户,自动完成客户端与上游之间的格式转换,并记录每次请求的 Token 消耗与费用;仪表盘把这些数据画成图表,还能把用量和配置同步到 WebDAV,多台电脑共用一套代理配置。

核心特性:

- 四种线格式互相转换:OpenAI Chat Completions(`/v1/chat/completions`)、OpenAI Responses(`/v1/responses`)、Anthropic Messages(`/v1/messages`)、Google Gemini GenerateContent(`/v1beta/models/{model}:generateContent`)。Claude Code、codex、OpenAI SDK、Gemini CLI 等工具可以同时接进来,客户端格式由请求 URL 自动识别
- 多账户路由:一个本地密钥绑定一个上游账户;聚合账户把多个上游合并成一个模型列表,同一模型可配置多个账户自动回退
- 峰谷定价:按时段给模型定价配倍率,成本在请求写入时按当时价格固化,改价不回溯
- 用量仪表盘:模型趋势、Token 类型分布、按用户分摊费用;存档只存用量与总价,改价不回溯
- 智能体管理:独立维护订阅与软件来源,通过统一 IR 导入 36 种本地 agent 用量,一个订阅同一时点只绑定一个 Agent,绑定关系可解绑或改绑
- 性能监控:成功率、延迟分布(P50/P95/P99)、输出速度分布、吞吐、实时并发
- WebDAV 同步:配置与聚合用量跨机器同步,明细数据不上传

技术细节(架构、数据库、计费、格式转换、代理内部、同步协议、API 参考、开发)见 [doc/](doc/) 目录下的专题文档。

## 环境要求与安装

- **运行平台**：Linux。默认使用 systemd 用户服务常驻后台进程；无 systemd 环境可设置 `TB_NO_SYSTEMD=1`。
- **系统依赖**：C++17 编译器（GCC 或 Clang）、CMake >= 3.16、OpenSSL 开发头文件（如 Debian/Ubuntu 下的 `libssl-dev`）、`curl`。
- **Python 环境**：Python >= 3.10，依赖声明在 `pyproject.toml`。推荐使用虚拟环境安装；`start.sh` 支持通过 `TB_PYTHON_BIN` 显式指定解释器，未设置时按已激活虚拟环境（`$VIRTUAL_ENV`）→ 仓库目录内的 `.venv/` 或 `venv/` → `PATH` 中的 `python3` 顺序自动检测：

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
# Python < 3.14 环境下导入 Codex 的 .jsonl.zst 归档时，安装可选依赖：
.venv/bin/pip install -e ".[zstd]"
```

- **前端资源**：图表库 ECharts 5.5.0 与 echarts-gl 2.0.8 从 jsDelivr CDN 加载并启用 SRI 完整性校验，查看图表需要可访问 jsDelivr。

## 快速开始

```bash
# 首次安装或系统升级：编译代理、初始化/升级数据库、安装并重启 token-proxy 与 token-maintenance 后打开仪表盘
bash start.sh --all

# 日常启动前台仪表盘（不迁移数据库、不重启后台服务）
bash start.sh

# 启动前台仪表盘且不自动打开浏览器
bash start.sh --no-browser
```

浏览器会打开前台仪表盘，通过左侧导航栏切换功能页面。仪表盘固定监听 **5000**，代理监听 **8800**。仪表盘仅在前台按需运行（按 Ctrl+C 关闭）；`token-proxy` 与 `token-maintenance` 在 systemd 环境下作为用户服务常驻。非 systemd 环境（或设置 `TB_NO_SYSTEMD=1`）时，后台进程与仪表盘均以前台会话方式运行。

## 配置 AI 工具

先给工具配上代理的地址和本地密钥(密钥在仪表盘生成,见下面的配置流程):

```bash
# OpenAI Chat Completions 工具(OpenAI SDK 等)
export OPENAI_BASE_URL=http://localhost:8800/v1
export OPENAI_API_KEY=<本地密钥>

# Anthropic Messages 工具(Claude Code 等)
export ANTHROPIC_BASE_URL=http://localhost:8800/v1
export ANTHROPIC_AUTH_TOKEN=<本地密钥>

# OpenAI Responses 工具(codex 等)
export OPENAI_BASE_URL=http://localhost:8800/v1
export OPENAI_API_KEY=<本地密钥>
```

几点说明:

- Base URL 的路径是 `/v1`,不是 `/v1/chat/completions`。SDK 会自己拼端点。代理同时兼容 `/v1/v1/...` 这种重复前缀,已把 `/v1` 写进 base URL 的客户端也能直接用
- 本地密钥对四种格式通用,一把密钥可以同时给 OpenAI、Anthropic 与 Gemini 工具用
- 工具请求的模型名要能被「模型定价」里的 pattern 匹配到,否则请求仍会转发,但计费会按 0 处理

## 配置流程

1. 打开仪表盘 → **代理管理 → 上游账户** → 添加账户,填上游 API 的 Base URL、Key,选 API 格式(OpenAI Chat Completions / OpenAI Responses / Anthropic Messages)
2. **代理管理 → 本地密钥** → 生成密钥,选关联的账户(密钥只显示一次,注意保存)
3. 把密钥填入 AI 工具的 `API_KEY`(或 `AUTH_TOKEN`),Base URL 指到代理
4. 发一个请求验证:用量会出现在 **消费报告** 和 **请求日志**,实时并发与延迟看 **性能监控**

## 账户管理

### 账户类型与并发

每个上游账户可配置:

- **上游账户类型**只有 `api`(按量计费)和 `plan`(订阅套餐)。plan 按每把上游密钥的订阅周期收费,与调用量无关;调用仍会记录一笔 api 口径的**虚拟消费**,用于衡量套餐价值。密钥可设置订阅起始日,周期、价格变更与取消判断统一使用 UTC+0。plan 还有一种**子分类** `opencode-go`:新建时预填 `https://opencode.ai/zen/go`、$10/月(USD)、anthropic 格式,并带**用量查询**——代理每 5 分钟读取一次用量,429 配额耗尽时自动换用同账户其他密钥,弹窗里用 API/Plan 页签切换,账户名悬浮卡展示各把密钥的 5 小时/每周/每月用量与重置倒计时(未开始计时的 5 小时窗口显示「未开始」),点击账户名立即唤醒一次用量刷新(卡片原地显示「刷新中…」,完成后就地更新);同一查询也是**订阅状态传感器**:上游以 403 EntitlementError 拒绝(未续费)即停止为该密钥生成新周期费用,并在调度中把它排除出候选(全部候选都停付时返回明确的 503),重新订阅后自观测到的复付时刻恢复计费与正常调度。Codex 等智能体不属于上游账户,请在**智能体管理**中分别维护订阅和软件来源。
- **并发限额**:同一账户同时进行中的请求数上限,留空 = 不限。显式并发槽耗尽时返回 HTTP 503 + `Retry-After: 1`;在聚合链里则自动切到下一个账户
- **plan 冷却**:plan 的单把上游密钥收到**真正的配额耗尽错误**时进入冷却——即上游返回 `429` 且错误体是 `{"type":"error","error":{"type":"GoUsageLimitError",…}}`(如 opencode.ai 的"5 小时/每周使用限额")。冷却时长优先取可信信息(用量快照里耗尽窗口的重置时刻,其次 429 报文 `metadata.limitName` 命中窗口的重置时刻),取不到时回落到 **5 小时**;同账户的其他密钥可立即接管。其余失败按类短避让、不进入冷却:普通 `429` 按上游 `Retry-After`(默认 60 秒)、`401/403` 15 分钟、`5xx` 与代理超时 30 秒,任意一次成功后立即恢复。冷却与避让都只存在内存中(重启即清)。冷却期的恢复观察分两条通道:带用量查询的子类型(opencode-go)每 5 分钟读一次用量快照,快照新鲜(10 分钟内)且耗尽窗口已开始新周期(重置时刻已变化)才提前解除(纯本地判断,不发请求);其余 plan 密钥每 1 小时发一条最小的"你好"调用,上游恢复返回 2xx 即提前解除、重新进入候选池(探测不产生任何请求日志、不占并发;账户没有目录模型名时退回 `GET /models` 探测)。间隔默认 5 分钟 / 1 小时,可用环境变量 `TB_USAGE_WATCH_SECS` / `TB_COOLDOWN_PROBE_SECS` 覆盖(单位秒)

### 上游账户聚合

把多个上游账户合并成一个,对客户端暴露统一的模型列表:

1. **代理管理 → 上游账户聚合** → 新建聚合账户
2. 为每个模型加一条映射:模型名 → 目标上游账户 → 上游模型名
3. 同一模型可以配多个上游账户,请求从上到下依次尝试:当前账户达并发上限、处于配额冷却或短避让期时自动换下一个;上游返回 429 / 5xx 且尚未向客户端发任何数据时,本次请求立即回退;全部候选被跳过时,本地并发容量不足返回 503,配额冷却/限速返回 429,其余暂时不可用返回 503。同一账户内,月窗口距重置严格小于 7 天且快照新鲜的 Key 优先;聚合账户之间的顺序不变

### 模型定价

**通用设置 → 模型定价**:

- 添加/编辑模型单价(元/百万 tokens):输入、输出、缓存命中(缺省按输入价)
- 可配置多个输入长度条件档:按完整输入 `prompt_tokens` 的十进制 K/M 门槛选择价格；未命中用基本价，条件档未填写的价格字段继承基本价
- 给每个定价配置**时段倍率**(峰谷定价):按「当日几点到几点」配一个倍率,比如夜间 1.2 倍。时段按电脑所在时区输入,跨午夜用起止倒置表示;保存后实际峰谷区间不随电脑移动而改变
- 在模型定价页拖动调整匹配优先级:同一请求命中多个 pattern 时,排在上面的生效
- 写入请求时使用当时的当前定价、时段倍率和汇率并固化费用；改价、调档、换序都只影响之后写入的新请求

消费口径的说明见 [doc/billing-pricing.md](doc/billing-pricing.md)。

## 仪表盘使用

侧边栏页面按“数据面板 / 智能体管理 / 代理管理 / 通用设置”分组,时间显示统一为电脑当前时区:

| 页面 | 用途 |
|------|------|
| 用量仪表盘 | 总 Token / 请求数 / 消费概览、按近期用量加权的模型占比饼图、Token 类型分布、按模型堆叠的 WebGL 3D 每日用量日历。模型分布按当前自然月向前每月乘以 0.9 加权，并隐藏加权占比不严格大于 1% 的模型；日历仍展示所有真实 Token 用量，隐藏模型在图例中合并为 `Other` |
| 消费报告 | 代理转发的请求统计:近 30 天滚动 Token / 请求 / 消费概览、每日用量堆叠图(折线为 API 等值消费)、今日各上游明细、导出数据与 WebDAV 同步 |
| 上游账户 | 账户增删改查、从上游拉取模型目录 |
| 上游账户聚合 | 聚合账户的模型映射与回退顺序 |
| 本地密钥 | 生成 / 复制 / 编辑 / 删除密钥,密钥列表打码显示 |
| 模型定价 | 单价与峰谷时段编辑器（通用设置） |
| 请求日志 | 分页请求明细，支持按账户、模型与状态筛选 |
| 性能监控 | 当前并发、RPM、成功率、平均延迟、P50/P95/P99、输出速度分布(P50/P95/P99)、每分钟请求数、各上游成功率、各模型延迟与 TTFT/速度采样,15 秒自动刷新 |
| 设置 | 代理超时配置(按客户端线格式分组)与 WebDAV 同步设置（通用设置） |
| 智能体管理 | 独立维护订阅与软件来源;支持注册表中的本地 agent 用量导入,一个订阅同一时点只绑定一个 Agent,绑定关系可解绑或改绑 |

### 数据仪表盘与代理导出

用量数据来自代理转发和已配置的智能体软件:消费报告页点「导出数据」,未同步的用量按写时固化的 `request_log` 增量聚合写入存档数据库(dashboard.db),已入库金额不受之后改价影响。智能体解析器位于 `app/services/agent_usage/adapters/`，每个 agent 一个文件，统一输出 `UsageEvent`；各来源的本地路径以 `/api/proxy/agent-types` 返回的注册表为准。项目和 session_id 只在导入过程的内存中使用,不再写入数据库或前端。CSV 导入已弃用。

仪表盘中的用户删除只清理已经归档的历史用量和费用，不影响源库中的账号、请求日志或已冻结账单；该账号后续产生的新用量仍可通过「导出数据」写回仪表盘，但已经成功导出的冻结账单不会再次写回。已删除的旧请求不会因再次导出而自动重放。

### WebDAV 同步

多台电脑共用代理时,用 WebDAV 同步配置与聚合用量:

1. **通用设置 → 设置** → 填 WebDAV 服务器地址、账号、密码 → **测试连接** → **保存配置**
2. 消费报告页点 **导出数据** 执行一次完整事务:拉取云端最新 → 导出本地新用量 → 上传云端 → 成功后替换本地存档

用量存档采用**追加模式**:每次导出上传生成带时间戳的文件,云端旧文件保留不删,拉取时自动取最新。**云端永远是最新版本**,每台机器的本地存档永远是云端的一个历史版本;上传失败自动回滚(本地与检查点不动)。

配置同步是**云端权威镜像**：仪表盘启动后异步拉取最新配置，拉取完成前设置为只读；管理页修改立即写入本机，离开设置页时整份配置上传。PUT 成功即视为成功；失败会立即恢复最近一次云端基线。单编辑者模型不做多机冲突检测。

同步边界按数据性质划分：普通配置和本地代理客户端密钥上传；上游 API Key 明文、WebDAV bootstrap 凭证、请求日志、导入游标、账单物化结果、汇率缓存、性能数据和在途请求不上传。Dashboard 聚合结果走独立同步链路。配置云端文件使用 gzip 压缩的 `token-board_config_YYYYMMDD_HHMMSS.db.gz`（新版仍可读取旧 `.db` artifact），机制详见 [doc/sync.md](doc/sync.md)。

## 运维

### 编译代理

代理是 C++17 + CMake,依赖已随仓库携带(`proxy/third_party/`),只需系统装了 OpenSSL 和 CMake:

```bash
cd proxy
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j
cd ..
PYTHONPATH=. python3 -m app.db.schema_upgrade.cli \
  --token-board-db data/token-board.db \
  --dashboard-db data/dashboard.db \
  --schema-dir schema
cd proxy
./build/token_proxy --db ../data/token-board.db --port 8800
```

历史 V0 数据库时间戳迁移默认使用本机当前时区，可按需通过可选参数 `--timezone <IANA-timezone>`（或运行 `start.sh --all` 时设置环境变量 `TB_LEGACY_TIMEZONE`）覆盖。

命令行参数:

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--db` | `data/token-board.db` | SQLite 数据库路径 |
| `--schema-dir` | — | 已废弃，仅兼容旧启动器；C++ 不读取 SQL、不执行升级。请先运行 Python schema-upgrade CLI |
| `--port` | `8800` | 监听端口 |
| `--host` | `127.0.0.1` | 绑定地址(默认仅本机可访问) |
| `--log-level` | `info` | 日志级别 |

数据库升级由 Python 统一负责，但只有 `bash start.sh --all` 会执行升级；普通
`bash start.sh` 只做只读 schema 验证。升级规则、V1 配对 transition、shadow 发布和失败恢复见
[doc/database-migrations.md](doc/database-migrations.md)。

### systemd 服务

`start.sh` 只启动前台仪表盘。`start.sh --all` 编译并升级后安装/重启 `token-proxy` 与 `token-maintenance` 用户服务。单独管理:

```bash
systemctl --user status token-maintenance   # FX、计费、Agent 导入
systemctl --user restart token-maintenance
systemctl --user status token-proxy         # 查看代理状态
systemctl --user restart token-proxy
journalctl --user -u token-maintenance -f
journalctl --user -u token-proxy -f       # 仅 warning/error 与 systemd 生命周期日志

# 按需查看完整 debug 日志（暂停服务，日志只输出到当前终端）
bash start.sh --debug                    # 根目录入口；打印上下游每次 HTTP 请求/响应
# 或直接调用代理启动脚本
bash scripts/start-proxy.sh --debug      # Ctrl+C 后恢复原服务状态
```

常驻的 `token-proxy` 服务会丢弃 info/debug 标准输出，避免大量日志进入磁盘；warning/error 仍保留在 journal 便于发现故障。需要完整请求级诊断时使用上面的 `--debug`，它会把上下游每一次 HTTP 请求、响应头、非流式 body 和流式 chunk 打到当前终端（认证头脱敏），不要把 systemd 服务改成 `--log-level debug`。

仪表盘与 `token-maintenance` 的应用日志（含同步、导出、归档和后台任务异常）分别写入 `data/dashboard.log` 与 `data/maintenance.log`（各自 5 MB × 5 轮转，权限 0600，仅本机保留）；仪表盘由 `start.sh` 启动时 stderr 被重定向，因此排查 Python 侧问题以这两个文件为准。

日志级别、输出流和前台调试生命周期的完整说明见[代理日志系统](doc/proxy-internals.md#日志系统)。

用户服务通常在登录后启动;若需无人值守(开机未登录也启动),可执行 `sudo loginctl enable-linger <用户>` 启用 linger。`start.sh` 会检测并提示,不会自行提权。

### 状态检查

```bash
bash scripts/status.sh
```

检查代理二进制、proxy/maintenance 后台服务、8800 健康检查、前台仪表盘端口和数据库行数；在 systemd 环境以及 `TB_NO_SYSTEMD=1` / 非 systemd 环境下均可运行。

### 数据目录

运行时数据都在 `data/`(已 gitignore):`token-board.db`(代理配置与本机运行库)、`dashboard.db`(用量+总价存档库)。两个库的 schema 由版本化迁移管理,升级规则见 [doc/database-migrations.md](doc/database-migrations.md)。

## 常见问题

**改了定价,之前的花费会变吗?**
不会。成本在请求写入时按当时价格固化,改价、调整峰谷档位、换匹配顺序都不回溯历史。原因和公式见 [doc/billing-pricing.md](doc/billing-pricing.md)。

**同一个模型为什么有时不走我想要的账户?**
多账户聚合时,回退顺序是 真实配额冷却跳过 → 并发满跳过 → 429/5xx 回退。普通失败不会进入配额冷却,但会留下以秒计的短避让(下一次成功即恢复)。想固定走某个账户,就把它排在链最前,且只给这个模型配它。

**智能体用量为什么没有出现?**
确认“智能体管理 → 软件管理”中已启用对应的软件来源,并检查数据目录是否指向实际的 agent 数据目录。导入器由 `token-maintenance` 在启动、每 30 分钟以及打开仪表盘时异步运行；导入后的本机请求日志需要在消费报告中点击“导出数据”才会进入 dashboard 存档。订阅绑定需要在软件编辑页手动维护,不会自动推断。

**为什么我的非流式请求总是走到 Deepseek API,而不走 plan?**
这是上游限制,不是路由故障。部分 plan 上游(如 opencode.ai 的 zen/go)**只接受流式请求**——实测对非流式 `/v1/chat/completions` 一律返回 HTTP 500,对流式则正常。代理会把这类非流式请求自动回退到下一候选账户(通常是 Deepseek API),所以客户端能正常拿到结果,只是用不到便宜的 plan 额度。想让 plan 账户接管非流式流量,请在客户端把请求配成 `stream: true`(OpenCode/Cherry Studio 等默认已开;自建调用在请求体里加 `"stream": true` 即可)。

**上游长时间没回,连接被断开?**
这是代理的上游读超时。超时按客户端线格式分三档配置(流式首字节 / 流式静默 / 非流式,默认值及说明见**通用设置 → 设置**),改完即时生效。超时后代理会按客户端格式发一个明确的超时错误(504,`timeout_error`),而不是静默断连;非流式的聚合请求会先尝试下一个账户,全部超时才返回 504。SDK 通常会按这个错误重试。

**流式请求为什么有时会等很久然后才失败?**
如果上游在**已经输出了首 token**之后停滞(部分 plan 上游配额耗尽时的表现——不再返回 429,而是接受请求、吐出一点内容、然后卡住),代理会等到「流式静默超时」(`streaming_idle_timeout`,默认 120s)才以 504 终止。因为内容已经写给了客户端,单请求内**不能再切换到下一个账户**(已提交的流式数据无法撤回),这是流式协议的固有边界。可在通用设置里调低静默超时缩短等待;配额恢复后该上游会重新进入候选链。

**想把账单明细带出去?**
明细在本地 `data/token-board.db` 的 `request_log` 表,用 sqlite 工具直接查;云端同步的只是聚合结果。

## 文档索引

| 文档 | 内容 |
|------|------|
| [doc/architecture.md](doc/architecture.md) | 总体架构、目录结构、数据流、设计决策 |
| [doc/database.md](doc/database.md) | 两个 SQLite 库的表结构、索引、触发器、计费公式 |
| [doc/database-migrations.md](doc/database-migrations.md) | schema 迁移机制与升级步骤 |
| [doc/billing-pricing.md](doc/billing-pricing.md) | 定价、峰谷档位、写时计价固化、plan 虚拟消费 |
| [doc/upstream-concepts.md](doc/upstream-concepts.md) | 上游账户模型：api/plan 类型、单上游多密钥、聚合上游，及智能体管理的边界 |
| [doc/format-conversion.md](doc/format-conversion.md) | 四格式转换、IR 与 codec、流式处理、think 抽取 |
| [doc/proxy-internals.md](doc/proxy-internals.md) | 路由、并发闸门、超时、回退、性能监控 |
| [doc/sync.md](doc/sync.md) | WebDAV 同步协议、云端权威事务、高水位检查点、追加模式 |
| [doc/api-reference.md](doc/api-reference.md) | 全部 API 端点与命令行参数 |
| [doc/development.md](doc/development.md) | 构建、自测、模拟上游、前端开发 |
| [doc/brand.md](doc/brand.md) | 品牌标识资产、配色与使用规则 |

## 致谢

本项目在部分设计与行为约定上受到以下开源项目的启发：

- [vibe-usage](https://github.com/vibe-cafe/vibe-usage)：多智能体本地用量解析与来源发现思路
- [cc-switch](https://github.com/farion1231/cc-switch)：代理超时模型、协议兼容细节与会话耗时估算思路

本项目基于以下核心开源项目与公开服务构建：

- [cpp-httplib](https://github.com/yhirose/cpp-httplib)：C++ 代理 HTTP 服务端与上游客户端
- [nlohmann/json](https://github.com/nlohmann/json)：C++ JSON 解析与序列化
- [SQLite](https://www.sqlite.org/)：本地配置、请求日志与用量存档存储
- [OpenSSL](https://www.openssl.org/)：上游 HTTPS / TLS 通信支持
- [Flask](https://github.com/pallets/flask)：仪表盘 Web 服务
- [Apache ECharts](https://echarts.apache.org/) / [echarts-gl](https://github.com/ecomfe/echarts-gl)：统计图表与 WebGL 3D 用量日历
- [Frankfurter](https://frankfurter.dev/)：USD/CNY 汇率查询服务
