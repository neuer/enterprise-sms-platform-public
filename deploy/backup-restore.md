# PostgreSQL 加密备份与恢复手册

## 适用范围与职责

本手册适用于主节点日常全量备份、发布前回退点和隔离恢复演练。仅 DBA 可使用 `sms_owner` 执行；所有运行角色均不得备份、恢复或创建数据库。数据库内手机号虽已加密，备份仍属于高敏资产，必须二次加密、0600 保存、限权传输并按审批周期销毁。

备份口令不是平台运行 secrets 清单的一部分，由备份保管流程独立托管。Phase 0 固定从
持久路径 `/etc/sms-platform/backup-secrets/sms-backup-passphrase` 读取：父目录 `root:root 0700`、
文件 `root:root 0600`、普通文件且不得是链接。禁止使用重启后消失的 `/run` 路径，也禁止把
口令值放进环境变量、命令参数、`.env`、工单或 shell history。

## 生产自动备份、隔离恢复与证据账本

生产默认使用 `lifecycle_manager.py` 复用本手册的流式加密备份和隔离恢复实现：

- `sms-backup.timer` 每天 02:30 与 14:30 各生成一次 AES-256-CBC/PBKDF2 密文快照，并保留
  最多 15 分钟随机延迟；相邻计划窗口不超过 12 小时 15 分钟，为 RPO≤24h 留出备份耗时和
  一次失败重试余量。逐文件核对大小与 SHA-256；
- 生产 `sms-lifecycle-status.timer` 每小时运行 `backup-status`，核对最新备份 manifest、大小、
  SHA-256、真实备份时点和 RPO。它不执行恢复，也不把同机结果标成可恢复。
  `sms-compose host-lifecycle backup-status` 将宿主 Python 预检事件写入标准错误。
  发布入口先检查退出码，再从标准输出读取单份状态 JSON。预检失败时不执行备份状态检查。
- full restore 只在具有独立 PostgreSQL/VMDK、禁止厂商生产发送出站并放置
  `/etc/sms-platform/preproduction-restore-host` marker 的一次性空白隔离恢复机手动执行。
  Phase 0 没有获批自动传输链，因此生产和预生产都不启用 `sms-restore-drill.timer`；
- 三类失败都向 journal 输出固定 `event=lifecycle_alert`、操作名和异常类型，不输出路径、
  命令错误、手机号、密钥或其他 PII；service 以 5 分钟间隔最多重试三次。

`beatdata` 只保存可重建的 Celery PersistentScheduler 调度元数据，不是任务运行事实，也不纳入
平台业务备份范围、lifecycle snapshot 或冷备恢复载荷。Docker VMDK 或该 named volume 丢失时，
恢复流程必须让 beat 从空调度库启动，不复制、拼接或恢复 `celerybeat-schedule` shelve；任务是否
已经执行一律以 PostgreSQL `job_run` 为准。空调度库会从恢复后的启动时点重新计算相对调度，
单个任务到新的调度到期点前至多会再经历一个完整 interval；到期后的实际入队、开始与完成
没有该上限，仍受 beat tick、broker、队列和 worker 健康状态影响。

这不改变下文 Phase 0 的生产恢复 No-Go。后续只有在获批 dedicated recovery action 完成全部
恢复门禁、唯一 beat 与对应 worker 已确认正常后，才可核对 `job_run`。`job_run` 看不到已发布但
尚未开始的消息，不能单独证明补跑安全；若 `housekeeping` 已逾期，恢复负责人还必须排除同名
任务在 outbox、broker 队列及 worker pending/active/reserved 中在途，并接受仍可能重复执行的
剩余风险，才可由管理员使用既有记审计入口
`POST /api/v1/web/admin/jobs/housekeeping/trigger` 触发一次。无法排除时等待受控调度，不得补跑；
禁止直接改写 shelve、执行 `celery call` 或绕过该入口向 broker 发布任务。

Phase 0 的生产快照隔离恢复只允许在从预生产资源池按需创建的**一次性、空白、隔离恢复机**
执行。该资源配额独立于可选的应用预生产机。开发、测试和应用预生产均不得安装生产 recovery bundle、生产备份
口令或生产 generation ID，也不得承担生产快照恢复演练。恢复前必须确认三只 lifecycle timer
均已停止/禁用，并按 snapshot manifest 的两个非敏感 generation ID 从离机 escrow 取回
recovery-crypto bundle 与 backup passphrase；canonical 26-secret、口令、两个固定 ID 文件、marker
及受控 runtime generation 的精确安装/读回步骤见 [failover.md](failover.md)。恢复完成并归档证据
后按批准的 VMware 流程整体退役该主机，不通过手工挑删文件把它改回共享预生产。

