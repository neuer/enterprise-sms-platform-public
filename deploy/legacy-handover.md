# 既有生产机接入 Harbor 前的只读核对与启动保护

适用于仍由旧版四镜像成功记录管理、没有 OCI 发布摘要的单机。维护人员在旧服务仍正常运行时先核对基线。应用预生产机可选，不要求预生产回执。此工具只提供核对和既有入口的临时保护，**不实施接管，不批准生产切换**。

## 独立准备

经单独的宿主变更批准，从内网只读 Git 将已审核提交的工具及同目录依赖放到独立的受控目录，例如 `/opt/sms-handover/deploy/scripts/`。使用系统 Python 3.12、root 所有的只读程序和不可由其他用户改写的父目录。保留原 `/opt/sms-platform`、包装器、配置、启动链接、数据卷和凭据。不要在旧 checkout 上更新脚本，也不要从镜像或发布清单提取程序执行。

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
- 同目录的 `hold` 一旦存在即阻止启动和定时动作，不能自行停止正在运行的服务。旧基线仍匹配且没有中断记录时允许原服务正常停止。一旦发布状态目录出现 `pending.json` 或 `handover.json`，全部转交均拒绝，包括停止。损坏的符号链接也按中断处理。保护记录的变更必须在同一生命周期锁内持久化，由另行批准的接管流程负责。不得手工删记录解锁。
- 维护窗口须单独停写、暂停调度并排空，确认定时备份暂停的影响。回读 systemd 实际状态、容器和业务探针。中断后先隔离并核对，不得自动降级数据库或重发 `submitted`、`uncertain` 任务。

接管前仍需同一候选摘要的隔离业务验收、[生产备份恢复演练](backup-restore.md)、独立切换实现与生产授权。保留原 IAM Key，验收时仅验证只读鉴权，无需发短信。
