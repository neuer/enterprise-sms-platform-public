# 生产部署索引

> 旧环境升级至 `0002_retire_security_daily` 前，请先[确认主机采集和独立日报邮件投递已停用](../docs/runbooks/security-daily-retirement.md)。
>
> 升级至 `0003_retire_import_test_market` 前，按[发送功能下线手册](../docs/runbooks/send-retirement.md)排空旧号码包，处置未结束的营销、试发批次及未决重发，保留普通预约和历史记录。

历史 `0080–0116` 离线迁移例外与 `cold_cutover` 入口已退役。`release status` 读取本机现有版本状态。现役发布范围以 [维护入口](../MAINTENANCE.md#生产发布) 为准。

> **V1 正式路径说明（优先于本文后续历史兼容示例）：**
> V1 正常发布路径收口为 GitHub Release Gate 构建扫描并生成 `release-gate.json` attestation，发布负责人核验精确 commit 与四个 `image@sha256:RepoDigest` 的候选证据，由 `/var/lib/sms-platform/releases` 单机状态目录与 `current.json` 指针维护激活版本。首次采用前必须通过**独立 OS 变更**预建 `/etc/sms-platform/platform.env`（`root:root 0600`）、`/etc/sms-platform/secrets`（`root:root 0700`，规范子项 `0600`）；单机生产控制统一由 `/opt/sms-platform/deploy/sms-compose` 与 `/usr/local/sbin/sms-compose` 软链承载。

API 容器固定运行两个 Uvicorn worker，以保留测试环境专项性能基线所需的并发余量。两个 worker 都在 API lifespan 内启动任务心跳服务，但 PostgreSQL 会话级 advisory lock 只允许一个进程执行巡检；领导进程退出或数据库连接中断后锁自动释放，存活进程在下一轮接管。不得把该巡检迁移为 beat 任务，也不得通过降低性能阈值替代容量基线。

Celery beat 的 PersistentScheduler 状态只保存可重建的调度元数据，但必须通过独占
`beatdata` named volume 持久化到 `/var/lib/sms/beat`。该卷由 Docker data-root 承载，不进入
生产 Runtime VMDK bind 或业务备份；不得改回 `/tmp`，否则容器重建会重置长周期任务的
`last_run_at` 并使每日任务反复延期。PostgreSQL 仍是任务运行事实源。

`deploy/docker-compose.yml` 是服务名和队列名的基础契约；生产必须由受控入口同时叠加 `docker-compose.production-storage.yml` 和 `docker-compose.production-restart.yml`，`isolated-standalone` 还必须叠加 `docker-compose.redis-tls.yml`。这些文件分别定义卷、凭据挂载和生产容器重启策略。生产部署须预建 `/etc/sms-platform/platform.env` 与 `/etc/sms-platform/secrets`；缺少对应文件或目录时，包装器会分别回退到 checkout 的 `.env` 或 `deploy/secrets`，运维须在启动前核对所用路径。通过 `sudo /usr/local/sbin/sms-compose` 执行生产操作，候选验收、镜像身份和备份证据见下文。

## 权威手册

- [secrets.md](secrets.md)：生产 26 件基础及 10 件通知权威源 `0700/0600`、UID 专属 `0400` 运行副本、挂载矩阵与轮换检查。
- [database-roles.md](database-roles.md)：八个运行职责和三个 NOLOGIN 属主、显式授权与 fail-closed 回滚。
- [dba.md](dba.md)：`sms_owner` 边界、审计不可变与分区生命周期。
- [storage.md](storage.md)：单台 12 vCPU/48 GiB 生产 VM 的五块固定 VMDK、七个 bind-backed named volume、70/80/90 阈值与在线扩容。
- [host-iac-provisioning.md](../docs/runbooks/host-iac-provisioning.md)：26 件基础凭据引导与 10 件通知凭据交接、单盘标准存储可选初始化与原生声明式宿主防火墙/TLS 基线编排。
- [production-resource-responsibility-freeze.md](../docs/runbooks/production-resource-responsibility-freeze.md)：Ubuntu 24.04.4、VMware/磁盘/网络/制品/PKI/监控资源冻结，RACI、宿主只读预检与安全初始化顺序。
- [backup-restore.md](backup-restore.md)：无明文落盘的加密备份、校验与隔离恢复。
- [vendor-egress.md](vendor-egress.md)：Phase 0 主出口报备、后续备出口启用条件、QPS 与错误码 1010 验证。
- [usage-ledger-recovery.md](../docs/runbooks/usage-ledger-recovery.md)：配额/频控事实解释、Redis 投影漂移复核与安全重建。
- [uncertain-web-resend.md](../docs/runbooks/uncertain-web-resend.md)：Web unknown 人工重发使用受控 system_effect 主体与源批次部门。
- [redis-ha.md](redis-ha.md)：broker/auth/control 故障域、ACL、托管高可用、切换恢复和密码轮换。
- [database-pool-recovery.md](../docs/runbooks/database-pool-recovery.md)：分进程连接预算、指标、故障恢复与 24 小时混合负载留证。
- [prometheus.example.yml](prometheus.example.yml)：内网 Prometheus scrape 样例。
- [failover.md](failover.md)：Phase 0 单主恢复、旧系统切回边界与 RTO≤12h/RPO≤24h 手册。
- `seed.example.sql`：真实 LDAP 模式 role_mapping 示例；生产禁止执行 `seed-dev`。

上线切换业务顺序见 [PRD 第 10 章](../PRD.md#10-上线切换与并行期方案v14-新增)。首发前按 [Phase 0 手册](../docs/runbooks/production-phase0-baseline.md) 收集证据并在生产变更单签收，日常发布按[维护流程](../MAINTENANCE.md#生产发布)执行。

## VPN 入口与端口边界

- Web 明文 HTTP 上游默认绑定宿主机回环 `127.0.0.1:18080`，映射到容器内非特权 Nginx `8080`；direct 模式生产强制回环。远程 TLS 终结器场景必须显式设置 `SMS_EXTERNAL_TLS_MODE=1`、将 `WEB_BIND_IP` 设为专用私网接口，并用精确 `SMS_TRUSTED_PROXY_CIDRS` 同时限制代理头信任与明文 listener 来源；其余来源由 Nginx 返回 444。
- `18443` 预留给配置证书后的 TLS 终结服务；Phase 0 只对经批准的公司 VPN
  来源开放，未配置证书前不得宣称 HTTPS 可用。
- 基础 Compose 不发布 API 宿主端口。仅 `SMS_DEV_API_PORT=1` 且实际环境文件为
  `ENVIRONMENT=development` 时，受控入口加载 `docker-compose.development-api.yml`，
  将 `${API_PORT:-8000}` 发布到宿主回环；local_test/G2 显式使用此模式。共享 test 与
  production 不加载覆盖文件，不能仅凭 secrets 模式或 dev profile 开放端口。
  dev profile 的 Mock `9028` 仍只绑定宿主回环，不得直接暴露到公网。
- Nginx API 全局最多 16 个活动请求、单来源最多 8 个，每个请求体上限 1 MiB，
  16 个请求的请求体总量最多 16 MiB，小于 64 MiB tmpfs。共享 NAT 用户共用 8 个槽位，
  客户端应限制并发并退避处理 503；多个来源仍可能耗尽全局预算。受信 TLS 代理继续恢复
  真实客户端 IP，客户端自行提交的代理头不能绕过限制。
- 移除宿主发布端口不等于禁止 Docker 网桥内部访问。Prometheus 继续按既有固定 ingress
  IP 直连 API 的 metrics 入口；宿主与内部网络访问仍由原有 ACL/防火墙与 API 认证约束。
- 明文 HTTP 上游默认绑定回环，仅允许本机或显式批准的 TLS 终结器访问；主机防火墙与
  Docker `DOCKER-USER` 转发链必须阻断 `80/443/8080/8443/8000/9028` 的互联网入站。
  `18443` 也不对互联网公开，只接受获批公司 VPN 网段；网络侧真实读回是上线证据。

## 存活、就绪与容器运行边界

API 的 `/livez` 只证明事件循环仍可响应，不访问数据库、Redis、密钥或运行配置；进程管理器
可用它判断是否需要重启。`/readyz` 是唯一接流判据，在一个 2 秒总预算内串行验证必要
secrets 可读取和解析、数据库迁移为镜像唯一 head、关键运行配置完整有效、当前月及未来至少
三个月分区齐备、auth/control 两个 Redis 故障域可用，以及启动期调度配置已成功加载。探针排队超过 100ms 或并发
超过 2 个时立即返回 503，防止依赖故障时由探针制造连接风暴。两个响应都固定为最小 JSON，
带 `Cache-Control: no-store`，不会返回组件名、地址、异常、版本或凭据派生信息。

Compose 的 API 健康检查每 10 秒执行一次 `/readyz`，单次上限 3 秒，启动宽限 30 秒，连续
6 次失败才标记 unhealthy；`/livez` 不应作为负载均衡接流条件。依赖短暂失败期间 livez
应继续为 200，readyz 为 503；依赖恢复且迁移、配置与分区再次满足后，readyz 自动恢复为
200，无需重启 API。滚动发布必须先等待新实例 readyz，再移出旧实例；若 livez 失败，由运维依运行状态决定是否通过受控生命周期流程重启，若仅 readyz 失败则保持实例隔离并调查依赖，不得以放宽超时或跳过检查
强行接流。`/healthz` 仅为旧监控兼容别名，禁止新增部署继续使用。

所有长期运行容器固定显式非 root UID、`read_only` 根文件系统、`cap_drop: ALL`、
`no-new-privileges`、进程/内存/CPU 上限和仅覆盖必要路径的 `tmpfs`；PostgreSQL 与 Redis
只把数据目录写入命名 volume，Web 仅监听非特权 8080。任何新增服务必须继承同等边界并在
Compose 合同测试中逐项登记，不能通过恢复 root、可写根目录或新增 Linux capability
解决启动问题。

## 单前端入口与回退

Web 镜像只包含青鸾单一 SPA：

- 唯一入口：`/`；
- 同源 API：`/api/`；
- 退役入口：`/next` 与 `/next/` 固定返回 `410 Gone`。

所有 history 业务路由必须可直接刷新。Web 健康检查只探测根入口，发布验收覆盖青鸾版登录、首次改密、业务深路由刷新、角色显示和退出，并确认退役入口不再返回 SPA。

单前端回退以整个上一版 Web 镜像为最小单位，沿用“四镜像统一发布”的受控状态机执行。不得只替换 Nginx 配置或手工复制静态文件；源码、构建产物、Nginx 与健康检查必须随同一镜像原子切换。

## 外部 TLS 与浏览器安全策略

容器内 Nginx 只监听 HTTP，不得在非 HTTPS 响应伪造 HSTS。外部 TLS 终结器必须负责证书、HTTP 到 HTTPS 重定向，并在最终 HTTPS 响应返回 `Strict-Transport-Security`；策略至少为 `max-age>=31536000` 且包含 `includeSubDomains`。生产发布前设置真实 `WEB_HTTP_BASE_URL` 与 `WEB_BASE_URL`，执行无凭据探针：

```bash
python3 scripts/verify_web_transport.py \
  --http-base "$WEB_HTTP_BASE_URL" \
  --https-base "$WEB_BASE_URL" \
  --min-certificate-days 14
```

探针要求 HTTP 第一跳只能重定向到配置的 HTTPS origin，TLS 不低于 1.2，证书剩余时间不少于 14 天，并检查 HSTS、CSP 与基础浏览器安全头；应由外部监控至少每日执行，失败立即告警。还必须在唯一入口 `/` 用真实浏览器验收登录、首次改密、注销、超时和多标签页强制下线，记录核心页面无 CSP console violation，且 Application 存储中不存在改密或 step-up 令牌。

内部 HTTP Nginx 的 CSP 禁止内联脚本、脚本属性和内联 style 块，仅为 Element Plus/ECharts 动态布局暂时保留 `style-src-attr 'unsafe-inline'`；这不允许 `<style>` 块或脚本执行。当前所有 JavaScript 均为同源静态文件，因此 nonce/hash 不增加有效覆盖；动态 style 属性无法用固定 hash 完整覆盖。代码未使用 `v-html`、`innerHTML`、`eval` 等 HTML 字符串注入点，Trusted Types 已评估但暂不强制，后续须先在青鸾单一前端以 report-only 验证，再作为独立变更进入 enforcement。内部 Nginx 负责返回 CSP、Permissions-Policy、X-Content-Type-Options、X-Frame-Options 和 Referrer-Policy；外部代理不得删除、重复或放宽这些响应头。

## 厂商与告警出站边界

生产 `VENDOR_BASE_URL` 必须使用 HTTPS；应用的厂商客户端和企微客户端均不继承宿主 `HTTP_PROXY`/`HTTPS_PROXY`，防止携带凭据或业务内容的请求被环境代理改道。DEBUG Mock 环境仍可使用 Compose 内部 HTTP 厂商地址。环境模式、认证路由、验证责任与回滚边界见 [runtime-security.md](runtime-security.md)。

企微告警只接受 `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...` 官方机器人地址。SMTP relay 的精确允许列表由生产平台环境文件的非敏感变量 `ALERT_SMTP_ALLOWED_HOSTS` 提供，例如 `smtp,mail-relay.internal`；管理员页面中的 `alert_smtp_host` 只能选择该集合内主机，不能扩大部署出站范围。保存配置和实际发送会分别复验；历史非法值只保留 `alert_log` 与安全日志，不发起网络连接。修改允许列表必须走部署变更并重启后端服务，不得把密码、token 或 webhook 写入 `.env`。

Callback 同样实行双层边界：生产平台环境文件的 `CALLBACK_EGRESS_ALLOWED_CIDRS` 与 `CALLBACK_EGRESS_ALLOWED_PORTS` 是部署者不可变最大集合，管理员 `callback_allow_cidrs` 只能配置其子网。生产 CIDR 为空时拒绝全部 callback，端口缺省仅 443；保存 URL 与实际投递都会复验网段和端口。扩大部署上限必须走受控部署并重启 API 与 callback worker，不能通过系统配置页完成。

## 安装受控包装器与 systemd

### Security-sensitive boundary

认证、API Key、加密、幂等、短信发送任务、会话面、迁移、部署和 CI workflow 属于安全敏感边界。目录默认由 `deploy/scripts/protected_path_policy.py` 定义，并与 `.github/CODEOWNERS` 一致。评审要求以实际生效的 GitHub 分支保护和 ruleset 为准，项目不额外要求独立评审或逐提交的口头确认；仓库不提供 owner 自动合并 workflow，已配置的 required reviews 与 ruleset 不得被旁路。

生产主机必须以 root 安装 host-only 配置、包装器链接与 unit。`/etc/sms-platform/compose.env` 只能包含示例中的三个路径/模式变量：项目根、secrets mode 与运行时 secret 根；不得复制项目根 `.env`，也不得出现任何 secret 名或值。

下列安装必须在专用生产主机的 Docker 首次启动前完成，并以 [storage.md](storage.md) 的五块
VMDK、UUID fstab、七个 Compose bind 源目录加独立备份目录（共八个固定子目录）及
owner/mode 真实读回为前置。若 Docker 已经启动或其
数据位于 OS 盘，先停机并按存储手册受控处置；禁止让应用安装命令自动搬迁
`/var/lib/docker/volumes/*/_data`。

首次安装由 root 将受控包装器链接、只读存储预检与 systemd 单元安装到固定宿主路径，并初始化持久化目录回执：

```bash
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/initialize_production_storage.py apply
sudo install -o root -g root -m 0755 \
  /opt/sms-platform/deploy/scripts/storage_preflight.py /usr/local/sbin/sms-storage-preflight
sudo ln -sfn /opt/sms-platform/deploy/sms-compose /usr/local/sbin/sms-compose
sudo install -d -o root -g root -m 0755 \
  /etc/systemd/system/docker.service.d \
  /etc/systemd/system/sms-platform.service.d
sudo install -o root -g root -m 0644 \
  /opt/sms-platform/deploy/systemd/sms-storage-preflight.service \
  /opt/sms-platform/deploy/systemd/sms-platform.service \
  /opt/sms-platform/deploy/systemd/sms-partition-maintenance.service \
  /opt/sms-platform/deploy/systemd/sms-partition-maintenance.timer \
  /opt/sms-platform/deploy/systemd/sms-backup.service \
  /opt/sms-platform/deploy/systemd/sms-backup.timer \
  /opt/sms-platform/deploy/systemd/sms-restore-drill.service \
  /opt/sms-platform/deploy/systemd/sms-restore-drill.timer \
  /opt/sms-platform/deploy/systemd/sms-lifecycle-status.service \
  /opt/sms-platform/deploy/systemd/sms-lifecycle-status.timer \
  /etc/systemd/system/
sudo install -o root -g root -m 0644 \
  /opt/sms-platform/deploy/systemd/docker.service.d/10-sms-platform-storage.conf \
  /etc/systemd/system/docker.service.d/10-sms-platform-storage.conf
sudo install -o root -g root -m 0644 \
  /opt/sms-platform/deploy/systemd/sms-platform.service.d/10-storage-preflight.conf \
  /etc/systemd/system/sms-platform.service.d/10-storage-preflight.conf
```

安装闭集包括 `/etc/sms-platform/compose.env`、`sms-storage-preflight`、`sms-storage-preflight.service`、
`10-sms-platform-storage.conf`、`10-storage-preflight.conf`、`sms-platform.service`、
`lifecycle.json`、`lifecycle.env`，以及 partition、backup、restore-drill、lifecycle-status
各自的 service/timer 与 `/usr/local/sbin/sms-compose` 软链。生产宿主不得存在 `vendor-control-agent.service` 或 `/etc/sms-platform/test-host`。

首次安装成功后再做只读 unit 验证和显式宿主动作：

```bash
sudo systemd-analyze verify /etc/systemd/system/sms-platform.service
sudo systemd-analyze verify /etc/systemd/system/sms-storage-preflight.service
sudo systemd-analyze verify \
  /etc/systemd/system/sms-partition-maintenance.service \
  /etc/systemd/system/sms-backup.service \
  /etc/systemd/system/sms-restore-drill.service \
  /etc/systemd/system/sms-lifecycle-status.service
sudo systemctl daemon-reload
sudo systemctl start sms-storage-preflight.service
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/host_python_preflight.py lifecycle
```

宿主固定 `/usr/bin/python3` 必须精确为 Python 3.12；上述 preflight 还会验证 lifecycle 所需标准库
模块，失败时不得把 unit 改指项目虚拟环境或其他解释器。安装前人工复核
`/etc/sms-platform/compose.env` 恰好三行有效配置，mode 为 `0600`；只检查变量名、路径与 mode，
不读取任何权威文件。备份口令必须持久落在仓库外固定边界：

```bash
sudo install -d -o root -g root -m 0700 /etc/sms-platform/backup-secrets
sudo install -o root -g root -m 0600 /secure/staging/sms-backup-passphrase \
  /etc/sms-platform/backup-secrets/sms-backup-passphrase
sudo install -o root -g root -m 0600 \
  /secure/staging/recovery-crypto-generation-id \
  /etc/sms-platform/recovery-crypto-generation-id
sudo install -o root -g root -m 0600 \
  /secure/staging/backup-passphrase-generation-id \
  /etc/sms-platform/backup-secrets/generation-id
sudo test -f /etc/sms-platform/recovery-crypto-generation-id
sudo test ! -L /etc/sms-platform/recovery-crypto-generation-id
sudo test -f /etc/sms-platform/backup-secrets/generation-id
sudo test ! -L /etc/sms-platform/backup-secrets/generation-id
test "$(sudo stat -c '%U:%G:%a' /etc/sms-platform/recovery-crypto-generation-id)" \
  = 'root:root:600'
test "$(sudo stat -c '%U:%G:%a' /etc/sms-platform/backup-secrets/generation-id)" \
  = 'root:root:600'
```

三个源文件必须由受控密钥/备份保管流程生成并另有离机 escrow，命令和输出不得显示值、长度或
摘要；禁止改回重启即消失的 `/run` 路径。两个 generation ID 只是 1–64 字节 ASCII 的非敏感
标签（字符集 `[A-Za-z0-9._-]`，首字符必须是字母或数字，可有一个结尾换行），**不是**密钥/
口令材料的摘要、MAC 或密码学绑定证明；代码只比较 manifest 与主机上的标签，无法证明材料
来自该 ID 对应的 escrow bundle。离机 escrow 必须以 ID 管理原子、不可变的 recovery-crypto
bundle（data AES/HMAC、API Key pepper、四个审计 keyring，按需含 alert pair）和 backup passphrase，双人见证
整包发放与一次性恢复机 provision；只要 35 天保留期内仍有 snapshot 引用，就必须保留相应
材料。报告中的标签匹配与实际探针成功只能证明当次已安装材料能读取已覆盖的样本，不能证明
escrow provenance、未抽样历史行或未来仍可取得材料。

示例 lifecycle 配置只含上述固定 ID 路径、口令路径、保留期和 RPO/工程恢复目标，不含口令或
密钥值。三个 lifecycle service 的 `ReadOnlyPaths=/etc/sms-platform` 只读覆盖这两个 ID 与备份
配置，只有备份保管流程可以在 service 停止后更新它们；不得为方便轮换扩大 systemd 写权限。
到首个 `release bootstrap` 成功前，
`sms-platform.service` 和四个 timer 必须保持未启用、未启动；全新主机禁止用普通 `up`
代替 bootstrap。bootstrap 成功后的 systemd 接管命令见首次引导章节。包装器要求动作是第一个
参数，只允许受控 `up`、`down`、`rotate backend`、
精确 `run --rm migrate`、`partition-maintenance [--dry-run]`、一次性 `init-admin`，以及
不会创建、启动或改变容器生命周期的 `config`、`ps [-a|--all]`、`logs [--no-color|--timestamps|--tail=<1..9999>|--since=<1..9999>[smh]] [service...]` 只读诊断入口（拒绝 `logs -f`）；生产通用 `exec`
不属于只读诊断能力，不得用于数据库恢复、SQL、Redis 或容器内变更。其他生命周期和未知动作
全部退出 2。包装器拒绝 `--profile`、第二个 `--env-file` 等 Compose 全局参数作为首参，内部通过 `--env-file` 指定所选平台环境文件。production 的 `up`、`rotate`、`run --rm migrate`、`partition-maintenance`、`init-admin` 会校验生产平台环境文件中的 `ENVIRONMENT=production`、`DEBUG=0`、`AUTH_MOCK=0`、`VENDOR_MOCK=0`，并拒绝 shell 或 `.env` 中任何非空 `COMPOSE_PROFILES`。缺失、重复、不安全设置或 Compose 展开失败都会在启动前阻断。

## 共享测试环境

共享测试环境只跑 Mock，不安装正式厂商凭据；真实联调功能及其主机控制面、仓库管理的
临时/持久 Cloudflare 隧道均已下线（D127、D128）。
测试环境的访问入口不再由本仓库管理。

### 测试环境重建

需要共享测试环境验收的应用代码在合并后通过默认入口：

```bash
scripts/test_rebuild.sh --ref origin/main
```

入口先核验目标 commit 的精确 `ci-gate=success`，再让服务器检出该 commit 并执行
`scripts/local_test.sh reset`：销毁 PostgreSQL、Redis 与 Mock 目录卷，重新构建、迁移并 `seed-dev`。只有输出 `state=rebuilt` 且对应表面验收完成才算成功。
测试环境只跑 Mock：服务器残留旧联调标记或 `.env` 不是纯 Mock 时入口失败关闭。重建不安装正式 Key，也不执行管理员初始化。

production `up` 白名单只接受 `-d`/`--detach`、`--remove-orphans`、`--no-deps`、`--force-recreate`，以及显式服务 `postgres`、`redis`、`redis-auth`、`redis-control`、`api`、`worker-realtime`、`worker-report`、`worker-bulk`、`worker-callback`、`outbox-dispatcher`、`beat`、`web`。`mock-vendor`、未知服务、所有 `--scale`、`--profile`、`--env-file`、`--build`、`--pull` 和其他未列出的参数均在 Python/Docker 调用前退出 2；development 仍可使用 Mock 调试参数。所有 `up/down/run --rm migrate/rotate backend` 由 `run_with_lifecycle_lock.py` 使用 Python `fcntl.flock` 共用非阻塞 lifecycle lock。helper 以 `Popen(..., pass_fds=...)` 让受控子 wrapper 继承锁 FD；私有 `__locked` 在 dispatch 前调用 `verify-held` 核对 FD 类型、mode、euid 与 dev/ino，独立 probe 只确认该 inode 已有锁，再对传入 FD 本身执行幂等 `LOCK_EX|LOCK_NB`：只有继承的同一 open-file-description 成功，指向同 inode 但未加锁的 FD 会在另一个 holder 存在时失败。单独伪造 marker 或 FD 均无效。helper 对 TERM/INT/HUP 转发给子进程并继续等待；即使 helper 遭 SIGKILL，继承锁 FD 仍由子进程及其后代持有，到最后一个持有者退出才由内核释放。`SMS_RUNTIME_ROOT` 必须是无 `..` 的绝对路径，词法规范化会去除尾斜杠，因此等价写法使用同一 `${SMS_RUNTIME_ROOT}.lifecycle.lock`。首次启动/reboot 时 helper 安全创建最终锁父目录，要求 mode `0700`、当前 euid、非符号链接；锁文件以 `O_NOFOLLOW` 创建为 `0600` 普通常规文件。诊断命令不取得该锁，runtime cleanup 也不删除锁 inode。

## 首个本地管理员初始化

数据库迁移完成且 `user_account` 仍为空时，在真实交互 TTY 中执行：

```bash
sudo /usr/local/sbin/sms-compose init-admin --show-temporary-password
# 可选：--username root.admin --display-name 平台管理员
```

命令在数据库事务中取得 advisory lock，只允许空系统的首个执行者成功；默认用户名为 `admin`、显示名为“系统管理员”。20 位临时密码由容器内进程生成，事务提交后仅写入当前控制 TTY 一次，不接受 `--password` 或任何外部密码输入，也不写日志、审计载荷或数据库明文字段。Codex 可通过 PTY 执行该受控命令并把当次 TTY 输出转告操作者；不要把密码追加到命令行、脚本或部署证据。初始管理员第一次登录必须修改密码。该流程只使用内置本地认证源，与 AD 配置、LDAP bind 和目录可用性无关；AD 对接应在登录后的系统配置页另行完成草稿、测试和激活。

API 已运行时，包装器通过 `exec` 的独立终端执行初始化；否则使用专用
`docker-compose.init-admin.yml` 关闭一次性容器的日志驱动。管理员完成改密后，
新库需要沿用调用方原 API Key 时运行 `sudo /usr/local/sbin/sms-compose enroll-first-app`。
该命令也使用这个覆盖文件，输入方式和验收步骤见[生产发布](../MAINTENANCE.md#生产发布)。
生产入口固定从 `/opt/sms-platform/deploy/docker-compose.init-admin.yml` 读取覆盖文件。

## AD 认证源配置

AD 默认禁用，初始化本地管理员并完成首次改密后，由管理员进入“系统参数 → 认证源”配置。非敏感 LDAP 参数不再从 `.env` 读取，必须按以下顺序操作：

1. **保存草稿**：填写 LDAP 服务地址、Base DN、Bind DN、用户过滤器、超时和属性映射。任何编辑都会生成新草稿版本，并使旧测试资格失效。
2. **测试连接**：后端使用当前草稿、`ldap_bind_password` Docker secret 和 `LDAP_CA_CERTS_FILE` 执行服务绑定与有界查询；页面只返回安全结果码，不接收或回显 Bind 密码、文件路径或内容。
3. **启用配置**：只有当前草稿版本测试成功后才能激活。启用后登录页才显示 AD；登录请求只调用用户明确选择的认证源，失败时不回退本地账号。
4. **禁用 AD**：立即从登录页移除 AD 入口，但配置与角色映射均保留；再次启用前应按变更后的当前草稿重新测试。

目录组到平台角色的映射也在该区域维护。AD 账号首次成功登录后进入用户台账；登录名若已被本地身份先占用，将拒绝该次 AD 登录并记录来源冲突审计。生产部署须提供全部 36 件 secrets，其中 LDAP bind 密码固定为 `ldap_bind_password`，CA 为只读受控文件而非 secret；未来 IAM Provider 仅预留扩展能力，本期不配置、不启用。

## 四镜像统一发布

交付单位是一个经批准的 OCI 摘要。内网发布机负责把精确提交的成品导入 Harbor，生产机在获批后按该摘要拉取。预生产机可选，启用时也拉取同一摘要。镜像通过 `docker pull` 后已在本机，无需再次加载压缩包。宿主 Compose、运维脚本和 systemd 通过内网只读 Git 单独安装，主机不执行仓库提供的新脚本。旧格式清单仅供开发和隔离 smoke，历史发布记录可查，旧平台接管须单独验证，禁止覆盖现役入口后直接启动。

首次接入既有生产环境前，先只读确认现役成功记录、数据库实际版本与迁移路径，验证备份可恢复并演练交接。旧格式记录、迁移图以外的库版本或宿主控制文件变化都不走日常升级。现役与候选必须同时匹配本机控制文件，禁止直接覆盖宿主 checkout、重写历史状态或对有数据的主机执行 bootstrap。跨基线切换须另行制定、演练和批准接管方案。旧版四镜像宿主先按[既有生产机首次接入 Harbor](legacy-handover.md)核实基线。仅同一迁移头、已单独批准并演练的主机可以分阶段接管。

### 公开候选与私有仓库认证边界

手机远程 Mac 或其他无桌面会话先执行 `scripts/docker_public.sh doctor`。本地候选构建、
development archive、G2、快速更新和数据镜像验证会自动进入一次性 public Docker
会话：配置为空认证，不读取 macOS Keychain，也不改变 `~/.docker`。自动化不得删除
全局 Docker 配置、不得解锁 Keychain，也不得在 public 会话执行 login、logout、push
或 registry output。

只有可信内网发布机能执行提升。它使用 `SMS_DOCKER_ACCESS=authenticated` 和预先配置的私有身份。不得把凭据写入聊天、命令参数、日志、发布证据或仓库。认证不可用时停止，禁止回退到匿名访问或临时修改全局 Docker 配置。

### 证据生成

在受保护主线精确提交的完整 CI 通过后，按[维护入口](../MAINTENANCE.md)触发 Release Gate。工作流的 `build-scan` 任务调用 `scripts/verify_release.sh` 一次构建四个成品镜像并逐个执行 Trivy，核对镜像 ID 和阻断级别结果。报告绑定归档、扫描结果与 CycloneDX SBOM 的 SHA-256。每个发布候选都对同批 PostgreSQL 与 Redis 成品执行 `scripts/verify_data_images.sh` 持久化测试。工作流分别为 `release-gate.json`、`data-images.json` 生成 attestation 并归档。

内网发布机只使用该次运行的原始报告与归档。提升工具在四个成品入库后以 `RELEASE_SOURCE_REPORT` 指向已验签的候选报告，调用同一个脚本按 `linux/amd64` 回拉最终 RepoDigest，复核四个镜像 ID 并另存 `promoted.json`。同一成品复用本次候选的扫描结果。不得覆盖来源报告或用本地构建代替工作流产物。

环境变量仅传非密钥的镜像引用。PostgreSQL 和 Redis 的 revision 标签取自各自构建输入的 SHA-256，包括 Dockerfile、安装器、该架构的 APK 摘要清单及相关入口文件。版本与 schema 标签仍参与镜像身份。即使只改应用也须比较数据镜像的最终 RepoDigest，再选择维护范围。

### 内网发布机

常规交付采用[共用发布机定时任务](delivery/README.md)。发布人触发 Release Gate 后，轮询服务自动发现成功版本，执行下述验签和入库过程。仅入库模式 `publish-only` 到此结束，不产生验收回执。完整交付模式向独立预生产机发送摘要。接收端运行只读核验后才启动隔离 Mock 栈。上线与生产授权仍由变更单控制。下述手工命令供首次核对及定时任务暂停时使用。

受控机器准备 Python 3.12、Git、gh、Docker 和经校验的 ORAS 1.3.0。配置可信 CA，禁用明文仓库或跳过证书校验。为本应用配置独立私有项目、`v*` 标签不可变规则和保留策略，至少保留现役、已批准候选和可回退版本。发布机仅有该项目的推送与拉取权限。生产和候选验收各用独立的项目只读身份。认证由已配置的客户端凭据助手提供，禁止把内网凭据交给公开工作流。

在受保护主线候选的干净 checkout 执行。`PROJECT_FILE` 是当前用户的 0600 普通文件，仅含一行 `registry.example.com/sms` 形式的主机和项目。`RUN_ID` 指向已成功的 Release Gate。输出目录须为仓库外不存在的绝对路径，重试使用新目录。

```bash
python3 scripts/promote_harbor.py --run-id "$RUN_ID" --project-file "$PROJECT_FILE" \
  --output "$VERIFY_DIR" --verify-only
SMS_DOCKER_ACCESS=authenticated python3 scripts/promote_harbor.py \
  --run-id "$RUN_ID" --project-file "$PROJECT_FILE" --output "$RELEASE_DIR"
```

第一条只下载并核验证据。第二条独立重复校验，确认源提交、工作流、运行尝试、完整 CI、四份归档、扫描、SBOM、数据镜像持久化和两份签名证明。所有归档与候选 ID 核对后才推送。存在的同名版本只接受相同成品，仓库状态不明时停止。全部回拉通过后才向 `release` 仓库写入单层 OCI JSON，并按摘要回读。

输出中的 `digest` 是变更单和 `--digest` 使用的 OCI 标识。`manifest_sha256` 只校验清单文件，二者不能混用。清单中 `schema_version` 固定为 2，`release_id` 由版本、短提交、运行号和尝试号组成，`git_sha` 是完整提交，`built_at` 沿用已签报告时间。`images` 逐一绑定四个固定角色的 RepoDigest 与 image ID。其余字段记录构建和数据库版本、两份签名报告摘要、完整工作流身份、数据镜像输入、迁移图与宿主文件摘要。清单入库不授予上线权限。归档、报告和审批证据保存在受控内部目录。

### 候选验收与生产批准

**预生产机可选。** 发布负责人在变更单中注明验收方式、覆盖范围和证据编号。两条路径均使用最终候选的同一 OCI 摘要，均须单独批准生产变更。

| 交付方式 | 申请生产变更时核对 |
|---|---|
| 无预生产机，使用 `publish-only` | 核对 `published-<运行号>-<尝试号>.json`、`last_published` 和 `last_digest`，确认该批已完成且无未决操作。附同摘要的验收记录。无需 `staged-*.json`，`last_success` 为空符合预期。定时器停用时，手动入库留存等价的验签、回拉和清单证据。 |
| 选择完整交付 | 由独立 Mock 预生产接收端验收，核对双方 `staged-*.json`、运行号、尝试号和摘要。已有失败或在途批次按[交付故障处置](delivery/README.md#结果与故障处置)处理，不能换模式跳过。 |

无预生产机时，可在开发机上使用隔离的 Mock 实例，或复用能证明实际运行过同一摘要且覆盖本次变更的验收记录。使用独立的 Docker 环境、测试数据和凭据，禁止接入生产卷、真实厂商或发布机的推送身份。共享测试更新流程不变。只覆盖源码的 CI、生产侧只读下载和入库记录各自只能证明对应环节。

需要手动核验时，在与候选控制文件匹配的非生产检出根目录放置本机 `harbor-project` 文件（0600，禁止提交），用项目只读身份执行以下命令。命令只填充本机镜像缓存并输出身份，不改运行配置或启动服务。

```bash
SMS_SECRETS_MODE=development SMS_DOCKER_ACCESS=authenticated \
  deploy/sms-compose release verify --digest "$DIGEST"
```

`images_verified` 只表示制品身份核验通过。没有接收端时，按以下步骤留存独立验收记录。

1. 对照入库记录核实 `digest`、`git_sha`、`workflow_run_id` 和 `workflow_run_attempt`。在[隔离 Mock 环境](../docs/LOCAL_TESTING.md)中，将输出的 `images` 中 `api`、`web`、`postgres`、`redis` 分别绑定到 `SMS_API_IMAGE`、`SMS_WEB_IMAGE`、`SMS_POSTGRES_IMAGE`、`SMS_REDIS_IMAGE`。仅使用已验证的镜像，启动时指定 `--no-build --pull never`，禁止重新构建。
2. 比对运行容器与 `image_ids`，检查 Web 就绪和四组队列。记录环境差异、候选身份、验收人、时间，以及迁移兼容、浏览器、账本、恢复和回退等适用结果。列明未覆盖项及原因，必要证据缺失时暂停发布。
3. 宿主或存储专项演练仍须满足对应环境要求。生产快照恢复仅在[一次性空白隔离恢复机](backup-restore.md)执行。这些要求与是否配置应用预生产机无关。

D132 的 `compatible_rolling` 分支另见[兼容发布和恢复](../docs/d132/compatible-rollout.md)。

生产使用 `/etc/sms-platform/platform.env`。同目录由宿主管理方安装三个 root 拥有的 0600 普通文件，不放进仓库。`harbor-project` 由主机独立限定仓库和项目。`release-entry` 仅一行受信任 HTTPS 业务域名的完整 `/readyz` URL。`release-approval.json` 由批准的变更单生成，示例中的占位符须替换为实际值。

```json
{
  "operation": "upgrade",
  "from_digest": "sha256:<现役 OCI 摘要的 64 位十六进制>",
  "digest": "sha256:<获批 OCI 摘要的 64 位十六进制>",
  "evidence_sha256": "<变更单配套证据文件的 64 位 SHA-256>",
  "expires_at": "<带时区的 ISO 8601 截止时间>",
  "rollback_compatible": true
}
```

签署与核验变更单、证据内容和实际维护窗口由具名负责人完成。主机只检查本机授权记录、摘要、基线与有效期，不能代替外部审批或浏览器验收。`bootstrap` 对应空基线 `from_digest: null`。`upgrade` 限同库版本、同数据镜像。`maintenance` 用于经演练的迁移或数据镜像变化，必须在锁外先建立并核验现役版本备份。`rollback`、`recover` 另发授权，目标摘要指向选定版本。未确认兼容时不得设置 `rollback_compatible` 为 true。

### 本机状态机命令

```bash
# 仅首次空主机
sudo /usr/local/sbin/sms-compose release bootstrap --digest "$DIGEST" --confirm-empty-host
# 日常升级
sudo /usr/local/sbin/sms-compose release upgrade --digest "$DIGEST"
# 也可分两步，在窗口前拉取
sudo /usr/local/sbin/sms-compose release prepare --digest "$DIGEST"
sudo /usr/local/sbin/sms-compose release activate --release-id "$ID"
# 只读检查
sudo /usr/local/sbin/sms-compose release status
sudo /usr/local/sbin/sms-compose release recover
# 已重新审批后，二选一
sudo /usr/local/sbin/sms-compose release rollback --release-id "$PREVIOUS_ID"
sudo /usr/local/sbin/sms-compose release recover --release-id "$RECOVERY_ID"
```

### 维护窗口与固定激活顺序

1. 先完成容量、证书及独立授权检查。下载串行但不占用生命周期锁。四个镜像全部拉取且身份验证通过后才登记候选。准备失败只保留缓存和证据，现役环境与启动指针保持不变。
2. 变更前冻结入口，排空消费和在途任务，确认旧系统与本机没有重复发送或重复轮询。单机有中断窗口。先读回数据库 revision、容器 ID、当前镜像引用、控制文件和备份，确认可恢复。在锁内重新核验后写入 `pending.json`，停止应用，切换镜像引用。只更新应用时使用 `--no-deps` 保留四个数据容器，并核对 ID。仅首次或专项变更执行迁移。生产启动禁用现场构建与隐式拉取。
3. 检查就绪端点、四个 Worker、实际容器身份、数据库与外部 HTTPS 入口的 `/readyz` 及 `/login`。通过后才提交成功指针并清除中断记录。恢复接流仍需人工完成业务、浏览器与账本验收。只有兼容的应用更新可自动恢复旧配置并复验。专项变更、未知库状态、补偿失败时保留中断记录，禁止自动重启。
4. 先查 `status` 与不带目标的 `recover`。确认库版本、在途业务及数据服务已就绪后，显式恢复到本次中断涉及且兼容的目标。恢复只重建应用，不重跑迁移、不降级数据引擎。数据库不可用或跨基线时按[故障恢复手册](failover.md)单独处理。禁止删除中断记录绕过检查或自动重发 `submitted`、`uncertain`。
5. systemd 不直接执行 release。release activate/rollback、升级与恢复操作同 systemd 单元共用同一个 lifecycle flock。发布或回退期间不得并发执行 systemctl restart，也不得并发执行 systemctl stop。投产成功后再启用服务。`RemainAfterExit=yes` 的单元负责开机经 `start-gate` 执行 `up` 和关机执行 `down`。Docker 生产重启策略保持 `restart: "no"`。保留本机现役和上一成功版镜像及清单缓存，断开仓库后仍须能通过启动检查。
6. 普通开机先验证清单和本地缓存，再单独启动并等待 PostgreSQL 与三域 Redis，核对实际数据库版本后才以 `--no-deps` 启动应用。版本缺失、不一致或存在多条时禁止启动发送链路。只启数据服务仍可用于隔离恢复。Harbor 生产模式只允许已批准的发布流程在锁内调用 `run --rm migrate`，禁止通过普通 `up`、重启或手动命令触发迁移。

### 首次引导、校验与浏览器验收

`首次引导`时，从公司内部只读 Git 镜像检出精确 commit（`git status --porcelain` 必须为空），核对 `SMS_SECRETS_MODE=production`，引导前保持平台 unit 未启动，成功后再启用并检查 active 状态；在**工具沙箱**受限环境中涉及外部网络或目标机的操作均须经人工显式授权。每次发布与回退完成后都必须执行**浏览器登录验收**，验证登录、首页加载、角色显示与退出。

每次生产执行必须有生产变更单，记录 `release_id`、40 位 `git_sha`、`manifest.json` SHA-256、
OCI 清单摘要、四个 `image@sha256:RepoDigest`、GitHub Release Gate 两份报告的 attestation 与 Trivy/SBOM 证据、
实际提供的数据/备份恢复证据、维护窗口、执行人、复核方式、回退决策人、开始/结束时间和终态；不记录任何 secret 或手机号。

涉及 PostgreSQL/Redis 镜像、持久化、Compose 拓扑或 schema 的变更须附相应数据镜像与备份恢复证据。是否启用预生产、维护窗口和风险例外按生产变更单记录。状态机不根据代码差异授予豁免。单人变更须如实记录执行与自复核身份。

发布目录在 `versions/<release_id>/` 保存规范化的清单和当前状态，用 `current.json` 与 `previous.json` 保存成功版本指针。原始清单、签发与校验证据、操作日志和旧镜像由发布负责人按变更单归档，至少保留到观察期结束和变更单关闭。清理另行审批。

## 生产上线顺序

### 独立发布镜像安全门禁

冻结候选 commit 后，Release Gate 在可联网更新漏洞库、可访问 Docker daemon 的受控构建环境执行 `bash scripts/verify_release.sh`，由工作流传入报告、归档、扫描与 SBOM 目录。内网发布机和生产机都不重复构建。

该门禁独立于 G2；CI 为指定的 G2 分片另行扫描其候选镜像；发布门禁基于 digest 固定的官方 Alpine 基线，真实构建 API、Web、PostgreSQL、Redis 四个最终交付镜像，再使用 digest 固定的 Trivy 0.70.0 扫描实际部署产物。扫描参数固定为 `HIGH/CRITICAL`、`--exit-code 1`，漏洞库更新、Docker、构建、扫描或发现漏洞任一失败都会原样阻断发布，禁止降低阈值或忽略 unfixed 漏洞。公开文档只保留门禁结论，不记录内部候选 SHA、工作流运行号或镜像标识；每个候选的结果以绑定其 SHA 和镜像 ID 的报告为准。

脚本要求 Git 工作树（含暂存区与未跟踪文件）干净，打印候选 commit，并使用 Docker volume `trivycache` 复用漏洞库缓存；它不读取生产 secrets。归档材料必须包含候选 commit、完整扫描报告、Trivy 镜像 digest、最终 API/Web/PostgreSQL/Redis 镜像 digest 与执行时间。首次运行或缓存失效会联网下载漏洞库，失败时不得把旧报告冒充本次证据。

四个生产镜像引用由 `/etc/sms-platform/platform.env` 的 `SMS_API_IMAGE`、`SMS_WEB_IMAGE`、`SMS_POSTGRES_IMAGE`、
`SMS_REDIS_IMAGE` 提供；本地默认标签只用于构建。生产路径必须是受控仓库固定摘要的
`image@sha256:RepoDigest`，由 `release_manager.py` 严格校验后原子写入环境文件，
不得手改成本地 tag。生成发布证据前，工作流还会对同一候选的数据镜像执行 `bash scripts/verify_data_images.sh`。

该脚本使用临时文件型 secrets 和一次性卷，验证 PostgreSQL 八个运行角色占位符和三个受限函数属主在初始化时
均为 NOLOGIN 且没有高权限、初始化与重启持久化，以及 Redis AOF 重启持久化；不得改成明文
密码环境变量。脚本通过不替代备份隔离恢复和 RTO 验证。

1. 冻结发布版本，记录 Git commit、镜像 digest、变更单、执行人和回退决策人。
2. 按 `secrets.md` 从受控密钥系统落盘恰好 36 件权威源（原 26 件加 10 件通知凭据），确认目录 `0700`、文件 `0600`；主体 `audit_context_key` 与 API/realtime/bulk 三个自治审计 key 必须是四个两两独立的 32 字节 base64 key，`api_key_pepper_key` 必须独立于 `data_hmac_key`，企微公私钥必须是匹配的 X25519 对，`redis_tls_server_key` 必须与内部 PKI 的三 SAN 服务端证书配对。不得从聊天、工单或 shell 历史复制值。
3. 按获批生产参数预建 `/etc/sms-platform/platform.env`，设为 `root:root 0600`；仓库 `deploy/.env.example` 含开发默认值；生产必须为 `ENVIRONMENT=production`、`DEBUG=0`、`AUTH_MOCK=0`、`VENDOR_MOCK=0`、`REDIS_HA_MODE=isolated-standalone` 和固定 `METRICS_ALLOWED_CIDRS=172.31.250.1/32`，且不得设置非空 `COMPOSE_PROFILES` 或启用 `dev` profile。Phase 0 先安装可读的系统 CA 文件但保持 `LDAP_ALLOWED_HOSTS` 为空、AD Provider 禁用；AD 地址、CA、bind secret、连接测试和角色映射齐备后再走独立变更。JWT 密钥可使用版本化 keyring；新签发令牌固定带 `kid/iss/aud`，`JWT_ACCEPT_LEGACY` 只用于非生产的旧无 `kid` 令牌观察窗口，**生产必须为 false，禁止观察窗口**。LDAP 服务、DN、过滤器、属性和超时均在系统配置页维护，不得回填为环境变量；任何不在 `LDAP_ALLOWED_HOSTS` 中的目标在读取或使用 Bind Secret 前失败关闭。可信代理地址由 Compose 固定网络契约管理。内部 Nginx 默认丢弃客户端代理头并覆盖为 `$remote_addr`（`X-Real-IP`/`X-Forwarded-For`），`X-Forwarded-Proto` 仅在 `$sms_trusted_proxy=1`（连接来自精确受信 TLS 终结器）时接受 `http|https`。direct 模式强制 `WEB_BIND_IP` 为回环。外部 TLS 终结拓扑必须设置 `SMS_EXTERNAL_TLS_MODE=1`，并在 `SMS_TRUSTED_PROXY_CIDRS` 中逐个枚举 TLS 终结器（IPv4 `/32`、IPv6 `/128`；禁止 `0.0.0.0/0`、整个云 VPC、客户端可达网段或任何多主机网段）；这些精确地址同时控制 Nginx 明文 listener allowlist，非受信来源在进入页面或 API 前返回 444。`sms-compose up` 启动前由 `deploy/scripts/render_trusted_proxy_conf.py` 渲染 `/usr/local/share/sms-platform/trusted-proxies.conf`（Git 工作树之外，目录 0755、文件 0644），配置缺失、非法或非主机前缀时失败关闭。直连模式（`SMS_EXTERNAL_TLS_MODE=0`）保持代理头信任标志为 0，任何客户端代理头都不会被接受。若调整代理地址，必须在同一提交同步修改 Web 静态 IP（`SMS_WEB_INGRESS_IPV4`）、API 的 `--forwarded-allow-ips`（引用同一变量）和部署契约测试。API 直连来源的 X-Forwarded-For 不会被信任。`.env` 不得包含任何密码、Key 或 token。
4. 按 `vendor-egress.md` 完成固定主出口 IP 报备，取得 QPS、单次号码上限和生效时间的书面回执。备出口待后续建设并在启用前另行报备、验证，不阻断 Phase 0 首发。
5. 用候选 digest 和隔离测试数据完成加密备份与恢复演练；此时生产库仍必须为空，
   不得在 bootstrap 前声称存在“当前生产备份”。
6. 执行 `sudo /usr/local/sbin/sms-compose config --quiet`，再核对 `sms_owner` secret 不会挂载到 api/worker/outbox-dispatcher/beat。
   PostgreSQL 的 `log_error_verbosity=terse`、`log_min_error_statement=panic`、`log_parameter_max_length_on_error=0` 是 PII 日志边界，禁止覆盖；错误类型仍保留，但失败 SQL、绑定参数与 DETAIL 不写容器日志。
   API 必须使用 uvicorn `--no-access-log`；Nginx 只使用 `pii_safe` 格式（`$uri`，不得记录 query string，禁止改回 `$request`/`$request_uri`）。这是手机号不得进入访问日志的硬约束。
7. 全新主机先用上述 `release bootstrap --digest "$DIGEST" --confirm-empty-host` 建立首个 succeeded 基线。成功并完成状态读回后，执行 `sudo systemctl enable --now sms-platform.service`；该次受控、幂等的 `up` 让 `Type=oneshot`/`RemainAfterExit` unit 正式进入 active，确保后续关机和重启受 systemd 管理，不能只 `enable` 而不启动。再执行 `sudo systemctl enable --now sms-partition-maintenance.timer sms-backup.timer sms-lifecycle-status.timer`，最后检查平台和这三个 timer；**生产不得启用 `sms-restore-drill.timer`**。migrate 会把主体 `audit_context_key` 与 API/realtime/bulk 三个自治审计 key（共四个）同步进仅 owner 可读的验证表。确认 postgres、migrate、api、四个 worker、Outbox dispatcher、beat、web 的健康与运行密钥 owner；生产不得启用 `dev` profile。更换企微 X25519 密钥对后，由管理员重新配置并测试。
   生产 Compose 不发布 API 宿主端口，外部业务流量经 Web/Nginx 入口。
8. bootstrap 后立即手动启动 `sms-backup.service`，确认 `backup-status` 通过；把首份生产密文
   快照经批准的离线通道送到具备独立 PostgreSQL/VMDK 和 preproduction marker 的恢复主机，
   按 `failover.md` 先停止该主机的平台与 lifecycle timers，再安装完整 36 件 canonical
   secret：其中 data AES/HMAC、独立 `api_key_pepper_key` 与四个审计 key（确需读历史告警时再含 alert pair）
   只能使用离机 escrow 按 manifest 所记 generation ID 原子发放且双人见证的不可变 recovery
   bundle，其余使用当前获批运行凭据；同时安装
   backup passphrase、两个固定 generation ID 和内容精确为
   `preproduction-restore-host-v1\n` 的 marker。先通过包装器执行受控
   `release bootstrap --digest "$DIGEST" --confirm-empty-host` 建立基线，随即执行 `sms-compose down` 与 `sms-compose up -d postgres redis redis-auth redis-control` 仅保留数据服务，
   再以显式 snapshot/manifest 调用官方 `restore_drill.py` 并配对报告；不得保持消费服务在线、通用 `exec`、手工 prepare 或修改 `/run`，也不得
   复制/手改生产 lifecycle state，也不得让其他主机的账本猜选候选。Phase 0 仍从预生产资源池
   按需创建一次性空白隔离恢复机，无需先配置应用预生产机。开发、共享测试和应用预生产均不得安装生产恢复材料或承担该演练。
   证据归档后按批准的 VMware 流程整体退役恢复机。该证据通过前不得初始化管理员、创建
   API Key 或开放 T0 流量。
   此时生产 `sms_message` 应为 0；schema v2 恢复报告的
   `crypto_probe_receipts.pre_migration`/`post_migration` 必须各自显示 15 个固定密文字段、
   `counts.encrypted_rows=0`、全部 `coverage.rows=0` 与 `status=not_applicable_empty`，绑定
   pre 的汇总检查也只能为 `not_applicable_empty`。这只作为**初始化前**空库结果，不能证明
   data AES/HMAC 能读取未来生产历史密文。首批最小 notice 形成事实后，必须在 3 天观察期内
   再生成一份生产快照，并在新的一次性空白隔离恢复机复验；报告须有
   `table_counts.sms_message>0`，两份 receipt 按 15 字段精确闭集逐字段逐实际版本抽样认证，
   且 pre/post 与绑定检查均为 `performed`。抽样结果不得外推为所有历史行、alert 历史密文/
   keypair 或 `audit_log` MAC 已验证；未取得该证据不得扩大到更多应用或 verify。
   通过后才使用正式入口初始化本地管理员、完成首次改密，并保持 local Provider 为 Phase 0
   唯一启用认证源。AD 草稿、连接测试、角色映射和启用留待地址、CA、bind secret 与组织映射
   齐备后的独立变更。禁止生产运行 mock seed。
9. 在生产 VM 宿主安装本机 Prometheus 或等价采集 agent，按 `prometheus.example.yml` 从 Docker ingress 网桥访问 `172.31.250.2:8000/metrics`。采集连接在 API 容器内应读为网桥网关 `172.31.250.1`；真实抓包/日志读回一致后，生产 `METRICS_ALLOWED_CIDRS` 必须收紧为 `172.31.250.1/32`，不得放行整个 `/24`。把独立 token 的受控副本落到 `/etc/prometheus/secrets/metrics_scrape_token`，`root:prometheus 0440`，验证 `up == 1` 并配置 `up == 0` 告警。该端点不经 Nginx 或公网开放。由于采集器与业务同 VM，VM 宕机告警必须另由 VMware/宿主外监控产生；两类告警都由外部日志/告警转发链送达企业微信和公司邮件。开发测试阶段按当前范围不执行生产监控或故障切换验收。
10. 在隔离验收环境按 `docs/UAT.md` 完成 28 项适用验收；生产首发只对 local Provider、1–2 个低风险 notice 应用及对应安全/运维边界做真人复验，确认企业微信和公司邮件均有真实接收证据且不泄露手机号/密钥。AD 用例延后到 Provider 启用前。
11. 按 PRD 第 10 章只接入首批 1–2 个 notice 应用，每个连续观察至少 3 天。verify 或更多应用另行审批，旧系统继续长期并行。
12. 归档变更记录、厂商回执、备份 SHA-256、权限检查、UAT 报告和监控截图；任一关键检查失败立即停止，不带病切换。

## 重启、`/run` 丢失与回退演练

在隔离 Mock 栈依次执行并记录 systemd/container 健康、密钥文件名/mode/UID/GID 与监听端口；禁止读取值、长度、摘要或哈希：

1. `sudo systemctl restart sms-platform.service`；
2. `sudo systemctl restart docker.service`；
3. 先 `sudo systemctl stop sms-platform.service`，再次确认目标目录属于本项目且没有真实数据或真实厂商发送，再删除 `/run/sms-platform/secrets`，随后 `sudo systemctl start sms-platform.service`；
4. 执行 `sudo reboot`，重连后检查 `sudo systemctl status sms-platform.service`。

每次必须自动重建 `current` generation 并恢复健康，且 `18443` 仍只允许经审批的公司 VPN
网段，不对互联网公开；`80/443/8080/8443/8000/9028` 与明文上游端口继续禁用。
失败时禁止手工 chmod `0644`、改 root 容器、绕过预处理器或部分启动新容器。

上面的重启和 `/run` 删除步骤**只限隔离 Mock 演练**，不得在生产中通过恢复旧 Compose、包装器、
预处理器或 unit 来做代码回退。生产 succeeded release 的回退只能构建新 commit、新 digest 走标准
`release prepare` 与 `release activate` 前推发布，或对同库同基座且确认业务兼容的上一成功版本执行受控 `release rollback`；
发布工具自身也必须随新候选评审，禁止停 unit 后手工替换旧工具绕过 release state。
补偿失败时须保持维护窗口，由 DBA、发布负责人和安全复核人根据归档的状态、操作日志、
容器和 migration 只读证据批准专项恢复方案，不得伪装成常规回退。

`rotate backend` 在共享 lifecycle flock 内执行整个 current-target→prepare→三 Redis 与全部客户端
重建→可能回切/恢复链；与 `up`、`down` 或 migrate 并发时也会在任何 Python/Docker 操作前
失败。无论轮换成功或失败都保留旧 generation，因为未重建的 PostgreSQL 仍可能挂载它。只有
全栈已停止或全部容器已重建，并用固定 `ps --all -q`/容器挂载证据确认无引用后，才允许受控
清理旧 generation。任何回退都不删除任何权威源、数据库卷或旧 generation。若经独立退役
变更彻底撤销 systemd 托管，可执行 `sudo systemctl disable --now sms-platform.service`，但不得把
后续生产操作切回 raw Compose。

## Prometheus 验收清单

Phase 0 的 Prometheus/agent 位于生产 VM 宿主，只从固定 ingress 地址
`172.31.250.2:8000` 访问 API；API 观察到的宿主网桥源地址必须读回并以精确 `/32` 写入
`METRICS_ALLOWED_CIDRS`。它通过 `authorization.credentials_file` 从
`/etc/prometheus/secrets/metrics_scrape_token` 提交独立、可轮换的
`metrics_scrape_token`；公网防火墙和 Nginx 明确拒绝 `/metrics`。抓取超时固定 3 秒。
宿主内采集不能证明整 VM 存活，必须另有 VMware/宿主外心跳告警。生命周期、存储预检和
Docker unit 的固定 `journal` 事件只提供信号，外部采集/告警链负责送达企业微信与公司邮件；
两个渠道的真实接收回执才构成闭环。开发测试阶段不执行生产监控/故障切换验收；进入生产
准备后再按本节留存证据。部署验收从平台公开的指标中选取以下二十组（共 20 项）family，须逐项确认存在：

- `sms_queue_depth`
- `sms_send_rate_per_second`
- `sms_vendor_error_chunks`
- `sms_uncertain_chunks`
- `sms_uncertain_lifecycle_chunks`
- `sms_callback_failures`
- `sms_frequency_filtered_messages`
- `sms_poll_lag_seconds`
- `sms_usage_projection_drift_dimensions`
- `sms_usage_projection_drift_absolute_delta`
- `sms_worker_stalled_leases`
- `sms_worker_lease_events`
- `sms_metrics_snapshot_age_seconds`
- `sms_send_admission`
- `sms_outbox_oldest_age_seconds`
- `sms_send_submit_outcome`
- `sms_uncertain_effect`
- `sms_uncertain_effect_usage_subject_error`
- `sms_uncertain_effect_oldest_pending_seconds`
- `sms_uncertain_effect_child_recovered`

`up == 0`、抓取超时或任一关键 family 消失均视为监控故障，不得用缓存旧值伪装健康。

## 数据密钥轮换格式

### JWT 签名密钥升级与回退

`jwt_secret` 的裸 v1 值必须非纯空白且 UTF-8 编码至少 32 字节；JSON keyring 的每个
base64 key 解码后同样至少 32 字节。解析器、JWT 服务构造和 API 就绪预检统一校验，
不提供短密钥兼容开关。长度检查不代表熵检查：新密钥必须用密码学安全随机源生成，
例如在受控凭据目录以 `umask 077` 将 `openssl rand -base64 48` 直接重定向至待安装
secret 文件，不得输出至终端、日志或工单。按既有 secret 安装流程挂载，禁止改为环境变量。

升级前由操作者在受控主机校验已有材料，保留原始有效字节；不要 trim 后再写回。
裸 v1 转 keyring 时，版本 1 的 base64 必须编码**原 UTF-8 签名字节**，不能把裸文本
误当作已编码 key 解码。新活动版本用于签发，仍有效的旧版本保留供历史验签。
若旧材料不合格，必须先完成受控轮换并要求旧会话重新登录，不能通过回退应用继续使用
弱密钥。回退目标也须支持所用 keyring 和验证规则，保留仍需验签的版本；生产继续禁止
`JWT_ACCEPT_LEGACY`。本变更不自动轮换任何部署凭据。

首次部署的 `data_aes_key`、`data_hmac_key` 均为 32 字节随机值的 base64 文本，自动视为 v1。轮换时不新增 secret 名，而是把两个文件同步改为 JSON keyring：

```json
{"active_version":2,"keys":{"1":"<旧base64>","2":"<新base64>"}}
```

两个 keyring 的版本集合和 `active_version` 必须一致。先保留旧版本完成历史数据解密/查询验证，再按 DBA 变更单重加密；不得提前删除仍被记录引用的版本。替换文件后需滚动重启 API、workers 与 beat，禁止把 keyring 内容打印到日志或工单。

`api_key_pepper_key` 是独立的第 26 件必选 secret，只挂 api。首次部署同样是 32 字节随机值的 base64 文本（v1）。轮换格式与数据 keyring 相同，但**禁止**复用 `data_hmac_key` 文件或派生 pepper。`app.api_key_hash_version` / `api_key_prev_hash_version` 记录摘要绑定的 pepper 版本；NULL version 不能单独判定历史算法：必须同时检查 algorithm 列，NULL+NULL 为未分类，不得默认为 SHA-256。轮换时必须保留仍被摘要引用的版本，否则 api 就绪检查失败关闭。数据 AES/HMAC 轮换不得改变 API Key 验证结果；API Key pepper 轮换使用独立变更单、审计和恢复路径。

### Callback HTTPS、私有 CA 与可选 mTLS

生产 callback URL 强制 HTTPS；HTTP 只允许显式 development/test Mock。每次投递都会重新
解析 DNS、校验 `callback_allow_cidrs`、固定当次已批准 IP，并以原域名作为 Host 与 SNI；
不跟随重定向。固定 IP 请求禁用 keep-alive，避免两个逻辑主机共享 IP/端口时复用首个
主机已认证的 TLS 连接；连接并发、5 秒总预算、单地址连接预算以及响应头/正文上限由代码
固定，禁止通过部署参数放宽。

标准生产 36 件 secret 契约不因 callback 默认 HTTPS 改变。私有 CA 或 mTLS 属于可选的独立部署
变更：只有在安全评审同步扩展凭据清单和 Compose 只读挂载、且私钥仅对
`worker-callback` 可见后，才可在生产 `platform.env` 配置
`CALLBACK_CA_CERTS_FILE`、`CALLBACK_MTLS_CERT_FILE` 与
`CALLBACK_MTLS_KEY_FILE` 的挂载路径。证书或私钥内容不得进入 `.env`、镜像、Git、日志或
工单；证书与私钥必须成对配置，任一文件不可读时进程启动失败。未完成该部署变更时保持
mTLS 配置为空，仅使用系统 CA 验证 HTTPS。

数据库业务入口默认拒绝通用 AAD，常规导出只读取上下文绑定的 SMSX2。号码文件导入已按 [D131](../docs/runbooks/send-retirement.md) 关闭，旧 SMSI2 文件不得重新挂入运行栈。保留仍被引用的 key version；旧格式的隔离恢复、重新导出及存量转换限制见[上下文绑定密文与历史数据恢复](../docs/context-encryption-migration.md)。
