## 变更说明

<!-- 简述本次 PR 解决的问题、改动范围及关联 Issue（如 Closes #123） -->

## 本地验证

<!-- 列出本地执行的构建、测试与门禁命令及其结果 -->

```bash
# 示例：
# ctest --test-dir proxy/build -LE "performance|soak" --output-on-failure
# .venv/bin/pytest app/tests -q
```

## 提交前检查清单

- [ ] 相关单元测试、集成测试与门禁脚本（`check_source_size.py`、`check_refactor_boundaries.py`、`check_ctest_registration.py`、`check_sqlite_leaks.py` 等）已通过
- [ ] 未修改任何已发布的 `schema/**` 迁移文件或 transition；若新增 `schema/token-board/v2/*.sql`，已同步更新 `kRequiredRuntimeSchemaMinor` 并通过 `schema_version` 验证
- [ ] 未提交本机绝对路径、API Key、凭证或 `data/` 运行时数据
- [ ] Commit Message 符合 Conventional Commits 规范