接入 Harbor 后，v2 快照以 `git_commit` 标记宿主控制 checkout，`release` 另存应用提交、OCI 摘要、原始描述及清单和数据库版本。恢复前重验两层摘要、项目和镜像绑定，恢复后在迁移前检查库版本。旧快照仍按原合同验证。仓库 bundle 只含宿主 checkout，须另行保留镜像和证据。中断期间禁止把不一致现场登记为正常恢复点。

生产 `backup-status` 核对最新账本快照的文件完整性和 RPO。备份成功时账本为 `integrity_verified=true`、`restore_verified=false`、`available=false`。在隔离恢复机用显式快照执行演练，由操作者在变更单按 snapshot ID、manifest SHA-256 和数据库密文 SHA-256 配对两端证据；异机生成的恢复报告不会自动写回生产账本。

隔离恢复的 `max_restore_seconds` 是数据库恢复工程上限，不等同于从 `outage_start` 计算的业务
RTO。业务 RTO 必须同时包含发现、决策、围栏和旧/新平台最小验收，并按
[failover.md](failover.md) 单独记录。任一 service 失败立即产生告警。

账本和报告以 0600 原子替换。每次新备份成功时，按快照 ID 排序至少保留最新两份，只清理账本中已通过完整性校验、超过配置保留天数的旧快照，成功输出列出本次清理的 ID。安装与启用命令见 [README.md](README.md)。
每天两份意味着稳定窗口最多约 70 个 snapshot generation；上线前必须用代表性隔离数据实测的备份密文大小
投影 35 天占用，确保 Runtime VMDK 低于 70% 告警线。预计越线时先在线扩容，不得缩短 35 天
保留、删除未过期恢复点或把备份搬到 OS/Docker/PostgreSQL VMDK。

## 备份前检查

1. 记录 Git commit、Alembic version、PostgreSQL 16 小版本、执行人、目标保留期和变更单号。
2. 确认固定备份根 `/var/lib/sms-platform/runtime/backups` 是 Runtime VMDK 上的
   `root:root 0700` 非链接目录，且剩余空间大于数据库已用空间的 1.5 倍。
3. 确认口令文件存在、权限 0600，且不在仓库目录。
4. 对发布回退点暂停会产生 schema 变更的操作；日常在线备份不需要停止业务。
5. 生产通用 `sms-compose exec` 已失败关闭；不得为了读 Alembic、执行 `pg_dump`
   或查表而放开它。这些预检、导出和无 PII 证据由已安装的 lifecycle service
   在固定参数、锁和日志边界内执行。

## 流式加密全量备份

生产唯一备份入口是 root-owned `sms-backup.service`，定时由
`sms-backup.timer` 调用；首份备份或批准的手动窗口用：

```bash
sudo systemctl start sms-backup.service
sudo systemctl start sms-lifecycle-status.service
sudo systemctl show --property=Result --property=ExecMainStatus \
  sms-backup.service sms-lifecycle-status.service
```

两个 service 任一启动失败、`Result` 非 `success` 或 `ExecMainStatus` 非 `0` 即停止。
`lifecycle_manager.py backup` 在锁内把 `pg_dump` 标准输出直接送入
PBKDF2 + AES-256-CBC，不写明文 dump、临时 SQL 或未加密 tar；它原子生成
0600 的 manifest、校验清单和账本。manifest 记录备份时间、Git commit、数据库名、两个密码学代次及三份载荷的文件名、大小与 SHA-256。业务表计数及迁移后的 Alembic revision 由隔离恢复报告提供。

实现直接写入最终快照目录，验证快照包后原子替换 `current`，再更新生命周期账本。文件及目录的部分步骤执行 fsync，但三个动作之间没有跨文件事务，也没有自动隔离孤立快照或修复指针的流程。中断后保留现场，核对最新账本、快照和指针的一致性；完成独立恢复验证前不得依赖该快照恢复生产。

## 密文与可恢复性校验

仅计算出哈希不代表可恢复。首份生产备份、重大迁移和恢复窗口都必须把密文快照送到独立
一次性空白隔离恢复机并恢复到隔离库。安装完整 canonical 26-secret、
backup passphrase、两个固定 ID 与 marker 后，按 [failover.md](failover.md) 先执行受控
`release bootstrap --digest "$DIGEST" --confirm-empty-host` 建立基线，再通过 `sms-compose down` 与 `sms-compose up -d postgres redis redis-auth redis-control`
在消费面关闭时只保留 PostgreSQL 和三个 Redis 数据服务。禁止保持全栈消费面在线、手工调用密钥 prepare 或修改 `/run`。

