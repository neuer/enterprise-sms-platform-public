# Redis 故障域、ACL 与高可用手册

## 生产模式与目标拓扑

**唯一可以称为生产 HA 的拓扑是 `REDIS_HA_MODE=managed`**：三个独立托管高可用端点
（Sentinel/托管主从/等价受控代理），各自具备选主、防脑裂和客户端重发现合同。
`isolated-standalone` 只是经风险批准的单 VM 首发形态，**不得描述为高可用**，也不得写成
`managed`。`standalone` 仅限 development/test。

生产必须显式设置 `REDIS_HA_MODE=managed` 或
`REDIS_HA_MODE=isolated-standalone`。两种生产模式都要求
broker/auth/control 使用三个不同 host:port 端点、三个独立域根凭据（broker 再派生六个独立职责凭据）和 TLS 主机名校验。
`sms-compose` 与 `deploy/scripts/redis_ha_preflight.py` 会拒绝把 standalone 标成生产 HA。

### 关键控制事实 fencing

幂等 Claim、queue pause、token bucket 与 admission epoch 必须带单调 generation。
旧主复活或复制回退不得覆盖更高 generation：token bucket 在 `last_ms` 回退时清零令牌；
pause 写入递增 `ratelimit:queue:paused:generation`；Claim 值为
`token:fingerprint:generation`，续租/释放按精确载荷匹配，权威租约与
`active/completed/released/expired` 状态在 PostgreSQL，Redis 只保存 generation-aware
投影。flush 或旧主低 generation 不得覆盖 PostgreSQL 当前 owner，只能按 DB 事实重建。
usage 投影丢失只能从 PostgreSQL 重建，缺失不得视为零。

`managed` 只用于三个独立托管高可用端点。禁止把三个 DNS 名解析到同一 Redis 集群；变更
复核需保存服务端实例/复制组 ID 的无敏感摘要。

Phase 0 选择 `isolated-standalone`：在承载 Core 与 PostgreSQL 的同一台生产 VM 内运行三个
独立非 HA Redis 容器。正式入口
必须按该模式叠加受控 TLS/持久化 Compose 合同，三个端点不可重复；canonical secret
`redis_tls_server_key` 只进入 `current/redis`，不得进入 backend。客户端仍只读取 CA 和三域
各自密码，使用 `rediss://` 并校验证书链与主机名。

不得把此单机形态写成 `managed`。精确最终 SHA 的 settings 校验、Compose 展开、36 件 secret
inventory、ACL/TLS/持久化测试、整 VM 故障演练和正式 release evidence 任一缺失，均为发布
**No-Go**。文档契约测试只证明风险和决策被记录，不证明运行态已经满足该拓扑。

### isolated-standalone TLS 材料

内部 PKI 必须签发一张带 `serverAuth` EKU 且 SAN 至少精确包含 `redis`、`redis-auth`、
`redis-control` 的服务端证书。宿主文件固定为：

| 文件 | owner/mode | 用途 |
|---|---|---|
| `/etc/sms-platform/redis-tls/ca.pem` | `root:root 0644` | 所有 Redis 客户端和服务端只读 CA bundle |
| `/etc/sms-platform/redis-tls/server.pem` | `root:root 0644` | 三个 Redis 容器共享的服务端证书；不得包含私钥 |
| `/etc/sms-platform/secrets/redis_tls_server_key` | `root:root 0600` | 与证书配对的无口令 PKCS#8 私钥，只进入 Redis runtime generation |

正式入口在 isolated-standalone 的生产启动预检中运行 `deploy/scripts/redis_tls_preflight.py`，验证文件非链接、
owner/mode、当前有效且至少剩余 7 天、serverAuth、三个 SAN、CA 链及 key/cert 配对。任一失败
立即 No-Go，不得通过关闭 hostname check、改用系统默认 CA 或临时启用明文端口绕过。

`rotate backend` 只支持 ACL/应用凭据轮换，必须逐字拒绝 CA、server certificate 或
`redis_tls_server_key` 任一变化；它的旧 secret generation 不能回退宿主公开 TLS 文件，禁止用于
TLS 轮换。TLS 轮换须取得全平台停机窗口：先停止业务与 lifecycle timers，保存旧三件材料的
受控副本并执行 `sms-compose down`；再分别以同目录临时文件、正确 owner/mode 和 `rename` 替换
CA、certificate、canonical private key，运行整套预检后通过普通受控 `up` 重建三 Redis 与全部
客户端。失败时再次停全栈，**同时**恢复三件旧材料、重跑预检并受控启动；禁止只回退 key、只
回退证书、分批重建或绕过 release/start gate。三个文件跨目录不是单一原子事务，因此整个窗口
始终保持入口与发送面关闭。

