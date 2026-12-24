# 企业短信管理平台生产移交

交接人按目标 release ID 和精确 commit 收集签收证据，在受限生产变更单记录执行人、复核人、结论与证据编号。提交和 CI 结果查 GitHub，活跃外部阻塞登记在 [PROGRESS.md](PROGRESS.md)。

## 通知网关边界

部署包含 D132 的候选时，按[开关与回退手册](docs/d132/switches.md)核实十项全部关闭。
本地七个模拟业务日只验证决策规则。[现场观察表](docs/d132/observation.md)、外部独立告警回执、
真实宿主联调和逐级审批均需另行留证。通知开通与短信备用分别审批。

## 生产签收

| 时点 | 交接人核对的事项 |
|---|---|
| 申请生产变更前 | 核对受保护 `main` 的 CI、Release Gate attestation、四份镜像扫描与 SBOM。将四个生产 RepoDigest 对应到已扫描的 image ID，记录清单摘要、审批、维护窗口和回退人。预生产机可选。使用同一 digest 在隔离环境完成发布、迁移、恢复、认证、告警、容量冒烟与单应用切回演练。[生产发布](MAINTENANCE.md#生产发布) |
| 开放入口前 | 核对 VPN、外部 TLS、HTTPS 重定向与 HSTS，用浏览器验证安全策略。取得厂商对固定主出口、QPS 和单次号码上限的书面确认，并验证余额查询。按生产清单双人复核 36 件运行 secret 及生产与测试的隔离。[部署手册](deploy/README.md) · [厂商出口](deploy/vendor-egress.md) · [凭据清单](deploy/secrets.md) |
| 空主机首次引导 | 通过受控入口完成空主机引导后，先生成首份生产加密备份，在一次性空白隔离恢复机验证空库。两名见证人核实离机托管密钥整包的来源、发放及恢复机的置备。验真通过后才能初始化本地管理员、首次改密并创建首批应用 Key。[备份与恢复](deploy/backup-restore.md) · [T0 激活](docs/runbooks/production-phase0-baseline.md#t0-激活) |
| 首批应用切入 | 首发使用本地认证，仅接入 1–2 个低风险 `notice` 应用。完成适用的真人 UAT 和最小发送，核实报告、回复、回调、查询及审计。确认企业微信和公司邮件的主接收人与替补可接收测试告警。真实 AD 在启用前另行核验 LDAP 地址、CA、绑定凭据、角色映射与故障行为。[UAT 用例](docs/UAT.md) · [AD 启用验收](docs/runbooks/auth-admission-ldap.md#验证与上线) |
| 观察与扩量 | 每个应用观察至少 3 天。在观察期内用含首批消息的生产快照在新的一次性空白隔离恢复机复验，核实密文抽样通过。扩至更多应用或 `verify` 前完成适用的长稳验收并另行审批。[观察期](docs/runbooks/production-phase0-baseline.md#观察期) · [性能验收](docs/PERFORMANCE.md) |

业务发送恢复目标为 RTO ≤ 12 小时，平台数据 RPO ≤ 24 小时。签收时核实每日备份、35 天保留、首批应用至少 12 小时的持久积压能力及 24 小时内稳定复用的 `biz_id`。业务恢复时间、数据恢复点与平台恢复耗时分别记录。[首发与切回步骤](docs/runbooks/production-phase0-baseline.md#首发与切回步骤)

切回旧系统前，冻结上游新请求与自动重试，关闭新入口并停用对应 Key。围栏新平台发送，取得稳定水位并盘点在途与未知结果后，才切换互斥路由。只有平台与厂商均证实未受理的请求才可经双人批准补发。`submitted` 和 `uncertain` 禁止自动重发。两套系统只拉取各自服务商的报告；新平台如有未终结批次，所需报告与对账只能经唯一、受控且不产生发送的路径继续。生产原地恢复仍为 No-Go，快照验真使用一次性隔离恢复机。[回退预案](PRD.md#103-回退预案) · [故障恢复手册](deploy/failover.md)

全日 10 万条长稳验收交接记录为 `[HANDOVER]`。性能负责人在专项完成后填写脱敏结论和受限记录编号。首发的停止条件、首发记录字段和延后事项见 [Phase 0 手册](docs/runbooks/production-phase0-baseline.md#首发-no-go)。

## 运维速查

在已受控部署的生产主机查看当前状态和日志。发布或恢复操作须按[部署手册](deploy/README.md)选择对应入口。

```bash
sudo /usr/local/sbin/sms-compose config --quiet
sudo /usr/local/sbin/sms-compose release status
sudo /usr/local/sbin/sms-compose probe-web-readyz
# /metrics 由 deploy/prometheus.example.yml 的宿主本地 collector 携 Bearer 抓取，禁止裸 curl 或把 token 放进命令参数。
sudo /usr/local/sbin/sms-compose logs --since=15m api worker-realtime worker-report worker-bulk worker-callback outbox-dispatcher beat
```

| 告警 | 含义 | 首要恢复动作 |
|---|---|---|
| `balance_low` / Send 返回码 999 | 余额低或双队列熔断 | 先核实余额告警是否已暂停队列；余额熔断时充值并核对最新余额快照，达到恢复阈值后按正常流程恢复，继续观察分片 |
| `vendor_error` / 鉴权、IP | 厂商密钥、出口白名单或服务异常 | 停止扩大流量，核对 SecretName/Key 与当前启用出口工单；不得打印凭据或盲目重发 uncertain |
| `uncertain` 超时 | Send 结果未知 | 仅通过 raw_vendor_log custom_ids 与厂商证据 reconcile；禁止自动或人工直接重发原 chunk |
| `callback_dead` | 首次投递及随后五次重试均失败 | 修复接收端，核对签名时间窗与密钥版本。仅当运维中心返回 `manual_retry_allowed=true` 时重推；变更 URL 或密钥会撤销旧任务 |
| `job_failed` | beat 任务连续失败 ≥3 | 查 job_run 错误摘要和对应 worker 日志，修复后在运维中心手动触发并确认新 success |
| `job_stalled` | 超过预期间隔 ×2 无心跳 | 检查单实例 beat 与 Redis 锁；确认旧 beat 已停止后只启动一个 beat，再验证 job_run 恢复 |
| `anomaly`（verify 为 crit） | 有历史用量时同时检查七日日均的倍数阈值和绝对下限；七日总量为零时按绝对下限的五倍判断 | 核查调用来源；必要时停用/轮换 API Key，确认无验证码轰炸，再调整阈值 |
| `unmatched` 增长 | 新平台服务商返回的 customId 不属于平台事实 | 保留加密记录，核对异常外部调用、恢复缺口或服务商侧事实；旧系统使用另一服务商，不向其导出或混合对账 |

数据库角色、审计归档、分区与备份恢复分别见 [deploy/dba.md](deploy/dba.md) 和 [deploy/backup-restore.md](deploy/backup-restore.md)。任何恢复都不得 UPDATE/DELETE `audit_log`，不得把手机号或 secret 输出到诊断记录。

## 首月观察项

- 每日将 `stat_daily` 的消息数与计费条数和厂商账单逐应用、类别核对；成功率只按 `delivered/(delivered+failed)`，unknown/other 单列。差异先查分段、签名和 unmatched，历史营销另核对原退订语。
- 每周复核 anomaly 的倍数阈值、绝对量下限与此前七个上海自然日计费条的日均值；有历史用量时两项阈值同时生效；无历史用量时核对五倍绝对下限。verify 告警始终为 crit 并带处置建议。
- T0 起连续观察 unmatched、uncertain、poll lag 与 raw replay；目标是新平台服务商凭据下没有未知 customId。未归零前不得重置或关闭对账证据，也不得归因给使用另一服务商的旧系统。
- 每日检查 Prometheus 暴露的队列、轮询、用量和执行租约等指标，以及 job_run 心跳、回调 dead、Redis/数据库容量和分区创建；调度间隔修改后必须重启 beat。
- 每周抽查审计只增权限、手机号密文、HMAC、掩码和密钥版本、verify 的 OTP 打码策略、导出密文落盘与配置的保留期（默认 7 天）；发现 PII/secret 进入日志立即按安全事件停止相关链路。
