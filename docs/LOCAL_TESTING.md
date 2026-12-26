# 本地测试与登录

在仓库根目录执行：

```bash
cd <repository-root>
```

## 一键启动

首次启动前确认目标是本机 Mock 环境，且不会占用其他会话的服务或数据卷。使用现有入口：

```bash
scripts/local_test.sh prepare
scripts/local_test.sh up
scripts/local_test.sh status
```

脚本会创建缺失的开发 `.env` 和 36 件 mock secrets，使用 dev profile 构建全栈，等待 API/mock 健康并执行幂等 `seed-dev`。已有有效随机 secret 会复用；历史固定 Mock 登录口令会轮换，脚本不打印 secret。默认端口为：

- Web 登录：<http://localhost:18180/login>
- API 存活：<http://localhost:18100/livez>
- API 就绪：<http://localhost:18100/readyz>
- Mock vendor 状态：<http://localhost:19128/_mock/state>

如端口被占用，可只对本次命令覆盖：

```bash
WEB_PORT=28080 API_PORT=28000 MOCK_VENDOR_PORT=29028 scripts/local_test.sh up
```

`local_test.sh` 显式启用仅限 development 的 API 回环端口覆盖。基础 Compose、共享 test
及 production 默认不发布 API 宿主端口；独立开发诊断使用 `deploy/sms-compose` 时，需
显式设置 `SMS_DEV_API_PORT=1`，且实际 `.env` 的 `ENVIRONMENT` 必须是 development。
此端口授权只接受单行环境配置，`ENVIRONMENT` 必须是唯一的等号赋值；冒号、裸键、
多行值或 shell 环境冲突均拒绝，不按猜测结果开放端口。
`perf_smoke.py`、`security_acceptance.py` 和 `e2e_api.py` 的默认
8000 URL 仅适用于显式以 8000 发布 API 的开发覆盖。本脚本默认使用 18100（Mock 19128），运行这些工具时应显式传入本次发布的地址。

### 在独占 Mock 栈运行 API 全流程验收

完整验收会调整测试配置、写入合成数据、模拟回调失败并短暂停止 beat。先确认 Compose 项目、数据卷、运行目录和端口仅供本轮使用。自定义项目名和端口时，启动和验收命令必须沿用同一个环境。

并行使用多套环境时，为每套环境单独指定 `SMS_RUNTIME_ROOT`，使用仅当前用户可访问且始终保留在本机的目录。不要放进同步盘、会按需卸载文件的目录或验收证据包。运行副本被卸载后，容器的现有挂载可能持续报 I/O 错误，主机取回文件后也要复查 `/readyz` 和通道健康状态。需要更换目录时，先确认没有在途任务，用原环境执行 `scripts/local_test.sh down` 并保留卷，再沿用原项目名、权威配置和 Mock 目录，设置新的运行目录后启动。不要用 `reset` 排查挂载问题。

UAT-20 的回调目标是容器网络中的 `http://mock-vendor:9028/_mock/callback`。本地默认仅允许 80 和 443，创建回调应用时会得到 `400 INVALID_PARAM`。按 G2 的开发配置仅对这次启动允许 Mock 端口。宿主机的 `MOCK_VENDOR_PORT` 只供验收客户端使用，不改变容器内回调端口。

```bash
CALLBACK_EGRESS_ALLOWED_PORTS=80,443,9028 scripts/local_test.sh up
uv run --locked --project backend python scripts/e2e_api.py \
  --base "http://localhost:${API_PORT:-18100}" \
  --mock-base "http://localhost:${MOCK_VENDOR_PORT:-19128}" \
  --keys deploy/secrets/dev-apikeys.txt --compose-file deploy/docker-compose.yml
```

结束后可用 `scripts/local_test.sh down` 停止本轮环境并保留卷。下次普通启动不传该端口覆盖。不把验收配置写入共享或生产环境。

### 其他本地检查

入口限额回归可运行 `python scripts/verify_nginx_admission.py`：使用候选 Dockerfile 的
固定镜像摘要，在无外网、无宿主发布端口的临时容器中验证单来源/共享 NAT、全局、旧导入路径与其他接口统一的 1 MiB 请求体限制
和受信代理边界。它不启动平台、不连接厂商，也不替代完整 G2 和最终镜像漏洞扫描。

本地开发的 Nginx 代理配置默认写入 `.test-update/trusted-proxies.conf`，无需写系统目录。
该选择要求显式本地开发模式与实际 development 配置一致；共享测试、生产及固定部署入口继续使用部署专用路径。

后续启动保留的数据卷使用 `up`：

```bash
scripts/local_test.sh up
```

## 登录账号

四个账号共用当前本地 Mock 密码，但密码是首次 `prepare` 时随机生成的，不写入 Git：

