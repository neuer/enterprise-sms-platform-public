# 共用内网发布机与可选的预生产接收器

由人选择发布版本。任务只消费指定项目、指定工作流的成功正式构建。发布机每五分钟主动查询 GitHub，验签后自动入库并按摘要回拉核对。是否继续交付预生产由安装时的角色决定。**没有生产目标、生产凭据或自动批准逻辑。** 生产仍按[生产发布](../../MAINTENANCE.md#生产发布)单独审批。

## 选择交付范围

| 现场条件 | 配置 | 成功终点 |
|---|---|---|
| 不使用预生产机 | 只安装发布端，使用 [publish-only.example.json](publish-only.example.json)。角色为 `publish-only`，`staging_host` 必须为 `null` | 每批写入 `published-<运行号>-<尝试号>.json` 并继续下一批。没有 SSH 交付和预生产回执 |
| 选用独立接收端 | 发布端使用 [publisher.example.json](publisher.example.json)，接收端使用 [staging.example.json](staging.example.json) | 发布机通过受限 SSH 交付清单标识。预生产机独立回拉并验收，双方保存 `staged-<运行号>-<尝试号>.json` |

仅入库模式保留全部来源、验签、镜像和摘要校验。发布端 `status` 的 `last_published` 显示最近完成入库归档的构建，`last_digest` 为对应短信清单摘要。此时 `last_success` 为空。**预生产机可选**，仅入库模式可长期使用。按[候选验收与生产批准](../README.md#候选验收与生产批准)补充同摘要的验收证据后即可申请生产变更，无需预生产回执，也不必为此更换角色或重建同一候选。入库回执本身不授予上线权限。失败批次仍保留进度并阻止后续批次，禁止借切换模式跳过失败。完整交付模式的接收端失联不会降为仅入库。

仅在决定启用自动交付至预生产时，先暂停原调度和新构建，核对所有在途批次、最后一份归档与工作流最新运行。保留原状态目录。独立准备接收端和新的发布实例，不能修改已初始化实例的角色。初始化后再发起新的正式构建用于端到端验收。历史入库记录不自动转为预生产回执。

## 一次性准备

仅入库时只执行以下步骤中发布端的部分，复制 `publish-only.example.json` 为发布端的 `agent.json`，不配置 SSH 目标、接收器和 Mock 栈。完整交付按两端部署。

1. 每个项目的发布端和接收端分别使用独立系统账号、状态目录、Docker 凭据和 SSH 身份。短信示例为 `delivery-sms`。发布机能访问 GitHub 和该项目的 Harbor。完整交付另需访问预生产机。预生产机只需访问内网仓库和自己的 Mock 服务。不要共用生产宿主、Docker daemon、存储或业务密钥。共用发布机时，各项目使用隔离的 Docker daemon、用户级凭据助手及私有工作区，禁止给预生产账户 Harbor 写权限。环境中不保留生产 SSH 密钥。
2. 两端安装受控的 Python 3.12、Docker、Compose v2、ORAS 1.3.0、OpenSSH、内部 CA。发布机另需 Git 和 gh，具备仓库内容、Actions 制品与构建证明的只读权限。让服务账号可以非交互读取 Git HTTPS 仓库和验证 attestation。机器启动后无需登录桌面。完成 Harbor 私有项目、不可变版本、保留及容量配置。
3. 两端将同一受审版本的 `scripts/delivery_agent.py` 安装到 `/opt/harbor-delivery/delivery_agent.py`。它是项目共用入口。各项目单独安装本项目的可信适配器和控制文件。短信项目分别在 `/opt/sms-delivery` 与 `/opt/sms-staging` 安装干净的受控代码。文件由管理员管理，服务账号不可编辑。调度器在专用目录检出目标提交，验证主线祖先、标签与历史方向。遇到工作流、提升脚本或宿主控制文件变化时先核对并独立更新受控安装。
4. 按上表选择配置。仅入库使用 `publish-only.example.json`，完整交付的两端分别使用 `publisher.example.json` 和 `staging.example.json`。由管理员安装为 `/etc/harbor-delivery/sms/agent.json`，同目录放置 `harbor-project`，仅含同一个 `registry.example.com/sms` 形式的项目，属主为本端服务账号，权限 0600。预生产的受控检出根目录也要有相同的 `harbor-project` 供 `sms-compose release verify` 独立核对。其他项目使用自己的目录名、账号、适配器、仓库、工作流及 SSH 别名。
5. 仅完整交付需要此步。在预生产专机按[本地 Mock 准备](../../docs/LOCAL_TESTING.md)执行 `scripts/local_test.sh prepare`，使用独立的开发凭据、专用测试数据和 0600 的 `.env`。保留 `ENVIRONMENT=development`、`DEBUG=1`、`VENDOR_MOCK=1`、`AUTH_MOCK=1`、`COMPOSE_PROFILES=dev` 及标准 Mock URL。仅运行数据和准备所需目录允许专用服务账号写入。不要调用共享测试重建或放入生产备份。私有 Compose 项目名固定为 `sms-staging`。不会创建管理员或重置任何卷。

## 网络与启动

仅完整交付需要配置 SSH。发布机 SSH 配置为别名 `sms-staging`，固定目标、专用账号和专用密钥。由管理员核对并预置主机公钥，禁用交互和转发。预生产 SSH 接收账号仅允许受限公钥，关闭口令及普通远程命令执行。该公钥在接收端强制命令的形式如下，示意占位符须替换。

```text
restrict,command="/usr/bin/python3 -I -B /opt/harbor-delivery/delivery_agent.py receive --config /etc/harbor-delivery/sms/agent.json" ssh-ed25519 <发布机专用公钥>
```

每个实例建立独占状态目录。仅入库只初始化发布机。完整交付先初始化预生产接收器，再初始化发布机。以下命令在各自宿主由管理员执行，每个实例只初始化一次。

```bash
sudo install -d -m 0700 -o delivery-sms -g delivery-sms /var/lib/harbor-delivery-sms
sudo -Hu delivery-sms /usr/bin/python3 -I -B /opt/harbor-delivery/delivery_agent.py init --config /etc/harbor-delivery/sms/agent.json
```

仅发布机安装定时器。在本目录执行以下命令。初始化将已有最大工作流序号作为起点，包含当时在途的运行。**初始化后再发起一轮新的正式构建**，不会回放旧版。服务账号需能在 systemd 非交互上下文中读取预配的认证信息，工作目录和输出目录位于专用状态目录。

```bash
sudo install -m 0644 harbor-delivery@.service harbor-delivery@.timer /etc/systemd/system/
sudo systemctl daemon-reload
project=sms
sudo systemctl enable --now "harbor-delivery@${project}.timer"
sudo systemctl list-timers "harbor-delivery@${project}.timer"
```

每轮选取序号高于进度的最早一个成功版本。尚未成功的旧运行不阻止新版本，已被后续成功部署跨过的序号不自动回退。新的工作流尝试不会覆盖已部署的同序号版本。分支 CI、失败构建、非主线手工运行不触发部署。每个实例有独立非阻塞锁和持久日志，故障时不放行后续版本。暂停轮询使用 `systemctl stop "harbor-delivery@${project}.timer"`，这不会中断已运行的服务。

## 结果与故障处置

```bash
sudo -Hu delivery-sms /usr/bin/python3 -I -B /opt/harbor-delivery/delivery_agent.py status --config /etc/harbor-delivery/sms/agent.json
```

- 发布机 `source/` 仅供本实例检出。每批保留原始验签证据和归档。维护者监控失败的 service、磁盘使用及队列进度，容量不足时暂停处理，禁止自动清理旧版或卷。
- 以下预生产步骤和回执要求仅适用于完整交付。两端 `journal.json` 记录进度。入库后持久化完整交付信息，SSH 传输失败只重送该信息。接收端按交付内容生成回执，同一批成功后再次收到只返回原回执。每次成功另存 `staged-<运行号>-<尝试号>.json`。预生产按摘要核验镜像，执行禁止构建和隐式拉取的 Compose 启动，核验 Web 就绪、四组队列与 13 个运行容器的镜像身份。浏览器、迁移兼容、业务和恢复演练仍须人工验收。
- 接收端开始处理后失败或断电，会保留 pending。先核对实际数据库版本、迁移状态、容器和备份。确认相同任务可以安全重入时，在接收端以服务账号执行同一入口的 `resume --config <本机配置> --confirm <status 返回的 confirmation>`。该命令重新执行同一预生产任务，不能用来迁移生产库。若已实施部分变更且兼容性未知，先隔离并按恢复手册处理。
- 永久放弃失败批次时，先停定时器、确认两端无在途操作，核对并解决现场差异。在存在 pending 的主机分别用对应的确认值执行 `reject --config <本机配置> --confirm <confirmation>`，先接收端后发布机。仅封存被拒批次并推进该实例序号，不回滚任何数据。禁止通过删日志、改摘要或重初始化跳过失败。
- 在完整交付中使用 `last_digest` 和双方一致的回执核对预生产真实版本。具名负责人完成验收并确认发版窗口后，才能独立签发生产授权。发布机和预生产机均不得写入生产授权文件。
