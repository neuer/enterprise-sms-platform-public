# 贡献指南

1. 从公开仓库的默认分支创建短生命周期分支。
2. 不提交真实手机号、邮件地址、主机地址、凭据、运行日志、截图或内部测试证据。
3. 接口新增或字段变更在同一 commit 同步 `openapi.yaml`，并在 `frontend/` 运行 `npm run gen:api-types` 同步生成文件及契约哈希；库表变更手写 Alembic 并同步 `schema.sql`。运行与本次变更对应的契约和回归检查；同时涉及两类时两组要求都适用。
4. 涉及发送结果未知、手机号保护、审计不可变或文件型 secrets 的改动必须保持 fail closed。
5. 首次克隆运行 `scripts/install_git_hooks.sh`（启用本仓库 git pre-commit/pre-push，
   不是 Cursor Settings）；提交前运行：

```bash
scripts/dev_check.sh --changed
```

6. 推送短生命周期分支。仓库 owner 推送非 main 分支且没有开放 PR 时，工作流会自动创建 Draft PR。精确 push CI 成功且用户授权合并后，可将同一 SHA 的 PR 改为 Ready 并请求 squash merge。合并须满足实际生效的分支保护和 ruleset，包括 required `ci-gate`、已配置的评审要求、会话解决及冲突保护，禁止直接推送 `main` 或管理员绕过。同仓分支 CI 由 `push` 运行一次，重复 PR 事件跳过；fork PR 才使用 `pull_request` 事件。
7. 测试部署前确认 `gh auth status --hostname github.com` 有效；只用系统钥匙串或官方
   设备登录，不在聊天、`.env` 或 shell profile 中保存 token。
8. 除非明确另行声明，向本仓库提交的任何贡献（Pull Request、补丁或文档）均按根目录 [LICENSE](LICENSE)（Apache License 2.0 第 5 节）同等条款授权入库。

安全缺陷不要通过公开 Issue 报告，请遵循 [SECURITY.md](SECURITY.md)。
