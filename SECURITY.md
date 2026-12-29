# 安全策略

## 报告安全漏洞

请通过 GitHub Security Advisories 私密提交安全漏洞报告：

- 漏洞报告入口：<https://github.com/RedrockerLi/Token-Board/security/advisories/new>

请在报告中提供以下信息，以便快速复现与定位：

- 受影响的组件与版本（或 commit SHA）
- 漏洞类型与触发条件
- 最小复现步骤或 PoC
- 潜在影响范围与建议修复思路（如有）

请勿在公开 Issue 或 Pull Request 中披露未修复的安全漏洞。

## 安全边界与防护机制

Token Board 面向本机及受控环境运行，当前内置以下安全边界：

1. **默认回环监听**
   - C++ 代理（默认端口 `8800`）与 Flask 仪表盘（默认端口 `5000`）默认均绑定 `127.0.0.1`，仅接受本机访问。

2. **仪表盘访问口令鉴权**
   - 当仪表盘绑定到非回环地址（如 `0.0.0.0` 或局域网地址）或显式设置环境变量 `TB_DASHBOARD_TOKEN` 时，自动启用访问口令鉴权（见 `app/dashboard_auth.py`）。
   - 请求通过 `tb_dash_token` Cookie（`HttpOnly`、`SameSite=Lax`）或 `X-Dashboard-Token` 请求头鉴权，口令比对使用恒定时间函数 `secrets.compare_digest`。
   - 未通过 `TB_DASHBOARD_TOKEN` 指定口令时，服务自动生成随机口令并持久化至 `data/dashboard_token.txt`（文件权限 `0600`）。

3. **WebDAV 同步数据隔离**
   - 配置同步仅上传普通配置与本地代理客户端密钥，不包含上游 API Key 明文、WebDAV 凭证、原始 `request_log` 明细、导入游标、账单物化结果与性能数据。
   - 用量存档同步仅上传按日聚合后的用量与总价结果，明细保留在本机 `data/token-board.db`。

4. **代理请求体上限**
   - C++ 代理对入站请求统一强制 32 MiB 请求体上限，覆盖 `Content-Length`、`Transfer-Encoding: chunked` 以及无长度头（EOF 界定）三种传输形式（`proxy/src/main.cpp` 与 `proxy/third_party/httplib.h` 中的 `TB-PATCH-1`，见 [proxy/third_party/LOCAL_PATCHES.md](proxy/third_party/LOCAL_PATCHES.md)）。
   - 超出上限时立即中止读取，返回 `413 Payload Too Large` 并关闭连接。

5. **前端外部资源完整性校验（SRI）**
   - 前端页面加载的 CDN 脚本（Apache ECharts 与 echarts-gl）配置子资源完整性校验（`integrity` 属性与 `crossorigin="anonymous"`）。

6. **本地敏感数据与日志处理**
   - 运行时数据库、自动生成的仪表盘口令与本地应用日志（`data/dashboard.log`、`data/maintenance.log`，权限 `0600`）均存放在 `data/`（已列入 `.gitignore`）。
   - 代理 `--debug` 前台诊断模式输出请求头时自动对认证头脱敏。