| 故障域 | 客户端 ACL 用户 | 数据 | 允许消费者 | 故障语义 |
|---|---|---|---|---|
| broker | `sms_broker_<role>`，按下表隔离 | Celery 队列、按职责隔离的确认与结果 | 对应职责 worker、beat、dispatcher | PostgreSQL Outbox 保留待发布事件；不得改变认证判断 |
| auth | `sms_auth` | 登录限流、会话撤销、step-up、锁定/封禁 Transition 信封 | api | 不可用时登录、JWT 校验和高风险操作 fail closed |
| control | `sms_control` | 配额/频控/幂等/业务锁/运行投影 | api、workers、beat | PostgreSQL 事实账本不丢；恢复后重建投影 |

## Phase 0 单生产 VM 三实例风险接受边界

三个 standalone 实例必须满足下列隔离合同；它们还与 Core、Nginx 和 PostgreSQL 共享同一 VM、
hypervisor 路径、宿主内核、电源和维护窗口，三者共享 Redis VMDK，属于**单 VM 共同故障域**，不得
描述为高可用、跨故障域或主从切换：

| 域 | 必须独立 | 同 VM 无法消除的失败 |
|---|---|---|
| broker | 容器/端口、配置、AOF 目录、ACL 用户/密码、资源上限 | VM/宿主重启会停止 Celery 投递；恢复依赖 PostgreSQL Outbox |
| auth | 容器/端口、配置、AOF 目录、ACL 用户/密码、资源上限 | VM 故障使登录、JWT 撤销/轮换和 step-up fail closed |
| control | 容器/端口、配置、AOF 目录、ACL 用户/密码、资源上限 | VM 故障使配额、频控、幂等与锁不可确认，相关写路径返回 503 |

三个实例必须关闭 default 用户，拒绝跨域凭据、跨域 key 和危险管理命令；使用
`noeviction`、AOF `everysec`、三个独立 AOF 持久化目录和启动顺序检查。Redis AOF 只支持同 VM
进程重启，不是平台灾备快照；整机恢复以 PostgreSQL 事实源、Outbox 和用量账本为准。三个
容器当前使用镜像内相同数值 UID/GID `999:1000`，隔离来自容器/挂载命名空间、独立目录和 ACL，
不得宣称独立 Unix 用户；这些措施只能降低误操作与横向越权，不能改变共同故障域结论。恢复演练必须模拟整台生产 VM 丢失，而不只是
重启某一个进程，并记录 auth fail-closed、Outbox 回放、control 投影重建、数据缺口与恢复
时间。

短信发送能力 business-RTO≤12h、平台数据 RPO≤24h 是 Phase 0 业务/数据目标，不等于 Redis
三实例各自具备同等持久性。旧系统受控切回可停止 business-RTO；整 VM/新平台恢复耗时必须
单列 `platform_recovery_elapsed`。当前没有
托管 PostgreSQL、KMS、跨机房备份或独立 Redis HA，任何静态配置、单元测试或 AOF 文件存在
都不能证明上述目标已经实现。

API 容器不挂载 broker 凭据，worker-callback 不挂载 auth 凭据。default 用户关闭；
auth 仅允许 `auth:*`、`export:step-up:*`、`vendor-test:step-up:*`，control 仅允许已登记业务前缀。
broker 不再开放共享 `unacked`、通配队列或 pidbox，详细边界如下。所有职责禁止 `KEYS`、`ACL`、
`CONFIG`、`FLUSHALL`、`FLUSHDB`、`MODULE`、`REPLICAOF`、`SHUTDOWN` 和 `CLIENT PAUSE/KILL/UNBLOCK`。
管理账号不进入应用 Compose；托管管理只走受控运维身份和双人审批。

