# 公开仓库开发与发布流程

## 安全边界

本仓库以无私有历史的公开根提交开始，日常开发直接在公开仓库的短生命周期分支进行。
历史私有归档只作为受限恢复副本，不得添加为本仓库 remote，也不得 fetch、merge、
cherry-pick 或推送其中的任何 Git 对象。

测试服务器只从公开仓库检出精确 commit 后铲掉重建（`scripts/test_rebuild.sh`），不迁移
旧数据，也不存在跨历史 cutover。不得通过临时 ref、Git pack 或对象导入把私有历史、ref、
URL 或对象带回公开仓库。

本地 `.env`、`deploy/secrets/`、运行数据、日志与导出文件保留在工作区供开发使用，
但必须同时满足 Git ignore、本地提交/推送门禁和 CI 公开仓库门禁。任何门禁只报告
文件位置与规则，不回显命中值。

## 日常流程

1. 从最新 `main` 创建短生命周期分支。
2. 首次克隆执行 `scripts/install_git_hooks.sh`（启用 git pre-commit/pre-push）；
   正常开发后运行 `scripts/dev_check.sh --changed`。
3. 推送分支时，版本化 pre-push Hook 校验目标为本公开仓库，并扫描工作区可公开文件和本次推送范围内的提交。
4. owner 分支自动创建 Draft PR；当前公开仓库没有自动 Ready/合并工作流。精确 push
   CI 成功且用户已授权合并后，可将同一 SHA 的 PR 改为 Ready；不额外要求独立评审
   或逐提交的口头确认，评审要求以 GitHub 实际生效的分支保护和 ruleset 为准。
5. required `ci-gate`、实际配置的 required reviews、会话解决和冲突保护全部满足后，请求
   squash merge；禁止管理员绕过，`main` 禁止直接推送、强推和删除。合并后核验
   实际 merge SHA 的 GitHub Actions `ci-gate=success`，不能以 PR head 结果替代。
6. 只有需要共享环境验收时才更新测试服务器：先确认
   `gh auth status --hostname github.com` 有效，再对合并后的精确 `origin/main` 执行
   `scripts/test_rebuild.sh --ref origin/main`；它会销毁测试数据后按该 commit 重建纯 Mock
   全栈。只使用系统钥匙串/官方设备登录，不粘贴或长期导出 GitHub token。

## GitHub 仓库设置要求

以下项目由仓库管理员在 GitHub 核验。仓库中的工作流声明运行权限与检查，实际生效的保护规则以 GitHub 配置为准。

1. 默认分支要求 Pull Request、会话解决、线性历史和唯一 required `ci-gate`；required
   check 必须绑定 GitHub Actions 应用，禁止同名外部状态伪造通过。
2. Actions 默认权限为只读仓库内容。自动 Draft PR 工作流声明 `contents: read` 和 `pull-requests: write`，仅仓库 owner 推送非 main 分支时执行建单步骤。Release Gate 另行声明签发候选证据所需权限。
   当前公开仓库不提供 owner 自动合并工作流；fork PR 不取得 secrets 或写权限，
   required reviews 与 ruleset 不得被旁路，禁止 `--admin` 绕过。
3. 启用 secret scanning、push protection、Dependabot alerts 与私密漏洞报告。
4. CI 执行规格、不变量、公开仓库、SAST、依赖、secret 和配置检查。
5. Release、artifact、Pages、Packages 与 workflow 日志不得承载凭据、PII 或内部证据。
6. 只允许 squash/rebase，自动删除已合并分支；`v*` 标签禁止改写或删除。

## 失败处理

推送前命中门禁时，先移除敏感内容并轮换可能受影响的凭据，再重新检查。若敏感内容已经
进入公开远端，立即将仓库设为私有、吊销凭据、隔离旧历史，并以新的无历史公开根重新
发布；追加“删除敏感内容”的提交不能清除旧对象。
