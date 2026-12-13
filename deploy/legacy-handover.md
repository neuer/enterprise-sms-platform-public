# 既有生产机首次接入 Harbor

适用于仍由旧版四镜像成功记录管理、没有 OCI 发布摘要的单机。维护人员在旧服务仍正常运行时先核对基线。应用预生产机可选，不要求预生产回执。先用 `legacy_handover.py` 核查和保护启动入口。只有在**另行批准的维护窗口**内，才用独立的 `release_handover.py` 分阶段交接。同一主机只允许完成一次。两个工具均不能签发生产许可。

## 独立准备

经单独的宿主变更批准，从内网只读 Git 将已审核提交的工具及同目录依赖放到独立的受控目录 `/opt/sms-handover/deploy/scripts/`。使用系统 Python 3.12、root 所有的只读程序和不可由其他用户改写的父目录。保留原 `/opt/sms-platform`、包装器、配置、启动链接、数据卷和凭据。不要在旧 checkout 上更新脚本，也不要从镜像或发布清单提取程序执行。

先在可信归档侧核对旧版精确提交、发布工作流身份、签名与四镜像扫描报告，确认旧版安装记录和本机配置。按独立变更单提供下列文件。所有文件均为 root 所有、单硬链接的普通文件，模式 `0600`。禁止从未核准的现状自动生成许可。