Redis 7 的 AOF 内部回放会按 default 用户检查事务命令。仅写 `user default off`
可能导致已持久化的 Lua 多写事务在重启时被拒绝，单条 SET 却正常恢复；上游问题与修复见
[Redis #14541](https://github.com/redis/redis/issues/14541) 和
[Redis #14545](https://github.com/redis/redis/pull/14545)。不能因为容器能启动或 PING 成功
就认定状态已完整恢复。

生成器以 `user default reset off` 清空密码并禁用登录，再赋予本故障域已有的受限键和
命令范围，附加 AOF 回放需要的 `SELECT/MULTI/EXEC/PEXPIREAT`。broker 的范围取其现有
职责权限并集；不授予全局键或全局命令权限，不增加运行账号权限，也不给运行账号修改
ACL 的能力。default 仍不能用空密码、运行密码或未认证连接执行命令。
`scripts/verify_redis_domains.sh` 对三个真实实例验证 Lua 事务的多键写入、过期键重启恢复，
同时拒绝 AOF 回放错误、default 登录、运行账号修改 ACL 和跨域访问。发现回放错误应保持
失败关闭并保留原始持久化文件；禁止清空认证事实或补写满桶来伪造就绪。

## Broker 职责隔离与首次切换

| 职责 / ACL 用户后缀 | 客户端 | 消费及同队列重投 | 跨队列生产 | 确认/结果 |
|---|---|---|---|---|
| realtime | worker-realtime | realtime | 禁止 | 仅 realtime 空间 |
| report | worker-report | realtime-report | 禁止 | 仅 report 空间 |
| bulk | worker-bulk | bulk | 禁止 | 仅 bulk 空间 |
| callback | worker-callback | callback | 禁止 | 仅 callback 空间 |
| beat | beat | 禁止 | 固定四队列入队及声明 | 无 |
| dispatcher | outbox-dispatcher | 禁止 | 固定四队列入队及声明 | 无 |

完整用户名为 `sms_broker_<role>`，职责由 `REDIS_BROKER_ROLE` 与 `SMS_COMPONENT` 的固定匹配
确定，不相信消息自报主体。每个消费者只可访问精确队列、对应 `_kombu.binding.<queue>`、
`unacked:<role>`、`unacked_index:<role>`、`unacked_mutex:<role>` 及 `result:<role>:*`。
禁用隐式 priority 后缀（业务优先级仍由 realtime/bulk 调度）、remote control、gossip、mingle 和
Celery 事件广播；数据库业务心跳不受影响。没有 `realtime*` 这种会误覆盖 realtime-report 的规则。
同队列重投与独立确认空间必须由真实 Redis/Kombu 恢复测试验证。

消费端 `BrokerTask.before_start` 再核对任务白名单、目标队列、人工任务包装器的嵌套目标；
拒绝 canvas 回调/链。拒绝不重入毒消息队列。任务签名/任务名不能替代 PostgreSQL 权威状态、
执行租约、当前权限和发送 CAS。恢复器将批次/分片恢复原子登记到 Outbox，再由 dispatcher
投递；不得给 realtime 追加 bulk 写权限来兼容旧恢复路径。

`redis_broker_password` 为高熵 canonical 根种子，只供宿主准备器和 Redis 服务端。准备器按
`HMAC-SHA256(seed, "sms-platform:broker-acl:v1:<role>")` 派生七个客户端密码，分别进入独立
只读挂载；backend 不再生成根种子副本。服务端 `redis_broker_users.acl` 只包含密码哈希。
原用户名 `sms_broker` 仅保留受限 PING/LLEN/EVAL 队列长度监测，旧应用不能用它消费或投递。
**首次启用前必须轮换 canonical 根种子**，不能从可能已经暴露的旧共享密码派生新角色。

首次切换/职责 ACL 轮换必须安排停止入口与发送、停止 beat/dispatcher 并排空活跃调用的完整
停机窗口，不支持旧共享身份与新职责身份混跑。保存受控配置与 PostgreSQL 恢复点后，轮换
canonical seed，通过现有运行凭据准备器重新生成 generation；同时安装对应服务端 ACL 与
所有客户端挂载。托管 Redis 使用受控管理身份安装相同用户、哈希与 selector 规则，须支持
Redis 7 的 ACL selector；不支持则 No-Go，禁止降级到共享密码或放宽 `~*`。先验证 TLS、职责
间拒绝矩阵，再在目标 SHA 的完整门禁通过后按正式发布流程启动。本文不授权实际切换。

旧共享 unacked 不复制到新职责空间，不直接重放旧 Celery 消息；停止旧消费者后仅从
PostgreSQL Outbox 和受控恢复器恢复 pending/到期 retrying 等可恢复事实。submitted、uncertain
和 unknown_terminal 不因切换重新发送。切换失败保持停服/失败关闭，按现有回退方案成套恢复
应用与 ACL/客户端 generation；不得混用新代码和旧宽权限 ACL。此变更不改变数据库 schema。

此隔离降低 broker 凭据泄露造成的跨职责投递、确认篡改和控制面访问风险，不隔离宿主/root
或 Redis 管理账号失陷，不替代数据库角色权限。被攻陷进程仍拥有本职责凭据和既有 DB 权限，
不得声称“单 worker 失陷完全无影响”。

基础 Compose 中的三个单节点服务仍只用于 development/test 和镜像契约验证；生产
`isolated-standalone` 必须由正式入口叠加专用 TLS/持久化合同，不能只启动基础 Compose。
生产应用连接由 `REDIS_BROKER_HOST`、`REDIS_AUTH_HOST`、`REDIS_CONTROL_HOST` 指向三个
独立端点，密码仅由三个同名 Docker secrets 提供；禁止配置 `REDIS_URL` 或把 URI/密码写入
`.env`、Compose environment、日志、镜像层和工单。生产运行时强制生成 `rediss://` 连接，
并从 `REDIS_CA_CERTS_FILE` 读取可信 CA，对 redis-py、Celery broker 和 result backend 同时
启用证书链与主机名校验；CA 不可读时启动失败。私有 CA 必须以只读文件挂载到所有 Redis
消费容器的同一容器内路径。

## 托管服务基线

- 每个域至少跨两个故障区，启用自动主从切换；维护窗前验证客户端 DNS/endpoint 在切换后保持稳定。
- auth/control 启用 AOF `everysec` 或托管服务等价持久化、加密快照和跨区域副本；broker 按 Outbox 可重放边界设置同等级或更强持久化。
- `maxmemory-policy=noeviction`；达到容量阈值时明确失败并告警，不得静默驱逐会话撤销、限流、配额键或未 ACK 的认证 Transition 信封。应用 ACL 不能 `CONFIG GET`，该合同由 `deploy/redis-domain-entrypoint.sh` 与部署测试强制。auth ACL 额外允许 `SCAN`/`ZSCORE`，仅用于信封完整性对账，仍禁止 `KEYS`/`FLUSH*`。
- 禁止公网入口；安全组只允许对应应用子网。传输层使用托管服务 TLS 与 CA 校验，证书到期在 30/14/7 天告警。
- 连接预算按 API/worker/beat/outbox 进程数核算，至少保留 20% 管理与切换余量。

## 监控与阻断阈值

### Phase 0 `isolated-standalone`

三个域分别采集可达性、连接数/拒绝连接、命令延迟 p95/p99、blocked clients、内存占用、
eviction、AOF rewrite/last write 错误、TLS 证书剩余天数和按域认证失败。任何域不得使用手机号、
用户名、batch_no 或异常原文作为标签。此模式没有 replica，不得伪造 replication lag、主从切换
次数或 Redis 备份年龄指标：

- 任一域不可达、eviction 非零、AOF 最近写失败或 TLS 过期/校验失败：critical；
- 连接或内存使用率超过 80%、p99 超过容量基线：warning，持续两个窗口升级 critical；
- broker 故障与 PostgreSQL Outbox backlog/dead 联判；auth 故障与 fail-closed 计数联判；control
  故障同时核对 PostgreSQL usage ledger 与 projection drift；
- 同 VM 采集不足以发现整机失联，必须另有 VMware/宿主外心跳告警并送达企微和公司邮件。

### `managed`（未来模式）

除上述业务指标外，三个独立托管端点还须分别采集复制状态、replication lag、主从切换次数和
托管快照年龄。复制中断为 critical；replication lag 超过内部 RPO 为 warning，持续两个窗口
升级 critical。只有提供商读回的三个实例/复制组 ID 和切换证据才可启用这些指标或声称 HA。

## 切换与恢复演练

### Phase 0 整 VM 恢复

1. 记录候选 commit、三个容器/ACL generation、TLS 证书代次、PostgreSQL 恢复点和演练人/复核人，
   不记录 secret、手机号或 Redis key。
2. 在隔离环境模拟整台生产 VM 丢失，而非只重启某一 Redis；从获批镜像、snapshot 绑定的
   recovery-crypto/backup-passphrase generation 和恢复时当前获批的 Redis/DB 等运行凭据建立
   三套空 Redis AOF 目录，并从 PostgreSQL 备份恢复事实源；不得复活整套已吊销旧凭据。
3. 验证 auth 在 Redis 不可用和新建期间保持 fail closed；broker 不丢 PostgreSQL Outbox，恢复后
   按稳定 event ID 回放；control 仅从 usage ledger 重建绝对投影且 drift 回到零。
4. 复核 TLS 主机名、关闭 default 用户、三域 ACL/key 前缀、危险命令拒绝、AOF 重启保留和
   `noeviction`，再记录平台数据 RPO、`platform_recovery_elapsed`、连接峰值、p99、blocked
   clients、eviction、Outbox 和 projection 差异。RPO>24h 或任一 fail-closed 失效即演练失败；
   该恢复耗时是业务回退 RTO 的输入和独立指标，不得冒充 business-RTO。

### `managed` 主从切换（未来模式）

1. 记录三个实例/复制组 ID、ACL 版本、托管快照对象、候选 commit 和双人复核，不记录 secret。
2. 分域制造主节点故障，确认稳定 endpoint 完成切换；并发验证 JWT 撤销、Outbox 发布、配额预留
   与回补，记录 replication lag、连接峰值、p99、blocked clients 和切换次数。
3. 从随机托管快照恢复到隔离实例，验证 ACL、default 用户、复制状态、key domain 和最小命令集。

候选镜像必须运行 `scripts/verify_redis_domains.sh`，实际验证三域凭据互不通用、跨域 key/危险命令被 ACL 拒绝、default 用户关闭及 AOF 重启保留数据。该脚本不能证明三域位于不同 VM、具备复制或能够承受共同宿主故障。托管服务的监控建设与主从/跨区切换验收不纳入 Phase 0；若未来切换到 `managed`，须按本节步骤完成独立变更并留存外部证据。Phase 0 的整 VM 恢复和三域隔离证据仍是生产首发门禁。

## 密码轮换

三个 ACL 密码独立轮换，禁止复用或跨域回退。

- `isolated-standalone`：取得维护窗口，保留旧 canonical generation，先在权威目录以同目录临时
  文件和 `rename` 替换对应 `0600` secret，再执行 `sms-compose rotate backend`，让目标 Redis
  ACL 与全部获准客户端在同一受控动作中重建。三域互斥登录、健康、Outbox、auth fail-closed 和
  control drift 探针全部通过后才能结束维护窗；失败时恢复同一域旧 generation 并重建，禁止
  用其他域密码临时顶替。当前没有在线双密码承诺，轮换允许在 12 小时 RTO 窗口内短暂停服。
- `managed`：先在托管平台创建同域新凭据并复核最小 ACL，再原子替换权威文件和重建客户端；
  健康及业务探针通过后吊销旧凭据。提供商不支持重叠凭据时必须采用获批停机方案。

## 降级与回滚

- auth：保持 fail closed；不得切到 control/broker，也不得绕过撤销检查。
- broker：dispatcher 持续把失败写回 PostgreSQL Outbox 重试状态；恢复后按稳定 event ID 发布。
- control：暂停需要新配额/频控判断的写路径；恢复后从 PostgreSQL usage ledger 重建并核对 drift。
- 代码回滚不得合并 Redis 域、重新启用 default 用户或恢复 `REDIS_URL`。若托管端点回滚，仍需三个独立实例和三个独立 secrets。

## 发送链路 control Redis 合同

control Redis 不可用时，发送准入（SendAdmissionGuard）失败关闭，返回 503
`DEPENDENCY_UNAVAILABLE`；查询与已完成幂等重放不探测 broker，也不得 fail-open。
broker 故障只由 Outbox 是否排空推断，API 不得持有 broker secret。

投影重建所有权由 PostgreSQL `pg_try_advisory_lock` 持有全局 `usage:projection:rebuild` 锁；所有活跃投影写入先取同名
共享事务锁，锁冲突失败关闭，避免在分页游标后提交遗漏维度。Redis
`usage:projection:rebuilding` 作为跨日的 300 秒可见屏障，每页推进时按 Owner token 续期。
重建按稳定维度游标分页并限制 Redis 命令行数和字节；全部页和审计成功后才原子发布
ready 并释放屏障。普通投影写入不发布 ready，中间失败保持失败关闭。并发实例只有一个 Owner，
其余返回 `USAGE_PROJECTION_UNAVAILABLE`。ready marker 只在投影完整后发布。

### 分域 RPO/RTO（Phase 0 isolated-standalone）

| 域 | 权威事实 | 业务 RTO | 故障语义 |
|---|---|---|---|
| control | PostgreSQL usage ledger | ≤12h | 新发送 fail closed；恢复后重建投影 |
| auth | PostgreSQL 会话投影 | ≤12h | 登录/JWT/step-up fail closed |
| broker | PostgreSQL Outbox | ≤12h | 已受理事件不丢，恢复后按稳定 ID 回放 |

### 演练证据包（无 Secret）

必含：时间线、`platform_recovery_elapsed`、RPO 结论、Outbox backlog、
projection drift、admission state、重建 Owner 数量。禁止 secret、手机号、
API Key、短信正文。

Celery 默认不存储或订阅任务结果（`task_ignore_result=true`）；调度与执行状态仍以
PostgreSQL/job_run/Outbox 为准。beat 不因发送周期任务而获得结果键或订阅权限。


### 无远程控制的发布健康验证

职责隔离启用后，发布验收不再使用 `celery inspect ping/active_queues`，也不得为了
通过健康检查而开放 pidbox、远程控制或跨职责 ACL。宿主发布控制器逐一进入既有四个
worker 容器，使用各自凭据向其固定队列发送无业务副作用的 `app.tasks.worker_probe`。
响应必须来自实际消费任务进程，并匹配随机挑战、容器主机名及唯一消费队列、exchange、
routing key；探测前后继续核验容器身份、镜像和健康状态。未消费、超时、错误队列或
响应绑定不符均不能发布成功，仍走原有回滚/人工恢复状态机。

探测不读取或修改业务数据库，不调用厂商，不使用 Celery 结果订阅；响应仅包含固定运行
元数据及随机挑战，使用本职责 `result:<role>:` 命名空间，30 秒过期，并在客户端退出时
清理。它是发布时的消费可用性验证，不替代日常任务心跳和外部监控。

## D132 三域维护与恢复

首次启用管理 Socket 需要独立维护窗 R。三个实例各有独立的只在容器内可见的
`/run/redis/admin.sock`（0600）。仅宿主准备器组合三域高熵文件生成按域隔离的
激活凭据，存放在 `current/maintenance` 下，禁止作为 Compose secret 或环境变量传入常驻容器。
Redis 只挂载该域的验证摘要。受锁的维护进程经标准输入将激活凭据交给
`redis-acl-apply active` 或 `redis-acl-apply rollback`，仅向本机 Socket 认证。
激活用户只可执行 ACL LOAD。工具备份生效文件，建立单次维护身份，原子替换
`/run/redis/users.acl` 并热载，再验证临时身份已失效。校验失败时恢复原件并复载。
若发现遗留 `.acl-lock` 或无法证实恢复，应保持通道关闭，复核实际 ACL、文件与在役代次，
不能凭上次退出码继续。维护账号不得用于常驻健康检查。

仅 dispatcher 可写 channel 队列与 binding。消费者只读队列与 binding，只能管理自己的未确认和
结果键。beat 仍仅有旧四队列的生产权。回切时实例启动模式与活动 ACL 均要设为
`rollback`，保持禁止登录的 default 回放权限，直至归档与安全重写已核准完成。
任何新增键已落 AOF 后不得退回缺少回放规则的旧 Redis 镜像。托管 Redis 由获批管理面提供同等隔离。

控制域重启后即便 `ch_script:v1` 正确，脚本缓存仍可能为空。worker 遇到 NOSCRIPT、标记失配、
响应异常或整个控制步骤超 200ms 均停止新增外呼。由专职 loader 先设置重建标记并加载固定脚本，
控制身份根据 PostgreSQL 最近 60 秒的尝试重建滑窗，仅重建成功后发布并复核脚本标识。
三个域使用 `scripts/verify_redis_domains.sh` 在无外网的一次性实例复核热载、拒绝矩阵与 AOF。
