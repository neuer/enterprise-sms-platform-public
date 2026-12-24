# 测试环境专项性能压测手册

完整负载压测不进入 G2，也不在日常、定时或人工 CI 中执行。日常 CI 只跑确定性复杂度门禁
（SQL 次数、准入公平性、报告字段与故障恢复单测/集成回归）；完整 G2 的后端测试也收集这些用例。万级容量与专项压测
只在隔离测试环境由测试负责人专项执行，结果单独归档，不得用普通 `ci-gate` 绿色状态代替性能证据。

## 分层门禁

1. **PR 快速门禁**（pytest）：`backend/tests/test_send_perf_gates.py` 与频控集合化测试
   检查万级主体解析的 SQL 上界、admission 公平性，以及容量报告不得含手机号/正文；半成功
   `uncertain`、Redis 投影重建与 Outbox backlog 排空不变量直接由 `test_send_worker.py`、
   `test_usage_ledger.py` 与 `tests/integration/test_perf_fault_recovery_postgres.py` 强制覆盖。
2. **候选版本容量门禁**：在真实 PostgreSQL/Redis/Celery/Nginx 环境采集指标后，用
   `scripts/perf_capacity.py` 绑定精确 Commit 与镜像摘要。10,000 recipients/request
   必须设置 `OUTBOX_POSTGRES_DSN` 或 `PERF_ALLOW_10K=1`（仅允许录入万号报告，不证明已采样）。
   按 NFR-01 判定普通受理 P95<2000ms、万级批次 P95<3000ms；P99、`sql_count`、
   `converge_s` 仍是另外的回归上限，不能代替 NFR。拒绝/失败请求必须为零。

候选容量场景至少覆盖 `recipients_1` / `recipients_100` / `recipients_1000` /
`recipients_10000`、`frequency_new_subjects`、`frequency_hmac_alias_merge` 与
`fairness_mixed_apps`。用 measurement.request_count 和采样窗口计算 RPS；报告给出 accepted recipients/s、segments/s、
P50/P95/P99、`sql_count`、锁等待、`pool_occupancy`、`wal_bytes`、`redis_ops`、
`worker_rss_bytes`、`outbox_oldest_age` 和收敛时间，且禁止手机号或正文。

```bash
uv run --project backend python scripts/perf_capacity.py \
  --scenario recipients_10000 \
  --expected-commit "$PERF_TARGET_COMMIT" \
  --metrics-json var/perf/recipients_10000.metrics.json \
  --output var/perf/recipients_10000.report.json
```

`--expected-commit` 使用独立记录的被测版本；不自动取报告机 HEAD。metrics JSON 的
`measurement` 对象必须完整包含以下字段，版本/场景/计数不一致、无时区窗口、非有限值、
负数或错误单位均失败。

| measurement 字段 | 合同 |
|---|---|
| source | 固定 `isolated-runtime-capture`，合成/未知来源不可作为实测 |
| commit / collector_commit | 被测版本与采集器版本的完整 40 位 SHA；被测版本等于 expected-commit |
| image_digests | 非空服务名到 `sha256:` 摘要映射，记录全部参与运行镜像；不得写主机或 Registry 凭据 |
| config_sha256 | 有效配置快照的 `sha256:` 摘要，不写配置明文或凭据 |
| scenario / latency_unit | 与所选场景相同；延迟单位固定 `ms` |
| started_at / finished_at | 含时区 ISO8601，结束严格晚于开始 |
| request_count | accepted_count + rejected_count + failed_count |
| sample_count / accepted_count | 相等且为正；分位数只计受理成功样本，失败率另行判定 |
| rejected_count / failed_count | 非负整数，正式通过必须都为 0 |

## 专项三阶段压测

`scripts/perf_smoke.py` 是测试环境的单文件有界三阶段压测：
- **阶段 1**：以 30 RPS 持续 60 秒（verify:notice=2:8），API 受理要求 `P95<2000ms`。
- **阶段 2**：同时施加 verify 1 RPS 和 Web notice 3 RPS 持续 60 秒，verify 从实际请求开始（含 API 受理）到观察到 mock Send 要求 `P95<2s`。
- **阶段 3**：停止施压后要求 PostgreSQL queued/sending 批次与 realtime、realtime-report、bulk、callback 四个队列在 `480s` 内清零。

D131 后两个类别都进入 realtime。阶段 2 的普通通知计数为 `notice_requests`，不再测量旧营销业务对 bulk 的压力。历史混合负载数据不能直接充当新版专项验收结果。