| 受控路径 | 内容 |
| --- | --- |
| `/etc/sms-platform/handover/` | root 私有目录，模式 `0700`。下表相对路径均位于此处。 |
| `release-gate.json` | 外部验签通过的旧版发布报告原文。工具检查报告摘要、提交、版本、四个扫描结果和镜像 ID。签名与工作流身份由发布负责人核实。 |
| `baseline.json` | 恰好四个字段，均为 64 位小写十六进制 SHA-256。见下表。 |
| `descriptor.json`、`manifest.json` | 比对指定候选时提供该摘要的 OCI 描述和清单原文，并按[部署手册](README.md#四镜像统一发布)独立配置 `/etc/sms-platform/harbor-project`。只查现役版本时不需要这三份文件。 |

| 基线字段 | 摘要输入 |
| --- | --- |
| `current_sha256` | `/var/lib/sms-platform/releases/current.json` 原始字节，必须与对应 `versions/<release_id>/state.json` 完全一致 |
| `environment_sha256` | 受控 `/etc/sms-platform/platform.env` 原始字节，仅本机核对。禁止读取或计算 secrets 文件的摘要 |
| `control_sha256` | 用 `release_contract.control_digest` 从已核准的旧版源码计算的宿主控制文件集合摘要 |
| `gate_sha256` | 已验签的旧版 `release-gate.json` 原始字节 |

## 只读核对

核对前确认原机器仍使用标准生命周期锁，12 个服务均已运行。下列两个入口分别核对现役版本、额外比对变更单上的目标 OCI 摘要。工具不登录仓库、不拉取镜像、不创建锁文件，也不更新任何发布状态。

```bash
sudo /opt/sms-handover/deploy/scripts/legacy_handover.py inspect
sudo /opt/sms-handover/deploy/scripts/legacy_handover.py inspect --digest "$DIGEST"
```

- 核对旧版成功记录、四个镜像引用与缓存 ID、构建标签和运行容器，检查 8 个命名卷的驱动、来源、服务挂载点及读写属性。它不检查卷内数据或磁盘 UUID，原有宿主存储预检仍需完成。
- 从已核对的 PostgreSQL 容器 ID 运行固定的只读事务，最多读两行。仅当 `public.alembic_version` 有且只有一行，且等于旧版报告中的版本时通过。查询前后复核运行状态与基线。候选比对只接受同一迁移头且版本在清单迁移图内的情形。跨版本迁移另行评审。
- 退出 0 返回 `status=legacy_verified`、版本、基线与运行摘要。未提供目标时 `candidate_digest` 为空。**即使核对成功，仍为 `activation_allowed=false`。** 退出 1 表示阻塞，退出 2 表示参数不受支持。检查失败时保留现场，禁止手工修改指针、绕过锁执行 SQL 或在现役机上运行空机引导。

## 启动保护的边界

只读检查不安装或启用启动保护。先在隔离环境演练。要在主机启用，须在专项窗口批准临时入口变更，验证系统服务、定时器及操作员权限只允许通过 `/usr/local/sbin/sms-compose` 访问旧包装器，隔离直接调用旧脚本、Docker 和其他调度入口的权限。无法落实时停止。不要在有正在执行的生命周期动作时变更入口。

临时入口须由上述固定软链指向独立目录中的 `legacy_handover.py`。它只在持有同一生命周期锁时转交以下原有命令。通过其他路径执行脚本不能转交启动操作。禁止使用这层保护作为新版日常发布入口。

| 用途 | 允许转交的完整参数 |
| --- | --- |
| 正常启动与停止 | `up -d --remove-orphans`、`down --remove-orphans` |
| 生产定时任务 | `host-lifecycle backup`、`host-lifecycle backup-status`、`partition-maintenance`、`security-report` |

- 启动和定时动作要求 `start-permit` 的内容为已批准 `baseline.json` 原始字节的 SHA-256，64 位小写十六进制加一个换行。启动前还要复核四个镜像缓存。工具不能签发许可。
- 同目录的 `hold` 一旦存在即阻止启动和定时动作，不能自行停止正在运行的服务。旧基线仍匹配且没有中断记录时允许原服务正常停止。出现 `pending.json` 时拒绝全部转交。出现 `handover.json` 时，禁止常规启动、停止和定时动作。只有下文两个稳定阶段可由原备份单元执行受控备份。损坏的符号链接也按中断处理。保护记录的变更必须在同一生命周期锁内持久化，由另行批准的接管流程负责。不得手工删记录解锁。
- 维护窗口须单独停写、暂停调度并排空，确认定时备份暂停的影响。回读 systemd 实际状态、容器和业务探针。中断后先隔离并核对，不得自动降级数据库或重发 `submitted`、`uncertain` 任务。

## 接管条件与职责

仅适用于实际数据库与两版报告的迁移头完全相同、单一旧版成功记录、原数据盘与凭据可原样续用的主机。存在旧 `previous.json`、未决发布或历史接管记录时停止，交由维护人员核查。禁止为了满足条件删除这些文件。本流程不执行迁移、角色初始化、数据库降级、凭据轮换或发送重试。

1. 在隔离环境连同最终成品演练完整切换、断电和回退。核对两个数据镜像的兼容性、挂载、磁盘、容器重启策略、数据库权限、备份恢复时长与窗口预算。应用预生产机可选。**恢复生产快照仍须使用单独批准的一次性空白隔离恢复机**，按[备份恢复手册](backup-restore.md)操作，不得在发布 Mac、共享测试机或现役库上执行。
2. 运维通过内网只读 Git 在 `/opt/sms-handover` 和 `/opt/sms-platform.next` 各预置一份独立且干净的完整 checkout。两者均须为获批候选的精确 Git 提交，包含同一套控制文件。原 `/opt/sms-platform` 保留旧版完整 checkout。三个目录均不得是软链接或共享 worktree。确认两个平台目录和 `/opt` 在同一文件系统，`/opt/sms-platform.legacy` 不存在。确认外部 systemd 单元、存储预检、运行凭据代次、权限及受控入口与新旧版本兼容。工具不替换系统单元。
3. 在正式主机按[四镜像统一发布](README.md#四镜像统一发布)准备只读拉取身份、受信 CA、Docker、ORAS、`/etc/sms-platform/harbor-project`、`release-entry` 与 `lifecycle.json`。入口固定为经过系统信任链验证的 HTTPS `/readyz`。启用上方启动保护，按 `inspect --digest` 结果核准本次基线。不要停止 `sms-platform.service`，原备份单元需要它保持 active。
4. 发布负责人核验 CI、签名、同摘要 Mock 验收、数据镜像、回退演练和授权。值班人负责在外部冻结写入口、厂商和回调出口，暂停定时器及其他调度入口，核实队列、未确认投递、在途业务和隔离措施。**工具核对文件与现场，不能替人完成外部隔离、审批、浏览器或 IAM 验收。** 仅允许验证流量进入，真实外发始终保持关闭。

### 授权与回执

下表文件均在 `/etc/sms-platform/handover/`，权限同基线文件。JSON 不能有重复键。文件摘要使用原始字节的 SHA-256 小写十六进制值，OCI `digest` 含 `sha256:` 前缀。时间使用带时区的 ISO 8601。禁止写入密钥、令牌、手机号、业务正文和登录材料。受控回执由独立变更流程提供，签名与人员身份由审批方核实。

| 文件 | 必需内容 |
| --- | --- |
| `acceptance.json` | 与已验签候选一致的 `digest`、`manifest_sha256`、`git_sha`、`control_sha256`、`gate_sha256`、`data_gate_sha256`。`same_digest`、`data_images`、`mock_acceptance`、`rollback_drill` 均须为 JSON 真值。 |
| `approval.json` | 仅含 `operation`（固定为 `handover`）、`digest`、只读检查返回的 `baseline_sha256` 和 `runtime_sha256`、`evidence_sha256`（验收文件摘要）、`valid_from`、`expires_at`、`operator`、`reviewer`。有效期须覆盖本次操作和两次备份、隔离恢复。 |
| `drain.json` | 在窗口内确认 `ingress_frozen`、`vendor_egress_frozen`、`callback_egress_frozen`、`timers_stopped`、`queues_drained` 均为真。 |
| `restore.json` | 停写后新快照在隔离恢复机生成的原始 v2 报告。核对快照 ID、清单与数据库密文摘要、迁移头、审计权限、历史密文和实际短信行覆盖。零行演练不能批准本流程。 |
| `switch.json` | 附 `drained` 阶段的 `nonce` 及 `restore_sha256`（恢复报告摘要）。 |
| `commit.json` | 附 `checking` 阶段的新 `nonce` 和 `runtime_sha256`。`iam_original_key`、`missing_key_denied`、`browser_login`、`roles`、`logout`、`ledger`、`no_sms`、`ingress_frozen`、`vendor_egress_frozen`、`callback_egress_frozen` 均为真。 |

`drain.json`、`switch.json` 和 `commit.json` 还必须各含 `operation`（与文件名去掉后缀一致）、`digest`、`approval_sha256`（授权文件摘要）、`approved_at`（实际确认时间）。后两份须在对应阶段完成后再签发。用 `status` 查看当前阶段、摘要和确认标识。不得预填后续阶段或复用上次标识。授权及已经使用的回执在接管期间不可替换。

### 在主机逐步执行

`DIGEST` 取自变更单。以 root 运行 `/opt/sms-handover/deploy/scripts/release_handover.py`，下表每行给出独立参数。按表逐步核验，禁止串成无人值守命令。可随时单独运行 `status`，只输出阶段及必要标识。

| 步骤 | 执行与核对 |
| --- | --- |
| 1. `prefetch --digest "$DIGEST"` | 在授权有效期内、冻结业务前，从固定 Harbor 项目按摘要回拉清单和四个成品镜像，校验缓存 ID 与标签。返回 `cached` 仅说明缓存可用，此时 `status` 仍为 `not_started`。 |
| 2. `drain --digest "$DIGEST"` | 外部冻结并签发停止回执。持锁检查旧版、最近健康备份、实际版本与批次、分片、Outbox、回调。先持久写入 `stopping`，再按原容器 ID 分组停止应用。确认仅四个数据服务运行，返回 `drained`。 |
| 3. `systemctl start sms-backup.service` | 这是独立的系统命令。核对单元结果与最新账本。将停写后新快照按批准的安全路径送到隔离恢复机，取得配对报告及切换确认。若快照更换须重新配对。 |
| 4. `switch --digest "$DIGEST"` | 先写 `data_may_change`。原 checkout 留存为 `.legacy`，预置版本就位，仅更新四个镜像引用。先启动四个数据服务，再启动 API 和 Web。确认卷与版本、HTTPS 登录页和就绪检查通过，返回 `checking`。 |
| 5. `commit --digest "$DIGEST"` | 先由验收人验证浏览器登录、权限、退出和账本。用原 IAM Key 进行只读鉴权，核实无 Key 被拒，全程不发短信。核对回执后启动四组 Worker、调度器和 Outbox 分发进程。检查 12 个容器和队列探针后，保存 `legacy-current.json`，原子更新 `current.json`，返回 `sealed`。不创建虚假的新版回退指针。 |
| 6. `systemctl start sms-backup.service` | 再次独立启动备份单元。新快照须绑定本次 OCI 摘要和 Git 提交。保持隔离。 |
| 7. `finish --digest "$DIGEST"` | 复核快照、成功记录、旧记录副本、控制文件、容器、卷和探针。恢复标准启动链接并归档 `handover-completed.json`，返回 `completed`。随后人工复核入口与凭据、积压、单实例 beat、备份调度和告警，按获批顺序恢复业务。工具不会开放流量或厂商出口。 |

### 停机与恢复回执复核

- 旧版 `outbox-dispatcher` 作为容器 PID 1 运行时可能不响应 SIGTERM。为首次停机预留完整的 120 秒等待时间和额外核查时间。新版处理信号时会等待已领取的事件回写，不能改变已运行的旧镜像。
- `drained` 只确认应用停止、数据库排空和基线复核通过。值班人还须核对原容器 ID、退出码和 OOM 状态。遇到强制终止、异常退出或无法确认的投递时保持隔离，复查数据库、队列未确认项和厂商侧结果，记录处置结论。未确认前不得签发切换回执。不得为缩短等待而跳过排空检查或重发。
- 在空白隔离恢复机首次准备运行凭据会输出诊断。使用已审查的恢复入口，确认加密探针的标准输出只有一份 JSON。解析失败时保留原快照和失败记录，修复恢复工具后重新演练同一快照。不得裁剪输出、手工补写或复用旧报告。

### 中断处置

退出 1 表示受阻，退出 2 表示参数不支持。先运行 `status`，核对发布目录、入口软链、旧版保留目录和实际容器。`drained`、`checking`、`sealed` 分别只接受下一步 `switch`、`commit`、`finish`，前后两个阶段额外允许原备份单元。只能在原授权仍有效、现场及所有回执重新核实后继续。

处于 `stopping`、`data_may_change`、`starting_consumers`、`committing`、`releasing` 或无法确认状态时，保持隔离并另行评审。应用启动或探针失败时工具会尝试停止应用，断电、进程被杀或停止命令失败时仍须检查实际运行状态。自 `data_may_change` 起，哪怕尚未登记成功，也要按数据可能已改变处理。禁止手工删日志解锁、重跑切换、重放短信、自动切回旧数据库或用日常 `release recover` 接手本流程。