runtime generation 与容器挂载的匹配须另行核对。snapshot 中的两个 generation ID 只是非敏感标签，不是密钥/口令材料的摘要、
MAC 或密码学绑定；恢复脚本核对 manifest 与主机 ID 字符串相等。上线 No-Go 要求离机 escrow 按 ID 原子发放不可变 bundle、两名真实
人员见证来源与整包 provision，且一次性恢复机所需的历史 data AES/HMAC、API Key pepper、四个 audit keys
（按需含 alert pair）只能来自该 bundle。探针成功只能证明当次已安装材料能解密其覆盖样本，
不能证明 escrow provenance、所有历史行或未来仍可取得材料。

只有上述入口成功且四个数据服务健康后，才可使用官方隔离演练入口：

```bash
sudo /usr/bin/env \
  BACKUP_PASSPHRASE_FILE=/etc/sms-platform/backup-secrets/sms-backup-passphrase \
  DRILL_ENV=1 \
  /usr/bin/python3 /opt/sms-platform/deploy/scripts/restore_drill.py \
  /var/lib/sms-platform/runtime/backups/imported/<snapshot-id>/<database-file>.dump.enc \
  /var/lib/sms-platform/runtime/backups/imported/<snapshot-id>/manifest.json \
  --report /var/lib/sms-platform/runtime/backups/reports/<snapshot-id>.json \
  --max-restore-seconds 43200
```

尖括号只替换为已与生产 `backup-status` 证据逐项匹配的固定文件名；禁止
`current`、glob 或“最新文件”。脚本自行完成哈希校验、流式解密/恢复、限时清理
和原子报告；操作者不得展开为 `dropdb`/`createdb`/`pg_restore` 或通用
`sms-compose exec` 管道。显式演练失败时返回非零并输出脱敏错误，操作者须将快照标为尚未通过恢复验证；
不手工清理来伪造成功。

## 隔离恢复验收

恢复到 0004 时须另按[通知恢复步骤](../docs/d132/compatible-rollout.md)执行
`drill-notify`。`backend/scripts_support/notification_recovery.py` 校验八个登录角色、三个
NOLOGIN 属主和 `sms_channel` 的审计隔离，在受限恢复库重放擦除并验证密钥用途。
基础快照恢复报告与这份演练回执须分别留存。

报告必须与生产侧同一 snapshot ID、manifest SHA-256 和数据库密文 SHA-256 匹配。脚本在临时库中运行迁移，记录迁移后的 Alembic revision、`sms_batch`、`sms_message`、`audit_log` 三个表的计数与恢复耗时。基础 SQL 检查原七个运行角色的审计更新、删除、截断权限，metrics 的审计插入权限，以及角色的超级用户、建库、建角色属性。DBA 另按[角色矩阵](database-roles.md)核对完整授权（含旧账号停用）与指定候选的迁移头。快照 manifest 不记录迁移头，演练脚本也不执行 `sms_accept` 身份的业务查询；这些验收项需要独立证据。

密码学探针在流式恢复完成后、任何 migrate/密钥表回填前首先以只读
事务执行，迁移后再执行一次。恢复报告固定为 schema v2，并携带
`crypto_probe_receipts.pre_migration`/`post_migration`；数据库探针生成的每份 receipt 包含
`schema_version`、`status`、`counts`、`coverage` 四个顶层字段。它把 snapshot 中
`audit_context_signing_key` 的主体、API、realtime、bulk 共四个审计 key 与 recovery
bundle 精确比对，扫描 public schema 的全部 `*_key_version` 引用。数据密钥代次须在 data AES/HMAC keyring 内。回调配置和目标信封代次独立校验。

`coverage` 按迁移前、后各自的数据库版本校验封闭清单。0003 有以下 15 个字段。
`app.callback_secret_enc`、`blacklist.phone_enc`、`callback_task.callback_secret_enc`、
`import_phone.phone_enc`、`raw_vendor_log.payload_enc`、`reply_event.content_enc`、
`reply_event.phone_enc`、`report_event.phone_enc`、
`sms_batch.display_content_enc`、
`sms_batch.send_content_enc`、`sms_message.phone_enc`、`sms_reply.phone_enc`、
`sms_template.content_enc`、`sms_template.name_enc`、`unmatched_report.phone_enc`。探针对每个非空字段的每个实际密钥版本抽取一条，
按该字段的真实认证上下文解密；phone 字段另复核 HMAC，raw payload 另复核明文
SHA-256。`counts.encrypted_rows` 是当前版本全部受检字段的非空行数之和，`coverage` 的每项固定为
`rows`/`key_versions_verified`。

