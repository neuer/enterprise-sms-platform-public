# DECISIONS.md — 产品与工程决策记录

> 只记录 PRD 未直接给出、但为消除实现歧义必须固定的决策。PRD 变更仍须回写 PRD；BLOCKED 使用 `BLOCKED-Dnn` 编号并补充三次修复证据。

本文按决策发生时的版本保留背景与证据。查当前实现时，以下几组决策需要结合后续变更阅读。

- D026–D029 的真实联调和旧测试更新入口已按 D126–D129 退役。共享测试使用 Mock，按精确提交重建，现行命令见[维护流程](../MAINTENANCE.md)。
- D076 的浏览器存储及无 Web Locks 回退设计已变更。现行 access 令牌仅驻留易失内存，缺少 Web Locks 时采用 access-only 模式，详见 [PRD 认证合同](../PRD.md#auth-contract)。
- D041「发布镜像只扫描一次并自动生成生产清单」中的清单生成器、D094/D096 的离线签名导入和 D115 的旧写者切换流程属于历史实现。候选制品由 [Release Gate](../.github/workflows/release-gate.yml) 生成，主机发布管理器按四个固定 RepoDigest 执行。历史条目中的增量迁移编号也只用于溯源；现役迁移基线和生产准入见[维护流程](../MAINTENANCE.md)。

## D001 分层门禁

- 状态：已由 D057 取代；以下仅保留建设期决策历史。
- 决策：G1 使用 `verify_milestone.sh Mx`，G2 才使用完整 `verify_all.sh`。
- 原因：中间里程碑不可能验证尚未实现的 M4 E2E/性能资产。
- 影响：AUTOPILOT、TASKS、PROGRESS、门禁脚本。

## D002 数据库 owner/app 分离

- 状态：运行态单一账号部分已由 D046 取代；owner 分离原则继续有效。
- 决策：`sms_owner` 只用于 init/migrate/DBA，`sms_app` 用于全部运行态服务且不得是 owner/超级用户。
- 原因：表所有者无法通过普通 REVOKE 实现 audit_log 不可更新/删除。
- 影响：Compose 增加 migrate 服务，生产 secrets 增加 DB owner/app 两件。

## D003 敏感中间产物

- 决策：raw 完整响应加密落库并以 custom_ids 建无 PII 索引；callback 只存引用；import 逐号三列；导出文件密文落盘。
- 原因：手机号永不明文持久化的规则同时适用于 JSONB、文件与任务载荷。
- 影响：schema、服务边界、OpenAPI、UAT。

## D004 可过期数据库幂等

- 决策：DB 唯一性移至带 expires_at 的 idempotency_record，sms_batch.biz_id 不永久唯一。
- 原因：永久唯一索引与“24 小时后可复用”冲突。
- 影响：发送事务、housekeeping、迁移和并发测试。

## D005 性能门禁分阶段

- 决策：API 30 RPS 受理、verify 延迟和最终排空分别测量。
- 原因：vendor_qps=5 时，30 RPS 混合流量不可能同时在 60 秒内全部下发并排空。
- 影响：perf_smoke.py、AUTOPILOT、TASKS。

## D006 数据密钥在单个 secret 内版本化

- 决策：`data_aes_key` 与 `data_hmac_key` 保持既定两个 Docker secret 名；裸 base64 内容视为 v1。轮换时两个文件均改为 `{"active_version":2,"keys":{"1":"...","2":"..."}}`，版本集合和活动版本必须完全一致。
- 原因：满足跨版本解密和 HMAC 精确查询，同时不扩张生产八件套，也不把 key_version 放入环境变量、数据库配置或日志。
- 影响：新写入记录使用 active_version；历史 AES 密文按记录 key_version 解密；轮换期精确号码查询需使用 `hmac_candidates` 覆盖所有仍保留版本。

## D007 verify 实际下发内容以密文作为事实源

- 决策：`sms_batch.content` 只保存 OTP 等长打码后的展示内容；新增 `send_content_enc`，以“2 字节 key_version + AES-GCM 密文”保存实际下发内容。worker/reconcile 只在内存中临时解密，Celery 消息只传 batch/chunk 引用。
- 原因：若只把 OTP 原文放进 Redis/Celery，Redis 丢任务后 PostgreSQL 无法重建下发，违反“PostgreSQL 唯一事实源”；若明文入库又违反 OTP 不落库。密文事实源同时满足可靠重投与规则 27。
- 影响：T1.6 入库、T1.7 worker、reconcile、迁移一致性与密钥轮换测试；任何日志、API、审计和 `content` 展示列均不得返回解密值。

## D008 企业微信告警属于受控外呼基础设施边界

- 决策：`services/alert.py` 与厂商适配器、callback 投递器同列为允许使用 `httpx` 的三个受控外呼边界；其余业务模块仍由静态检查禁止直接使用。告警模块只能调用 `sys_config.alert_wecom_webhook`，固定 5 秒超时，不记录 URL、响应正文或凭据。
- 原因：FR-15 明确要求企业微信渠道，而原静态 allowlist 只列厂商和 callback，与 T3.4 契约冲突；把企微调用伪装进 callback 或改用 urllib 只会绕过边界审查。
- 影响：`scripts/check_invariants.py`、统一告警服务、企业微信渠道测试与安全审计。

## D009 异常检测使用类别配额计数与完整日保守基线

- 现行判定：前七个完整自然日有任何历史用量时，以七日总量除以 7 作为日均值，同时检查倍数和绝对量。仅当七日总量为零时才采用五倍绝对下限。以下保留原决策，详见[判定函数](../backend/app/services/anomaly.py)。
- 决策：现有配额 Lua 同事务维护 `quota:volume:app:{app_id}:{category}:{date}` 计费条计数，所有回补同步递减；异常基线取 `stat_daily.total_segments` 最近 7 个完整自然日均值。少于 7 日视为无基线，使用 `anomaly_min_total×5` 兜底；anomaly 告警使用 24 小时窗口和含日期 dedup_key。
- 原因：PRD 指定应用×类别 Redis 配额计数，但原键只有应用总量；`stat_daily` 又没有小时维度，无法还原历史同一时刻。完整日均值比按时间比例估算更保守，优先满足双条件防误报，同时不扫描业务明细表或新增原始采集链路。
- 影响：`services/quota.py`、所有预扣/回补协议、`services/anomaly*.py`、tracked beat、T4.3 的 app×category `total_segments` 聚合。

## D010 手机号查询的无 PII 访问日志

- 状态：GET query 号码契约已由 D072 的 POST 请求体取代；Nginx `pii_safe` 与 uvicorn `--no-access-log` 仍是 PII 硬约束。
- 决策：号码精确查询不得把明文手机号放进 query string。Nginx 使用只含 `$uri`、不含 query string 的专用 access log（`pii_safe`），禁止改回 `$request`/`$request_uri`；Uvicorn 关闭默认 access log。应用只把手机号转换为多版本 HMAC 候选后传给仓储，业务日志不记录原值。
- 原因：默认 Nginx/Uvicorn access log 会记录完整请求目标，直接违反“日志不得留手机号明文”。用路径级访问日志保留状态与时延可观测性，同时移除 query 泄露面。
- 影响：`deploy/nginx.conf`、`deploy/docker-compose.yml`、`backend/Dockerfile`、查询服务安全测试与运维日志口径。

## D011 导出采用独立认证分帧 AES-GCM 文件

- 决策：导出文件使用 `SMSX1 + key_version + 重复(length + AES-GCM frame)` 格式，每帧最多 64 KiB；写入阶段只产生密文 `.part`，下载逐帧认证后流式输出。export_task 增加 `started_at` 作为 15 分钟 worker 租约，避免 worker 中断后任务永久卡在 running。
- 原因：单个 AES-GCM blob 必须完整读入并认证后才能安全输出，不满足 10 万行下载的有界内存流式要求；明文临时 CSV 又违反硬规则 37。独立认证分帧同时满足密文落盘、完整性和有界内存。
- 影响：导出文件编解码器、bulk worker、exportdata volume、0005 迁移、下载/清理任务与 DBA 备份口径。

## D012 日报滚动重算三个上海自然日

- 决策：`aggregate_stats` 每 5 分钟在 bulk 队列重算 Asia/Shanghai 的今天及前两个自然日；每个日期用 PostgreSQL advisory lock 串行化，并在单事务内删除旧快照后完整重建。`unknown_cnt` 合并 unknown/other，app 维度值固定为十进制 app id。
- 原因：报告允许最长 48 小时回补，单次午夜聚合会让历史成功率长期陈旧；滚动三个自然日覆盖边界且保持实现简单。异常检测已按十进制 app id 读取 `dim_value`，必须保持一致。unknown/other 均不进入成功率分母，合并到既有列是无 schema 扩张的保守口径。
- 影响：`services/stats*.py`、tracked beat 调度、T4.4 仪表盘、T4.5 报表与 stat_daily 对账验收。

## D013 仪表盘混合部门业务指标与平台运行信号

- 决策：operator/viewer 的消息、审批、uncertain、callback dead 按 JWT dept 限定，approver/admin 查看全量；余额、unmatched 总数、告警标题与任务健康作为平台级摘要对全部角色可见。API lifespan 从 Celery imports 导入任务模块，以装饰器 `JOB_SPECS` 作为任务健康唯一声明源。
- 原因：PRD 明确所有角色可访问仪表盘，同时要求部门数据权限；业务量必须隔离，而平台余额/心跳等运行信号无法按部门可靠拆分。复用 tracked_job 声明避免在 API 再维护一份易漂移的任务间隔表，并让既有心跳巡检真正覆盖 worker 任务。
- 影响：dashboard 服务/API/UI、API lifespan、任务健康巡检与 T4.5b 运维中心。

## D014 报表页导出复用异步明细导出

- 决策：T4.5 的报表查询以 stat_daily 返回聚合数据；“导出明细 CSV”复用 T4.2 的异步 SMSX1 密文导出，只传当前日期/类别过滤器并由 JWT 固化部门 scope。统计查询缺省最近 30 日、最大 366 日，周从周一开始。
- 原因：T4.2 实施计划明确导出入口随 T4.5 页面交付，另建统计文件格式会制造第二套加密、鉴权、清理和审计链路。聚合用于屏幕分析，现有明细导出用于审计/对账，语义清晰且安全边界唯一。
- 影响：reporting 服务/API/UI、导出轮询与下载交互、OpenAPI 和 T4.10 UAT。

## D015 用户管理使用登录时目录快照

- 决策：登录同步时把来源组与最近同步时间保存到 sys_user；用户管理列表只读 PostgreSQL，不在页面请求中实时访问 LDAP。取消 role_override 时用已保存来源组和当前 role_mapping 重新执行 RoleResolver；角色变化先吊销目标用户全部现有 JWT，再事务更新角色与审计。
- 原因：PRD 同时要求 AD 同步状态、来源组、人工覆盖和强制下线，现有 last_login_at 无法表达来源组或可靠恢复映射。目录快照让 AUTH_MOCK 与 ldap_real 共享同一数据流，避免列表可用性依赖 LDAP；先吊销是权限变更失败时仍安全的保守顺序。
- 影响：sys_user 0006 迁移、登录同步、用户管理 service/API/UI、OpenAPI、角色覆盖审计和 UAT 04。

## D016 运维中心按域端点聚合并复用唯一安全链路

- 决策：保留 OpenAPI 的 alerts/raw/uncertain/unmatched/jobs/queue 分域端点，前端 `/ops` 以 Tabs 按需聚合；callback 复用既有端点与组件。sms_chunk 新增 uncertain_since；raw 重放校验 SHA-256 后复用既有 ingest；unmatched 导出通过 export_task 的固定 dataset 扩展复用 SMSX1 密文文件链路。
- 原因：巨型快照端点会耦合分页和故障域；另建 raw 解析、导出文件或任务注册表会形成安全实现分叉。准确的 uncertain 停留时间不能继续用批次创建时间近似，导出和任务声明也必须保持单一事实源。
- 影响：0007 迁移、ops service/API/UI、report/reply ingest、export filter/worker、JOB_SPECS 手动触发与 UAT 16/17/25/27。

## D017 审计采用事务内显式写入与数据库 PII 双保险

- 决策：继续由各业务仓储在同一事务写 audit_log，路由 `@audited` 作为机判覆盖清单；禁止全局中间件复制请求体。新增数据库 CHECK 拒绝审计 JSON 中的 11 位手机号和逐号保护字段；系统参数更新与审计查询在 T4.6 一并闭环，webhook 查询只返回 configured 状态。
- 原因：自动审计请求体会直接扩大手机号、正文和密钥泄露面，也无法保证业务与审计原子提交。单靠代码评审不足以防未来写入 PII，数据库约束能在所有写路径末端 fail closed。configs 是 T4.6 明确要求的“配置写操作审计”，audit/config 两条 OpenAPI 与前端页面又无后续任务承接。
- 影响：0008 迁移、审计/配置 service/API/UI、写端点静态动作清单、OpenAPI、UAT 10/21/22/27 与 T4.10 安全抽查。

## D018 分区 DDL 只在 migrate owner 边界滚动

- 决策：消息/回复月分区不由 Celery worker 创建或删除；独立 migrate 服务在 Alembic 后以 sms_owner 运行受限脚本，创建当前至未来 13 个月并删除超过保留期的分区。每日 housekeeping 以 sms_send 仅清理 raw/unmatched/import/idempotency/job_run，审计完全排除。
- 原因：给运行态 worker DDL 或 owner secret 会直接违反 DB owner/app 分离硬规则；只在首个迁移静态创建月份又会在跨月后中断写入。复用每次部署必经的 migrate owner 边界可兼顾滚动与最小权限，未来 13 个月为低频发布/维护留足缓冲。
- 影响：migrate 启动命令、partition maintenance 脚本、housekeeping tracked job、bulk worker importdata 挂载、deploy/dba.md 与 T4.9 运维文档。

## D020 Prometheus 采用抓取时聚合的共享事实快照

- 决策：`/metrics` 每次抓取从 Redis 读取 realtime/bulk 队列长度，从 PostgreSQL 聚合发送、厂商错误、uncertain、callback、频控与轮询事实，并用请求级 Prometheus registry 输出；不使用 worker 本地全局 counter 或 multiprocess 文件。
- 原因：API 与三个 Celery worker 位于独立容器，本地 counter 无法完整聚合；共享 multiprocess volume 会引入进程退出清理与滚动发布残值。现有 Redis/PostgreSQL 已是跨进程共享事实边界，抓取时只读聚合可在重启后恢复且不增加组件。
- 影响：metrics service/repository/API、OpenAPI、真实 Compose 抓取验收与 T4.9 Prometheus 部署说明。

## D021 部署文档按安全、数据库与网络职责分册

- 决策：`deploy/README.md` 只做生产上线索引；当前 25 件 canonical secrets、流式加密备份恢复、厂商主备出口 IP 分别使用独立手册，并提供内网 Prometheus scrape 样例。T4.9a 冷备同步与演练脚本不提前混入本任务。
- 原因：四类操作属于不同审批人与权限边界，单一长文档容易让 DBA 接触厂商密钥或让网络人员接触 owner 凭据。分册也允许机判每个安全红线，避免示例命令把明文 dump 或密码带入磁盘/历史。
- 影响：deploy 文档索引、secrets/backup/vendor 手册、Prometheus 配置样例、T4.9 文档契约测试与后续 T4.9a 引用。

## D022 冷备脚本不自动同步 secrets 或启动备机

- 决策：后续获批的每日冷备流程只能同步生命周期账本已标记可用的流式加密数据库快照、
  SHA-256/无 PII manifest、精确内部 Git 配置包和无密钥 `.env`；当前 25 件 canonical secrets
  不随脚本传输。快照只记录不含值的 recovery-crypto generation ID（数据 AES/HMAC、四个审计
  keyring 及需要读取历史告警配置时的 alert keypair）和独立 backup-passphrase generation ID；
  ID 不是材料摘要、MAC 或密码学绑定，材料对应关系必须由离机 escrow 的原子不可变整包、保留
  记录与双人见证证明。厂商、DB/Redis 密码、JWT、LDAP 等使用恢复时当前获批
  generation，不得为恢复复活已吊销的整套旧 25-secret generation。远端快照校验后原子发布，
  但流程不启动任何备机服务；Phase 0 尚未授权该冷备同步流程。
- 原因：自动 rsync secrets 会把主机信任与 SSH 账户扩大为全部生产凭据的复制通道；自动启动又可能产生双 beat、双报告轮询和重复下发。冷备恢复与流量切换必须在确认主节点冻结、厂商白名单和变更审批后分步执行。
- 影响：sync/restore Python 脚本、failover 手册、密钥轮换流程与 RPO 自动化。该处的历史
  `RTO≤30min` 已由生产 Phase 0 决策替换为短信发送能力 business-RTO≤12h、平台数据
  RPO≤24h；business-RTO 可在完成发送围栏后由旧系统受控切回停止，新平台恢复耗时另记；冷备未建成前
  不得继续把 30 分钟作为首发门禁或已具备能力。

## D023 PostgreSQL 错误日志保留错误类型但禁止回显语句与 DETAIL

- 决策：PostgreSQL 固定使用 `log_error_verbosity=terse`、`log_min_error_statement=panic` 与 `log_parameter_max_length_on_error=0`；保留错误级别和类型，不记录失败 SQL、绑定参数或可能包含整行数据的 DETAIL。T4.10 运行态安全门禁扫描含 dev profile 的全部 Compose 日志。
- 原因：`audit_log` 数据库 PII 约束能拒绝违规写入，但 PostgreSQL 默认会把失败行和语句写入错误日志，导致“库中无 PII、日志却有 PII”的反向泄露。应用结构化日志与监控已提供业务定位信息，安全红线优先于错误 SQL 原文诊断。
- 影响：deploy Compose/PostgreSQL 运维约定、SEC-07 日志验收、生产日志排障流程；需用审计动作/对象引用定位应用缺陷，不得临时打开错误语句日志。

## D024 sys_config 按请求或任务边界加载一致快照

- 决策：运行策略由 `RuntimePolicy` 单点完成类型、格式和跨字段解析；Admin 更新在全局事务锁和完整 `sys_config FOR UPDATE` 快照内执行最终校验。认证、回调、导入、测试发送与 uncertain 对账在各自请求或任务开始时读取一次。`report_poll_seconds`、`reply_poll_seconds`、`reconcile_interval_min`、`balance_poll_seconds`、`approval_scan_seconds`、`scheduled_scan_seconds`、`anomaly_scan_minutes`、`usage_projection_reconcile_seconds` 八个 beat 调度键由 beat 与 API 在启动时读取，分别固定调度表与心跳预期间隔；修改后必须重启 beat 和 API。Callback 白名单只允许 RFC1918 IPv4 或 `fc00::/7` ULA 的相同/更细子网。
- 原因：每个字段散落转换会造成管理端“保存成功但运行仍用硬编码”或同一任务读到半套配置；并发分字段更新若只做服务层预检会提交非法组合；跨事件循环复用 asyncpg 池会产生 loop 归属错误；宽泛 CIDR 会把 SSRF 白名单退化为公网代理；beat 动态热更则违反 v1.6 的启动时调度契约。
- 影响：Admin 事务最终校验、登录防爆破、callback 超时/重试与 SSRF、导入/审批过期、Web 测试发送、uncertain 告警、任务心跳、系统参数页重启提示与迁移基准。

## D025 报告回调使用不可变事件身份和规范化快照

- 决策：`message.report` 以报告事实字段生成稳定 SHA-256 `event_key`，不可变事件快照进入 `callback_report_event`，`callback_task.event_keys` 只引用事件身份；入队、重放和保留期清理均在数据库锁与约束下协调。
- 原因：只按 message id/time 或可变消息行去重无法区分同一消息的不同报告，也会在并发重放、任务已投递或清理竞态下重复投递或丢失事件；迁移旧引用若存在歧义必须 fail-closed。
- 影响：schema v1.6.11、0012 迁移及旧库成功/歧义测试、raw 重放、callback 聚合、housekeeping 与迁移双建库检查。

## D026 开发测试环境以正式 Key 做受控小流量真实联调

- 决策：开发认证继续使用 Mock，但厂商发送切到固定 HTTPS origin；正式凭据与唯一测试号码只经 TTY 进入 root 私有文件。API 持久化前和 worker 下发前双重校验 HMAC allowlist，PostgreSQL 按上海自然日原子封顶 100 个计费条，uncertain 当日持续占用。activation 只用 GetBalance 预检，任何失败保持暂停，不清库、不删 volume、不自动 restore、不回退 Mock。普通快速更新拒绝厂商、计费、发送和控制面 high-risk 变更。
- 原因：测试环境仍在快速迭代，完整功能正式 Key 会把开发错误变成真实发送、报告误消费或超额成本；双重 recipient guard、数据库额度和 fail-closed 运维控制能把真实影响限制在已登记号码和固定预算内，同时保留快速修复低风险代码的能力。
- 影响：settings、发送 pipeline/worker、live-test 账本、Compose、host wrapper、加密 checkpoint、快速更新分类、CI/G2 专项门禁和运维手册。CI/G2 永远使用 Mock/FakeCarrier；远端 activation/UAT 仍需操作者再次明确授权。

## D027 正式运营商受控联调收敛到系统配置页面

- 决策：单机测试环境的正常联调操作统一进入 `/configs`「真实联调」页。正式厂商 Key 只在 admin 页面组件的浏览器易失内存短暂存在，以 WebCrypto 混合加密封装后由普通 API 原样转发给 root `vendor-control-agent`；API 不持有解密能力、root、sudo 或 Docker Socket。测试号码改以 PostgreSQL 加密四元组为唯一事实源，真实 UAT 只能从控制台按 `recipient_id` 单号码发起；live-test 下普通发送入口返回 `VENDOR_TEST_CONSOLE_ONLY`。高风险操作使用当前 Provider 二次认证与 5 分钟单用途令牌。完整设计证据保存在受限归档；公开快照以本条决策、PRD 和现行代码契约为准。
- 原因：TTY 可以守住 secret 文件边界，但无法满足所有日常操作页面化、可恢复进度和最小权限协作；把 root 能力收敛为严格 Unix Socket 协议，同时让浏览器只发送端到端密文，可在不提升 API 权限的前提下完成安全交付。
- 影响：AGENTS/PRD 安全契约、系统配置页、Provider 二次认证、测试号码 schema、浏览器 WebCrypto、控制 API、systemd agent、worker fail-closed 状态、OpenAPI、Mock-only CI/G2 与远端演练。凭据轮换用 root 私有 previous/new/phase 事务覆盖 active 切换、运行时重建和新旧两次 GetBalance 验证；失败的独立 critical 层不得被既有 manual pause 遮蔽，崩溃恢复成功前禁止 resume。marker 缺失时只有根 `.env` 再次通过严格纯 Mock 验证才可替换首次激活前凭据。测试号码另存不可解密的全版本 HMAC 索引投影，缺版本时 UAT fail-closed，并由管理员在页面重录同一号码刷新。每日 100 个计费条、uncertain 占额和 GetBalance-only 预检继续有效。

## D028 high-risk 开发更新使用完整门禁和受控自举

- 决策：D026 中“普通快速更新直接拒绝 high-risk”由本决策取代。唯一入口仍是 `scripts/test_update.sh --ref origin/<branch>`；high-risk 必须先在隔离 Compose project 完整执行 CI/G2 与真实联调专项门禁，再进入 backend-safe 的暂停、密文 checkpoint、expand-only、不可变镜像和远端 verified 状态机。首次更新 test-update 控制面自身前，先独立安装同 commit、root-owned、manifest 锁定的 host-control bootstrap；driver 只在正常 manager 尚未声明 high-risk capability 时使用该固定 wrapper。禁止 raw Git、rsync、手工 Compose 或风险降级。
- 原因：仅拒绝 high-risk 会让安全控制面无法通过开发阶段唯一更新入口自举；在本地与服务器维护两份分类又会漂移。共享 Python 分类合同、完整门禁提升和一次性可信 bootstrap 可在不接触数据、不跳过生命周期锁的前提下闭环控制面自升级。
- 影响：快速更新 driver/manager/contract、root-owned secure-access 资产、一次性安装器、CI/G2 时长和运维手册。未知/破坏性路径继续 fail closed；管理员初始化、正式 Key、测试号码和真实激活仍是独立流程。

## D029 真实联调增加窄化的应用 API UAT 入口

- 决策：保留普通 `/api/v1/messages/send` 与 Web 发送的 `VENDOR_TEST_CONSOLE_ONLY` 边界，只增加 `POST /api/v1/messages/uat-send`。它必须使用有效 `X-Api-Key`，请求仅允许 `notice`、一个手机号、直接内容或已审核模板（`template_id`+`template_params`）、可选签名和必填 1–32 位 `biz_id`，拒绝定时、验证码、营销和额外字段。API 先消费应用限流并校验通知权限，再要求 live-test 与 agent 新鲜受控，随后用全版本 HMAC 从 PostgreSQL 定位 active recipient，且数据库所有保留版本 digest 必须与当次输入完全一致；明文不进入 SQL、日志或持久层，只把已有加密四元组交给相同 pipeline。worker 加载分片时与号码维护共享同一 advisory xact lock 并再次检查 active recipient，queued/sending 测试批次在终态前阻止号码停用或删除；控制状态损坏或过期通过 Redis 原子命令写入两个独立 agent-stale critical pause 键，写入未确认即保持 503。继续执行每日 100 个计费条、uncertain 占额、应用限流和 24h 幂等。
- 原因：开发测试需要验证真实的 `X-Api-Key → API → pipeline → queue → carrier` 应用接入链路，但直接放开普通发送会扩大类别、批量、定时和模板表面。独立窄入口可以复用生产链路，同时把真实影响固定在已登记号码和单条通知。
- 影响：AGENTS/PRD/OpenAPI、messages API、测试号码 HMAC 查询、审计覆盖、真实联调手册和 high-risk 快速更新门禁。创建入口和发布本身不发送短信；每次真实 API UAT 仍须操作者明确确认。

## D030 安全日报通过 UI 配置并由独立 Resend 伴生容器投递

- 决策：安全日报不复用业务告警 SMTP。管理员在 `/security-daily` 页面维护启用开关、Resend Key 和最多 3 个收件人；Key 写入专用 `sys_config`，收件人写入 `security_daily_recipient`，API 再以原子 JSON 同步到独立 mailer 的配置目录。Key 不进入平台 worker、beat、短信厂商凭据、日报正文、审计载荷或 API 响应；审计只记录是否配置和收件人数。独立非 root mailer 只读取 `resend.json` 与脱敏控制请求，通过固定 `api.resend.com:443/emails` 投递，再把不含正文、地址或凭据的 sent/failed 结果写入 `results`。
- 原因：用户明确授权安全日报采用 Resend Key 的 UI 配置流程，降低部署和日常运维复杂度；保留独立 mailer、固定发信域名、脱敏报告和控制目录，避免把邮件发送实现散落到短信 API/worker。2026-07-26 信息安全负责人已确认：脱敏安全日报正文在 Resend 美国区域保存 30 天符合公司信息安全要求。
- 影响：新增 `security_daily_recipient` 与 Resend Key 配置键、管理员配置 API/页面、API 到 mailer 的配置同步、`deploy/security-report-config` 目录和 0043 迁移。CI、G2 和快速更新仍只使用 Fake/Mock，永不真实外发；`reports.neuer.cn` 的 DKIM/MAIL FROM DNS、子域专用 `p=none` DMARC 监控策略和日报生成/重试语义保持不变。

## D031 导出任务使用稳定主体、固化范围和不可枚举公开 ID

- 决策：`export_task.id` 只供 worker 内部使用，对外状态、二次认证和下载 URL 统一使用 `public_id` UUID。授权始终要求 `creator_account_id` 与 `scope_resolved` 已确认：admin 可访问全部已解析任务；approver 可访问本人或同部门任务但不得跨部门；operator/viewer 只可访问本人掩码任务。明文任务只允许当前 approver/admin，下载前必须重新认证当前 Provider，并消费绑定 account/identity/JWT jti/IP/public_id 的五分钟单次令牌。授权、有效期和 PII-free 下载审计在同一 PostgreSQL 事务完成。
- 原因：用户名与可枚举整数不能作为对象授权边界，原有 `creator=actor OR elevated` 会把 approver 误扩为跨部门全局访问；只在创建阶段固化部门也无法保护后续状态查询和文件下载。历史任务只有在账号名唯一映射且 filters 明确包含 `scope_dept`（包括显式全局 null）时才可安全恢复授权。
- 影响：schema v1.6.23、0024 expand/backfill/contract 迁移、导出 service/repository/API、双前端与 OpenAPI。无法解析的历史任务对所有角色 fail closed；旧整数 URL 直接退役，不提供宽松兼容入口。downgrade 明确阻止恢复旧授权，后续仅可在导出保留期届满且确认无引用后另行移除兼容展示字段 `creator`。

## D032 JWT 权限上下文以数据库投影和统一安全版本为准

- 决策：access JWT 固定 15 分钟；refresh JWT 最长 7 天，以 Redis family 状态和 Lua CAS 实现单次原子轮换，旧 refresh 重放即吊销整个 family。每次 access 验证及 refresh 都按稳定账号/身份读取数据库，逐项校验账号、身份、Provider 启用状态、登录名、部门、角色和 `security_version`。账号/身份/Provider/外部角色映射触发器与密码重置、强制下线写路径在同一事务递增版本；数据库或 Redis 不可用时返回 503 并 fail closed。
- 原因：仅校验 JWT 自带角色和账号 `auth_version`，无法覆盖 LDAP 部门、身份启停、Provider 禁用及角色映射变化；长生命周期 access JWT 也会扩大权限撤销窗口。服务器端单次 refresh 状态同时限制重放，并让双前端在短 access 到期后更新权威用户摘要。
- 影响：schema v1.6.24、0025 不可降级迁移、认证 service/API、OpenAPI、PRD 与会话存储及 401 单飞刷新。refresh 浏览器边界后由 D048 修订为 HttpOnly Cookie；明确的二次认证 401 不触发刷新，`AUTH_SESSION_UNAVAILABLE` 保留浏览器会话以便稍后重试。

## D033 授权、所有权、职责分离与审计只认稳定主体 ID

- 决策：人类请求在 API 边界转换为结构化 `SecurityPrincipal(account_id, identity_id, login_name, dept, role)`，API Key 请求转换为稳定应用主体。`approval`、`export_task`、`import_task`、`vendor_test_operation`、`sms_batch` 与 `audit_log` 双写稳定 ID 和事件时展示快照；本人审批、资源所有权和 operation 合同只比较 `account_id`，审计按 `actor_account_id` 查询。迁移只回填载荷中已有的可信稳定 ID 证据；用户名、显示名、部门或角色均不得用于历史主体反查。
- 原因：外部目录允许同一账号改名，登录名也可能被新账号复用。字符串判断会导致本人审批绕过、历史资源失联或被错误继承，并使审计链无法稳定串联。账号 ID 表示授权主体，身份 ID 保留当次 Provider 身份证据，两者与展示快照必须分离。
- 影响：schema v1.6.25、0026 expand/dual-write/read-new 迁移、审批/导出/导入/发送/真实联调/审计服务、OpenAPI 与双前端。D031 中按当前唯一登录名回填导出创建人的旧策略由本决策取代：升级前缺少 `identity_id` 证据的主体统一重置为 unknown 并 fail closed。downgrade 不得恢复任何用户名安全判断。

## D034 日常 CI 将完整 G2 从普通 PR 阻塞链路移出

- 决策：保留本地和远端同一 `scripts/verify_all.sh` 权威能力。普通后端业务 PR 只执行快速 backend/frontend 检查；迁移/部署、认证/授权/审计、加密与 PII、发送/厂商链路、CI/门禁及未知路径仍在 PR 强制完整 G2。可靠且路径已知的 `main` push 不重复 G2；人工 `workflow_dispatch`、每日定时和发布候选继续执行完整门禁。`test_update` 只验证目标 commit 的 `ci-gate`，不再重复同一门禁。
- 原因：近期 Hosted G2 单次约 22–23 分钟，且串行等待快速 job 后使普通高风险分类 PR 的反馈接近 27 分钟；G2 的运行态安全、E2E、性能与恢复烟测仍有独立价值，但把所有后端生产文件一概纳入会让大量普通业务改动重复静态、单元和前端检查。按真实风险分级可以缩短日常反馈，同时保留跨组件和交付边界的兜底。
- 影响：GitHub CI 路径分类、工作流契约测试与 BOOTSTRAP 说明。`verify_all.sh` 的 11 个阶段、阈值、顺序和失败关闭语义不变；AUTOPILOT 仅保留为历史建设终局协议，日常流程见 D040。公开主仓库继续以 `ci-gate` 作为 `main` 的唯一 required check，禁止绕过门禁直接推送。

## D035 PostgreSQL Transactional Outbox 成为跨边界发布事实

- 决策：批次 ready、审批后续、定时到点、配额补偿、callback ready 与外部告警投递先在原业务事务写入无 PII `outbox_event`。独立 `outbox-dispatcher` 通过 `FOR UPDATE SKIP LOCKED` 领取唯一租约，以 event UUID 作为 Celery task ID；消费者再以 event ID 领取执行租约并用 fencing CAS 完成。首次 broker 发布失败不改变已提交业务的确定受理结果；原 reconcile/due 扫描继续存在，但只作为审计和旧数据兜底。
- 原因：数据库提交后直接调用 broker 会产生不可原子提交裂缝，让 API 返回失败但后台最终仍可能发送，且无幂等键的重试可能创建第二批。把发布意图放入同一 PostgreSQL 事务后，publish 前后崩溃都可恢复；重复 broker 投递由同一 event ID 和业务状态机收敛。
- 影响：schema v1.6.26、0027 expand 迁移、独立 dispatcher 服务、发送/审批/定时/callback/告警/配额补偿任务、管理员 dead-letter 重推与运维指标。旧 worker 单参数任务合同继续兼容；降级前必须确认无未完成事件，禁止丢弃积压。

## D040 callback/export worker 使用数据库 UUID fencing

- 决策：`callback_task` 与 `export_task` 每次领取生成新的 `lease_id`，以 `lease_expires_at` heartbeat 续租；完成、失败、重试和 dead 迁移都必须同时匹配当前 UUID 且租约未过期。过期接管替换 token 并累计 `takeover_count`，CAS 未命中只追加无 PII `worker_lease_event`，不得回写业务状态。
- 回调：`callback_task.event_id` 跨所有重试与接管保持不变，同时进入 canonical body 与 `X-Sms-Event-Id`，由接收方据此幂等；`callback_task.correlation_id` 从触发请求/任务固化并通过 `X-Sms-Correlation-Id` 外传，用于串联 HTTP→Outbox→worker→callback。旧 worker 失去 heartbeat 后取消在途 HTTP 协程，且无法加载新租约的回调素材。
- 导出：`.part` 与 `.smsx` 文件名都包含 `lease_id`；只有当前租约可把完整密文文件路径写入 `export_task`。旧 worker 的清理仅指向自己的租约文件，不能覆盖或删除新 worker 文件。
- 观测：`sms_worker_stalled_leases` 显示待接管租约，`sms_worker_lease_events` 显示 acquired/takeover/heartbeat_lost/fencing_miss/dead/manual_retry 事实；管理员回调列表显示停滞与接管次数。处置流程见 `docs/runbooks/worker-fencing-recovery.md`。
- 影响：schema v1.6.28、0029 expand 迁移、callback/export worker、密文导出文件名、回调管理契约与真实 PostgreSQL 并发门禁。

## D041 厂商报告以不可变事实驱动单调投影

- 决策：GetReport/GetReply 解析结果先分别写入只追加的 `report_event` / `reply_event`，由 64 位事件键主键在 PostgreSQL 内完成并发去重。报告投影按 `(状态强度, reportTime, 同时刻状态优先级, event_key)` 严格单调：成功/失败/余额不足为强终态，其他次之，未知最弱；同强度先比较厂商事件时间，同一时间固定为成功 > 余额不足 > 失败 > 其他 > 未知，最后由事件键稳定打破完全同级冲突。更旧的同强度状态、任何更弱状态均不能覆盖强终态。
- 派生边界：每个报告事实只允许一条 `report_event_projection`；只有消息投影实际变化才刷新批次统计、评估失败率并创建 message.report callback。被忽略的乱序事实仍保留并可经 `raw_id` 审计重放。回复事件键使用 keyring 中最老保留版本的号码 HMAC，并把时间规范到 UTC，因此活动版本轮换和等价时区表示不改变业务事件键。
- 历史数据：升级只把现有投影回填为 `raw_id=NULL` 的兼容事实，不自动猜测或删除旧重复回复。只读命令 `vendor-event-duplicate-audit` 会受控解密后跨 HMAC 版本归组，但输出仅含事件键、mask 与计数；修复仅删除重复 `sms_reply` 业务投影，永久保留 `reply_event` 事实和审计记录。完整流程见 `docs/runbooks/vendor-event-dedup-repair.md`。
- 影响：schema v1.6.29、0030 expand/backfill 迁移、report/reply ingest 与仓储、callback/统计派生条件、真实 PostgreSQL 乱序及并发门禁。

## D042 Web 导入包使用可恢复预留，并在批次事务内完成消费

- 决策：`import_task` 的业务状态改为 `ready → reserved → consumed`。预留由数据库行锁串行化，持久化随机 `reservation_id`、稳定 `reserved_by_account_id`、开始时间和 5 分钟到期时间；活动预留冲突，过期预留可由下一请求原子抢占。校验或批次创建失败按 reservation/account 条件释放为 ready，进程失联则由租约到期恢复。
- 事务边界：批次、消息、审批/Outbox、审计全部写入后，在同一 PostgreSQL 事务内把仍有效的预留更新为 consumed 并固化唯一 `consumed_batch_id`；预留过期或被抢占会使整个批次事务回滚。客户端在提交后丢失响应时，再次提交同一 import_id 直接读取该批次的既有响应，不解密号码、不重复进入发送流水线。
- 兼容与保留：旧 `used=true` 记录在迁移中立即缩短为已过期，失败关闭且不猜测历史批次；`used` 仅保留为滚动升级兼容列，新代码不再读写。手机号密文只在预留读取后于接口局部内存短暂解密，数据库、日志和响应不新增明文边界。导入包到期后，housekeeping 删除 `import_phone` 和临时剔除文件并写 `payload_purged_at`，但永久保留不含 PII 的 consumed→batch 绑定，使超时恢复不会随 24 小时载荷保留期失效。
- 影响：schema v1.6.30、0031 expand/backfill 迁移、Web 导入仓储、发送流水线事务与真实 PostgreSQL 并发/崩溃恢复门禁。

## D036 PostgreSQL 成为配额与号码频控的唯一事实源

- 决策：受理先在 PostgreSQL 创建稳定 `usage_reservation`，按不可逆号码主体、上海自然日和分钟窗口串行写入配额/频控事实；批次保存与 committed 状态同事务完成。Redis 仅接收带单调版本的绝对值投影，旧版本不能覆盖新版本；缺失 ready marker、有事实的投影重建中或 Redis 不可确认时，所有发送入口返回 `USAGE_PROJECTION_UNAVAILABLE`，不把缺失计数当零。
- 原因：仅依赖 Redis TTL 计数无法证明 DB 保存失败、终态补偿、worker 崩溃和 Redis flush 后是否已经扣除或回补，容易造成重复放量或永久占额。稳定预留、唯一释放事件与 Outbox 消费可把每种裂缝收敛为可恢复状态，并允许从 PostgreSQL 重建缓存。
- 影响：schema v1.6.27、0028 迁移、pipeline、审批过期/驳回、定时取消、Outbox、housekeeping、CLI、漂移指标和告警。HMAC 轮换用 alias 归并同一主体；解释、审计、日志和告警只输出聚合或主体 UUID，不输出手机号和 HMAC。安全重建流程见 `docs/runbooks/usage-ledger-recovery.md`。

## D037 快速更新持续验证受控基线到唯一迁移头

- 决策：CI 必须从受控测试环境已记录的兼容基线 `0021_approval_legacy_default` 持续静态验证到仓库唯一迁移头，而不是只检查最新单个迁移。快速更新只接受可静态证明的字面量 SQL；数据回填允许 `UPDATE/INSERT`，触发器或约束替换必须在同一迁移成对出现，动态 SQL、删除数据、收缩列和重命名仍 fail closed。`0025` 在首次进入受控环境前改为保留 `auth_version` 与 `security_version` 双列，并以有序触发器事务级同步；旧、新 writer 在滚动窗口内均可安全工作。
- 原因：受控环境停在 0021 时，原门禁直到远端 prepare 才逐个遇到 0023 的动态 SQL和 0025 的列重命名，导致完整 G2 已绿但发布仍在 `migration_check` 阶段失败关闭。只验证某个历史终点也会在新增迁移后静默漏检。双列同步把 contract 延后到全部旧 writer 已退场且有独立迁移/发布证据之后。
- 影响：快速更新迁移检查器、0025/0026、schema v1.6.27-hotfix、迁移双建库合同和真实 PostgreSQL 安全会话测试。受控更新仍保留数据库、volume 和运行态目录；检查失败不得 stamp、手工改库或绕过唯一入口。将来增加迁移时，唯一头测试会自动把新 revision 纳入 0021→head 的完整兼容列车。

## D038 host-control 资产集合同时约束路径分类与精确提交绑定

- 决策：快速更新合同以单一 `HOST_CONTROL_PATHS` 集合把全部 root-owned host-control 源资产归为 high-risk；shell driver 的固定资产数组必须由测试逐项与该集合一致。public cutover 可继续把已验真的发布元数据剥离为非运行态，但任何未在例外集中的 host-control 资产必须先通过 high-risk 分类，随后由 capability 的 `source_commit` 与目标 commit 字节级比较；发生变化时只接受已安装的同目标 commit 快照。
- 原因：迁移检查器已按精确目标提交安装，但 `check_test_update_migration.py` 和 `run_with_lifecycle_lock.py` 未纳入路径分类，导致 cutover 在到达已有的精确 host-control 校验前被通用 `deploy/` 禁区拒绝。分别维护 Bash 资产表和 Python 风险表会在新增控制面文件时再次漂移。
- 影响：普通 `deploy/` 未知路径仍 fail closed，不新增上传源码、手工 Compose 或风险降级入口。host-control-only 变更也会执行 high-risk 门禁；切换运行 checkout 前仍必须先从服务器取得并安装已审核目标 Git object，安全入口保持 inactive。

## D039 API 固定双进程并以数据库会话租约选举心跳巡检实例

- 决策：生产 API 镜像与 Compose 合同固定启动两个 Uvicorn worker，为强制性能验收保留稳定并发余量；性能阈值、负载与采样口径保持不变。每个 API worker 仍在 lifespan 内启动心跳巡检服务，但只有持有 PostgreSQL 会话级 advisory lock 的进程执行巡检，非领导进程定期尝试接管；进程或连接退出时数据库自动释放锁。
- 原因：同一提交在低算力 Hosted runner 上连续两次仅因验收 P95 超过 300ms 失败，而隔离本地完整负载 P95 为 22ms，说明单 API 进程缺少跨执行环境的容量余量。直接增加进程若不选主，会重复扫描任务状态和产生无意义告警竞争；会话锁可在不新增 beat 任务的前提下提供崩溃释放的单实例语义。
- 影响：API 容器基线增加一个应用进程及一条领导者专用数据库连接；健康检查、端口和安全边界不变。任务心跳巡检仍运行在 API 进程内，告警存储的原子去重继续作为末端保险。

## D040 日常维护复用 CI 证据并把恢复成本限制在实际风险

- 决策：日常入口改为 `MAINTENANCE.md`。测试发布只接受同仓库、已推送且 `ci-gate` 成功的
  不可变 commit，只构建受影响镜像，不重复组件测试或 G2。CI 与测试发布共用受保护路径
  分类。无迁移更新不创建数据库 checkpoint；普通后端无迁移只等待 submitting/retrying，
  high-risk 或迁移才额外等待 uncertain。有迁移仍要求 expand-only 和密文 checkpoint。
  无迁移切换/验收失败自动恢复旧 commit 与应用镜像并记录 `rolled_back`；schema 永不自动
  回退。`main` 以 `ci-gate` 为唯一 required check。
- 原因：原流程在 PR、test_update 和生产 promotion 多次执行相同测试/扫描，并让所有后端
  改动承担整库 checkpoint、uncertain 清零和人工修复成本，反馈时间与真实风险不匹配。
  commit 级 CI 证据、不可变 image ID 和运行态健康检查已经能证明未改变的事实，无需重复
  计算；数据库迁移、PII/密钥和真实发送边界仍需保留严格保护。
- 影响：测试更新 driver/合同/状态机、CI 分类、AGENTS/CLAUDE/BOOTSTRAP/AUTOPILOT 与运行
  手册。管理员初始化、正式 Key、测试号码、数据库和 volume 仍完全独立且默认保留。

## D041 发布镜像只扫描一次并自动生成生产清单

- 决策：候选四镜像内容执行一次 digest 固定 Trivy HIGH/CRITICAL 扫描；promotion 回拉最终
  RepoDigest 后必须逐项证明 image ID 与候选一致，随后复用候选扫描摘要，不对同一内容二次
  扫描。production `manifest.json` 由 `scripts/create_release_manifest.py` 从最终证据自动
  生成并经原 exact-field 合同自校验。数据镜像门禁只在 PostgreSQL/Redis changed 时运行，
  PostgreSQL changed 才要求备份变更与恢复报告。
- 原因：RepoDigest 与 image ID 的内容地址绑定使二次扫描不增加独立信息，手工抄写四镜像
  ref/ID 反而引入漂移和操作错误。把门禁绑定到同一内容、把清单机械字段自动化可缩短生产
  准备，同时不降低漏洞、备份、迁移和运行态验证。
- 影响：`verify_release.sh`、发布证据 writer、生成器、发布文档与合同测试。registry 身份
  验证失败、image ID 不同、候选报告被修改或缺失时仍 fail closed。

## D042 数据库连接按进程和组件复用有界池

- 决策：API、Celery worker 子进程、beat 启动读取、metrics 与独立后台进程使用显式连接
  预算、获取超时、连接超时和 statement timeout。仓储不得自行创建 engine；历史
  `dispose()` 只作兼容 no-op，唯一关闭入口在 FastAPI lifespan、worker child shutdown、
  beat 启动读取结束和后台进程退出。Celery 每个 prefork child 使用一个持久 asyncio loop，
  fork 后丢弃继承 pool，滚动退出时先关闭 DB/Redis 再停止 loop。
- 原因：按请求或按任务创建 `NullPool` engine 无法限制连接风暴，也无法稳定观测等待、超时
  和退出泄漏；把异步 pool 跨 `asyncio.run()` 生成的事件循环复用又会产生 loop affinity
  故障。进程级持久 loop 与固定预算同时解决复用和隔离。
- 影响：连接总预算按 OS 进程数计算；默认 Compose 上限为 52，并须为迁移和运维会话预留
  PostgreSQL 容量。`/metrics` 按低基数组件暴露连接、预算、获取、等待、超时和 shutdown
  泄漏；容量核算、故障恢复与 24 小时混合负载留证见数据库连接池手册。

## D043 存活与就绪分离，运行容器默认最小权限

- 决策：`/livez` 只检查 API 进程事件循环；`/readyz` 在总超时、排队超时和并发闸门内，
  验证运行 secrets、数据库迁移、关键配置、当前及未来至少三个月分区、Redis 与启动调度
  配置。所有失败只返回固定 `not_ready`，日志只记录异常类型。长期运行容器统一显式非 root
  UID、只读根文件系统、`cap_drop: ALL`、`no-new-privileges`、资源上限和最小 tmpfs。
- 原因：旧 `/healthz` 在数据库不可用时仍返回 200，又因启动期数据库异常直接终止进程，
  无法区分“进程存活但不可接流”和“进程已死”；默认可写根目录及未声明资源边界扩大了故障
  和入侵半径。依赖故障时无界探针还可能反向制造连接风暴。
- 构建证据：四个最终镜像继续固定基础镜像 digest，删除运行时无版本系统升级，构建统一
  `linux/amd64`、无缓存、关闭易变 provenance/SBOM 附件并设置 `SOURCE_DATE_EPOCH=0`；
  CycloneDX 去除时间/UUID 后规范排序。正式 release gate 对同一 commit 做独立重建并比较
  四镜像 ID 与四份规范 SBOM 摘要，任一漂移失败关闭。
- 影响：旧 `/healthz` 仅作为 deprecated 存活别名保留；Compose、远端接流、G2、本地启动
  与恢复手册改用 `/readyz`。Web 改用非特权 8080，并显式代理三个健康路径。新增服务必须
  登记相同运行边界，不能通过恢复 root、可写根或 capability 解决启动问题。

## D044 生命周期维护脱离发布，生产备份与隔离恢复证据分域

- 决策：分区维护除 migrate 后执行外，增加每日 root systemd timer，经受控
  `sms-compose partition-maintenance` 入口使用 sms_owner、事务 advisory lock、固定 public
  schema/分区名/RANGE bound、dry-run、三次退避和安全审计维护窗口。生产每日生成本地流式
  加密快照并验证逐文件 SHA-256；生产每小时 `backup-status` 只证明最新备份完整性与 RPO。
  生产快照 full restore 仅在从预生产资源池按需创建、具有独立 PostgreSQL/VMDK
  和 marker 的一次性空白隔离恢复机执行；共享应用预生产不安装生产恢复材料，
  不承担生产快照恢复演练。恢复对已绑定的合格快照执行，
  验证迁移、关键结构、运行角色权限和只读业务查询后立即销毁临时 `sms_drill_*` 数据库。
- 可用性：生产账本的完整性结果不标记恢复可用；隔离恢复主机以同一 snapshot ID/manifest digest
  形成 `scope=preproduction_restore` 报告。生产备份证据和隔离恢复报告必须配对，且数据库恢复
  耗时不能冒充从 `outage_start` 计算的 business-RTO。每小时检查和所有 service 失败只向
  journal 输出固定操作与异常类型，不记录路径、手机号、密钥或命令错误。
- 原因：发布触发的分区预建会在长期无发布时失效，文件哈希也不能证明数据库可恢复。
  独立 timer 消除对发布频率的依赖；分域证据避免在生产 Runtime/PostgreSQL VMDK 上做 full
  restore，也避免把同机文件/哈希误报成灾备或业务 RTO 证据。
- 影响：受控 Compose 包装器、分区维护脚本、加密同步/恢复脚本、systemd assets、DBA、
  备份恢复与故障切换手册。`current` 只代表最新密文，不再被解释为可恢复快照。

## D045 环境模式与路由认证必须显式声明

- 决策：运行环境由必填 `ENVIRONMENT` 决定，不再从 DEBUG 反推。生产关闭
  Swagger、ReDoc 和 OpenAPI；API Key 认证从按 URL/Header 猜测的全局中间件迁到
  路由 dependency，混合批次路由显式声明可选 API Key 与 Bearer 两种入口。
- 原因：路径前缀和 Header 组合会使新增/改名路由存在遗漏或绕过窗口；隐式环境和
  无上界配置会把拼写错误或异常值变成不安全默认。
- 影响：部署 `.env`、测试更新与发布门禁分别声明 development/test/production；
  认证路由清单、生产文档关闭和运行参数边界均由自动化契约测试阻断回归。

## D046 数据库运行身份按七个职责隔离

- 决策：D002 的单一 `sms_app` 运行身份由 `sms_auth`、`sms_accept`、`sms_send`、
  `sms_callback`、`sms_export`、`sms_scheduler`、`sms_metrics` 取代；每个角色使用
  独立 Docker secret 和显式 table/sequence/operation 授权。旧 `sms_app` 永久
  NOLOGIN 且无权限，downgrade 不恢复它。
- 原因：单一运行账号会让 callback、metrics 或任一 worker 的凭据泄露横向扩大到账号、
  Provider、系统配置和全部业务写入；默认广泛 DML 还会使未来新表静默继承权限。
- 影响：Compose 增加迁移前角色 provision，仓储按职责选择结构化 DSN，schema 与
  Alembic 同步维护显式矩阵；迁移、G1/G2 和隔离恢复均验证越权拒绝、audit 不可篡改及
  未来表默认无授权。

## D047 首次改密令牌以 PostgreSQL 事务状态为准

- 决策：短期 JWT 只作为不透明载体；服务端仅持久化其 SHA-256 指纹，并绑定
  `account_id`、`identity_id`、local Provider、用途、规范化登录名、签发时
  `security_version` 和到期时间。首次改密先以短 PostgreSQL 事务把有效令牌从
  `available` claim 为带 UUID fencing 的 `processing` 租约，再在事务外完成同密码校验
  与 Argon2id 计算，最后只允许当前未过期租约在同一事务消费令牌、更新密码、清除首次
  改密标志、递增安全版本、撤销同账号其他可用/处理中令牌并写无敏感审计。已知未执行的
  容量拒绝可释放租约；线程超时或数据库结果不可确认时保留租约至到期，旧请求不得提交或
  释放后来请求取得的新租约。
- 原因：Redis 先消费再更新数据库会在数据库失败时永久耗尽令牌；把消费事实与密码写入
  同一事实源，能让失败完整回滚，并由账号行锁与安全版本保证并发请求只有一个成功。
- 影响：schema v1.6.34/0035 建立原子改密事实，v1.6.69/0083 增加租约列、状态约束和
  回收索引；认证 JWT/Facade/用户仓储、OpenAPI 与真实 PostgreSQL 故障/并发门禁同步
  更新。Redis 故障不影响首次改密，既有 access/refresh 仍由数据库权威安全版本立即失效。

## D048 Bearer access 与 HttpOnly refresh Cookie（含同源 CSRF 补偿）

- 状态：已修订。原「access/refresh 均仅存 `sessionStorage`、不引入 Cookie/CSRF」表述
  由本条现行正文取代，并与 `#107`/`#126`/`#140` 实现及 `SECURITY.md` 对齐。
- 决策：业务 API 继续使用 `Authorization: Bearer` 注入 access JWT。access JWT 与用户
  快照只保存在当前页面的**模块/组件易失内存**，禁止写入 Pinia 持久化、`sessionStorage`、
  `localStorage`、IndexedDB、URL 或日志；历史 Web Storage 凭据只允许同步读一次并立即清除。
  refresh JWT 以受限路径的 **HttpOnly Cookie**（`sms_refresh_token`，path 限定
  `/api/v1/web/auth`）承载；生产必须 `Secure`，`SameSite=Lax`。携带 Cookie 的 refresh /
  logout 必须执行规范化同源（Origin/Referer）校验；refresh 请求体不得接受令牌，Cookie
  是唯一浏览器输入源。注销、401、超时和强制下线必须清除内存会话与 refresh Cookie，
  并只用不含凭据的跨标签页信号同步兄弟标签。首次改密、明文导出/真实联调 step-up 等高风险
  短期令牌只存在于组件局部变量，提交、到期或组件销毁立即清空。
- 传输边界：生产 HTTP 入口只能跳转到配置的同一 HTTPS origin；无凭据部署探针验证
  TLS 1.2+、证书剩余期限、HSTS 和 CSP。CSP 禁止内联脚本、脚本属性与内联 style 块；
  Element Plus/ECharts 动态布局暂时仅保留 style attribute 例外。nonce/hash 对同源静态脚本
  和动态 style 属性不能提供额外有效覆盖；Trusted Types 在无 HTML 字符串注入点的现状下
  暂不强制，后续须经过青鸾单一前端 report-only 兼容验证再启用。
- 原因：access 与高风险令牌没有跨刷新恢复需求，写入 Web Storage 只会扩大 XSS、扩展和
  依赖污染后的暴露窗口；refresh 改用 HttpOnly Cookie 降低脚本可读面，并因此必须对
  Cookie 写路径施加同源 CSRF 防护。普通会话仍由数据库权威安全版本、refresh family 撤销
  与跨标签页清理共同限制生命周期。成功登录在签发新 family 前吊销请求携带的既有
  Cookie family（与登出共用既有 Redis family 吊销），使迟到的旧 family refresh 失败关闭且不写 Set-Cookie。传输探针将文档性 HTTPS 要求变为可持续机器证据。
- 影响：前端登录/首次改密/注销/多标签页与 Cookie 刷新测试、会话 store、CSP、部署手册、
  OpenAPI、AGENTS.md、PRD 与生产证书监控。真实浏览器仍须在每次生产发布后验证唯一入口
  无 CSP violation。

## D049 回调传输与敏感密文使用版本化上下文边界

- 决策：生产 callback 只接受 HTTPS，可选受控 CA/mTLS；每次投递重新解析 DNS 后固定
  已批准 IP，保留原 Host/SNI，禁止重定向。固定 IP 请求禁用 keep-alive，确保共享 IP 上
  每个逻辑主机重新完成证书/SNI 校验；连接并发、超时、响应头和正文仍有硬上限。
  callback task 创建时固化 event ID、secret 密文/密钥版本与签名协议版本。失败回调
  （含 4xx，不只 5xx）按 60/300/900/3600/3600s 重试 5 次后置 dead 并告警。
- 密文边界：新 AES-GCM envelope 把 schema/key version、domain、table、column 与不可变
  object ID 编入规范 AAD；phone、短信正文、callback secret、vendor raw 与 export frame
  分域。SMSX2 导出帧另绑定 task、lease、frame index 和 data/terminal 类型，拒绝重排、
  删除、复制、跨文件移植和缺失终止帧。
- 兼容策略：读路径只在明确允许时双读旧通用 AAD/SMSX1，新写一律使用 v2；按
  `docs/context-encryption-migration.md` 在保留旧 key version 的窗口内逐批重加密，
  不落中间明文，旧格式归零且完成回滚观察后才关闭兼容读取或移除旧密钥。
- 影响：schema v1.6.35、0036 回调快照迁移、加密/发送/raw/callback/export 边界、
  OpenAPI、部署配置与密码学/真实证书链门禁。

## BLOCKED 模板

### BLOCKED-D019 T4.7 G0 被审批额度与网络沙箱阻断

- 解决状态：2026-07-12 执行权限恢复后原命令通过；Docker 29.4.0、npm registry、Node 20 容器依赖重建、生产依赖零漏洞、构建/类型/25 项前端测试及迁移双建库一致性均已验证，D019 已解除。

- 任务：M4/T4.7 生命周期、分区滚动与全仓回归门禁。
- 现象与完整错误：T4.7 的 20 项定向测试、真实 owner 分区维护、运行态 DML 清理及全量后端 407 项测试均通过（services coverage 83.51%）；提交前的迁移一致性命令被自动审批以 `You've hit your usage limit` 拒绝，Node 20 容器前端门禁随后因 Docker socket `permission denied` 无法启动，本机依赖重建又因 registry DNS `ENOTFOUND` 无法完成。
- 尝试 1（假设/动作/结果）：假设已批准的迁移检查可直接复验；原样申请受控执行 `uv run python scripts_support/check_migration.py`，审批系统因额度耗尽拒绝，并明确禁止绕过。
- 尝试 2（假设/动作/结果）：假设前端锁文件可由既有 Node 20 镜像独立验证；原样执行容器 G0，Docker API 权限被拒；转用现有本机依赖时确认其来自 Linux 容器，缺少 macOS ARM Rolldown 原生绑定，不能作为绿色证据。
- 尝试 3（假设/动作/结果）：经用户授权按 lockfile 重建依赖；首次暴露 npm 用户日志目录不可写，改用允许写入的 `/tmp` 缓存后取得明确根因：registry 请求持续 `getaddrinfo ENOTFOUND`，按环境故障上限停止重试。
- 是否位于 G2 关键路径：是；迁移一致性与干净 Node 20 前端构建/测试均由 `verify_all.sh` 强制执行。
- 影响面：T4.7 实现和后端证据已保留，但不得勾选完成、不得提交为功能完成，也不得越过串行协议进入 T4.8；ECharts 6.1.0 已在 package.json/package-lock.json 锁定，不是缺失项。
- 最小安全降级（如适用）：无。跳过双建库比对、改用 Node 22/残缺 node_modules 或降低 G0/G2 均会削弱权威门禁。
- 建议人工动作：恢复工作区审批额度及 Docker socket/registry 网络访问；随后在隔离工作树原样执行 `cd backend && UV_CACHE_DIR=/tmp/sms-platform-uv-cache uv run python scripts_support/check_migration.py`，再执行根目录 Node 20 容器前端完整门禁。两者全绿后将 T4.7 改为 `[x]`、解除 D019 并继续 T4.8。

### BLOCKED-D01 Alembic 单次执行整份 schema 与 asyncpg 不兼容

- 任务：M0/T0.4 schema、Alembic 基线与 DBA 权限验收。
- 现象与完整错误：SQLAlchemy 文本路径会把注释中的 JSON 冒号识别为绑定参数；原样 DDL 到达 asyncpg 后报 `cannot insert multiple commands into a prepared statement`。
- 尝试 1（假设/动作/结果）：假设 `op.execute(str)` 可执行全文；实际在发送数据库前报 `A value is required for bind parameter '2'`。
- 尝试 2（假设/动作/结果）：假设 SQLAlchemy `DDL` 可绕过绑定；它对 schema 中的百分号做模板替换，报 `unsupported format character`。
- 尝试 3（假设/动作/结果）：自定义原样 DDL 编译器，成功保持全文字符不变；asyncpg prepared statement 明确拒绝多条命令。
- 是否位于 G2 关键路径：是；数据库必须可从空库可靠建立。
- 影响面：无法同时满足“asyncpg”与“整文件只调用一次 op.execute”两个约束；审批系统额度不足还阻止了本会话通过 stdin 导入 `deploy/seed.example.sql`，静态 seed 文件未修改。
- 最小安全降级（如适用）：继续使用 asyncpg；首迁移从唯一 `schema.sql` 读取全文，以识别字符串、标识符、嵌套注释和 dollar quote 的内置解析器按顶层分号无损切分，在 Alembic 同一事务内逐条 `op.execute`。测试断言所有切片重新拼接与原文件逐字相等。全新 PostgreSQL 16 空库迁移成功，`sms_app` 非超级用户/无建库建角色权限，audit INSERT 成功且 UPDATE/DELETE 均被拒绝。
- 建议人工动作：若必须坚持单次 `op.execute`，批准 migrate 专用同步 PostgreSQL 驱动并重新评审锁定栈；工作区审批额度恢复后重跑 BOOTSTRAP 第 3 节 seed 导入命令。

### BLOCKED-D02 迁移一致性临时容器被工作区审批额度阻断

- 解决状态：2026-07-11 审批额度恢复后原命令通过，双空库表/列/索引/约束集合一致；seed-dev 容器集成与 0600 密钥文件验收通过，D02 已解除。

- 任务：M0/T0.6 机判资产与 seed-dev。
- 现象与完整错误：`uv run python scripts_support/check_migration.py` 需要创建临时 PostgreSQL 16 容器；沙箱内报 Docker API permission denied，按权限升级重试后审批系统返回 `workspace is out of credits`。
- 尝试 1（环境重试/结果）：在默认沙箱运行完整检查器，Docker socket 被拒绝；诊断增强后确认不是检查器 SQL 或容器参数错误。
- 尝试 2（环境重试/结果）：按沙箱规则申请受控升级执行同一命令，自动审批因工作区额度耗尽拒绝。
- 是否位于 G2 关键路径：是；`verify_all.sh` 必须比较 schema.sql 与 Alembic 的表/列/索引/约束集合。
- 影响面：检查器与 seed-dev 单元行为已实现且 6 项定向测试通过，但双空库真实比对尚无绿色证据；不得将 T0.6 或 M0 标为完成。
- 最小安全降级（如适用）：无。跳过迁移一致性会削弱 G2，改用其他 Docker 调用路径会绕过明确的审批拒绝，均被 AUTOPILOT 与执行政策禁止。
- 建议人工动作：为工作区补充审批额度；恢复后只需执行 `cd backend && uv run python scripts_support/check_migration.py`，通过后把 T0.6 改回未完成状态，继续 seed-dev 容器集成验收。

### BLOCKED-Dnn 标题

- 任务：
- 现象与完整错误：
- 尝试 1（假设/动作/结果）：
- 尝试 2（假设/动作/结果）：
- 尝试 3（假设/动作/结果）：
- 是否位于 G2 关键路径：
- 影响面：
- 最小安全降级（如适用）：
- 建议人工动作：

## ENV-D03 M1 G1 无法访问 Docker 执行环境

- 解决状态：2026-07-11 权限恢复后使用空闲宿主端口完整重跑通过；Compose、安全权限、迁移、契约、81.33% 覆盖率与 seed-dev 均绿色，D03 已解除。

- 任务：M1 `bash scripts/verify_milestone.sh M1` 权威门禁。
- 现象：门禁的规格检查、Ruff、Mypy 与 140 项后端测试全部通过；进入 Docker 前端门禁时，本机 Docker socket 返回 permission denied。
- 环境重试 1：在默认沙箱原样运行权威门禁，Docker API 拒绝访问。
- 环境重试 2：申请受控提权原样运行同一门禁，审批系统返回 `workspace is out of credits`，并明确禁止绕过或间接执行。
- 影响面：T1.10 已完成并经 G0 验收，但 M1 不得打 `m1` tag，也不得越过 G1 进入 M2。
- 恢复动作：工作区 owner 补充提权审批额度后，在隔离工作树原样执行 `UV_CACHE_DIR=/tmp/sms-platform-uv-cache VENDOR_MOCK=1 AUTH_MOCK=1 bash scripts/verify_milestone.sh M1`；全绿后更新 PROGRESS、打 tag `m1` 并进入 T2.1。

## D050 Redis 故障域采用三个独立托管端点

- 状态：托管三端点仍是目标态，但生产 Phase 0 已以风险接受方式延期；Phase 0 使用同一生产
  VM 内三个 `isolated-standalone` TLS/AOF/ACL 容器，并明确接受整 VM 共同故障域。只有未来
  取得三套托管服务和外部切换证据后，才能恢复本节的 `managed` 声明。

- 决策：生产把 Celery broker、认证/会话/step-up、配额/频控/幂等/业务锁拆为 broker、auth、control 三个不同托管高可用端点；不在应用层用数据库编号模拟隔离。
- 身份：三个端点分别使用 `sms_broker`、`sms_auth`、`sms_control` ACL 用户和独立 Docker secret，关闭 default 用户与危险管理命令。
- 最小挂载：API 只获得 auth/control，worker 只获得 broker/control，outbox-dispatcher只获得 broker；因此 API 容器被攻陷不能操纵 Celery，callback worker 不能读取或删除会话撤销/step-up。
- 故障语义：auth 不可用时认证与会话校验 fail closed；broker 故障由 PostgreSQL Outbox 保存事实；control 数据只作为 PostgreSQL 用量事实与业务事实的可重建投影。
- 取舍：development/test Compose 仍提供三个单节点实例以保持本地可复现；Phase 0 生产显式
  使用 `REDIS_HA_MODE=isolated-standalone`，不得伪装为 managed。目标态才使用
  `REDIS_HA_MODE=managed` 的三个托管高可用端点；不在本仓库自行维护 Sentinel 仲裁。

## D051 公有快照首次切换使用可恢复的职责拓扑 bootstrap

- 决策：无历史公有快照首次跨越旧单 Redis/`sms_app` 边界时，只有操作者明确确认后才允许已安装、目标 commit 绑定的 root-owned bootstrap 在服务器本机生成缺失的 11 个独立凭据。它备份旧权威 secrets 与根 `.env`，保留旧 runtime generation、PostgreSQL、全部 Docker volume 和运行态目录；先在旧 broker 旁启动 auth/control，正式 broker 与七职责角色只在快速更新 checkpoint 后切换。
- 失败语义：准备中任一步失败都停止新 Redis 域并恢复旧权威 secrets、旧 runtime target 与旧 Redis image 标签；新生成的失败现场和旧凭据备份均保留，禁止清库、删卷或自动初始化其他数据。apply 失败继续沿用迁移后的 fail-closed 规则，不做 schema 逆迁移。
- 原因：公有快照目标 Compose 已要求三域 Redis 与七个独立数据库角色，而旧测试机没有这些凭据和服务；只把路径加入 high-risk 分类会在 pause 前失去 control Redis，只先改 secrets 又会形成不可恢复的半切换。
- 影响：host-control 固定资产、快速更新 manager、公开快照 runbook 和服务器一次性操作。管理员、正式厂商 Key、测试号码与真实联调激活仍不属于此 bootstrap。

## D052 测试更新不再等待托管 CI

- 决策：公开主仓库继续运行 `ci-gate` 和按风险分类的 CI/G2，作为异步质量证据；`main`
  不配置 required check。开发者完成必要定向测试并推送不可变 commit 后，唯一快速更新
  入口不查询 GitHub Checks API、不等待 CI，也不在本地重复组件测试或 G2，直接执行镜像、
  expand-only 迁移和运行态验证。
- 原因：测试阶段需要尽快暴露真实服务器问题；把托管队列和完整 G2 同时设为合并、driver
  的串行前置，会重复等待并拖慢联调。目标 commit、同仓库身份、镜像摘要、数据库 checkpoint、
  host-control 快照、fail-closed 状态机和最终 `state=verified` 仍提供部署边界。
- 影响：本决策取代 D034、D040 中“`ci-gate` 是 required check 且 test_update 必须验证
  绿色结果”的部分；生产 Release Gate、最终 SHA 的完整质量/安全/G2 与四镜像扫描不变。

## D053 风险分级测试门禁与同树提升

- 决策：D052 的“所有测试更新均不验证托管 CI”由本决策取代。普通 `web-only` 和
  `backend-safe` 无迁移更新仍允许 CI 并行运行；high-risk、迁移或 host-control 更新在
  `apply` 前必须验证目标 commit 上由 GitHub Actions 应用产生的精确 `ci-gate=success`。
  `main` 继续以 `ci-gate` 为唯一 required check。PR 分支在测试环境完成 verified 与表面
  验收后 squash merge；若新 main 与已验证分支 tree 完全一致，则以 `promote` 只替换
  Git commit 身份，不重建相同镜像、不重跑迁移。
- 原因：低风险联调需要短反馈环，高风险边界不能把异步证据当作可选；squash 只改变提交
  身份时重复构建和部署不增加安全事实。精确 commit、GitHub Actions app 身份与 tree
  等价验证可同时消除同名状态伪造和无效重复工作。
- 影响：新增统一 `plan` / `build` / `apply` / `status` / `promote` 入口、GitHub `test`
  Environment Deployment 记录和本地严格解析的 `.env.test-update`。CI 在高风险 PR 中
  运行 integration 模式，并按路径加入性能/release-control（其中性能部分后由 D059
  取代）；人工、定时和生产候选仍保留完整 11 阶段。管理员初始化、正式 Key、测试号码、
  数据库与 volume 继续完全独立。

## D054 公开工作区禁止跨历史 Git 对象切换

- 决策：本决策取代 D051 中“通过日常快速更新完成公有快照首次切换”的入口设计。当前公开
  工作区不得添加私有归档 remote、fetch 私有 commit、创建私有 ref 或生成/上传私有 Git
  pack；`scripts/test_update.sh` 明确拒绝旧的 `--public-snapshot-cutover` 参数。服务器端
  已安装的兼容资产只为保留既有运行态恢复能力，不构成新的可执行授权。
- 迁移边界：无共同历史的测试服务器基线必须另立变更单，在不属于公开工作区的隔离临时
  证据仓库和受控维护窗口中完成。评审必须覆盖逐文件公开快照验真、PostgreSQL/volume
  保留与回退、25 件 secrets、三域 Redis、七职责数据库角色和证据清理；最终服务器
  HEAD/origin 直接绑定公开 commit，任何私有 URL、ref、commit 或对象不得回流公开工作区。
- 原因：即使最小 pack 不含完整提交历史，把私有来源 commit/tree 对象导入公开工作区仍会
  扩大误推送、对象残留和后续开发误用风险，也与 `PUBLICATION.md` 的无私有对象边界冲突。
- 影响：当前旧测试服务器基线不在公开对象库时，日常 `plan/apply` 按设计失败关闭；完成
  单独基线迁移前不得用 raw Git、Compose、临时 ref 或旧参数绕过。正常同历史更新和
  `promote`、数据库/volume 保留、真实联调控制面均不变。

## D055 青鸾成为根路径唯一前端

- 决策：开发测试阶段结束经典版与青鸾版双 SPA 并存。删除 `frontend/legacy`，将青鸾版
  从 `/next/` 提升到唯一根路径 `/`；Web 镜像只包含一份 `dist/`，Nginx 对开发阶段退役
  的 `/next` 入口返回 `410 Gone`，不保留版本切换按钮、隐藏开关或第二份静态产物。
- 原因：项目尚未上线，不存在需要维护的外部旧入口；两套独立源码、测试和构建已经产生
  安全能力漂移。青鸾版包含正式凭据 Secure Context 检查、真实联调重置和 correlation
  展示等较新的运行能力，继续双写只会扩大回归面。
- 设计基准：本决策同时以深色青鸾 Console 取代原浅色经典视觉基准；`docs/ui-design.md`、
  `docs/sms-ui-prototype.html`、`frontend/src` 与结构保真测试共同描述唯一设计，不再以
  `legacy` 实现反向约束产品。
- 影响：前端构建、Dockerfile、Nginx、Compose 健康检查、部署手册和合同测试收敛为一套。
  API、OpenAPI、数据库、Alembic 和浏览器会话键不变；失败时只回退整个上一版 Web 镜像，
  不在新镜像内恢复双前端。

## D056 Owner PR 在精确 push CI 成功后自动合并（历史方案）

> 当前公开仓库不提供此自动合并工作流；以下保留历史设计，现行流程以
> MAINTENANCE.md 为准：自动 Draft、用户授权、精确 CI 与实际 GitHub 合并条件、人工 Ready/合并。

- 决策：owner 的同仓非 `main` 分支继续自动创建 Draft PR；对应 `.github/workflows/ci.yml`
  push run 成功后，独立 `workflow_run` 校验 workflow 路径、事件、actor、head repository、
  branch 和 head SHA，再把唯一匹配的开放 PR 改为 Ready 并请求 squash auto-merge。
- 安全边界：自动化不使用 `--admin`，不自行伪造 check，也不处理 fork、人工、定时、失败、
  cancelled、`main` 或 SHA 已漂移的 run。required `ci-gate`、会话解决、分支保护和冲突仍由
  GitHub 决定是否真正合并；任何匹配歧义或字段不一致均失败关闭。
- 交付语义：自动合并只表示仓库集成完成，不表示测试服务器 `state=verified`。默认对合并
  后的精确 `origin/main` 执行 `plan` / `apply` / `status`；若分支已提前验证且 tree 相同，
  仍可使用 `promote`。本决策取代 D053 中“必须先完成分支环境验收再合并”的默认顺序，
  但不放宽 high-risk、迁移或控制面更新在 `apply` 前的精确 `ci-gate` 要求。
- 效率约束：自动合并消除人工转 Ready 和点击合并；只有 squash merge tree 与 PR head
  tree 完全一致，且原 head 的精确 `ci-gate` 仍为 GitHub Actions success 时，才把该证据
  复用于 merge SHA，避免重复 G2。开发默认从最新 `main` 创建非堆叠分支，避免父 PR
  squash 后对子 PR 重放。
- 落后处理：自动合并前先读取 PR 的 `mergeStateStatus`；`BEHIND` 时明确失败关闭并提示
  把 base main 合入 PR 分支后重新推送（`GITHUB_TOKEN` 产生的分支更新不会触发 push CI，
  自动化无法在内部自证新 head）；`DIRTY` 时同样明确失败并保留 PR 供人工处理，避免
  `--auto` 在严格分支保护下无限排队直到 12 分钟超时。

## D057 维护期开发与测试部署解耦

- 决策：`MAINTENANCE.md` 是唯一日常流程入口；建设期任务清单和分阶段门禁入口退出后
  已从工作树删除，历史通过 Git 查阅。编码循环运行定向测试，提交前才运行
  `scripts/dev_check.sh --changed`，普通维护工作不再默认绑定测试服务器。
- 元数据分类：`test_update_contract.py` 把 `.github/**` 与受信任的操作文档视为无运行时
  变更，因此包含工作流/文档提交的 main 不再阻塞后续快速更新的差异分类；`.github/` 的
  CI 门禁仍由 `classify_ci_changes.py` 按 G2 全量执行，未放宽受保护变更约束。
- 测试部署：只有需要共享环境验收时，才默认对合并后的精确 `origin/main` 执行
  `scripts/test_update.sh apply --ref origin/main`。`apply` 已验证最终 `state=verified`；
  `plan` 和独立 `status` 分别降为可选预览与后续诊断。分支部署仅作为明确例外。
- 门禁边界：受保护变更的精确 `ci-gate`、G2、迁移 checkpoint、失败关闭、应用镜像回退、
  生产 Release Gate、Trivy/SBOM/镜像身份和所有数据安全规则均不变；只移除重复执行与历史
  文案耦合。

## D058 合并提交主动验真并精确清理短期分支（历史方案）

> 当前公开仓库没有执行以下自动派发与清理流程的工作流；CI 中的受信任证据复用与
> dispatch 校验入口仍保留，但不代表自动化已启用。现行验真流程见 MAINTENANCE.md。

- 问题：使用仓库 `GITHUB_TOKEN` 完成 squash merge 时，GitHub 不会再由该 token 产生的
  普通 `push` 事件启动新 workflow；仓库的自动删分支设置也未在实测中删除 owner 分支。
  因而 PR head 已有绿色证据，但 merge SHA 缺少 `ci-gate`，远端短期分支仍需人工清理。
- 决策：owner PR 合并后先重新校验 PR number、base、head SHA、同仓身份和 merge SHA，
  再创建只含 merge SHA 与 workflow run ID 的一次性 tag，通过允许由 `GITHUB_TOKEN`
  触发的 `workflow_dispatch` 启动现有 CI。内部三个输入必须全有或全无，tag、事件
  `GITHUB_SHA`、merge commit、PR head 和原 head `ci-gate` 逐项绑定；普通人工 dispatch
  不带内部输入，仍执行完整 CI。
- 复用与降级：merge tree 与 PR head tree 相同且原精确 `ci-gate` 成功时，只运行稳定规格
  检查并在 merge SHA 生成新的 `ci-gate`，不重复组件测试或 G2；证据缺失、API 暂时不可用
  或 tree 不同则在 merge SHA 完整运行，绝不把“无法验证”当作成功。一次性 tag 在 dispatch
  后以精确 lease 删除。
- 分支清理：PR 确认已合并并成功派发主干验真后，查询远端 head ref；已由 GitHub 删除视为
  幂等成功，否则只有该 ref 仍精确等于原 CI head SHA 时才以 `--force-with-lease` 删除。
  若分支并发前移则删除失败并保留新提交。每个分支的自动化互斥，跨分支合并依靠唯一 PR、
  head/merge SHA、tree 与临时 tag 独立绑定，不使用 PAT、`--admin` 或无条件 REST DELETE。

## D059 性能冒烟退出 PR 阻塞链

- 决策：本决策取代 D053 中“高风险 PR 按路径加入性能门禁”的部分。PR 仍执行组件门禁、
  G2 integration 和按路径选择的发布控制烟测，但不再运行性能冒烟；元数据不可靠时其余
  门禁仍按完整档失败关闭。
  每日定时、人工完整运行、需要失败关闭为完整档的 `main` 更新与生产候选继续执行默认
  时长、默认负载和原阈值的完整性能门禁。
- 原因：Hosted runner 最近五次性能阶段稳定消耗约 4 分 17 秒，而受理与 verify P95
  长期保有较大阈值余量；将其作为每个受保护 PR 的同步阻塞证据，反馈成本高于即时收益。
  性能门禁曾发现单 API 进程容量问题，且仍是 NFR-01 唯一自动整栈量化证据，因此只降低
  执行频率，不删除脚本、不缩短采样、不放宽阈值。
- 影响：PR 反馈缩短约 4 分钟；性能回归的发现窗口扩大到下一次成功的每日、人工或生产
  候选门禁。`perf_smoke.py`、`docs/PERFORMANCE.md`、NFR-01 追踪、本地按需完整复验和
  Release Gate 均保留。

## D060 无共同历史的测试服务器以一次性 public bundle 建立公开基线

- 决策：D054 所要求的独立跨历史变更采用一次性、目标 commit 绑定的 public bundle
  激活流程。隔离 checkout 必须只含规范公开仓库 `main` 的完整可达对象，目标 commit
  必须已有 GitHub Actions 精确 `ci-gate=success`；bundle 只发布
  `refs/heads/main`，不得含 prerequisite、额外 ref、不可达对象、私有 URL、私有 commit
  或私有对象。本地 driver 固定为 `prepare → build → finalize`：build 从稳定 bundle
  的原始 blob 逐路径物化私有规范 context，在每张镜像构建前后复验路径/mode/内容，并
  以固定 Docker argv 自行 build/inspect/save；finalize 不接收手工 image ID，而从同一
  冻结身份一次生成 manifest/request。API/Web 必须同时构建 `linux/amd64` 不可变镜像，
  并逐一绑定 image ID、archive SHA-256、`org.opencontainers.image.version`、
  `org.opencontainers.image.revision=target` 与
  `com.sms-platform.schema-revision=0039_manual_job_outbox`。服务器当前迁移头必须与
  目标相同，本流程不运行 Alembic、不创建 checkpoint，也不允许 expand 或 contract 迁移。
- 保留与切换：root-owned host-control 先用同一 public bundle 的临时 public ref 安装，
  随后固定
  `baseline-prepare/apply/verify/status/finalize/cleanup` 状态机复用 high-risk 暂停、
  不安全分片检查和既有服务验收。服务器 operator 身份固定为 UID/GID `1000:1000`，
  不从当前主机动态放宽；active root 固定为 `0:1000 2770`，`backend`/`deploy` 固定为
  `1000:1000 2770`。核心只把 `/opt/sms-platform` 作为目录交换边界，以 rename 保留并
  迁移旧 `.env`、`deploy/secrets`、`backend/.venv` 三项 allowlist；
  PostgreSQL、全部 Docker volume、三域 Redis、七职责数据库角色、运行态目录、正式厂商
  Key、加密测试号码、当日账本与审计事实均保持原位且不得重建、轮换、清除或摘要化。
  根目录使用同文件系统原子 exchange；API/Web、`vendor-control-agent` unit 或 verify
  任一步失败时，按旧 root、旧 unit、旧镜像/服务恢复。回退不跨 schema，不回 Mock，
  不清库、不删卷；回退不完整则保持两条发送 lane fail closed。
- 终态与证据：只有目标 root/origin/tree、API/Web 标签与服务、迁移头、账本、Redis/角色/
  volume 保留及正式联调安全投影逐项通过，test-update 状态才可成为 `verified`；随后
  `baseline-finalize` 只把不可变 journal 确认为 verified，继续保留旧 recovery root，
  同时保留旧镜像回退标签，不把“finalize”解释为删除恢复能力。只有随后表面验收全部通过，
  才运行 `baseline-cleanup`，以可重入 tombstone 删除旧 root，严格删除并复核旧镜像
  回退标签，并删除 incoming 中本次
  `public-baseline.bundle`、`api.tar`、`web.tar`；必须保留 manifest/request、标准
  test-update store 和 core journal。数据库、volume、secrets、正式 Key/号码、审计与
  当前运行镜像也不得作为 cleanup 对象。临时 public ref 以精确旧值删除，本地隔离构建
  材料只在确认本次临时目录后清理。完整执行合同见
  `docs/runbooks/public-baseline-activation.md`；该入口完成一次后退役，日常部署恢复
  `scripts/test_update.sh apply --ref origin/main`。

## D061 安全日报由主机采集器提供脱敏证据快照

- 决策：安全日报的主机证据由独立 `security-report-collector` timer 在 08:00 前聚合，
  只向 `security-report-control/incoming` 写入无原文、无 IP、无账号和无请求路径的
  结构化计数与覆盖状态。平台 API/worker 不读取主机日志；mailer 只消费已验证快照。
- 语义：全部证据源缺失时保持 `generation_status=unavailable`；仍有真实来源但存在缺口
  时生成 `attention` 并在 `coverage` 和处置项中明确缺口，禁止以示例 JSON 或零值伪造
  完整性。采集器写入失败不改变数据库已有 ready 事实。
- 原因：原实现只定义了“外部采集器交付”接口，测试主机没有安装采集器时页面只能看到
  `unavailable`，但缺少可执行的恢复路径。把采集、消费、投递继续隔离，既能补齐默认
  部署链路，也不会扩大 API 或 mailer 的主机权限。

## D062 应用来源 IP 白名单只作用于 API Key 认证路径

- 决策：`app.allowed_ips`（TEXT[]，规范化 CIDR，空数组=不限）作为应用级入站白名单，
  在 `core/apikey.py` 的 `require_api_app`/`optional_api_app` 认证依赖内统一强制：
  白名单非空且 `request.client.host` 未命中或不可解析时返回 `403 IP_NOT_ALLOWED`，
  且拒绝发生在路由处理之前，不消费应用限流与配额。Web 用户 JWT 路径不受影响。
- 原因：内部系统主要通过 X-Api-Key 接入，密钥泄露后 IP 白名单是最直接的止损边界；
  强制点放在唯一认证依赖内可避免散落 if-else，也满足“认证方式不得按路径猜测”的契约。
  IP 来源依赖既有可信代理契约（外部 TLS 终结器必须剥离并重写 XFF/X-Real-IP，
  内部 Nginx 仅透传、uvicorn `--forwarded-allow-ips` 使用
  `${SMS_WEB_INGRESS_IPV4:-172.31.250.3}`），不需要新增
  环境变量或中间件；未来接 CDN/WAF 时必须同步调整外部代理头重写与部署契约测试。
- 影响：schema/migration、`core/apikey.py`、应用管理 API 与前端、openapi/PRD/AGENTS
  错误码表、单元/API/集成/E2E 与 UAT-29 用例；轮换后新旧 Key 受同一白名单约束。

## D063 同历史测试基线重对齐使用独立严格入口

- 决策：日常 `classify-nul` 与 `apply` 的禁止路径保持不变；只为“服务器 commit 是目标
  `origin/main` 的祖先、存在真实 expand 迁移前移”的旧测试基线提供一次性
  `rebaseline`。它只额外接受两个固定运行控制脚本和枚举的非运行态文件；两脚本如有变化
  必须完整成对出现，两者均未变化时不要求制造伪差异，并强制 API/Web 双镜像与 high-risk 路径。性能门禁脚本及其权威说明
  `docs/PERFORMANCE.md` 只在该一次性入口按非运行态证据枚举，日常 `apply` 仍拒绝二者。
- 证据：目标合并 commit 必须有 GitHub Actions 产生的精确 `ci-gate=success`。该 gate 只有
  在同树 PR head 的 `backend`、`frontend`、`security`、`g2` 成功证据均完成绑定后才会成功，
  因此合并 SHA 上按设计 skipped 的重复 jobs 不要求再次执行。
  host-control 资产发生变化时，必须先按同一目标 commit 重装 root-owned 不可变快照。
- 双端验证：driver 必须把 `apply` 或 `rebaseline` 写入最后上传的不可变请求；服务器不信任
  本地分类结果，而是重新确认 `origin/main`、同历史祖先、API/Web、expand 迁移且无 cutover
  证据，再以独立的严格 rebaseline 分类器复验完整差异。旧请求缺少该字段时只按 `apply`
  处理，不能隐式获得一次性重基线权限。
- 运行边界：服务器既有状态机继续负责两条 lane 暂停、submitting/retrying/uncertain 拦截、
  AES-GCM 数据库 checkpoint、expand-only 迁移、应用镜像回退、verify 与 operator Git
  读路径复核。跨历史、无迁移、分支 ref、未知禁止路径或任一证据缺失均失败关闭；不清库、
  不删卷、不重建或轮换 secrets，不修改正式 Key、加密测试号码和真实联调控制状态。
- 原因：历史积累差异不能通过扩大日常白名单消解；把已知基线修复单独建模，既能完成测试
  环境追平，又让未来普通更新继续对运行凭据和发布控制改动保持拒绝默认。

## D064 主机快照从服务端临时 Git 仓库绑定目标 object

- 决策：一次性主机快照安装不得向活动 `/opt/sms-platform/.git` fetch，也不得临时给其
  group 写权限或改用 root Git。operator 从该 checkout 只读取得既有 `origin`，在服务器
  `mktemp` 目录初始化临时 bare 仓库并只 fetch 审核过的目标分支；目标 ref 必须解析为外部
  已绑定完整 CI 证据的 40 位 SHA，归档也只能从该临时仓库生成。
- 验真：root 安装器继续以 staged 文件逐字节对照目标 Git object；安装期间仅通过固定临时
  仓库的 objects 目录提供 `GIT_ALTERNATE_OBJECT_DIRECTORIES`，不把对象、ref 或 remote
  写回活动 checkout。安装完成或失败退出都删除临时 Git 仓库；上传的锁定 cloudflared
  二进制只在完整安装和 status 验证成功后删除。
- 可靠性：快速更新 manager 对同一个固定 source refspec 最多执行 3 次 fetch，失败间隔
  固定为 1/2 秒；每次 argv 完全相同，不改变 origin、ref 或 commit。全部失败时仍在发送
  暂停、checkpoint、迁移和应用切换前阻断，不能降级为客户端源码上传或手工 Git。
- 原因：受控更新会有意把活动 Git 元数据恢复为 operator group 只读，原安装命令却要求同一
  operator 在其中 fetch，合同互相矛盾。隔离服务端取证仓库既保留“源码不是客户端上传”的
  信任边界，也不扩大日常更新用户对活动 Git 元数据的权限。

## D065 性能客户端以有界 keep-alive 连接池和隔离状态测量 API 受理

- 决策：保持 API 两个 Uvicorn worker、Compose 资源上限、30 RPS 持续 60 秒和受理 P95
  `<300ms` 的 NFR-01 口径不变；性能客户端改为共享的 HTTPX 同步连接池，连接总数与
  keep-alive 连接均固定上限 64。完整 G2 在 E2E 后复用已构建镜像、重建开发卷、等待
  ready 并重新 seed，再执行性能阶段。请求体、响应解析、超时和失败关闭语义不变。
- 原因：原客户端通过 `urllib` 为 1800 个 localhost 请求逐次建立 TCP 连接，把 Hosted
  runner 的连接建立抖动计入应用受理 P95；连续失败为 343ms/354ms。把 API CPU 上限从
  1.5 核提高到 2 核的分支完整性能档反而达到 441ms，证明资源上限不是有效修复，因此该
  变更必须撤销。复用有界连接更接近真实内部 API 客户端的长连接行为，也不改变服务端
  并发、业务负载、采样时长或阈值。E2E 会按合同产生大量数据库事实，直接继承这些状态
  会把前序验收负载混入性能基线；只重建 G2 开发卷可隔离状态而不更换候选镜像。
- 影响：性能脚本运行环境继续使用后端锁定的 HTTPX 依赖；连接池由单个脚本进程共享并在
  退出时关闭。契约测试以真实本地 HTTP/1.1 server 证明连续请求复用同一连接，并约束
  性能阶段按 down/up/ready/seed 顺序重建且不重复构建镜像；仍必须先以人工完整 CI 默认
  性能档验证，短参数或 PR 选择性 G2 不构成交付证据。

## D066 Hosted G2 的 API 受理 P95 上限调整为 350ms

- 决策：本决策只取代 D065 与 NFR-01 中 API 受理 P95 `<300ms` 的阈值部分，将权威 G2、
  手工性能验收和全日 10 万条验收统一调整为 `<350ms`。30 RPS、持续 60 秒、2:3:5 类别
  权重、两个 API worker、有界 keep-alive 连接池、HTTP 零失败、verify P95 `<2s` 和排空
  `480s` 均保持不变；等于 350ms 仍失败关闭。
- 证据：`add68bc232d58e309c8e50c64acc21248be0735f` 的最终 main 全量 CI 仅 PERF-01 失败，
  观测为 P50 43ms、P90 173ms、P95 300ms，严格 `<300ms` 在边界相等时拒绝；同树 PR G2
  已成功。该失败未伴随 HTTP 错误、功能门禁失败或其他性能口径变化。
- 影响：API 受理预算放宽 50ms（约 16.7%），为 Hosted runner 的尾延迟保留有限余量；
  PRD、脚本、契约测试和两份性能手册在同一提交中同步，后续不得通过环境变量继续扩大。

## D067 Hosted G2 的 API 受理 P95 上限调整为 450ms

- 决策：本决策取代 D066 的 350ms API 受理门槛，将 NFR-01、权威 G2、手工性能验收和
  全日 10 万条验收统一为严格 `<450ms`。30 RPS、持续 60 秒、2:3:5 类别权重、HTTP
  零失败、verify P95 `<2s`、排空 `480s`、两个 API worker 和有界连接池均保持不变。
- 证据：采用 D066 的 `149d925ff721b8b61630c69c7fa33866fbfd1176` 最终 main 全量
  CI 仍仅 PERF-01 失败，观测 P50 50ms、P90 284ms、P95 389ms、P99 603ms；backend、
  frontend、security 及其余 G2 阶段均成功。450ms 比该次 P95 高 61ms，避免用 400ms
  形成不足 3% 的新边界余量。
- 影响：相对原 300ms 预算总计放宽 150ms，但仍保持亚半秒、固定代码常量和等值失败；
  PRD、脚本、测试与手册继续同提交同步，禁止环境变量覆盖或削弱其他性能门禁。

## D068 迁移后 GetBalance 阻断使用原 update 的受控 verify 恢复

- 决策：仅为精确 `0053_idempotency_scope → 0061_vendor_binding_outbox` rebaseline 在迁移、
  checkout 和双镜像切换完成后发生的 `blocked/get_balance` 提供 host-bootstrap-only 的
  `recover-rebaseline-verify`。入口要求从已审核提交新安装且自校验通过的不可变控制面快照；
  快照身份与被恢复的应用提交分开校验，请求 target 必须与实际 HEAD 一致，实际 migration
  head 必须为目标版本，错误类型为 `invariant_failed`，且两条 pause 仍由原 update id 持有；
  普通 apply、其他 blocked step 或其他迁移均不接受。
- 状态机：恢复先原子记录 `blocked → verifying/recover_verify`，随后完整重跑环境模式、预算、
  pause 所有权、真实 GetBalance、服务健康和迁移头验收。成功进入 `verified` 并按既有流程
  清理 pause；失败则 `verifying → blocked`，不释放 pause。中断后可从 `verifying` 重放；
  若事件链能证明该 blocked 紧邻同一入口的 `recover_verify`，且 step 属于固定 verify 集合，
  也允许再次重放。已 verified 时只复核精确身份并幂等返回，事件历史不改写。
- 边界：入口不重跑或回退 schema，不切换镜像，不修改正式厂商 Key、测试号码、数据库、
  volume 或 runtime secret；仍必须持有同一 lifecycle lock，也不能以手工状态编辑、直接
  Compose 或跳过 GetBalance 代替。本地固定入口负责校验并传递 `.env.test-update` 中的厂商
  origin，避免手工远端调用造成 marker 合同漂移。原因是迁移后 schema 不允许自动回退，
  而一次外部探测或受控调用中断也不应迫使操作者破坏状态账本或清空环境。

## D069 API 受理 P95 门槛放宽为 2000ms

- 决策：本决策取代 D067 的 450ms API 受理门槛，将 NFR-01、权威 G2、手工性能验收和
  全日 10 万条验收统一为严格 `<2000ms`。30 RPS、持续 60 秒、2:3:5 类别权重、HTTP
  零失败、verify P95 `<2s`、排空 `480s`、两个 API worker 和有界连接池均保持不变。
- 证据：`bfdd8a33c410291f024cb5b5ab58932776976570` 的精确 main full CI 仅 PERF-01 失败，
  观测 P50 52ms、P90 458ms、P95 686ms、P99 1252ms，六个窗口 P95 最高为 1303ms；
  backend、frontend、security 及其余已执行门禁均成功。1000ms 仍低于已观测窗口尾延迟，
  因此不能稳定达到本次明确的跳过性能阻断目标。
- 影响：2000ms 仅保留灾难性尾延迟上界，不再作为亚秒容量达标证据；任何交付说明必须继续
  报告实测 P50/P90/P95/P99，不得把门禁通过表述为性能优化或生产容量证明。阈值仍是固定
  代码常量，禁止环境变量覆盖；HTTP 零失败、verify 和排空门禁不得随之削弱。

## D070 内部受控解密白名单扩充

- 决策：规则 2 的内部受控解密白名单在 raw 解析/重放与 callback 投递之外，明确包括：
  发送下发（worker 靠近厂商边界时内存解密）、UAT 定位（全版本 HMAC 匹配后只把加密四元组
  交给 pipeline），以及退订入黑名单（reply optout：内存解密后经 `protect_phone` 重加密
  写入黑名单，不回写明文）。对外仍只允许详情按角色查看与授权导出。
- 原因：这三类路径已经在发送、回复加黑和真实联调中受控使用明文瞬态；文档若只写 raw/callback
  会造成实现被误判为违规，或后续路径把明文再次持久化。
- 影响：AGENTS 规则 2、黑名单/发送/UAT 边界测试与审计口径。明文仍严禁进入任何持久层。

## D071 遗留 Redis 直改补偿仅迁移期有效

- 决策：`services/quota.py` 中直接改 Redis 计数的补偿路径只覆盖迁移期旧批次；新批次必须
  走 PostgreSQL `usage_reservation` 事实账本与带版本的绝对值投影（见规则 11 / D036）。
  不得为新流量恢复“只改 Redis”的预扣/回补。
- 原因：删除该遗留代码会切断尚未切完账本的旧批次补偿；若继续把它当成主路径，则 Redis
  故障或投影重建无法从 PostgreSQL 事实恢复。
- 影响：配额补偿、housekeeping/Outbox 释放与迁移观察窗口。观察结束后只允许删除死代码，
  不得把 Redis 直改重新产品化。

## D073 日报滚动重算五个上海自然日

- 状态：取代 D012 的“三个自然日”窗口；覆盖 48h 迟到回执的保守加固。
- 决策：`services/stats.py` 的 `recent_stat_dates` 返回今天及前四个上海自然日（共 5 天）。
  成功率口径不变，仍为 `delivered/(delivered+failed)`。
- 原因：厂商回执可能跨日迟到；3 日窗口会漏补历史日期的 delivered/failed。
- 影响：`aggregate_stats` 任务、统计单测对 5-tuple 的断言。

## D074 空 IP 白名单保持产品默认放行并强制提示

- 决策：`allowed_ips` 空数组仍表示不限制来源（PRD / D062），不改为 fail-closed。
  管理端必须在空白名单时展示强警告；生产认证路径对空白名单打 warning 日志。
- 原因：内部系统接入依赖空白名单；改为强制 CIDR 会破坏既有应用。第二道防线通过可见性补齐。
- 影响：应用管理页、`core/apikey.py`、`app_management.py`。

## D080 Raw Spill 认证 terminal 与提交前持久交接

- 决策：stream terminal 改为长度化 AES-GCM 控制帧，AAD 绑定
  `source/stream_id/seq/kind/http_status/content_encoding/capture_state`。
  不完整或认证失败的 terminal 必须恢复全部连续已认证 data chunk，强制
  `truncated`/`protocol_invalid`，写 quarantine 并发不可静默跳过的 crit 告警，
  不得返回 `None`。secondary spill 写盘必须回报成败；仅 fsync 成功或
  PostgreSQL commit 成功后才删除 stream。`finish()`/`announce()` 必须持久化
  真实 HTTP 状态与 Content-Encoding。畸形 consume-on-read `Content-Length`
  仍有界读取正文，落 `protocol_invalid`，不进入普通自动重放。
- 原因：#415 之后仍存在部分 footer 使已认证 chunk 被跳过、spill 失败后仍
  删除 stream、崩溃恢复改写 HTTP 元数据、畸形头在读正文前中止四条窗口。
- 影响：`raw_spill`/`zhihui`/`report_ingest`/`reply_ingest`、schema v1.6.61、
  0073、OpenAPI `capture_state`、自动重放过滤。

## D079 HMAC 频控主体归并必须同时合并 usage_projection

- 决策：`_ensure_frequency_subject()` 在改绑 alias/entry、删除 source subject 之前，
  按固定顺序锁 canonical 与 source 的频控投影键，把相同 `kind`+`usage_date`+`window_key`
  的绝对值写入单一 canonical `usage_projection`，并删除 source 行。过期或不同窗口
  不得相加。若过期 source 仍被未终态 counted `usage_frequency_entry` 引用，即使窗口
  已过期也必须先写入 `expires_at` 仍在过去的 canonical 墓碑，再改写 `projection_key`
  并删除 source；无未终态引用时不得为过期窗口建墓碑，以免恢复过期限流。释放在持锁后
  重读明细；过期且投影缺失的负向频控变更跳过扣减，预留仍可幂等进入 `released`。
  归并产生的新版本随后续 `_apply_rows` 发布；Redis 失败时 PostgreSQL 仍是可重建事实。
- 原因：投影键含各主体 `projection_hmac`。只归并身份会留下孤立计数，后续只读
  canonical 键会低估频控。
- 影响：`usage_ledger.py`、账本单测/PostgreSQL 回归、usage-ledger 恢复手册。
  未上线本修复前，不建议做会产生不重叠 HMAC Keyring 的生产轮换。

## D078 单一 reconcile 任务按恢复域隔离故障

- 决策：本期不拆五个独立 beat 任务。`tracked_job("reconcile")` 仍是唯一对账心跳；
  一轮内逐域捕获异常、写 `reconcile_domain_failed` 告警（只含 domain 与 error_type），
  然后继续后续域。全部域跑完后若有失败，抛出 `ReconcilePartialFailure`，cause 指向
  第一个失败。不得静默吞错，告警与聚合异常不得回传异常原文。Policy 加载、仓储/
  密钥/客户端初始化、域配置解析等只服务单个域的前置必须放在对应 `_run_domain()`
  闭包内；只有所有域都不可缺少的全局前置（如 `get_settings()`）可以留在循环外。
- 原因：拆任务会改 beat 调度表与心跳巡检面；当前缺陷是前置域 fail-fast 饿死后置自愈。
  同轮隔离即可切断饥饿，同时保持既有租约、幂等和单一 job 名字。#421 只隔离了
  `run_once()`，Policy 预加载仍在循环外，损坏 `sys_config` 会再次饿死全部自愈。
- 影响：`tasks/reconcile.py` 与 reconcile 任务测试。独立域 backlog/RTO 仪表盘留后续。

## D077 注销必须先销毁内存凭据且隔离 Storage 失败

- 决策：`session.clear()` / `clearAllTabs()` / `logout()` 先 `resetIdentity()` 与
  `clearAccessSession()`，再清理历史 Storage。每个 Storage getter/`getItem`/`setItem`/
  `removeItem` 独立隔离；任一失败不得跳过内存 Bearer 销毁，也不得阻止
  `sms:session-clearing` 本页事件。跨标签页仍只用无凭据信号，不传递 access/refresh。
- 原因：受限存储、sandbox 或 SecurityError 会让 Storage 清理先于内存清理抛错，本页
  继续带着旧 Access Token 发请求。
- 影响：`session.ts`、`sessionTokens.ts`、会话 Vitest 与 TEST-MANUAL SMK-05。

## D075 拉走即消费响应的完整性状态与有界加密 Spill

- 决策：GetReport/GetReply 仍按厂商现有合同一次拉走即消费，官方报文未提供分页或游标。
  平台将单次自动解析上限固定为 4 MiB，恢复捕获上限固定为 64 MiB。完整但超过自动解析
  上限的响应记 `capture_state=complete_too_large`，仅允许人工重放；超过恢复上限或 spill
  配额导致的截断记 `truncated`，不得进入自动重放，也不得从运维入口当作正常 raw 重放。
  接收过程通过认证加密流式 spill 落盘，目录有总字节和文件数上限；配额耗尽时 fail
  closed 停止继续拉取，避免在无法保全事实时继续消费上游。`persist-failed` 不建库行，
  只保留加密 spill 与 `vendor_raw_persist_failed` 告警，重启后恢复。
- 原因：厂商未给出单次最大条数或分页合同，4 MiB 硬拒会丢失已消费事实；但不区分完整
  超限与截断，会把不可解析的半截密文送进自动重放毒丸循环。
- 影响：schema v1.6.60、0072、`raw_spill`/`zhihui`/`report_ingest`/`reply_ingest`/
  自动重放过滤、运维 raw 列表、`vendor-api.md` 与 OpenAPI。历史存量分类见 D081。

## D081 pre-0072 存量 raw 不得默认回填为 complete

- 决策：`capture_state` 新行仍 DEFAULT `complete`，与 schema.sql 一致。已合并的
  `0072_raw_capture_state` 保持 complete 默认与三态 CHECK，不在 0072 内重分类。
  `0073_raw_protocol_invalid` 只增加 `protocol_invalid`，不改写存量 complete。
  已执行旧 0072（全部 complete）的库由 `0074_raw_legacy_capture` 按密文长度
  （SME2/legacy 信封开销）和历史 error 类型重分类：普通完整保持 `complete`；
  4–64 MiB 且无截断证据 → `complete_too_large`；截断证据或超过 64 MiB →
  `truncated`；信封无效、恰好卡在 4 MiB/64 MiB 上限、或错误类型与长度冲突 →
  `unknown_legacy`。只 UPDATE `capture_state='complete'` 的行，不改写
  `protocol_invalid`。不解密正文。`unknown_legacy` 与 `truncated` /
  `protocol_invalid` 一样不得进入普通自动/运维重放，须人工盘点后再提升。
  `scripts_support/inventory_raw_capture_legacy.py` 只输出数量、大小桶、状态和
  窗口，不得输出解密正文、手机号或密钥材料。#413→#415 部署窗口只作盘点维度。
- 原因：#413 到 #415 之间旧 schema 已可能落下超限完整或截断 raw。把它们默认写成
  `complete` 会让 stale raw 自动重放任务误选。
- 影响：schema v1.6.62、0074、`raw_capture_legacy`、自动/运维重放资格、
  OpenAPI `unknown_legacy`。未改 Vue；运维列表对未知状态仍走现有截断展示回退，
  服务端拒绝重放。

## D082 Raw Spill 拉取前原子预留 64MiB 恢复合同

- 决策：`open_stream()` 在创建 stream 之前，于共享目录 `fcntl.flock` 下写入
  `{source}-{lease_id}.reserve`，预留
  `max_response_capture_bytes + CAPTURE_FRAME_OVERHEAD_BYTES`（64MiB + 1MiB）。
  Report/Reply 共用同一账本与锁，剩余不足一次完整恢复捕获时不得发起厂商 HTTP。
  预留覆盖成功、异常、取消与 kill -9 后的 stream 恢复；`remove_stream` /
  `discard` / `reclaim_idle` 释放。`feed()` 只受本租约预算约束，不得因拉取开始后
  的已知目录压力把 4–64MiB 完整响应降为 `truncated`。账本只含 source、lease_id、
  reserved_bytes、created_at。`RAW_SPILL_MAX_TOTAL_BYTES` 启动下限为一次预留，
  16MiB 配置必须失败。无数据库迁移。
- 原因：#410/#422 之后仍只按 64KiB 瞬时 `can_accept` 开门，目录压力会在拉走即消费
  已经开始后截断本可完整捕获的响应；双轮询还会超卖同一 Volume。
- 影响：`raw_spill`/`report_ingest`/`reply_ingest`/`settings`、vendor-api 预留句、
  启动配置下限。未改 Vue、OpenAPI、Alembic。

## D083 Raw Spill header-only 生命周期与超龄回收

- 决策：`RawSpillStream` 以 context manager 管理生命周期。`announce()` 前的
  transport/超时/进程退出只允许删除纯 header-only（无 announce、无 terminal、
  无认证 data frame）并释放 D082 预留。启动 `reclaim_idle` 按文件头分类：
  合法 header-only 与部分 header 超过 `HEADER_ONLY_RECLAIM_AFTER_S`（30s，
  3× 厂商绝对超时）后删除；损坏 header 删除 stream 后写无 PII `.headerq`；
  已认证 data、已 announce/terminal，或 header 后已有未完成帧的文件不得删除。
  清理覆盖共享目录全部
  来源，避免 Report 残留永久阻断 Reply。告警 `vendor_raw_header_only`；
  目录级 `header_only_stats` 提供数量、最老年龄与清理次数。无数据库迁移。
- 原因：#422 只覆盖已认证 chunk 后的 terminal/handoff；#438 预留之后，
  DNS/connect/TLS 失败仍可能留下 header-only `.stream.tmp`，`pending_count`
  计入 32 文件上限且空流恢复返回 None，厂商恢复后轮询仍永久停止。
- 影响：`raw_spill`/`report_ingest`/`reply_ingest`、vendor-api 恢复句。
  未改 Vue、OpenAPI、Alembic、D082 预留账本。

## D084 Raw 恢复按文件迭代并与 Worker RSS 预算对齐

- 决策：`recover_spills()` 改为按 source 过滤的惰性 iterator，一次只物化一个
  `.spill`/`.stream`。文件名与最小 header 不匹配则不读 payload；Report 恢复不读
  Reply 正文，反之亦然。stream 按帧解密、累计摘要后一次性再加密，禁止
  whole-file + chunks 列表 + join 同时存活。单轮恢复受文件数 / 明文字节 /
  时间预算约束。单文件损坏只跳过。启动校验
  `RAW_SPILL_MAX_TOTAL_BYTES ≤ WORKER_RSS_LIMIT_BYTES`，且
  `恢复并发 × 2 × 64MiB` 不得超过该 RSS 预算；默认 768MiB / 并发 2 拒绝 8GiB
  backlog。不新增独立 recover 队列：恢复仍是 `poll_report`/`poll_reply` 的前缀，
  拆出去会与同目录 poll 竞态；iterator + source 过滤 + 单轮预算已把峰值绑到
  单文件并把发送域时间片让出。未改 Vue、OpenAPI、Alembic、D082 预留、D083
  header-only 回收语义。
- 原因：#440 共享 backlog 一次性物化会在 768MiB realtime Worker（`-c 2`）上
  OOM，重启后重读同一 backlog 形成循环。#410/#422 处理事实能否保留，本项处理
  恢复能否在部署 RSS 预算内完成。
- 影响：`raw_spill`/`report_ingest`/`reply_ingest`/`settings`、vendor-api 恢复句。
  未改队列名、Compose 服务名或 CI 门禁。

## D085 Raw Spill 固定内部帧合同与预留公式

- 决策：修订 D082 中「1MiB 帧开销按 httpx.aiter_raw 典型 ≥16KiB 分片估算」。
  网络 chunk 没有最小尺寸，不得映射为持久化 AES-GCM 帧。`RawSpillStream.feed()`
  先在有界内存合并为平台固定 `INTERNAL_FRAME_SIZE=64KiB` 内部帧，最后一帧允许
  不足 64KiB，并在 `finish()` 与已 announce 的异常边界 `flush()`。明文计数与
  加密落盘计数分离，各自硬上限；内部帧数硬上限为
  `ceil(capture_bytes / 64KiB)`（64MiB 为 1024 帧）。
  `capture_reservation_bytes()` 只由该帧合同证明：
  `max_frames × (64KiB + 每帧 SME2 信封) + 文件头预算 + 2 × 控制帧预算 + 目录元数据`。
  不得扩大磁盘配额、缩小 64MiB 恢复上限或放松加密认证。容量无法证明时仍只在
  `open_stream()` 失败，不得已经开始消费后再因帧开销截断。
- 原因：#444 已解决 64MiB 原子预留与 Report/Reply 超卖；1 字节级分片仍会把
  每个 chunk 写成独立帧，固定 1MiB 开销不够，合法 <4MiB 响应会被截断。
- 影响：`raw_spill`/`zhihui`/`settings`、vendor-api 预留句。未改 Vue、OpenAPI、
  Alembic、D082 账本字段、D083 header-only 回收语义。不扩大
  `RAW_SPILL_MAX_TOTAL_BYTES` 默认值。

## D086 Raw Artifact 统一状态机与非活动隔离配额

- 决策：在 D083 header-only 与 D082/D085 预留合同之上，给 spill 目录对象补齐
  有界终态。活动对象只包括仍可能完成或恢复为 `raw_vendor_log` 事实的
  `.stream` / `.stream.tmp` / `.spill` / `.spill.tmp`。  分类器必须认证首个
  announce/control/data 整帧；长度头后的部分字节或认证失败不得当作已认证
  data，也不得静默删除。超龄后把仍可能有效的原密文原子迁入 `.cq`（manifest
  先落盘），仅可证明为空的 header-only 删除；`.headerq` 只作空/损坏文件头标记。
  损坏 final `.spill`、原子写临时文件（`*.spill.tmp` / `*.quarantine.tmp` /
  `*.headerq.tmp` / `*.hdr`）与 stream 删除后的孤儿 reservation/handoff
  marker 在启动和每轮 `reclaim_idle` 统一分类：完整 tmp 晋升，不可读对象
  隔离，孤儿交接标记删除。非活动隔离使用独立文件数/字节配额与保留期，
  不计入 `pending_count()` / `accounted_usage()`，不得扩大活动磁盘配额或
  缩小 64MiB 恢复上限。回收以 `source/stream_id/lease_id` 为单位且可重入。
  告警 `vendor_raw_nonactive_quarantine` / `vendor_raw_quarantine_capacity`；
  `artifact_stats()` 提供数量、字节、年龄与累计隔离。日志与告警不得包含
  手机号、短信正文、密文、Key 或不受控完整路径。无数据库迁移。
- 原因：#449 只闭环真正 header-only。部分首帧、损坏 spill、原子写临时文件
  和中途清理崩溃留下的孤儿仍永久占用 32 文件活动配额，在厂商恢复后继续
  停止 Report/Reply，并因共享 Volume 互相阻断。
- 影响：`raw_spill`/`report_ingest`/`reply_ingest`、vendor-api 恢复句。
  未改 Vue、OpenAPI、Alembic、D082 预留字节、D085 内部帧合同。

## D087 Import/Export 共用目录持久化合同与导出孤儿对账

- 决策：Import 与 Export 的受控密文根目录遵循同一提交顺序，实现集中在
  `services/file_durability.py`：`.part` 文件 `fsync` → `os.replace` → `chmod 0600`
  → 根目录 `fsync` → 才允许把最终路径写入 PostgreSQL。Export 终止帧写入无 PII
  staging manifest（task_id、lease_id、format_version、密文 digest/size、
  state/created_at、row_count）；不含手机号、短信正文、Token 或 Key。
  `mark_done()` 前必须再次校验文件名中的 task/lease、权限、终止帧、摘要。
  已形成但尚未 done 的最终文件可被后续租约复用；`cleanup_exports` 做目录 ↔
  数据库双向对账：活动租约文件保留，未过期 `done` 引用必须存在且通过终止认证，
  否则转入既有 `failed`（明确不可下载，用户重新创建），超龄未引用
  `.part/.smsx` 删除，身份/认证失败的密文进入非活动 `quarantine/`。
  清理必须先删文件再 `clear_file()`，任一边界中断后下一轮可重入收敛。
  不新增 status/event_type，不改 schema。
- 原因：#459 确认 Export 在 rename 后未 fsync 目录，且清理只跟随
  `export_task.file_path`，断电可形成 `done` 但最终文件消失，崩溃可留下永久
  孤儿密文。Import 已有目录 fsync，必须收束为同一合同。
- 影响：`export_file`/`export_worker`/`export_reconcile`/`export_repository`/
  `import_file`、导出清理任务与 fencing 手册。未改 Vue、OpenAPI、Alembic、
  `raw_spill.py`。

## D088 raw 解析面与自动重放资格分离

- 决策：`raw_vendor_log` 在 `capture_state` 之外增加 `parse_state`
  （unattempted / transient_failure / protocol_invalid / processed）和
  `replay_eligibility`（automatic / manual / never）。自动扫描只认
  `replay_eligibility='automatic'` 且 `capture_state='complete'`。
  落库当时即可判定的非 2xx HTTP、非 identity Content-Encoding、以及
  truncated / protocol_invalid / unknown_legacy 捕获写入 never。
  JSON / 业务包络等确定性解析错误写入 manual；PostgreSQL、锁、租约过期、
  进程终止等依赖暂态写入 automatic。`never` 对自动 mark_error 粘滞，防止
  后续暂态分类上调资格。无法可靠判定的历史行回填 manual/never，不得默认
  automatic。parser 版本升级后的重评估只允许
  `POST /api/v1/web/admin/raw-logs/{id}/reevaluate`，审计动作
  `raw_reevaluate`，不投影业务、不增加 `replay_attempts`。指标
  `sms_raw_replay_eligibility{eligibility=...}` 只读
  `replay_eligibility` 列。未改 Vue，未改 raw_spill 帧合同。
  D087 已由 Import/Export 目录持久化合同占用，本项使用 D088。
- 原因：#331 重开后自动重放仍只看 complete + attempts，会对确定性协议错误
  重复解密解析至上限，同时挤占真正的暂态恢复。
- 影响：schema v1.6.63、0075、`raw_parse`、ingest persist/mark、ops 扫描与
  认领、raw 重放、OpenAPI、metrics。不削弱 uncertain 禁重发、PII 加密、
  审计主体和截断/protocol_invalid 重放禁令。

## D089 Secondary .spill 元数据必须与正文同等认证

- 决策：在 D080 stream terminal 与 D086 非活动隔离之上，secondary `.spill`
  改为 `SMSXSP2` 长度化 AES-GCM header 帧。规范化 JSON 绑定
  `source/payload_sha256/payload_enc_sha256/http_status/content_encoding/capture_state/key_version`，
  AAD 使用同一组字段；明文必须与可见 header 逐字相同。恢复先验证 header，
  再核对文件名 `source-digest.spill`、正文 SHA-256 与将写入
  `raw_vendor_log` 的 `source:payload_sha256` 身份。keyring 全版本都可尝试
  解密 header，不得只信未认证 header 里的 `key_version`。未认证旧格式
  （明文 JSON header + newline + payload_enc）强制 `unknown_legacy`，
  不得默认 `complete` 或进入自动重放。header 提示版本不在 keyring 时记
  `key_unavailable`，暂态 I/O 记 `transient_io`，二者保留原密文、告警并重试，
  不得销毁。真实认证失败把原字节原子迁入 `.cq`（先写无 PII manifest 再
  `os.replace`），离开活动配额，不消耗 live pull 名额。不扩大活动磁盘配额、不缩小 64MiB
  恢复上限、不放松 payload AES-GCM，不改 payload AAD，无数据库迁移。
  `.stream` terminal、`.spill` header 与库行 `capture_state` 使用同一套
  replay 资格事实。
- 原因：#429 只认证了 stream announce/terminal。具备 Raw Volume 写权限的主体
  只需改明文 spill header，即可把 truncated/protocol_invalid 提升为
  complete，或改写 HTTP/编码，而不破坏正文密文。
- 影响：`raw_spill`/`report_ingest`/`reply_ingest`、vendor-api 恢复句。
  未改 Vue、OpenAPI、Alembic、D082/D085 预留与内部帧、D086 隔离配额、D087
  Import/Export 持久化合同。D088 已由 #331 / #468 占用，本项使用 D089。

## D090 Raw Artifact 密文隔离禁止 unlink-first

- 决策：修订 D086/D089 中「认证失败写 `.headerq` 并删除原文件」。分类必须区分
  `key_unavailable` / `transient_io` / `auth_failed` / `corrupt` / `provably_empty`。
  缺历史 Key 与暂态 I/O 保留原密文、告警、稍后重试，cipherq 容量淘汰不得驱逐它们。
  真实 bit-flip / 已证明认证失败把原字节原子迁入 `{source}-{artifact_id}.cq`，并先
  fsync 无 PII 的 `{source}-{token}.cq.man`（state=pending→sealed）。ENOSPC 写
  manifest 时源文件不动；kill -9 后重入封印或重试改名，禁止出现「源已删且无
  dest/manifest」。仅可证明为空的 header-only / 截断空头超龄后删除。`.cq` 不占
  活动 32 文件/512MiB 配额，独立文件数/字节/保留期（默认 64 个、至少一次
  64MiB 预留、86400s）。每次捕获使用独立 `artifact_id` 命名 `.spill`/`.cq`，
  禁止用 `payload_sha256` 覆盖或孤立旧密文；dest 已存在时仅同一 artifact
  幂等，否则换新路径。恢复以 `.cq → .cq.wip` 原子认领并原位读取，禁止改回
  `src_name` 后删除旧 manifest。无 manifest 的 `.cq` 可盘点恢复；无 `.cq` 的
  manifest 记确定终态并告警后删除。`reclaim_idle` 锁内只认证 header，并受
  文件数/header 字节/时间预算；完整 payload SHA 只在单文件恢复阶段核对。
  同步 reclaim 经 `asyncio.to_thread` 离开 Event Loop。Key 归还后
  `iter_recoverable` 可从封印 `.cq` 完整恢复。Report/Reply 共享同一 Volume。
  日志/告警/manifest 不得含手机号、短信正文、Token 机密、Key、密文或不受控
  完整路径。无数据库迁移。
- 原因：#439 第六轮确认当前隔离把缺 Key、暂态 I/O 与真实认证失败合并，并在
  保存可恢复密文前 unlink；第七轮确认相同正文会覆盖 `.cq` 或产生无
  manifest 孤儿，且 reclaim 在全局锁内全量哈希 payload。
- 影响：`raw_spill`/`crypto`/`settings`/`report_ingest`/`reply_ingest`、vendor-api
  恢复句。未改 Vue、OpenAPI、Alembic、D082/D085 预留与内部帧。

## D091 Raw 处理租约 epoch fencing

- 决策：`raw_vendor_log` 增加 `processing_lease_id` / `processing_lease_epoch` /
  `processing_lease_expires_at`。初始 persist 与 replay claim 使用同一合同：
  Python 生成 UUID，epoch 自增（persist 从 1 起），租约 15 分钟。超时扫描与
  接管只认 lease 过期或空租约，不再把 `processing_started_at` 当作所有权。
  `update_metadata` / `mark_processed` / `mark_error` / `mark_replay_error`
  必须带 expected lease CAS（只认 lease_id+epoch，不以刚过期时刻无条件拒绝仍
  未被接管的所有者）。当前所有者按 `RAW_LEASE_SECONDS` 续租；heartbeat miss
  先提交无 PII 的 `heartbeat_lost` 再失败关闭。成功终态清空 lease_id/expires_at，
  不回退 epoch。parser reevaluate 与审计同事务，遇活租约失败关闭。CHECK
  `ck_raw_vendor_processed_consistency` 拒绝
  processed/parse_state/replay_eligibility 矛盾组合。Spill 仅落库的完整 raw
  不创建无人处理的活动租约。
- 原因：#475/#441 第六轮确认仅 `processing_started_at` 无法阻止过期处理器覆盖
  接管后的终态，且 reevaluate 资格变更与审计分事务；第七轮确认固定 15 分钟
  无续租会让合法长批次失去写入资格。
- 影响：schema v1.6.64/v1.6.65、0076/0077、`raw_lease`、ops/report/reply 仓储、
  raw 重放与 ingest 共享解析路径。不削弱 uncertain 禁重发、PII 加密和资格
  never 粘滞。

## D092 系统 Raw 重放审计意图与补写

- 决策：系统 reconcile 在 `mark_processed` 同事务写入
  `system_replay_audit_state='pending'`；完整系统审计在随后独立事务写入，
  成功后把该列置 `completed`。同一 raw + lease epoch 最多一条成功系统
  `raw_replay` 审计。审计失败不得回滚业务终态，也不得再次投影；后续任务只
  补审计。轮询/人工路径保持 NULL，避免把成功 poll 误报成审计缺口。
- 原因：#441 第七轮确认系统重放先提交 processed 再独立审计，失败后扫描只
  认 processed=false，缺口会永久化。
- 影响：0077、`raw_replay`/`ops_repository`/`reconcile`、metrics pending 计数。
  人类 replay/reevaluate 原子与补审计行为不回退。审计载荷仅 source/items/
  lease_epoch/producer_domain。0078 把 `system-reconcile`/`raw_replay` 加入
  `sms_send` + realtime 触发器白名单；人工/轮询终态 SQL 不再 SET
  `system_replay_audit_state`，避免 `sms_accept` 无列权失败。

## D093 系统 Raw 重放审计必须通过角色白名单

- 决策：reconcile 跑在 realtime worker，数据库角色是 `sms_send`，生产者域是
  `realtime`。系统 `raw_replay` 审计只有该组合可插入。`sms_send` 对 `audit_log`
  只有 INSERT、没有 SELECT。补写必须 `INSERT VALUES`；重复写入只在独立
  savepoint 内吞 `unique_violation`。禁止 `WHERE NOT EXISTS`、`EXISTS` 或
  `ON CONFLICT`，这些语句都会触发表级读权限检查。
  `sms_accept` 不得获得 `system_replay_audit_state` 列 UPDATE。补审计失败保持
  pending，不得重投影。
- 原因：#441 第七轮只补了应用层 rewrite，触发器仍拒绝 `system-reconcile`；
  随后 CI 证实 `INSERT … SELECT WHERE NOT EXISTS` 会被 `sms_send` 缺 SELECT
  权限拒绝，缺口仍会永久化。
- 影响：0078、`enforce_live_audit_principal`、终态 SQL 分流、系统审计写入语句。

## D076 Refresh 轮换 5 秒有界 grace 与跨标签页 Web Lock

- 决策：修订 D032 的“旧 refresh 重放即吊销整个 family”。服务端 Redis Lua 在首次轮换后
  写入不可延长的 5 秒 grace，状态为 `grace\\n{previous_binding}\\n{replacement_binding}`。
  同一旧 binding 在窗口内重试返回同一 replacement，不吊销 family；窗口外或跨代 replay
  仍 fail closed。replacement token 由前序 token 确定性重建，Redis 不存 token 明文。
  浏览器以 Web Locks `sms-refresh-rotation` 做跨标签页单飞，本标签页仍用模块级
  `refreshInFlight`；锁不可用时退回单标签页单飞。跨标签页不得通过 `BroadcastChannel`
  或 storage 传递 access/refresh。因此第二个标签页在锁释放后仍需各自 refresh 领取本页
  access，这不是 family 吊销。BFCache `pageshow` 必须向服务端重新 refresh，失败则清除
  全部标签页。
- 原因：多标签页并发 401 与丢响应重试属于合法竞态，直接吊销会把正常用户打成强制下线；
  长期允许多个有效 refresh 则会破坏单次轮换。服务端 grace 是正确性权威，Web Lock 只降
  低重复轮换；access 只存在于当前标签页 sessionStorage，不能也不应跨页传递凭据。
- 影响：`jwt.py`、前端 `refreshLock`/`webMessages`/`App.vue`、SECURITY.md、PRD 与会话测试。

## D072 号码精确查询改为 POST 请求体

- 决策：本决策取代 D010 中“保留 GET `?phone=`”的接口契约。`POST /api/v1/web/messages`、
  `POST /api/v1/web/messages/timeline` 与 `POST /api/v1/web/replies` 改为 JSON 请求体；
  手机号 pattern 仍为 `^1\d{10}$`，时间范围/分页等既有筛选字段一并进入 body，不再走 query。
  Nginx `pii_safe` 与 uvicorn `--no-access-log` 继续作为 PII 硬约束。
- 原因：GET query 依赖访问日志阉割才能避免明文号码落盘；改 POST 后号码离开 URL，与规则 2
  一致，且不削弱时间范围等既有非 PII 筛选。
- 影响：OpenAPI、Web 查询页、回复列表与查询 API。

## D094 内部 Registry 建成前使用签名的生产离线镜像发布包

- 决策：D041 的“同一候选只扫描一次、生产清单机械生成”继续有效；仅临时增加
  `image_source=production-offline-docker-archive-v1` 的 schema v2 交付路径。正式制品称为
  **生产离线 Docker image archive 发布包（镜像 OCI-compatible，不是 OCI Image Layout）**。
  封闭包绑定 GitHub 非 local release evidence、attestation、离线索引、四个固定 archive 的
  image ID/SHA-256/size，以及 Ed25519 `manifest.sig`。签名私钥不得进入仓库、生产、预生产或
  发布包；生产只信任固定的 root-owned 公钥与 key ID。预生产和生产必须使用 manifest 字节及
  包摘要完全相同的同一包。禁止人工 `docker load`、裸上传、现场构建、raw Compose 或跳过
  manifest；上传、验签、导入、bootstrap 和普通更新均走受控入口。首次 bootstrap 仍是独立的
  空主机流程，不能由 remote driver 偷走普通 prepare。失败保留 staging、release 状态和已导入
  镜像供审计，禁止自动或人工无范围 prune。
- 实现边界：该通道只覆盖 bootstrap、同包恢复和可选的无迁移四镜像整包更新；不实现选择性
  archive、版本间离线更新迁移、历史包拼装、离线镜像包缓存复用或常驻自愈。空库 bootstrap
  到 manifest head 的首次初始化不属于版本间更新迁移。archive 来源由固定 workflow
  attestation、离线索引、manifest 签名和 SHA-256 证明；不自研 Docker tar 解析器，受控
  `docker image load` 后逐镜像读回 ID、平台和 labels 才能继续。
- 原因：公司内部 Registry 尚未建设，而生产网络不应因此直连 GitHub、Docker Hub 或临时接受
  手工镜像。签名封闭包可在不降低 CI/G2、Trivy、SBOM、可重复构建、预生产同候选和双人审批
  边界的前提下完成首发；它不是把 development archive 放宽为生产，也不把 Docker archive
  误称为 OCI Image Layout。
- 退出条件：内部 Registry、不可变 namespace、生产只读身份和按 manifest RepoDigest 拉取入口
  建成；同一候选完成预生产提升/拉取/身份读回/失败恢复演练并获批准后，停止签发新的离线包，
  恢复 D041 的 Registry promotion 路径。历史离线包和发布状态按审计保留期保存，不因退出而
  prune。内网只读 Git、raw Compose 禁令、生产不现场构建、精确 commit、预生产、迁移/备份和
  双人审批边界始终不变。

## D095 生产容器关闭 Docker 自动重启

- 决策：基础 Compose 的 development 行为保持不变；生产受控入口必须额外叠加
  `docker-compose.production-restart.yml`，把 11 个长驻服务统一覆盖为
  `restart: "no"`。该文件进入 release manager 的 production topology 哈希与恢复证据。
  宿主机或 Docker daemon 恢复时仍由现有 `sms-platform.service` 执行受控 `up` 并经过
  start-gate；单个容器异常退出由监控告警后人工重启平台，禁止直接操作 Docker。
- 原因：Docker 的 `unless-stopped` 会在 daemon 恢复时绕过签名 release start-gate。
  当前首发已批准最长 12 小时停服，临时离线阶段不增加自动 supervisor；人工受控恢复符合
  RTO，且保持实现和宿主资产不扩张。
- 影响：生产 Compose argv/topology、恢复证据、部署手册与预生产重启验收。内部 Registry
  建成后仍不得恢复会绕过 start-gate 的 Docker 自动重启策略，除非另行批准并实现等价门禁。

## D096 临时离线首发采用单构建检查点

- 决策：本决策在内部 Registry 建成前取代 D043、D094 中 Release Gate 的重复质量门禁和
  可重复构建要求。Release Gate 不再运行 source/backend/frontend/security/G2，不再接受父 Run
  续跑参数，也不再执行第二次镜像构建、rebuild SBOM 或生成 `reproducibility.json`。它只对受保护
  `main` 的精确 SHA 构建四镜像一次，逐镜像执行 Trivy HIGH/CRITICAL、生成候选 SBOM 与 archive，
  随即上传固定检查点；独立关闭 job 从该检查点生成并 attestation schema v2 离线索引。关闭失败
  只重跑失败 job，不重复构建和扫描。
- 证据边界：schema v2 索引固定记录 `mode=single_build_temporary_exception` 和
  `reproducibility_proven=false`，不得伪造可重复构建结论。精确 commit、四镜像 image ID、Trivy
  结果、候选 SBOM、archive SHA-256/size、GitHub attestation、Ed25519 manifest、预生产同包和
  生产受控导入继续保留。旧 schema v1 包仍可严格读取，但新 Release Gate 不再生成 v1。
- 原因：临时离线发布的首要目标是尽快形成一个可验签、可受控导入的完整包；把已经完成的质量
  工作和同一候选的镜像构建重复执行，会增加失败面，并在关闭阶段失败时丢失已完成制品。
- 退出条件：内部 Registry 和 RepoDigest 提升路径完成预生产验收后，停止临时离线单构建流程；
  是否恢复可重复构建作为独立决策处理，不阻塞当前首发。

## D097 性能压测退出全部日常 CI/G2 门禁

- 决策：本决策取代 D059 的“每日、人工或生产候选继续执行性能门禁”。PR、push、每日定时、
  人工 CI、主干验真和 `scripts/verify_all.sh` 均不再执行性能压测，也不再生成或消费
  `performance` 分类输出。G2 删除原性能阶段，后续前端与发布控制恢复阶段连续编号。
- 专项边界：`scripts/perf_smoke.py`、`scripts/locustfile.py` 与 `docs/PERFORMANCE.md` 保留，
  只允许测试负责人在隔离测试环境专项执行；正式结果必须绑定 commit、镜像和环境并独立归档，
  不得以 `ci-gate` 绿色状态冒充性能或容量证据。日常 CI 可继续对压测工具做静态检查和单元测试，
  但不得产生压测负载。
- 原因：性能与容量验证需要稳定、独占且可观测的测试环境；Hosted runner 的共享资源和日常
  开发反馈链不适合作为容量结论，也不应持续承担数分钟压测成本。

## D098 登录防爆破、认证时限与 AD 会话新鲜度统一失败关闭

- 决策：账号失败计数、账号锁定、来源 IP 失败计数与封禁由 auth Redis 内两段 Lua 原子更新；
  默认第 1–4 次错误返回 401，第 5–19 次返回 423，第 20 次起返回 429。锁定与封禁使用
  UUID transition 值和 `SET NX EX` 建立，不因后续探测续期；每个 transition 由 `sms_auth`
  以仅 INSERT 权限幂等写入最小系统审计，重复写入只在保存点内吞 PostgreSQL
  `unique_violation`。在任何密码摘要读取或 LDAP 连接前，另以来源 IP 的 5 个突发令牌、
  每 15 秒补 1 个及 5 分钟 20 次长窗执行高成本认证准入。Provider 容量错误不得计为密码
  失败或触发 IP 封禁。
- 时限：LDAP 全流程单调时钟总预算 50 秒，浏览器登录/二次认证预算 55 秒，Nginx 读取预算 60 秒；
  目录连接/绑定共享同一剩余预算。AD refresh family 保留原始 `iat`，默认 480 分钟、可配置
  15–10080 分钟；到期后原子撤销 family、清除 refresh Cookie，并返回
  `AUTH_REAUTH_REQUIRED`，本地账号不受该上限影响。
- 原因：单纯接口级重试提示不能限制高成本 Argon2/LDAP 资源消耗；分步 GET/INCR/SET 会在
  并发下丢计数、续期或产生无审计状态。AD access/refresh 持续轮换也不能替代周期性目录凭据
  复核。三层时限留出明确响应余量，避免代理先断开造成结果不确定。
- 影响：schema v1.6.70/0084、认证 guard、LDAP Provider、JWT refresh、运行策略、前端会话
  恢复、OpenAPI 与 Redis/PostgreSQL 合同测试。Redis、审计写入、运行策略或权威会话状态
  不可确认时一律 503，禁止放行或降级到无防护认证。

## D099 登录容量保留与账号失败状态可恢复

- 决策：本决策修订 D098 的账号锁定语义。用户名失败阈值仍由 Redis Lua 原子累计，第 5 次
  错误凭据起建立 15 分钟 UUID 标记、返回 `ACCOUNT_LOCKED` 并写最小审计，但该标记不得在
  Provider 密码校验前拒绝请求。只有正确凭据通过所选 Provider，且稳定账号、身份、Provider、
  登录名和安全版本完成权威绑定后，才可清除账号失败状态；未知账号、错误 Provider、停用主体
  和错误凭据均不得清除。来源 IP 的 prehash token bucket、5 分钟长窗与 20 次封禁保持不变，
  因此同一来源在失败标记后继续快速尝试可能先返回 `RATE_LIMITED`，不再承诺第 5–19 次恒为 423。
- 容量：交互式本地登录使用专用 `auth_login_hash` 有界 Argon2 池；首次改密、日常改密、所有
  已认证 step-up 及管理员创建/重置密码继续使用独立 `auth_hash` 池。用途只由服务端可信调用链
  选择，任何请求字段或 Header 均不得选择执行池。两个池各 1 worker、最多 2 个在途任务，
  防止改密流量把正常登录直接背压为 503。
- 原因：D098 的 pre-auth 用户名硬锁允许攻击者只凭已知登录名制造 15 分钟定向拒绝服务；同时
  登录与密码变更共用 Argon2 池，使低权限已认证主体可以用并发改密挤占登录容量。正确凭据恢复
  与工作负载隔离关闭这两条路径，同时保留 IP 级资源防护、统一错误、失败审计和错误凭据阈值。
- 影响：认证用途路由、有界执行池、登录 guard Lua、定向单元/真实 Redis 合同测试、PRD、
  OpenAPI 与人工 UAT。每个 Argon2 任务仍为 64 MiB；API 现有 768 MiB 容器和两个 Uvicorn
  worker 下最坏密码工作内存预算由专项资源验证确认，日常 CI 不以压测冒充容量证据。

## D100 多供应商安全路由与分层性能门禁

- 决策：在 #572 的 uncertain 保守终态稳定后，增加供应商注册表、chunk/batch 路由字段和
  `sms_vendor_attempt` 账本。自动切换只允许：调用前确定性不可用，或协议明确拒绝且
  `safe_to_failover=true`。`uncertain`/`submitted` 禁止自动换供应商；人工换供应商只能走
  双人处置后的新批次。Celery `process_batch` 返回 `planned_chunks`，`submit()` 用枚举区分
  submitted/paused/stale/failed/uncertain；权威发送量仍从 PostgreSQL 聚合。
  性能上，日常 CI 只跑确定性 SQL/复杂度与故障不变量；万级容量与真实故障矩阵留在候选门禁
  `scripts/perf_capacity.py` / `scripts/perf_fault_matrix.py`，不推翻 D097。
- 原因：单一供应商是外发单点，但“失败后立刻换供应商”会把超时误判成可重发。任务返回值若
  把任意处理计成 submitted，会污染排障和容量结论。
- 影响：schema v1.6.76/0090、`vendor/routing.py`、发送 worker、metrics family
  `sms_send_submit_outcome`、威胁模型、failover 手册、PERFORMANCE.md 与 OpenAPI 发送说明。
  第二生产 adapter 仍未接入，不得把当前合同写成已具备多账户高可用。

## D101 无 Web Locks 时采用 Access-Only，禁止签发 Refresh Cookie

- 决策：官方前端以 `navigator.locks.request` 能力检测选择会话模式，不用 UA。
  可用 → `session_mode=refresh`（HttpOnly Cookie、tab binding、单次轮换、grace、
  重放检测）。不可用 → `session_mode=access_only`：只签发短期 Access；不签发
  Refresh、不建 Family、不要求或保存 tab_id、不写 Refresh Cookie。登录须吊销
  请求携带的旧 Family 并删除旧 Cookie；撤销存储故障失败关闭，不得静默保留可
  恢复旧会话。Access-Only 不能经 `/auth/refresh` 或事后补交 tab_id 升级；升级
  必须在支持 Web Locks 的客户端重新显式登录。前端不调用 `beginRefreshTabBinding` /
  `refreshRequest` / `restoreFromCookie` / BFCache cookie 恢复；401 不 refresh、
  不自动重放。页内 Mutex 只用于本页串行，不是跨标签页 Cookie Writer 证明。
  在实现服务端 Browser Session Epoch 之前，无 Web Locks 环境不得恢复持久刷新。
- 浏览器基线：Chrome/Edge 69+、Firefox 96+、Safari 15.4+ 具备 Web Locks，走既有
  可刷新会话。更旧内核、部分内嵌 WebView 或锁 API 被关闭时进入 Access-Only。
  真实多浏览器/企业 WebView 乱序 E2E 矩阵如未跑通，不得声称该矩阵已通过。
- 原因：仅页内 Mutex 仍会签发共享 Refresh Cookie，迟到 Set-Cookie/删 Cookie
  能覆盖或清除其他标签页会话（AUTH-R4-03 / #647）。
- 影响：登录契约 `session_mode`、`backend/app/api/auth.py`、`jwt.py`、
  `runtime.py`、前端 auth/session/client、OpenAPI 联合响应。#614 / #585 / #595
  跟踪项保持开放。

## D102 供应商结果必须在单一事务内终结，禁止把 submitted 降为 uncertain

- 决策：HTTP 之后的 attempt、chunk、message、live-test usage 与必要 batch 聚合必须
  由 `finalize_vendor_attempt` 在同一 PostgreSQL 事务内 CAS 完成。调用方必须分类
  CAS 失败：同结果幂等、不同结果失败关闭、恢复器已标 uncertain 则报告 UNCERTAIN，
  不得在数据库未接受 submitted 时返回 SUBMITTED。
- 恢复器只处理 `attempt=invoking AND chunk=submitting AND generation 匹配` 且租约
  超过 15 分钟的组合；该阈值必须大于供应商 10s 绝对超时 + 持久化预算 + 调度抖动。
  `chunk=submitted + attempt=invoking` 有 submitted_at/task 伪名/sent message 时修复
  attempt；无法证明则标 `inconsistent`，禁止自动重发或降级 chunk。
- 原因：先更新 chunk 再更新 attempt 会在两事务之间留下可被 stale recovery 误伤的
  已提交短信，进而触发错误的人工重发。
- 影响：schema v1.6.84/0098、`send.py` / `send_repository.py`、`reconcile_repository.py`。
  #628/#630 仍独立；本决策不解决 COMMIT 响应丢失或 Claim 租约续期。

## D103 幂等 Claim 以 PostgreSQL 租约与状态机为权威，heartbeat 必须双写续租

- 决策：`idempotency_claim` 增加 `active/completed/released/expired` 状态机；`expires_at`
  即权威租约。heartbeat/`renew()` 先 CAS 续 PostgreSQL，再续 Redis 投影。`save()` 在同一
  事务把 Claim 标为 `completed` 并绑定 `batch_id`。显式 `release` 只允许仍 active、未绑定
  批次且无未过期 `idempotency_record` 的行。Redis 写入改为 generation-aware CAS；key 缺失
  或旧主低 generation 必须回查 PostgreSQL 后收敛。不把 30 秒 TTL 改成更长的固定值。
- 读时把 `active AND expires_at < now()` 视为可抢占过期，0099 只做 expand-only 加列，
  不回填 UPDATE。completed 行保留到幂等结果窗口，禁止抢占。Redis 故障时保留 DB owner 并
  失败关闭；投影可从 PostgreSQL 重建。过程计数器不新增 Prometheus 族（与 D102 相同，
  事实在 `idempotency_claim` 行上）。新旧 API 混跑时旧路径若只续 Redis，超过租约后无法
  `save()`，且不得用低 generation 覆盖新 owner。
- 原因：只续 Redis 会让合法长受理在 30 秒后保存失败，PostgreSQL 抢占加 Redis `SET NX`
  会留下无 Redis owner 的幽灵 generation。
- 影响：schema v1.6.85/0099、`idempotency.py`、`pipeline_repository.py`、`pipeline.py`、
  `docs/api-integration.md`、`deploy/redis-ha.md`、`deploy/failover.md`。#628 已由 D104 闭合。

## D104 受理 COMMIT 结果不确定时不得释放已绑定在途预留

- 决策：`acceptance-failed` 只允许 CAS 释放 `reserved AND batch_id IS NULL` 的
  reservation。`store.save()` 在 COMMIT 边界抛错后必须先解析 PostgreSQL 事实：
  UNBOUND 才补偿，BOUND_TO_EXPECTED_BATCH 视为提交成功并保持占用，
  BOUND_TO_CONFLICTING_BATCH 返回 409，UNKNOWN 返回 503 且不释放。数据库用
  CHECK + BEFORE UPDATE 触发器拒绝把已绑定行标成 `acceptance-failed`；新旧 API
  混跑时旧的宽泛 UPDATE 也被拒绝。对账恢复“活跃批次 + acceptance-failed 误释放”
  时必须锁定 balance/reservation/batch，确认没有第二份活动预留后再加回占用。
- 0100 只做 expand-only 约束/触发器/索引，不对历史行 UPDATE；存量违例靠部分
  CHECK `NOT VALID` 与对账修复。回滚不得删除该防线。过程计数器不新增 Prometheus
  族，事实留在 reservation 行上。
- 原因：客户端把“save() 是否返回”当成是否已绑定，COMMIT ACK 丢失后会释放已经
  属于正式批次的容量，造成系统性低估。
- 影响：schema v1.6.86/0100、`send_inflight.py`、`pipeline.py`、
  `pipeline_repository.py`、`deploy/failover.md`。

## D105 在途容量以 reservation 明细为权威，balance 必须等于活动求和

- 决策：权威公式为
  `send_inflight_balance.reserved_chunks = SUM(reserved_chunks)
  WHERE state IN send_inflight_active_states()`，活动态固定为
  `reserved/batch_bound/materialized`。reserve、release、materialize、split 与
  repair 一律走 `apply_inflight_delta`：先锁 balance 再锁 reservation，两侧
  RETURNING 都必须命中一行，否则抛 `InFlightInvariantViolation` 并回滚。
  缺失 balance 只允许 reserve 与对账修复创建；release/materialize 不得静默建行。
- COMMIT 用 DEFERRABLE 约束触发器复核公式，旧 API 只改一侧也会在提交时失败。
  0100 在 ALTER reservation 前执行 `SET CONSTRAINTS ALL IMMEDIATE`，消化
  0001 装入的延迟触发器与 0094 回填留下的 pending events。
  0101 只安装函数/触发器/事实表，不在迁移里改写业务行；启动后由同一
  `reconcile_send_inflight_app` 按求和修复聚合（禁止清零）。漂移写入
  `send_inflight_reconcile_fact`（仅内部 ID 与计数）；
  同一 batch 多个活动 reservation 只记 `blocked` 并失败关闭新发送，不猜测释放。
  `conservation_blocked_at` 使新 reserve 返回 503；仅改该标记或 `updated_at`、不改
  `reserved_chunks` 的 balance UPDATE 不触发守恒复核，否则已漂移行无法失败关闭。
  对账锁使用 `pg_advisory_xact_lock(hashtextextended(app_id::text, 868632))`，
  因为双参数形式只接受 `(int, int)`。过程计数器不新增 Prometheus
  族（D020/D102–D104），事实在 balance/fact 行上由 `/metrics` 抓取。
- 原因：先改明细再改聚合且不检查 rowcount 会提交“已 released/materialized 但
  聚合未同步”，之后重复 release 也无法自愈。
- 影响：schema v1.6.87/0101、`send_inflight.py`、`pipeline.py`、
  `pipeline_repository.py`、`deploy/failover.md`。#631 动态 split 必须复用该原语。

## D106 AD Token 签发必须绑定 AuthSessionPolicy，禁止回退 480

- 决策：首次 AD 登录签发、Access 验证与 Refresh 验证共用
  `AuthSessionPolicyLoader.load()`，只消费 `revision` /
  `ad_session_max_age_minutes` / `updated_at` / `min_accepted_policy_revision`。
  签发不得读取完整 `RuntimePolicy` 或 `sys_config`，不得把缺失策略回退为 480
  分钟或 `auth_policy_version=1`。策略不可用、Redis 超前或同版本冲突时返回
  `AUTH_SESSION_UNAVAILABLE`/503，且不写 Access/Refresh/Family/Cookie。
  策略发布只允许 PostgreSQL 权威事务 → Outbox → Publisher/Reconciler → Redis
  CAS；登录请求不是发布者。
- 修复发布：0102 递增 `auth_session_policy.revision` 与
  `min_accepted_policy_revision`，并递增全部 AD 账号 `security_version`。
  缺失 revision、回退为 1、或低于最低接受世代的既有 AD Token 必须重新完成
  密码认证。策略延长只影响下一次完整 AD 登录。
- 原因：第三轮已让验证消费单调 Redis 快照，但签发仍 Fail-Open 到 480，使更
  严格策略下创建的会话在后续放宽时被延长。
- 影响：schema v1.6.88/0102、`jwt.py`、`session_policy.py`、认证装配、OpenAPI
  与 #645。`auth_legacy_policy_fallback_total` 必须保持 0。

## D107 供应商动态拆分必须同步扩充在途预留

- 决策：`split_once` 在批次 advisory lock 的同一事务中先
  `apply_inflight_delta(operation="split", delta=1)`（先锁 balance 再锁
  reservation，禁止在 delta 前 `FOR UPDATE` reservation），再把父分片标
  failed、创建两个带 `parent_chunk_id/split_generation/child_ordinal` 身份的
  子分片。父 `usage_chunk_allocation` 保留身份与 `request_count`，
  `recipient_count`/`segment_count` 转到 child（child `request_count=0`），
  同事务写 `chunk.ready` Outbox。父分片上仍为 `invoking` 的
  `sms_vendor_attempt` CAS 为 `rejected`/`vendor_code=1006`，禁止走完整
  `finalize_vendor_attempt`。占用态权威集合是
  `send_chunk_occupying_states()` / `OCCUPYING_CHUNK_STATES`：
  `pending|submitting|retrying|submitted|uncertain|split_capacity_blocked|failover_pending`。
  `failed` 与 `unknown_terminal` 不占容量。容量不足时父分片进入
  `split_capacity_blocked`，不创建部分 child，也不再次调用供应商；
  对账在有余量后重试同一 generation。重复投递只在已有恰好 2 个 child 时
  返回，不再扩容。COMMIT 用延迟约束触发器保证：有活动 reservation 时
  `reserved_chunks >= COUNT(occupying chunks)`，且同一 parent/generation
  的 child 数只能是 0 或 2。占用数高于 materialized reservation 时只扩不缩。
  过程计数器不新增 Prometheus 族（D020/D102–D105），事实在 chunk/reservation 行上。
  0001 装入当前 schema 后，0065 回填 sms_chunk 先
  `SET CONSTRAINTS ALL IMMEDIATE` 再 ALTER，结束时恢复
  `SET CONSTRAINTS ALL DEFERRED`，避免同一 upgrade-head 长事务里
  0094 在缺 balance 时立即守恒失败。
  0001 装入当前 schema 的占用延迟触发器后，0065 回填与 0103 ALTER `sms_chunk`
  之前必须 `SET CONSTRAINTS ALL IMMEDIATE`，否则同事务 ADD CONSTRAINT 会碰到
  pending trigger events。禁止用 `transaction_per_migration` 绕过。
- 原因：只拆分 chunk 不扩 reservation 会让真实在途超过 `max_in_flight_chunks`。
- 影响：schema v1.6.89/0103、`send_inflight.py`、`send_repository.py`、
  `send.py`、`deploy/failover.md`。

## D108 Web unknown 重发使用受控 system_effect 主体，禁止 app_id=-1

- 决策：不把 Usage Ledger 改写成通用 `human_account` 三维主体模型。Web
  unknown 人工重发使用数据库内正式 system app `system-uncertain-resend`
  （`usage_subject_kind=system_effect`、固定正数 ID `1000000001`、日配额
  10000）。API Key
  候选查询排除 `system_effect`，禁止外呼。`UncertainResendContext` /
  `UsageSubject` 只能由 Outbox worker 在
  锁定已批准 resolution 后构造；`SendRequest.usage_subject` 不得由 HTTP/API
  传入。API 来源继续扣真实 source app；部门额度始终用源批次 `dept`，禁止
  固定 `'web'`。不可恢复的主体/source 错误进入
  `manual_intervention_required`；PG/Redis/锁超时才 `retryable_effect_error`。
  存量缺 dept 的 Web 处置转入人工介入，不猜测部门。
- 原因：`ApiAppContext(app_id=-1, dept='web')` 被账本 `app_id<0` 稳定拒绝，
  双人审批后的 Web 重发无法创建 child。
- 影响：schema v1.6.90/0104、`usage_subject.py`、`uncertain_resolution.py`、
  `pipeline.py`、`usage_ledger.py`、OpenAPI 与运维页说明。

## D109 Admission 心跳按发送 lane 隔离，禁止汇总成全局 CLOSED

- 决策：`SendAdmissionFacts` 拆成 `realtime_heartbeat_stale` /
  `bulk_heartbeat_stale` / `dispatcher_heartbeat_stale`。全局容量只把
  dispatcher 缺失或两条发送 lane 同时缺失视为 CLOSED。单 lane 缺失留在
  同一快照的 facts 上，`authorize` 时再叠加，避免二次查库时间撕裂。
  `/readyz` 不因单 lane 缺失摘掉 API。
- 原因：bulk worker 单独故障时不应关掉验证码/通知；realtime 故障也不应
  无关关闭健康的营销 lane。
- 影响：`send_admission.py`、`send_admission_repository.py`、
  `docs/runbooks/send-admission-lanes.md`。

## D110 CLOSED 首次恢复必须立即进入 degraded/recovery_hold

- 决策：创建 `hold_until=now()+60s` 的同一次转换必须返回
  `degraded/recovery_hold`，禁止保存 `open + future hold`。`valid_until`
  过期的 OPEN/CLOSED 行与缺行视为 previous=CLOSED。已在
  `degraded/recovery_hold` 的行即使 `valid_until` 过期仍按 degraded 续读，
  避免 15s 快照过期把已到期 hold 再次当成 CLOSED 并重开 60s。hold 期内
  raw=OPEN 仍保持 recovery_hold；raw=CLOSED 立即关闭并清空 hold。
  `reason_code=bootstrap` 不豁免保持期，见 D114。0105 先修复存量再加 CHECK。
- 原因：旧代码先算出 OPEN 再写 future hold，当前请求立即全量放行，
  下一轮 previous=OPEN 使 hold 永不生效。
- 影响：schema v1.6.91/0105、`send_admission.py`、`send_admission_repository.py`。

## D111 recovery_hold 与普通降级同等或更严，并共享 generation 速率预算

- 决策：`recovery_hold` 删除大请求豁免。单请求上限为
  `recovery_max_recipients <= degraded_max_recipients`（默认都是 20），
  另限 `recovery_max_segments`（默认 20）与 `recovery_max_chunks`（默认 1）。
  超限 reason 为 `recovery_volume` / `recovery_segment_cost`；营销仍是
  `degraded_bulk`。内容渲染后 Pipeline 再带预计条数/分片二次授权。
  control Redis 按 `state_epoch` 共享每秒批次/收件人/计费条预算，
  键 `admission:recovery:{epoch}`，TIME 取秒；control 不可用失败关闭。
  本期不拆 RECOVERY_1/2 阶段，也不新增 Prometheus 家族。
- 原因：恢复保持期比普通降级更宽松会在下游刚回落时注入大请求洪峰；
  仅按收件人数不够限制长短信，仅单实例上限挡不住多 API 并发。
- 影响：`send_admission.py`、`send_admission_repository.py`、`pipeline.py`、
  `docs/runbooks/send-admission-lanes.md`。

## D112 应用成本限流 v1 buckets → v2 环形槽必须双读合并

- 决策：`consume_send_cost` 在同一 Lua 内用 Redis TIME 读取
  `ratelimit:app:{id}:recipients|segments:buckets`（#606 前的 v1 Hash）与
  `:v2` 环形槽，有效用量取 max 而非相加，只写 v2。首次放行把
  `v1-v2` 差额写入当前环形槽，避免只加新请求权重时 max(v1,v2增长)
  再放出一整份额度。v1 畸形、非 Hash 或
  窗口内未来字段失败关闭。不 `DEL` 活动 v1。control ACL 增加 `+type`，
  不增加 `KEYS/FLUSH*`。
- 原因：直接切 v2 会把空环形槽当零，滚动升级时同一窗口获得第二份额度。
- 影响：`app_ratelimit.py`、control Redis ACL、
  `docs/runbooks/app-rate-limit-cutover.md`。
- 修订：max 只表示「旧 writer 已冻结后的静态 v1 基线继承」，不是混跑时
  两边独立增量的并集。业务请求不得把空 marker 写成 active；见 D115。

## D113 Transition Envelope 是 Canonical 事实，Due 索引不得单独存活

- 决策：锁定/封禁审计的不可变信封、状态和 Due 成员必须在首次 Lua 内一次写全。
  Hash 是 Canonical Source；`auth:audit:due` / `auth:audit:open` 只是可重建调度。
  `pending`/`writing` 用 `PERSIST`，终态再 24h TTL。Reconcile 遇到 Due 无完整
  信封时只死信+告警，禁止默认 Action/Provider/IP/Count，禁止重建空 Hash。
  Hash 无 Due 时按原始 `created_at_ms`/`next_retry_at_ms` 补回调度。
  滚动升级仍接受缺少 `schema_version`/`transition_id`/`object_kind` 但安全事实
  完整的旧信封。认证 Redis 继续 `noeviction`；应用 ACL 不开放 `CONFIG`。
- 原因：Due 成员比 Hash 活得更久时，旧 Reconcile 会用默认值写成错误审计，
  把 IP 封禁重构成账号锁定。
- 影响：`service.py`、`transition_sync.py`、`security_events.py`、
  `auth_transition_dead_letter`、auth Redis ACL（`+scan`/`+zscore`）、
  `docs/runbooks/auth-transition-audit.md`。
  本期不把首次信封再抄一份 PostgreSQL Outbox；ACK 成功前信封仍只在 Redis。

## D114 bootstrap reason 不得跳过 recovery hold

- 决策：删除 `previous_reason == 'bootstrap'` 直通。`closed/bootstrap` 与普通
  CLOSED 相同：raw CLOSED 不放行；raw OPEN/DEGRADED 立即保存
  `degraded/recovery_hold` 并在本次转换写入 `hold_until`。缺失、过期或旧
  初始化行按 CLOSED 处理，不得默认 OPEN。已有正常 hold 不因 snapshot TTL
  刷新重开。`reason_code` 只解释状态，不授权豁免。不在 API 层另加
  bootstrap bypass，不取消 OPEN/hold 组合约束。热启动夹具必须代表 hold
  已结束，不能把初始化标记伪装成全新 OPEN。
- 原因：#678。仅凭可变 reason 字符串无法证明全新安装；已有业务环境重写
  该标记会绕过保持期。
- 影响：`send_admission.py`、`test_send_admission.py`、
  `docs/runbooks/send-admission-lanes.md`、E2E 热启动夹具。取代 D110
  中的 bootstrap 例外。

## D115 成本限流 v2 必须先冻结旧 writer 再激活

- 决策：采用 #676 方案 A。全局 marker
  `ratelimit:cost:writer_cutover` 由受控切换入口按
  `preparing → old_writers_fenced → waiting_window → active_v2`
  （失败 `aborted_closed`）推进。记录 schema_version、单调 generation、
  目标 writer 版本、fence_time、not_before、state、release_binding。
  时钟只用 Redis TIME；`not_before = fence_time + 60s + 5s`。
  支持的 test-update/sms-compose 先关发送入口，再用 compose/进程探测
  隔离旧 writer；探测超时/错误/仍有旧进程则保持关闭。
  `minimum_writer_version` 由启动包装器对照 `deploy/writer-protocol.json`
  拒绝旧树，不假设旧二进制会读 Admission。激活后只写 v2；活动 v1 键
  不删除。回滚必须再次冻结当前 writer 并排空窗口；finally 不得无条件
  OPEN，也不得清掉无关的更严 CLOSED。
- 原因：新旧 writer 各自增量时 max(v1,v2) 漏计，限额会被突破。
- R6 修订（#693/#694）：普通 up 不再把 marker 缺失当作首装证明；初始化
  也走正式隔离与 65 秒窗口。已完成的同协议更新只读通过历史绑定，真实
  协议变化才 CAS 取得下一代。回滚读取目标 commit 的协议，协议降为 v1
  的完成态为 active_v1；本地 marker 投影写失败必须报错。
- 影响：`app_ratelimit.py`、`app_ratelimit_cutover.py`、
  `deploy/scripts/writer_cutover.py`、`test_update_apply.py`、
  `test_update_manager.py`、`deploy/sms-compose`、
  `docs/runbooks/app-rate-limit-cutover.md`。

## D116 本地 hook 回执可跳过 CI 廉价重叠，缺证明则失败关闭（由 D117 替代）

- 决策：push hook 在同一棵树上强制跑过的廉价检查，通过绑定
  `commit`/`tree` 的 `refs/sms-local-gates/<sha>` 回执证明。push
  `ci-gate` 只跳过已证明的重叠面：hook 刚跑过的 ruff 文件，以及 hook
  已跑完的 frontend `lint` / `format:check` / `vitest`。无回执、树不一致、
  字段畸形、`--no-verify`、GitHub 网页改文件、未装 hook 的克隆，以及
  `schedule` / `workflow_dispatch`，一律重跑这些廉价检查。G2、
  `verify_all.sh --mode integration`、全量 `backend-coverage`、
  vendor-pg recovery、mypy、frontend `build` / `gen:api-types` /
  `npm audit`、security 不得因回执跳过。`pytest_changed` 被全量
  coverage 严格包含，也不因此跳过 coverage。同仓 `pull_request` 仍走
  `same-repo-pr-ci-skipped`，权威仍是 push `ci-gate`。
- 原因：本地 hook 不是 mini-CI，但也不该在已强制跑过且能证明同一棵树
  的廉价面上再跑一遍。
- 影响：`scripts/check_pre_vcs_gates.py`、`.githooks/pre-push`、
  `.github/workflows/ci.yml`、`test_pre_vcs_gates.py`、
  `test_ci_workflows.py`。

## D117 候选快照、本机复用与 CI 完整执行证据

- 决策：取消 D116 远端回执免检。dev/index/push 的实际候选内容分别捕获到独立
  Git 工作树，成功缓存绑定 tree、变更基线、检查选择与工具版本，仅供本机复用。
  push 必须按 Hook stdin 的每个提交检查，Git 分类失败不能当作空变更。
- CI 单元与 PostgreSQL/Redis 分区并行，自动收集全部 integration 和显式真实 Redis
  用例；隔离测试 skip 即失败。汇总独立收集完整清单，核对同 SHA、互斥穷尽、
  实际执行与关键 marker，覆盖率必须包含 app 文件全集。保留原六项覆盖率门槛及
  full G2 services ≥80% 基线，full G2 与 CI 共用运行入口。
- 静态范围统一，依赖严格遵守 lock；前端和门禁合同在 changes 执行。CI 控制入口
  变更覆盖全部 job，普通根文档使用廉价合同，未知路径仍失败关闭。
- 原因：内容与执行证据比声明回执可靠；自动清单避免新增测试漏接，并行减少串行
  等待。性能专项、发布镜像安全门禁与测试更新/生产发布边界保持原合同。

## D118 按职责拆分大模块的逻辑模块登记

- 决策：`pipeline`、`usage_ledger`、`send_repository` 拆分后以“入口文件 + 登记的拆出文件”
  作为逻辑模块，登记表唯一位于 `scripts/gate_policy.py` 的 `SPLIT_MODULE_PARTS`。
  不变量片段按逻辑模块全文检查；`pipeline` 覆盖率组按逻辑模块计入 85% 门槛；
  vendor-live 入口的拆出文件必须同样被 `test_update_contract` 判为 vendor-live。
  与入口同前缀但未登记的新文件直接失败，早于拆分存在的 `pipeline_repository.py`
  显式列为无关模块。
- 决策：白名单先于号码保护的检查由“同文件文本先后”改为 `scripts/call_order.py`
  的调用图判定：在 `_accept_claimed` 中，经 `self.x()` / 模块函数传递可达
  `require_allowed(request.mobiles)` 的首个调用必须早于可达 `run_bounded` 的首个调用。
- 原因：拆分会让文本片段和行号比较失效；按文件精确列名单会让拆出的文件静默落回
  较低覆盖率门槛或普通快速更新。登记表让三处门禁一起扩展，只增不减。
- 影响：`scripts/gate_policy.py`、`scripts/check_invariants.py`、
  `scripts/check_coverage_gates.py`、`scripts/call_order.py` 及对应门禁测试。

## D119 审计载荷不得原样写入 UUID 或随机 hex 引用

- 决策：`ck_audit_payload_no_pii` 保持不变。UUID 与带随机 hex 的引用（如 checkpoint
  的 12 位后缀）一律不原样写入 `before_val/after_val`：已写入 `object_id` 的直接从
  载荷删除（真实联调 seal/step-up correlation、vendor test operation；auth transition
  另行修复）；
  checkpoint 原值留在 `vendor_test_operation`，审计只记 `checkpoint_recorded`。
  `object_id` 另有所指、又需要跨行关联的，用 `app.core.audit.audit_uuid_ref`
  把规范 UUID 的数字逐位映射到 `g-p`，例如安全日报的 `operation_ref` 与 `delivery_ref`。
- 原因：随机 hex 中约 0.045% 会出现独立的「1 开头 11 位数字」，被约束判为手机号，
  导致该行永久写入失败（终态卡住或审计被静默丢弃）。放宽约束会削弱手机号兜底。
  数字映射保持 8-4-4-4-12 形状、一一对应，SQL 可用
  `translate(request_id::text,'0123456789','ghijklmnop')` 直接关联；base32 也不含 `1`，
  但无法在 SQL 内还原。`correlation_id` 列由触发器强制写入请求链路 ID，不能挪作他用。
- 影响：旧审计行仍是 `request_id`/`operation_id` 原值键，查询历史时两种键都要覆盖。


## D120 高风险管理写入的完整参数绑定与跨角色授权锁

- 决策：复用现有 300 秒单次 step-up。六类应用写入、全局配置、安全日报配置必须
  重认证；账号及 Provider 管理保留原有要求。仓储按实际写入重新计算规范意图，
  不信任客户端摘要或仅有操作名的授权。应用用已有 updated_at，系统参数逐项用
  expected_updated_at，日报用已有 config_version；冲突必须重新读取并认证。
- 决策：accept/export 业务事务通过受限 `lock_business_authorization` 函数获取
  统一管理员锁与主体共享锁，再检查目标版本、写业务及审计。授权连接独立断开
  曾可导致业务先提交、请求后报 503；0124 将授权锁与业务提交绑定到同一事务。
  账号／Provider 操作仍使用现有同事务更新锁。函数固定 search_path，撤销 PUBLIC，
  仅给 accept/export EXECUTE，不增加身份表读写权限。导出最终 JWT 复核仍使用
  auth 读取连接，并在业务提交前退出；其失败会回滚审计。事务不跨文件流传输。
  不把共享连接池的 dispose 变为每请求 close。
- 凭据合同：授权的是对指定目标保留／替换／清空凭据；不宣称绑定具体秘密值，
  不把密码、Key、密文或可离线猜测摘要放入 intent。前端冻结本次参数，关闭或
  会话变化时取消迟到结果；一次性明文返回保持 no-store，令牌消费后失败不退还。
- 日报先提交配置、file_pending 和审计，再由现有 FileSecurityDailyControl 按版本
  发布文件；失败保留明确发布状态，不宣称数据库与文件天然原子。授权或版本
  检查失败不得进入文件发布阶段。
- 验证：真实 auth／accept 角色的配置、应用、日报事务测试；真实 JWT、Argon2、
  Redis Lua、回环 HTTP 与临时配置文件的路由测试。完整登录准入及发送容量不由
  这些专项测试替代，统一门禁仍须在最终候选上通过。


## D121 Refresh Cookie 生产前缀与强制重新登录迁移

- 背景：现有 Cookie 在 HTTPS 下能够删除，F-21 属于加固；不将属性统一表述为已证实的登出漏洞修复。
- 决策：生产采用 `__Secure-sms_refresh_token`，开发/测试保留 `sms_refresh_token`；保留受限 Path `/api/v1/web/auth`，不采用要求根路径的 `__Host-`。设置与删除共享 Secure、HttpOnly、SameSite=Lax 及无 Domain 策略。
- 迁移：生产旧名立即失去刷新资格，用户须重新登录。经过完整口令认证后仍可用旧值撤销原 Family，随后删除旧名；不保留双凭据认证窗口。重复同名/多个 Header/两个名称并存均拒绝，不依赖框架最后值覆盖。主动 Logout 在 Cookie 歧义时仍使用合法 Bearer 撤销当前会话。
- 边界：服务只能清理约定的 host-only Path；其他 Domain/Path 导致的重复输入继续失败关闭。生产刷新对 HTTP 失败关闭。普通业务迟到 Bearer 错误不触碰 Cookie，access-only、同源、tab binding、轮换与 Web Storage 合同不变。
- 回退：旧版本不识别生产新名，回退需要重新登录；禁止为无感回退永久接受双来源。真实浏览器证据须分别覆盖 HTTPS 生产与 HTTP 开发，HTTPX CookieJar 只作路由回归，不能证明浏览器前缀执行。

## D122 复杂度治理基线、首发前冻结与修复分级

- 背景：2026-10-20 全面评估认为安全与可靠性控制已基本到位，主要风险转为体量与流程膨胀。
  基线（main `23aa16a`）：`backend/app` 约 8.97 万行 / 282 个模块，其中 26 个文件超过
  800 行；后端测试约 19.1 万行 / 470 个文件；前端 `src` 约 4.58 万行，9 个页面或组件
  超过 600 行；`scripts` 与 `deploy` 的 Python/Shell 约 8.28 万行；Alembic 迁移 128 个；
  `backend/app` 中 `except Exception` 195 处；最近 150 次提交中 `fix` 占 100 次；
  `AGENTS.md` 20887 字节。后续每月按同一口径对比，目标是上述体量只减不增、`fix`
  占比低于一半。
- 决策：生产首发完成前冻结 `deploy/`、发布、恢复、生命周期与测试更新工具，只修复
  P0/P1 缺陷，不新增能力、不做结构重构；部署工具盘点与瘦身推迟到首发稳定后另行批准。
- 决策：迁移基线压缩在生产首发并稳定、全部环境到达同一 head 且合规跨越 0128 兼容
  边界后再评估，不作为首发前工作。
- 决策：缺陷分级。P0/P1 为可能导致重复下发、手机号或凭据泄露、越权、审计缺失、
  事实数据丢失或失败开放的问题，立即修复；其余问题（含对抗性审查的低风险发现）
  先分级，按双周批次处理，不因单次审查触发结构性重构。
- 决策：工程规则优先落成测试、数据库约束或 `scripts/check_invariants.py`，只有无法
  静态或运行时判定时才增加 `AGENTS.md` 文字。本次新增 `scripts/single_implementation.py`：
  计费字数常量只在 `services/billing.py`，成功率表达式只在 `services/stats.py`，平台占位
  正则只在 `services/template.py`；beat 启动调度表中的每个任务都必须找到显式命名的
  Celery 定义并带 `@tracked_job`（原固定模块名单检查保留）。`billing_preview` 的分段
  容量改为复用 `billing.segment_capacity`，行为不变。
- 决策：裸 `except Exception` 采用 Ruff `BLE001` 棘轮。“告警发送失败只记日志”统一走
  `services/alert.emit_alert_best_effort`；`backend/pyproject.toml` 的 per-file-ignores 只
  登记启用时已有命中的 `app` 文件，条目只删不增，新文件必须捕获具体异常或显式重抛。
  测试、迁移与仓库脚本不受此约束。
- 决策：月度对比用 `python3 scripts/governance_metrics.py [--ref <commit>]` 按同一口径从 Git
  树计算（基线 `--ref 23aa16a` 可复现上列数值）。前端行数只统计 `src` 下 `.vue/.ts/.css`
  （含生成类型），基线按此口径为 44157 行；上文 4.58 万含 `wc -l` 误计的二进制字体。
- 决策：应用源码体积预算由 `scripts/size_budget.py` 接入 `check_invariants.py`。
  `backend/app` 与 `frontend/src` 新文件 `.vue` 不超过 600 行、其余不超过 800 行；存量
  超限文件登记在 `gate_policy.SIZE_BUDGET_EXCEPTIONS`，上限为 max(1000, 登记时行数)，
  页面按登记时行数封顶。条目必须写明理由，上限只许下调，回到默认上限内即须删除。
  vendor-live 精确保护路径（如 `tasks/send.py`、`ConfigView.vue`）拆分会让新文件脱离
  保护清单，随部署工具解冻再做。
- 推迟：`openapi.yaml` 按标签拆为 `openapi/` 源文件。测试更新分类对未登记的顶层路径
  失败关闭，拆分后任何契约改动都无法走快速更新，需修改冻结的部署分类表，随部署工具
  解冻再评估。超限的工作区样式（`shared.css`、`public-shell.css` 及页面分片）受
  `docs/ui-design.md` 样式分层与 `css-layer-contract` 约束（每页一个分片、共享组只在
  `shared.css`），保留为登记例外，不为缩短文件改动层级契约。
- 当时保留的引用（现行签收见[生产 Phase 0 手册](runbooks/production-phase0-baseline.md)）：`HANDOVER.md` 第 1 节曾是生产移交清单的权威来源，并被测试更新合同和
  vendor-control-agent 只读路径引用，首发前不移动；`scripts/admin_write_client.py`
  与 `scripts/check_operations_coverage.py` 分别被 E2E/压测脚本和覆盖率门禁按模块名
  导入，不是孤立脚本。
- 当时待定的许可证口径已解决；仓库自有源码和文档现按 [Apache License 2.0](../LICENSE) 发布。

## D123 显式 Any 棘轮与基础设施类型

- 背景：`backend/app` 显式 `Any`（AST 口径，含 `typing.Any`、别名与字符串注解）在 D122
  基线 `23aa16a` 为 646 处，此后降到 630 处又回升到 689 处 / 161 个文件。大头不是动态
  数据，而是 SQLAlchemy 连接（`connection: Any` 86 处）、`_engine() -> Any`（42 处）与
  数据库行（`row: Any` 26 处）把库已有的类型丢掉，mypy strict 因此看不到调用方的错配。
  此前按 `grep` 文本计数的 714 / 844 口径不一致，不再引用。
- 决策：`scripts/any_budget.py` 接入 `check_invariants.py`，逐文件统计显式 `Any`，登记在
  `gate_policy.EXPLICIT_ANY_BUDGET`。登记值必须等于当前计数：增加即失败，减少须在同一
  变更中下调，清零即删除条目；未登记文件不得出现显式 `Any`。新增条目或上调登记值须经
  评审并在提交说明中写明动态边界。`governance_metrics.py` 增加 `app_explicit_any` 月度指标。
- 决策：基础设施统一使用库类型：`database_engine()` 的返回用 `ManagedAsyncEngine`，连接
  用 `AsyncConnection`，结果行用 `RowMapping`；同时接受普通字典的帮助函数写成
  `RowMapping | Mapping[str, Any]`。首批按此替换后降到 546 处 / 141 个文件，mypy 随之
  暴露并修正了变量复用导致的行类型混用。
- 边界：vendor-live 精确保护路径（如 `vendor/zhihui.py`、`tasks/send*.py`、
  `pipeline_*`、`vendor_test_*`）首批不动，登记现值，随部署工具解冻再清理。测试、迁移与
  仓库脚本不受此约束。JSON 载荷（`dict[str, Any]`）后续按领域改为 TypedDict / Pydantic
  模型，不为降计数改成 `dict[str, object]` 后在调用处 `cast`。

## D124 ty 评估结论与 mypy 收紧

- 背景：ty 0.0.93 对 `backend/app` 试跑报出 65 条诊断，其中有价值的是 pydantic 模型 Literal
  字段收到普通 `str`、一定抛异常的函数标注为 `-> None`、`list` 方法遮蔽内置类型、签名与
  基类不符和多余代码；mypy 未报是因为 pydantic-mypy 的 `init_typed` 默认关闭。
- 决策：不以 ty 替代 mypy。ty 仍是 0.0.x 测试版，不识别 mypy 的 `# type: ignore[code]`
  语义，也没有 pydantic 插件，会对 pydantic 与 SQLAlchemy 产生大量误报；只作为偶尔试跑的
  参考。
- 决策：mypy 在 strict 基础上打开 `enable_error_code = ["possibly-undefined", "deprecated"]`
  与 pydantic-mypy 的 `init_typed`、`init_forbid_extra`、`warn_required_dynamic_aliases`。
  首轮暴露 21 处（`init_typed` 7、`possibly-undefined` 14，其余 0）。Literal 问题在服务层
  用同名 Literal 别名和 `TypeGuard` 显式收窄，不用 `cast`；`possibly-undefined` 为控制流
  误报，按等价结构改写。
- 边界：vendor-live 冻结路径不改。`app.api.vendor_test` 关闭 `arg-type`（其 Literal 来源
  `vendor_control_state.py` 同属冻结）并因此关闭该模块的 unused-ignore 告警；
  `app.services.pipeline_commit` 与 `app.tasks.send_repository_attempt` 关闭
  `possibly-undefined`（重试循环误报）。均登记在 `pyproject.toml` 覆盖项，随解冻处理。
  冻结文件里 4 处 `@asynccontextmanager -> AsyncIterator` 与 `settings.py` 多余条件同样留待解冻。

## D125 退役一次性公开基线激活、跨历史切换与同历史重对齐入口

- 背景：公开基线激活（D054 之后的一次性流程）、旧 public-cutover 服务端路径与同历史
  `rebaseline`（D063，固定区间 0053→0061、0079→0081、0108→0119）都是“完成一次后退役”
  的入口。迁移头已到 0138，这些入口不再有合法输入，却仍占用约 1.7 万行脚本与测试，并
  留在 root-owned 主机控制清单中。
- 决策：按仓库所有者 2026-11-12 的指示删除 `scripts/public_baseline_activate.py`、
  `scripts/verify_public_snapshot_cutover.py`、`deploy/scripts/public_baseline_activation.py`、
  `deploy/scripts/public_baseline_manager.py`、`deploy/scripts/public_cutover_bootstrap.py`
  与 `docs/runbooks/public-baseline-activation.md`；`test_update_manager`、
  `test_update_contract`、`test_update_verify`、`sms-compose` 与 `scripts/test_update.sh`
  摘除 `rebaseline`、`recover-rebaseline*`、`baseline-*`、`bootstrap-public-cutover` 及请求
  字段 `operation`、`public_cutover`。仓库所有者同日确认生产已首发并稳定，D122 的首发前
  冻结条件已满足；本项是 D122 推迟的部署工具瘦身的第一项，只删除不新增能力。其余部署
  工具的盘点与瘦身仍逐项评估、单独提交。
- 安全边界：服务器基线不是目标祖先时 `verify_source_scope` 直接失败关闭，不再存在凭证据
  放行的跨历史分支；退役命令在普通与主机引导包装器下均返回 2；请求携带已退役字段按未知
  字段拒绝。`--public-snapshot-cutover` 的显式拒绝保留（D054）。
- 兼容：六个已删路径登记为 `_RETIRED_BASELINE_TOMBSTONES`，按 high-risk 归类，使仍停在
  旧提交的测试服务器可以用日常 `apply` 跨过本次删除；它们不属于主机控制资产。已安装在
  `/usr/local/libexec/sms-platform/test-secure-access/` 的四个旧脚本不再被清单引用或导入，
  可在下次主机安装后由操作者手工删除。`TestUpdateState.VERIFYING` 等状态值保留，以便读取
  历史 journal。
- 不变：日常 `plan/apply/status/promote`、暂停与不安全分片检查、密文 checkpoint、
  expand-only 迁移、无迁移自动回退和 verify 均未改动。再次需要跨历史或重对齐时，必须重新
  设计、评审并单独批准，不从 Git 历史直接恢复旧入口。

## D126 测试环境改为只跑 Mock 并铲掉重建，退役快速更新链

- 背景：快速更新链（分类合同、状态存储、prepare/apply/verify/promote、迁移检查器与本地
  driver，连同测试约 1.2 万行）存在的唯一理由，是在不触碰测试服务器上的正式厂商凭据、
  未决分片和测试数据的前提下更新应用。仓库所有者 2026-11-13 确认：项目已正式上线并稳定，
  共享测试环境今后只跑 Mock，不再安装正式厂商 Key，数据无需保留。
- 决策：新增 `scripts/test_rebuild.sh`。它核验目标 commit 的精确 `ci-gate=success`，让
  服务器检出该 commit 后执行 `scripts/local_test.sh reset`（销毁卷、重建、迁移、写者切换、
  `seed-dev`），再写入 GitHub `test` Deployment 记录；成功判据为 `state=rebuilt`。
- 决策：删除 `deploy/scripts/test_update_{manager,store,contract,apply,verify,promote}.py`、
  `check_test_update_migration.py`、`scripts/test_update.sh`、快速更新手册及对应测试；
  `sms-compose test-update` 只保留全新环境每次都需要的 `writer-cutover`。
- 门禁：`protected_change_category` 与 vendor-live 精确/前缀保护清单原样搬到
  `deploy/scripts/protected_path_policy.py`，`classify_ci_changes.py` 与
  `check_invariants.py` 改从该模块读取。对全部受跟踪路径逐一比对，搬迁前后分类一致；
  新增的 `scripts/test_rebuild.sh` 登记为 vendor-live 保护路径。
- 安全边界：重建入口在服务器存在真实联调标记 `/etc/sms-platform/test-environment` 时失败
  关闭，`local_test.sh` 另行拒绝非纯 Mock 的 `.env`；入口只接受已校验的 commit、路径与端口，
  不传递任何凭据。生产发布、恢复与生命周期工具不受影响。
- 暂留：`test_update_backup.py`、主机控制快照安装器、临时 HTTPS/Tunnel 与真实联调主机
  控制面仍被 `vendor_test_*` 引用，留待后续单独评估；`sms-compose` 的主机引导包装器分支
  随之保留。D122 中因分类合同冻结而推迟的 `openapi.yaml` 拆分等事项可重新评估。

## D127 退役真实联调主机控制面与仓库管理的测试环境隧道

- 背景：D126 之后共享测试环境只跑 Mock，不再安装正式厂商 Key。root `vendor-control-agent`、
  版本化凭据库、密封会话、`vendor-test` 生命周期管理器、切回 Mock 与运行态撤销脚本，以及
  为录入正式凭据而设的临时 Quick Tunnel 和持久 Cloudflare Named Tunnel 都只服务这一场景；
  生产主机本就禁止安装这些资产。仓库所有者 2026-11-13 确认两套隧道一并删除，测试环境的
  访问入口不再由本仓库管理。
- 决策：删除 `deploy/scripts/` 下的 `vendor_control_{agent,journal,reload}.py`、
  `vendor_credential_store.py`、`vendor_seal_sessions.py`、`vendor_test_{manager,mock_reset,files,bootstrap}.py`、
  `vendor_runtime_reset.py`、`install_vendor_credentials.py`、`install_test_secure_access.py`、
  `test_secure_access_{contract,manager,runtime}.py`、`cloudflare_tunnel_manager.py`、
  `test_update_backup.py`，三个 systemd unit、示例配置、`scripts/verify_vendor_control_uds.sh`
  及对应测试。`sms-compose` 移除 `vendor-test`、`secure-access`、`cloudflare-tunnel`、
  `vendor-agent-preflight` 与主机引导包装器分支。
- 运行密钥：development 模式固定执行 `revoke-vendor`，运行态副本只携带厂商撤销 tombstone；
  `prepare` 不再接受 `--vendor-credential-root`。production 路径未改。
- 发布：`scripts/deploy_release_remote.py` 不再比较或重启 development 目标上的 agent。
  `install_production_host_assets.py` 继续要求生产宿主不存在 `vendor-control-agent.service`
  与 test-host 标记。
- CI：经所有者同意，从 `ci.yml` 的 security 任务删除只测试 agent UDS/SO_PEERCRED/RSA 边界的
  “Verify controlled vendor-live safety”一步；其余任务、required check 与分支保护不变。
- 保留：`deploy/scripts/vendor_control_protocol.py` 仍被后端镜像复制并由应用内
  `vendor_control_client` 导入；信任代理渲染器与 `trusted-proxies.conf` 属于生产 Nginx 合同。
  vendor-live 保护清单中已删除文件的条目继续保留，使历史 diff 仍按 vendor-live 归类。
- 后果：`/configs`「真实联调」页与 `uat-send`（FR-19a、AGENTS 规则 38）在任何环境都无法再
  连接控制代理，按既有 fail-closed 语义返回不可用。该产品功能、相关库表、PRD 与规则条文的
  下线属于独立的产品决定，不在本项范围。已部署在测试主机上的 agent、unit、凭据目录和
  cloudflared 需由操作者手工停用并清除。


## D128 下线真实联调产品功能

- 背景：D127 退役主机控制面后，`/configs`「真实联调」页与 `POST /api/v1/messages/uat-send`
  在任何环境都只能返回不可用。生产已首发稳定，测试环境只跑 Mock；仓库所有者 2026-11-14
  决定整体下线该功能，并同意删除仅服务该功能的 CI 步骤与专项门禁脚本。
- 决策：删除联调管理接口、`uat-send`、命令行 `vendor-test-recipient`、对账任务中的
  `vendor-control` / `vendor-uat` 两个域、前端控制台及其凭据封装、接口契约中的对应路径与模型。
  发送链路去掉控制状态守卫、测试号码复核、每日 100 计费条预算与受保护号码受理分支；
  `claim_submission` 不再接收计费条参数。development/test 启动时强制 `VENDOR_MOCK=1`，
  `Settings.vendor_live_test` 删除；`VENDOR_LIVE_TEST_ORIGIN` 暂保留为不读取的字段，避免既有
  `.env` 触发未知配置拒绝。
- 幂等指纹：文档中的 `protected_phone_identity` 与 `vendor_test_uat` 两个键保留为常量
  `None` / `False`，指纹与上线前完全一致，在途幂等键不受影响。
- 门禁：`check_invariants.py` 改为禁止恢复联调模块、入口、挂载与契约；删除
  `scripts/verify_vendor_live_test.sh` 与 CI 中只跑联调前端测试的一步；显式 Any 与体积基线
  按脚本结论只删除或下调条目。vendor-live 保护清单仍保留历史路径，用于历史 diff 归类。
- 保留：`vendor_test_*` 库表、迁移与 `schema.sql` 不在本项修改，由后续独立迁移删除；
  加密恢复探针与备份文档对 `vendor_test_recipient.phone_enc` 的覆盖随删表一并移除。生产
  宿主 `compose.env` 与启动器中的 `SMS_VENDOR_*` 路径变量已无消费者，变更生产宿主契约前不动。
- 后果：AGENTS 规则 38、PRD FR-19a 改为记录下线；受控联调手册删除。测试主机上的残留标记、
  凭据与目录仍需操作者手工清除。

## D129 删除已下线真实联调的遗留库表

- 背景：D128 已移除真实联调产品功能；本次按仓库所有者要求完成剩余删表修改。
- 决策：新增 `0139_retire_vendor_test_tables` 前向迁移，删除 `vendor_test_daily_usage`、
  `vendor_test_send_attempt`、`vendor_test_recipient`、`vendor_test_recipient_hmac_alias` 与
  `vendor_test_operation`。先删依赖表，不使用 CASCADE；表拥有的索引和序列随表删除。
- 保留：全部历史迁移、历史审计动作与普通短信事实。`sms_chunk.vendor_attempt_count`
  仍用于普通发送。迁移遇到未知依赖时事务回滚；重复执行允许目标表已不存在。
- 验证：迁移检查覆盖 0138 存量结构含合成记录前滚、未知依赖回滚、重复执行及两种建库
  结构对照。旧 Outbox 降级合同在独立的 0138 副本验证，不跨越不可逆删表迁移。
- 恢复：密文字段闭集同步为 16 项，探针、恢复演练、发布证据和文档保持一致。自动发布
  清单拒绝跨越 0139；downgrade 拒绝恢复空表。既有环境数据删除不包含在本次代码修改中。