发生器按默认 30 RPS / 60 秒提交计划，最多 64 个在途请求；在途已满或实际开始迟到超过 0.25 秒时停止增加负载，收尾已提交请求并判定本轮无效。成功 JSON 输出各阶段请求数、受理与 verify 的 P95（秒）、排空与清理耗时，以及阶段 1 定时批次的正式取消计数 `cancelled_scheduled_batches`。任何取消失败均以 `PERF-04` 结束本轮；进程内存等资源指标由隔离环境另行采样。

```bash
uv run --project backend python scripts/perf_smoke.py \
  --base "http://localhost:${API_PORT:-18100}" \
  --mock-base "http://localhost:${MOCK_VENDOR_PORT:-19128}" \
  --keys deploy/secrets/dev-apikeys.txt
```

示例采用 local_test.sh 的默认回环端口，覆盖端口时传入实际值。执行脚本前必须确认独占的干净 Mock 测试环境、完成 `seed-dev`，且 `sys_config` 为 `vendor_qps=5`、`reserved_realtime_qps=2`。结果只归档无 PII 聚合测量、请求数、P95、排空秒数、scheduled 取消数量、Git commit 与 Compose 镜像 digest，不归档请求 body、手机号、JWT 或 API Key。

## `[HANDOVER]` 全日 Locust 10 万条

全日运行同样不进入日常 CI/G2。由性能负责人在隔离的非生产环境执行 `scripts/locustfile.py`；该脚本固定 100000 个单号码请求、24 小时目标速率、verify:notice=2:8 类别权重，并在达到总量后停止。必须使用单用户 `-u 1`，增加用户数会按用户倍增吞吐。

API Key 文件从 `seed-dev` 或受控测试密钥系统生成，只传路径 `PERF_KEYS_FILE`，权限 0600：

```bash
cd backend
PERF_KEYS_FILE=../deploy/secrets/dev-apikeys.txt \
  uv run --with 'locust>=2.32,<3' locust \
  -f ../scripts/locustfile.py \
  --host "http://localhost:${API_PORT:-18100}" \
  --headless -u 1 -r 1 --run-time 25h \
  --csv ../var/perf/sms-100k
```

1. **开始前**：使用与候选版本相同的 Python 3.12 / PostgreSQL 16 / Redis 7 / Node 24 镜像，`VENDOR_MOCK=1`、`AUTH_MOCK=1`、告警 log-sink；确认无其他压测或旧 queued/sending。
2. **运行中监控**：记录 Locust 每分钟 RPS、失败率与受理 P50/P95/P99，以及 `/metrics`、PostgreSQL 连接/锁/磁盘、Redis 内存/队列、uncertain 与 `alert_log`。
3. **通过与停止**：完成数恰好 100000，HTTP 失败率为 0，受理 `P95<2000ms`；停止后按 `480s` 口径确认排空；执行结果保持 `[HANDOVER]`，终局写入 `HANDOVER.md`。

## D132 通知入口并发对照

`scripts/notify_capacity.py` 的 `measure` 由独占 Mock 验收环境调用。只能在已核实归属、无外部路由的开发栈使用。启动前给两组相同的合成主体、短时凭据、预览模板、镜像、代理、资源、连接池和开关。凭据只经内存传参，不能写入结果。每组从新建的 PostgreSQL 和 Redis 开始，执行同样的就绪检查、预热和本节前述的 30 RPS、混合与排空测试。每组使用 15 个具有相同限额的合成定时应用，每个 120 张未来订单。混合组沿用原生应用。每个测量周期完整保留，禁止拼选不同轮次的样本。

压力组通过两个真实源地址从 Web 代理并发发送 REST v2 预览和 MCP 能力发现。每轮每来源、每区四个合法业务请求，默认间隔一秒。第一帧进入代理后，从第三个独立地址同时探测两个区，探测结束后立即并发传完 16 个请求。前后空载探测应返回 401，满载时两路均须返回 Nginx 的 503，随后 16 个请求都要获得可验证的成功业务结果。记录逐波开始、探测、释放、完成、字节数及返回时间。这是脉冲式连接饱和测试，报告两段各自同时占满的实测次数和最大间隔，不将两次采样之间的空闲时间计作饱和。每段至少取得 40 次有效双满采样，最大间隔 4 秒。独立探测的预期限流单列，新旧入口的每个业务请求都进入分母。

`scripts/notify_resources.py` 的 `collect` 同期采集 PG 实际物理会话、池中非空闲会话、锁等待、两类 Outbox 存量和最老年龄、broker 与 control 的 INFO memory。记录各容器 cgroup 的 memory.peak 字节数。通道进程所在容器上限为 545259520 字节，容器变更或中途重启使结果无效。混合组 60 个 verify 请求全部追踪到 Mock Send，P95 严格小于 2000 毫秒。通知入口对照不改变 v1 阈值及配额，其他 M1b 滚动发布的前中后约束仍单独执行。