该结果只证明闭集、全部被引用代次和逐字段逐版本样本，不得外推为这些字段的
所有历史行、历史告警密文/alert keypair 或 `audit_log` MAC 已验证。
`checks.historical_ciphertext_validation` 绑定 pre-migration receipt；pre/post 是两份
独立 receipt，迁移造成数据变化时状态可以不同。

0004 要求 19 列。增加 `notify_sms_slot.phone_enc`、`notify_sms_slot.render_material_enc`、
`notify_app_template_grant.template_source_enc`，并要求保留列 `notify_leg_target_secret.template_vars_enc`
无值。短信材料绑定订单、腿、槽位和收件人引用摘要。模板绑定应用、类型、标识、版本、通道、
类别与内容摘要。新增密文不得使用旧版无上下文解密路径。

### 通知擦除重放

恢复工具仅允许在专用演练环境中使用 `sms_restore_drill_` 前缀的新库。恢复时保留受限函数属主。
在独立快照中从源端读取已擦除订单标识与策略版本，按顺序通过标准输入传给受理角色。
清单绑定目标库和加密快照 SHA-256，带首尾计数。源库不可用、缺清单、逆序、缺项、
保留令未解除或重放后仍有目标载荷即失败。目标库尚无的订单单独计数。旧版源端须明确证实唯一旧头。
本机演练要求源端同时可读，现场异地恢复需预备同样可信且最新的源端擦除记录。

API 仅用通道公钥封装随机探针，通道进程用本职责私钥解封，双方都通过实际登录核对数据库、
八个登录角色与三个受限属主。报告 `checks.notification` 记录目标库、快照摘要、清单数、
重放数、快照中不存在数及密钥边界结果。此探针只证明挂载密钥配对和恢复流程，不解封客户收件人。
禁止将明细、密钥或探针原文放入报告。清单有问题时先处理源端和保留策略，禁止编造空清单。

首份 pre-T0 空库恢复除 `table_counts.sms_message=0` 外，还必须在两份 receipt 中看到
`counts.encrypted_columns` 与版本匹配（0003 为 15，0004 为 19）、`counts.encrypted_rows=0`、全部 `coverage.rows` 为 0，
且 pre/post 与绑定 pre 的汇总状态均为 `not_applicable_empty`；这表示受检密文字段
为空，只能作为初始化前门禁。首批最小 notice 后、3 天观察期内必须对新生产快照使用
新的一次性恢复机复验；报告必须为 `table_counts.sms_message>0`，两份 receipt 的
`status=performed` 且绑定检查均为 `performed`，否则不得扩大到更多应用或 verify。

## 生产恢复

当前 Phase 0 只封口了“一次性隔离恢复机的快照验证”，没有封口把密文快照
恢复到 live `sms` 库并逐级恢复消费面的 dedicated production action。因此真实新平台
生产恢复在该入口实现、契约测试和隔离演练全部完成前为 **No-Go**；不得用
通用 `sms-compose exec`、手工 `pg_restore`、普通 `up`、raw Compose 或手改 `/run`/
release state 拼接生产恢复。故障时按 [failover.md](failover.md) 先冻结/围栏新平台，
再受控切回使用不同服务商的旧系统以恢复发送能力，新平台保持停服并另行计时。

后续 dedicated action 至少必须在同一 lifecycle lock/持久 recovery fence 内实现：
快照 manifest/database digest 绑定与流式恢复；恢复前/后密码学探针和 migrate；
不可变 restore receipt 及两名真实人员复核；gap fence 绑定；先 API 只读验收，
再 callback→发送 workers→单个 outbox-dispatcher→单实例 beat→web 的固定恢复顺序；
任一失败重新围堵并持久化 `failed/recovery_required`。实现前不得在文档中宣称该路径可执行。

## 保留与销毁

备份文件、SHA-256 台账、恢复报告和访问记录按公司备份策略保存；关键日可提高频率。销毁按实际介质及离机副本留存情况审批，记录所涉快照、保管介质与审批人。严禁把 `.dump.enc`、`.sha256` 或任何解密中间物提交 Git。