| 用户名 | 角色 | 主要测试范围 |
|---|---|---|
| `admin01` | 管理员 | 全部菜单、系统参数、用户角色、审计、运维 |
| `approver01` | 审批员 | 待审批、授权解密、报表与查询 |
| `operator01` | 操作员 | Web 发送、批次、回复与本部门数据 |
| `viewer01` | 查看员 | 本部门只读查询与报表 |

密码由测试负责人从本机 `deploy/secrets/ldap_bind_password` 的 0600 文件通过受控渠道提供；不要把值复制到聊天、截图、Issue 或命令参数。浏览器打开 Web 登录地址，**在登录会话选择「AD 账号」**。四个 seed 账号均为 AD 身份。回访时若沿用上次的「本地账号」，先切换为「AD 账号」，再输入相应用户名与该轮密码即可。登录使用现有 `/api/v1/web/auth/login` 获取 Bearer access JWT；支持 Web Locks 的浏览器以 HttpOnly Cookie 刷新，无 Web Locks 的浏览器采用 access_only，页面刷新后需重新登录；退出会调用服务端吊销接口、清除 refresh Cookie 并清理浏览器会话。切换角色时先点击右上角“退出”，不要手工复用旧 token。

连续五次输错密码会建立可恢复的账号失败标记并在当次返回 423；从未触发 IP 限流的出口提交正确凭据并完成账号绑定后会自动清除该标记，无需重置数据。同 IP 高频失败仍会独立触发限流；登录失败不需要销毁测试数据，按认证状态定位原因。

## 状态与停止

```bash
scripts/local_test.sh status  # 容器、API 和 mock 健康状态
scripts/local_test.sh down    # 停止容器，保留数据卷
```

`scripts/local_test.sh reset` 会删除本地测试卷并重新 seed；仅在操作者明确要求重建该环境数据时使用，不作为首次运行、修复测试或处理登录失败的默认步骤。

`scripts/local_test.sh` 把开发 profile 的 mock-vendor 模板/签名编号和审核状态写在 `.test-update/mock-vendor-catalog`（可用 `SMS_MOCK_CATALOG_DIR` 覆盖），并在启动前把该目录设为可写。直接使用基础 Compose 且未设置该变量时使用命名卷 `mock-vendor-catalog`；镜像内目录属主是 10001，避免把宿主目录建成 root 后容器无法写入。普通 `down`/`up`/`restart` 与 PostgreSQL 卷一起保留这些编号，避免重启后从 1 重新分配并与旧绑定冲突。该目录只含版本、序列和 ID/状态，不含模板正文、签名文本、短信、号码或凭据。`/_mock/state` 的 `reset` 只清易失队列；`reset_catalog` 才会清空目录。目录损坏、过大或版本不受支持时，`up`/`status` 会停止绑定验收，不会把序列静默回零。首次迁移到该目录时，若数据库里已有厂商编号而目录为空，同样停止验收。只有在隔离测试环境、并且明确授权成对重建时，才执行 `scripts/local_test.sh reset`（删除数据库卷并清理仓库 .test-update/ 下的 Mock 目录；自定义到该范围外的宿主目录会保留）。不要为了继续验收去改死信、放宽厂商编号唯一约束或删除未知卷。

查看安全日志时禁止开启 shell trace，也不要输出 `deploy/secrets/` 或 `dev-apikeys.txt` 内容：

```bash
docker compose -f deploy/docker-compose.yml logs --since=10m api worker-realtime worker-report worker-bulk worker-callback beat
```

## 安全边界

- 本地脚本只接受 `DEBUG=1`、`AUTH_MOCK=1`、`VENDOR_MOCK=1`、`CHANNEL_MOCK=1` 和 `http://mock-vendor:9028`；检测到其他值会拒绝启动。
- 测试不会请求真实 LDAP、厂商、企业微信或 SMTP；告警只写 `alert_log` 与结构化日志。
- `.env`、36 件本地测试 secrets、开发 API Key、数据库卷均是本机测试资产，已被 Git
  忽略；已有安全随机值会复用，旧式固定开发凭据会自动轮换；仍不得上传、复制到聊天或
  用于生产。
- 真实 LDAP 的验证条件见 [交接手册](../HANDOVER.md)。真实厂商仅允许在经批准的 production 配置下访问，development/test 始终使用厂商 Mock。

### 本地通知网关

新建的开发配置包含 `CHANNEL_MOCK=1`。沿用已有开发目录时先核实属于该项目且所有凭据均为合成，再显式补齐此值并运行 `bash scripts/local_test.sh prepare`。生成的 36 个文件各自仅供受控服务，通道使用单独的 X25519 密钥对。未登记宿主公钥、未配置通知主体或未开启隔离演练开关时，系统不会接收通知。生产与共享目录不得运行此准备命令。
