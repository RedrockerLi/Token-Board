# 贡献指南

欢迎向 Token Board 提交 Issue 与 Pull Request。代码库由三部分组成：C++17 代理（`proxy/`）、Python/Flask 仪表盘与维护服务（`app/`、`server.py`），以及前端 SPA（`static/`、`templates/`）。架构与内部设计详见 [doc/architecture.md](doc/architecture.md) 与 [doc/development.md](doc/development.md)。

## 环境依赖

- C++17 编译器（GCC 或 Clang）
- CMake >= 3.16
- OpenSSL 开发头文件（如 Debian/Ubuntu 的 `libssl-dev`）
- Python >= 3.10
- Node.js（用于运行前端 JavaScript 测试）
- `curl`

代理第三方 C/C++ 依赖（`cpp-httplib`、`nlohmann/json`、`sqlite3`）已随仓库放置在 `proxy/third_party/`，构建时无需额外下载。

## 开发环境初始化

在仓库根目录创建虚拟环境并安装开发依赖：

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## 构建与本地验证

### 1. 编译代理与运行 CTest

```bash
cmake -S proxy -B proxy/build \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_TESTING=ON \
  -DPython3_EXECUTABLE="$(pwd)/.venv/bin/python"
cmake --build proxy/build -j
ctest --test-dir proxy/build -LE "performance|soak" --output-on-failure
```

仅编译生产代理二进制时可传入 `-DBUILD_TESTING=OFF`。修改 `proxy/tests/CMakeLists.txt` 或 `app/tests/CMakeLists.txt` 后，需要重新执行 `cmake` configure 以刷新 CTest 注册清单。

### 2. 运行 Python 测试

```bash
.venv/bin/pytest app/tests -q
```

### 3. 运行质量门禁脚本

```bash
.venv/bin/python scripts/check_source_size.py
.venv/bin/python scripts/check_refactor_boundaries.py
.venv/bin/python scripts/check_ctest_registration.py --build-dir proxy/build --source-root .
.venv/bin/python scripts/check_sqlite_leaks.py .
.venv/bin/python scripts/check_python_env.py . --only guard
.venv/bin/python proxy/tests/start_scripts_configure_test.py
```

### 4. 快速本地调试

- **Codec 自测**：`./proxy/build/format_conv_test --self-test`
- **模拟上游服务**：`.venv/bin/python scripts/mock_upstream.py --port 9100`

## 核心工程约束

提交代码前请确认满足以下约束：

1. **已发布迁移文件冻结**
   - `schema/<库>/v<major>/*.sql` 与 `schema/transitions/**` 一经发布即冻结，所有字节（含注释与空白）均参与 SHA-256 校验。
   - 结构变更仅通过追加新的小版本 SQL 文件（`schema/<库>/v<major>/<major>-<minor>_*.sql`）实现；需要数据转换或跨库协调时，在 `schema/transitions/` 下新增独立 transition ID。详情见 [doc/database-migrations.md](doc/database-migrations.md)。

2. **C++ 运行时 Schema 版本同步**
   - 每次推进 Token Board V2 Minor 版本号时，必须同步更新 `proxy/src/store/database_lifecycle.cpp` 中的 `kRequiredRuntimeSchemaMinor`，重新编译代理并验证：
     ```bash
     PYTHONPATH=. .venv/bin/python proxy/tests/schema_version_test.py schema .
     ctest --test-dir proxy/build -R '^schema_version$' --output-on-failure
     ```

3. **源码体积与模块边界**
   - 生产源码需通过 `scripts/check_source_size.py`（逻辑行数参考上限：`.py`/`.cpp` 为 500 行、`.h` 为 300 行，超过 2 倍即失败；禁止直接 `fprintf(stderr, ...)`、禁止静默 `except: pass`、禁止 `#include "*.cpp"`、禁止生产代码查询 V0 表）。
   - 模块结构需通过 `scripts/check_refactor_boundaries.py`（禁止通配符导入、禁止同步流程绕过 profile 直接调用 `sqlite3.connect` 等）。

4. **实体名称仅作展示属性**
   - 账户、聚合路由、智能体软件、订阅及实例标签的 `name` 仅用于展示与筛选，所有引用与历史记录均通过 `id` / `uuid` 关联，禁止新增 `UNIQUE(name)` 或基于名称的外键与历史绑定。

5. **测试隔离与资源清理**
   - C++ 与端到端测试位于 `proxy/tests/`，Python 应用与前端测试位于 `app/tests/`。
   - SQLite 连接需显式关闭并通过 `scripts/check_sqlite_leaks.py` 检查。

## 提交规范与 PR 流程

### Commit Message 格式

采用 [Conventional Commits](https://www.conventionalcommits.org/) 规范：

- `feat:` 新增功能
- `fix:` 缺陷修复
- `docs:` 文档更新
- `refactor:` 代码重构（无行为变化）
- `test:` 测试新增或调整
- `ci:` CI 与门禁配置变更
- `chore:` 构建脚本、依赖或杂项维护

### Pull Request 流程

1. 从最新 `main` 分支创建功能或修复分支。
2. 保持改动聚焦，附带必要的单元测试或端到端测试。
3. 在本地跑通相关测试与上述门禁脚本，确保工作区不包含本机绝对路径、密钥或 `data/` 运行时文件。
4. 按 PR 模板填写变更说明与验证结果，提交 Pull Request。
