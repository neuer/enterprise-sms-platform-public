# MAINTENANCE.md — 安全且高效的日常交付

平台已进入维护期，本文件是唯一日常流程入口。完整 G2 仅用于受保护变更、专项复验和
生产候选，不进入普通编码循环。

D132 变更还需核对[网关验收范围](docs/ACCEPTANCE.md#通知网关)与[两单元兼容回退](docs/d132/compatible-rollout.md)。
现阶段仅在隔离 Mock 环境打开功能开关。生产默认全部关闭。

`PROGRESS.md` 只登记需要仓库外状态变化或操作者协调才能解除的活跃阻塞；普通提交、
PR、CI 和已完成状态不回填。PR 与 CI 事实以 GitHub 为准，发布不可变证据以生产变更单
和 release manifest 为准；无活跃阻塞时只保留明确空态。

## 日常开发

首次克隆或新 worktree 启用 git pre-commit / pre-push。这是本机门禁的启用步骤，
不是 Cursor Settings → Hooks：

```bash
scripts/install_git_hooks.sh
```

`git commit` 走 `.githooks/pre-commit`，`git push` 走 `.githooks/pre-push`，按变更路径
选检查，不是一刀切。`git commit --no-verify` 会绕过 git hook，不要用。
编码过程中直接运行与改动相关的 pytest/Vitest 或局部静态检查。准备提交时再执行一次：

```bash
scripts/dev_check.sh --changed
git add <本次文件>
git commit
git push -u origin <branch>
```

`dev_check --changed` 是提交前组件检查，不要求每次保存后运行，也不触发测试服务器部署。
检查在临时 Git 候选工作树中执行：dev 捕获工作内容，commit 捕获实际 index，push
逐个检查 Hook stdin 中的提交 SHA。不会把未暂存的修正算作已暂存代码通过。
同一候选 tree、变更基线、检查选择和工具版本的成功结果只在本机缓存，后续 commit/push
可复用；内容变化或检查失败不会写成功缓存。临时 index 不修改操作者的暂存区。
后端依赖使用 `uv --locked`，不允许检查过程改写锁文件。

推送时，`pre-push` Hook 会扫描工作区和即将公开的提交，只报告文件/规则而不回显命中内容。
仓库 owner 推送非 main 分支且该分支没有开放 PR 时，工作流自动创建 Draft PR。Ready 与合并由维护者执行。自动生成的 PR 正文仍含独立评审提示；该工作流只创建草稿，实际评审要求由分支保护和 ruleset 决定。
精确 push CI 成功且用户已授权合并后，可将 PR 改为 Ready 并请求 squash merge。
项目流程不再额外要求独立 Code Review 或逐提交的口头评审确认；评审要求以 GitHub
实际生效的分支保护和 ruleset 为准，已配置的 required reviews 仍须满足。
required `ci-gate`、会话解决和冲突保护全部满足后才能合并，禁止管理员绕过。
若 PR 落后于 main 或存在冲突，先在任务分支处理并重新推送，再核验新 head SHA 的 CI
与 GitHub 实际合并条件；不因新提交重复索要口头评审确认。
合并后核对 PR 的实际 merge SHA 与 `origin/main`，并验证该 SHA 的 GitHub Actions
`ci-gate=success`；PR head 的绿色结果不能直接当作合并提交通过。main 的每次 push
均独立完整执行，不取消运行中或排队中的旧提交，也不以 PR 证据复用代替实际执行。
分支 push/fork PR 仅保留同一分支的最新一次；人工与定时运行使用独立并发组。
若合并提交没有 CI，使用现有 `workflow_dispatch` 执行完整 CI，并确认运行绑定目标
SHA。旧 `post_merge_*` 参数与 PR 证据复用入口已退役，人工运行不接受免检参数。
清理已合并分支前检查远端 ref，存在后续提交时保留；合并本身不代表测试部署完成。

CI 每次独立运行检查，不读取本地免检回执。门禁/前端契约由完整后端清单执行；
前端专用变更在 changes 中补跑 Python 契约。CI 控制入口变更覆盖全部相关 job；
普通分支只改 README、CONTRIBUTING 或分类器认定的普通 Markdown 文档时，`changes` 仍校验规格、不变量、公开仓库边界和发布元数据，再由 `ci-gate` 汇总，
不能用 workflow 级 paths-ignore 跳过 required check。受保护运行手册、产品契约和未知
源代码路径仍保留相应校验；main、定时及人工运行一律全检。
后端单元测试拆为 5 片，隔离 PostgreSQL/Redis 按模块拆为 4 片，在独立 Ubuntu runner
并行执行。64 MiB 单字节分片用例与真实租约等待模块各占独立 runner，其余用例自动分配；
每片上传同一 SHA 的实际执行清单、JUnit 和覆盖数据。隔离分区自动收集 `tests/integration/` 以及显式真实 Redis 用例，
任何 skip 都失败；各集成模块从同一迁移基线克隆独立临时库，避免状态污染。
汇总重新独立收集完整清单，逐片验证确定性分配、分区互斥且穷尽、关键 marker 实际通过，
并核验 app 文件全集及 application/auth/pipeline/export/tasks/api 六项覆盖率，
同时保留原 full G2 的 services ≥80% 基线。
前端 CI 使用 `npm run test:coverage`（Python 3.12 / Node 24），先用真实 Vitest
负向 fixture 验证未导入文件进入分母，再执行完整组件测试。
`check_frontend_coverage.py verify` 重新核验完整 TS/Vue 文件集、测试执行清单、
报告哈希、源码/配置摘要和提交 SHA；API、会话、composables 分组独立达标，
不能用全局覆盖率抵消安全模块缺口。版本化门槛见该脚本和 Vite 配置。
证据包含 JSON summary、测试报告、manifest 与 lcov；失败重跑先废止旧成功回执。
Python 同一分片同时覆盖 `app`、`scripts`、`deploy/scripts`，后两组及高风险入口
有独立语句/分支门槛，合并前校验每个分片的覆盖数据摘要。完整分母、实测基线、
最终命令与语言边界见 [覆盖证据说明](docs/coverage-evidence.md)。
full G2 复用 `scripts/run_backend_tests.sh full <临时证据目录>` 和相同静态入口，
不再重复执行关键 marker 子集。普通分区仅保留公开快照缺失文档与本机无 Lua 的明确例外。

CI 由 `scripts/classify_ci_changes.py` 按路径选择门禁。后端认证/授权/审计、加密与 PII、发送/厂商、迁移和部署运行态等
受保护变更进入 G2 integration。普通前端安全域运行前端与安全检查，单独命中该分类不会启动 G2。21 项 API 验收按审批、心跳和其余场景分到 3 个独立
Mock 栈，场景集合互斥且穷尽，真实超时与全部断言不变；本地 full G2 仍串行跑全量。
发布控制烟测仍按路径选择，与 API 验收在独立 runner 并行，两者均须通过精确 SHA 校验。性能压测不进入 PR、push、
每日定时或人工 CI/G2 门禁，只在隔离测试环境按 `docs/PERFORMANCE.md` 专项执行并单独归档证据。

## 数据库迁移期限

Alembic 的在线执行和离线 SQL 都在迁移事务开始时设置 `lock_timeout=5s`、
`statement_timeout=30s`，不依赖某个历史 revision 才启用。前者限制每次锁等待，
后者限制单条 SQL；它们不是完整迁移链的总运行时限。迁移仍使用单个事务，超时或
历史数据约束校验失败时回滚并停止交付。应先诊断阻塞事务、语句成本与历史数据来源，
再按原维护入口重试；不得通过去掉期限或约束、改写审计事实、跳过 revision 强行成功。
已经发布的迁移保持不变；升级前应结合目标版本及数据规模安排维护窗口。

`0001_schema_v16` 使用[冻结基线](backend/migrations/versions/0001_schema_v16.sql)，后续增量迁移与根目录 `schema.sql` 同步维护。
`0002_retire_security_daily` 隔离旧日报数据，禁止自动回退至含投递凭据的旧版本。
存量环境升级前须按[下线手册](docs/runbooks/security-daily-retirement.md)确认旧采集器与独立邮件进程已停用。
`0003_retire_import_test_market` 收回号码文件导入权限并停止试发和营销发送。
升级前按[发送功能下线手册](docs/runbooks/send-retirement.md)核实旧号码包已清理、旧批次已终结且没有未决重发。保留旧卷，禁止跳过检查或混跑新旧写者。
`0004_qingluan_v2_foundation` 必须先补齐八个运行身份和三个不可登录的函数属主，保持兼容双头 API 和十项开关全关。
先执行独立受检子步，再由 Alembic 终检。新建库通过同一入口串联。断点、四路建库对照与禁止降级见[底座说明](docs/d132/foundation.md)。
构建时 `scripts/release_metadata.py` 检查迁移图，记录唯一 head 和全部可达 revision。生产按实际数据库版本、上一成功清单及目标迁移图交叉核对。迁移兼容性须独立演练，缺失路径或分叉旧库单独接管，禁止直接 stamp。

## 按需测试部署

本节是 AGENTS 规则 39“开发与测试部署解耦”的权威合同。共享测试环境只跑 Mock，不保存
正式厂商凭据，也不保留需要迁移的数据（D126），因此发布方式是按精确 commit 铲掉重建：

- 只对 `ci-gate` 已成功的精确 commit 重建，默认是合并后的 `origin/main`；分支重建只作为
  明确的合并前验收例外。
- 每次重建都会销毁测试环境的 PostgreSQL、Redis 与 Mock 目录卷，再构建、迁移并执行
  `seed-dev`。测试环境里不得存放任何需要保留的数据。
- 服务器残留旧联调标记或 `.env` 不是纯 Mock 时入口失败关闭；由操作者手工清除残留标记
  与正式凭据后再重建，不得绕过。
- 只有入口输出 `state=rebuilt` 且完成对应表面验收才算成功。生产发布不走本入口。

测试部署与日常开发解耦。只有需要共享环境、浏览器或接口验收的功能才部署；纯文档、
纯测试和不改变行为的重构无需部署。默认等待 PR 合并后执行：

```bash
scripts/test_rebuild.sh --ref origin/main
```

入口依次完成：解析并核验目标 commit 的 `ci-gate`、在服务器检出该 commit、调用
`scripts/local_test.sh reset` 重建全栈、写入 GitHub `test` Environment 的 Deployment 记录。
`--dry-run` 同样要求有效的 SSH 目标配置，并从 origin 刷新引用、向 GitHub 核验 CI，随后在连接测试服务器前退出。

首次使用时才准备本地连接文件和 GitHub CLI：

```bash
cp test-update.env.example .env.test-update
chmod 600 .env.test-update
gh auth status --hostname github.com
```

`.env.test-update` 的有效字段为 `SMS_TEST_UPDATE_TARGET` 与 `SMS_TEST_UPDATE_PORT`。解析器忽略旧版联调 origin 字段，拒绝其他未知字段。文件被 Git 忽略且必须为当前用户拥有的非符号链接普通文件。不得在仓库、命令历史或文档中记录真实主机地址、
账号、密钥或测试数据。鉴权失效时只用 `gh auth login --hostname github.com --web`；
不得粘贴或长期导出 GitHub token。

PR 合并只表示仓库集成完成，不代表测试服务器已更新。

## 生产发布

历史离线迁移包和 `cold_cutover` 入口已退役；既有发布记录可用 `release status` 查询。

1. 最终候选必须是受保护 `main` 的精确 SHA。发布工作流在 `main` 手动触发或由与 VERSION 一致的 `v*` 标签触发，核验该提交属于 `main` 历史且对应 CI 已通过。Release Gate 只负责制品生成及其安全证据，质量与 G2 复用该提交的 CI 结果。
2. 工作流一次构建四个最终镜像，分别生成 Trivy、SBOM、归档和摘要。独立验证数据镜像持久化，通过后分别为 `release-gate.json` 和 `data-images.json` 签发 attestation。本流程只构建一次，未证明可重复构建（`reproducibility_proven=false` 是证据边界说明，报告没有这个布尔字段）。
3. 启用[共用发布机定时器](deploy/delivery/README.md)后，内网每五分钟检查成功的正式发布。发布机按[Harbor 操作手册](deploy/README.md#四镜像统一发布)核验 CI、签名、提交和全部文件，入库后按 digest 回拉四个镜像，最后写入 OCI 清单。未启用定时器时使用同一手动入库路径，同一项目禁止两条入口并发。禁止手工 `docker load`、裸上传、现场构建和按 tag 部署。
4. **预生产机可选。** 无预生产机时使用 `publish-only`，凭入库记录和同一摘要的[候选验收证据](deploy/README.md#候选验收与生产批准)申请生产变更，无需预生产回执。有独立接收端且已选择完整交付时，须核对双方回执。两种方式都由发布负责人核实当前基线、候选 OCI 摘要、证据摘要和维护窗口，按批准的变更单独立授权。入库或验收成功均不会自动部署生产。
5. 全新空主机使用 `sudo /usr/local/sbin/sms-compose release bootstrap --digest "$DIGEST" --confirm-empty-host`。日常使用 `release upgrade --digest "$DIGEST"`，也可先 `release prepare --digest "$DIGEST"` 再 `release activate --release-id "$ID"`。预拉取在生命周期锁外完成。登记和切换在锁内复核实际库版本、现役容器、运行配置、本机镜像和备份。迁移与数据镜像变更须使用专项窗口。控制文件不匹配时暂停常规升级，另行演练并批准宿主基线交接。
6. `release status` 查看现役记录和容器身份。切换验证通过后才更新成功指针。只有同库同数据镜像且确认兼容才允许自动补偿或 `release rollback`。发生中断先用 `release recover` 只读核对现场，另行批准后再选择恢复目标。自动操作不降级数据库，不重放短信。恢复数据按[备份与恢复手册](deploy/backup-restore.md)执行。

上传、验签或激活失败时须保留制品、适用的交付回执、发布状态和镜像以供审计，禁止无范围 `prune`。Phase 0 只有一名管理员时，允许同一具名操作者执行并自复核，按单人变更如实记录并保留维护窗口。

管理员初始化与正式厂商 Key 安装/轮换都是独立操作，绝不夹带进代码发布。数据库、
Docker volume 与运行态目录默认永久保留。

全新部署需要沿用调用方已持有的 API Key 时，在 API 就绪、首个管理员完成改密后，通过交互终端执行
`sudo /usr/local/sbin/sms-compose enroll-first-app`。按调用方已核准的配置填写应用名、部门、短信类别、
来源 IP/CIDR 和每日计费条数。管理员登录并再次验证密码后，隐藏输入两次原 Key。工具仅显示应用 ID，
与普通开户并发时由数据库事务确定首个业务应用，已有业务应用时导入会被拒绝。
从已放行的调用方来源请求 `GET /api/v1/messages/batches/{batch_no}/details` 验收。

原基线应用若还需沿用签名与全局模板的稳定 ID，按[同机目录迁移](docs/runbooks/catalog-transfer.md)
完成源端只读盘点、未决工作处置和加密交接。保留原来源策略时执行
`sudo /usr/local/sbin/sms-compose catalog-enroll`。原白名单为空须经明确核准，
有效 Key 的调用来源在目录导入成功后长期不受限制。普通登记仍要求指定来源。
在新库登记原 Key 后、恢复受理前通过
`sudo /usr/local/sbin/sms-compose catalog-import` 导入并复核。此工具不会更换业务 Key 或重报厂商。
