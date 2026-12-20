# 同机迁移首个应用、签名及模板

仅适用于源数据库版本 `0084_auth_security_and_ad_freshness` 和目标空库 `0003_retire_import_test_market`。密文包沿用原 v1 格式标识。
目标应用只接受 `verify` 和 `notice`。源策略含 `market` 时停止迁移，先按[发送功能下线手册](send-retirement.md)核对原业务和授权。禁止将营销权限自动转换为通知权限。
不会迁移历史短信、账号、队列或厂商凭据。原应用必须启用、日配额为正、没有处于宽限期的第二把 Key、
回调配置或残留回调密钥。保留全部签名及全局模板的主键、审核状态和厂商编号。
每张表须有 1 至 1000 条记录，序列高位不超过 100 万。单包上限为 8 MiB。
超出范围、未完成绑定或已有业务数据均中止。不要删除源数据来满足条件。

## 准备和只读盘点

- 按[维护流程](../../MAINTENANCE.md#生产发布)核验候选、受保护提交、镜像摘要、候选验收及回退证据。
  核对源版本、旧 API 镜像 ID、厂商账号、应用的大小写、部门、类别、日配额及生产出口。
  要求保管人可以在受控终端登记当前原 Key。无法取得时保持旧端服务。
- 从已核验的固定源码取出下列文件。将三个源端文件同级安装到 root 独占的
  `/opt/sms-catalog-<十六进制摘要>` 目录，目录权限 0700。安装前后比对 SHA-256。
  脚本权限 0500，Python 文件均为 0444 单链接普通文件。在同一批次固定文件和旧镜像，禁止混用版本。
  源端采用原机现役健康 API 容器的本地镜像，要求部署使用标准容器名、默认内部网络、数据库名称和运行密钥路径。
  工具按角色挂载文件，禁拉取、禁日志、无宿主 Docker 接口，不复用 API 进程。

| 文件 | 作用 |
|---|---|
| `scripts/catalog_inventory.sh` | 校验镜像、健康状态、挂载与文件权限，执行固定的一次性命令 |
| `backend/scripts_support/catalog_inventory.py` | 按命令进行只读清点、内存预演或双快照复核后封包 |
| `backend/app/catalog_bundle.py` | 校验签名、变量、映射和序列，使用原模板 ID 验证密文 |

从该固定目录执行以下命令。标准输入只读取应用名，每次输入后回车。镜像 ID 从源发布清单核对，
变量中只存非密钥 ID。盘点只挂载业务数据库密码。预演和封包另挂载源数据 AES/HMAC 文件。
预演只在内存生成临时材料，不写入目录或应用数据库。

```bash
sudo ./catalog_inventory.sh "$SOURCE_API_IMAGE_ID" inventory
sudo ./catalog_inventory.sh "$SOURCE_API_IMAGE_ID" preview
```

## 冻结、封包和切换

1. 保持原域名和代理配置。冻结配置修改、受理与上游重试，让旧端处理完在途任务。
   逐项核实幂等保护、配额与频控、黑名单、未决回执和回调。未决发送遵循[故障切换手册](../../deploy/failover.md)。
   不得自动补发、重绑或重放不可重放的响应。有在途下发、可自动重放的待处理响应、活跃回调、有效频控或当日有效用量时，正式封包拒绝执行。
   未到期业务号只允许属于本次唯一应用，最多 1000 条。仅业务号和原到期时刻进入加密包。
   目标在新应用下以无批次、空指纹、有原结果到期时间的 active Claim 占位，不生成短信或伪造历史结果。
   保护期内 API 返回 409 IDEMPOTENCY_CONFLICT，禁止换号补发。到期才允许按常规事务竞争下一代。
   工具无法接管旧端的未知结果与人工处置记录。这些记录需在旧端保留并隔离，调用方停止历史重试后才可接管。
   只读预演通过不能代替上述确认。源端封包需源数据库和 API 可用。
2. 在旧端 root 受控目录中准备已核验的 `deploy/scripts/catalog_transfer.py`。该宿主工具要求
   Python 3.12 和提供 Ed25519 原始字节接口的 cryptography。以 root 运行下列命令，工作目录为源端工具目录。
   `TRANSFER_TOOL` 指向上述受控文件的绝对路径。将封包命令报告的非密钥摘要单独传给接收命令。

```bash
sudo /usr/bin/python3 -I "$TRANSFER_TOOL" prepare
sudo ./catalog_inventory.sh "$SOURCE_API_IMAGE_ID" seal
sudo /usr/bin/python3 -I "$TRANSFER_TOOL" receive "$CATALOG_SHA256"
sudo /usr/bin/python3 -I "$TRANSFER_TOOL" check
```

3. 同机临时材料只存于 `/run/sms-catalog-transfer`。一次性生成独立随机批次、AES-GCM 密钥、
   Ed25519 签名密钥。接收端校验源输出摘要与预留公钥，拒绝覆盖。重启导致材料丢失时，恢复旧端后重新核对。
   隔离旧端全部发送与厂商轮询。原目录、卷、调度状态、宿主控制版本、密钥代次、镜像和发布清单保留，
   核实新数据目录为空且不会写入任一旧卷。不得把已运行主机声明成空主机，不执行数据库降级。
   按正式流程部署新版，受理入口保持隔离。
4. 经授权单独完成管理员初始化和改密。选择以下一种方式登记首个应用，均由保管人在隐藏输入终端登记原 Key。
   - 保留原来源策略时使用 `sudo /usr/local/sbin/sms-compose catalog-enroll`。自动读取验签包内的应用名、
     部门、类别、日配额和地址。原名单为空时，获准保留所有来源才在终端输入 `ALL`。
     登记完成至导入事务成功前，生产空名单仍会被拒绝。
   - 收紧旧空名单时使用 `sudo /usr/local/sbin/sms-compose enroll-first-app`。核对原应用名、部门、类别、
     正数日配额和明确核准的地址。不要用通配网段或临时关闭应用。
5. 执行两次 `sudo /usr/local/sbin/sms-compose catalog-import`。每次都要管理员登录和重认证。
   首次事务写入签名、模板、默认签名、限流、黑名单策略、应用频控和未到期业务号保护。审计记录包引用、
   数量及是否沿用空名单。获准长期放开来源时，`sys_config` 内部记录
   `__catalog_unrestricted_source_app_id` 仅绑定本应用 ID，普通配置接口不可修改。
   在应用编辑页核对长期授权和空白名单。保留正数日配额、原因和空名单且不设豁免到期时间时持续有效。
   保存明确地址、改用限时豁免或停用将撤销授权。撤销后恢复空数组不能重新授权。
   再次执行只核对同一包，计数、内容、状态或映射漂移即停止。序列只前进，事务失败可留空洞。
   任何失败均保留现场，不覆盖已有目录。该命令不发起任何厂商请求。
6. 由唯一生产端通过既有厂商状态同步能力逐项复核审核结果。核实原来源与原 Key 鉴权、
   旧模板编号、签名和边界参数渲染，真实下发须单独授权。验证无重复下发或旧请求跨库重试后再开放流量。
   记录验收结果，按受控流程销毁本批临时材料，保留非密钥审计证据和回退代次。
   已有新受理或消费厂商结果时，先冻结两侧并对账，禁止直接切回。

## 定向验证

```bash
scripts/verify_vendor_postgres_recovery.sh tests/integration/test_first_app_enrollment.py
cd backend
ENVIRONMENT=test DEBUG=1 AUTH_MOCK=1 VENDOR_MOCK=1 uv run --locked pytest tests/test_catalog_transfer.py tests/test_sms_compose_script.py
```
