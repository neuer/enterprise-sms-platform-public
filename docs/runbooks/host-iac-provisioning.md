# 宿主零依赖 IaC 基线、密钥引导与持久化存储初始化手册

本手册定义宿主层零第三方依赖（纯 Python 3.12 标准库）的三项受控初始化入口：

1. **权威 Secret 零泄漏引导器**：`deploy/scripts/bootstrap_authority_secrets.py`
2. **单机持久化存储目录初始化器**：`deploy/scripts/initialize_production_storage.py`
3. **声明式宿主网络与外部 TLS 基线编排器**：`deploy/provision-host.sh`（委托 `deploy/scripts/provision_host_baseline.py`）

---

## 1. 拓扑档位与防降级边界

| 拓扑档位 | 存储初始化入口 | 状态回执 | 适用边界 |
|---|---|---|---|
| `enterprise-5vmdk` | `deploy/scripts/initialize_production_storage.py` | `/etc/sms-platform/production-storage-state.json` | 专用 VMware 生产五块独立 VMDK 认证形态 |
| `single-disk-standard` | `deploy/scripts/initialize_production_storage.py` | `/etc/sms-platform/production-storage-state.json` | 预生产或经风险签收的单机标准目录布局 |

> [!IMPORTANT]
> **生产防降级硬围栏**：`/etc/sms-platform/production-storage-state.json` 会记录初始化时的 `topology_profile`（旧回执缺省视为 `enterprise-5vmdk`）。若回执为 `enterprise-5vmdk`，在 manifest 中传入 `topology_profile="single-disk-standard"` 的宿主编排会立即失败关闭，绝不允许将已认证五盘生产主机降级为单盘配置。

---

## 2. 权威凭据的引导与交接

引导器管理原 26 件基础凭据。目标为 D132 时，另由受控密钥系统按
[通知凭据表](../../deploy/secrets.md#通知网关的十个独立源文件)提供十件独立源文件。
`init-internal` 和 `import-external` 均不会生成这十件。禁用开发用的合成密钥。

引导器锁文件固定位于 `/etc/sms-platform/.authority-secrets-bootstrap.lock`，不会污染 `/etc/sms-platform/secrets` 目录清单。任何 CLI 输出、错误消息与状态文件均不包含明文、长度、前缀、哈希或摘要。

### 2.1 盘点与生成 22 件内部凭据

```bash
# 只读盘点缺失项
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/bootstrap_authority_secrets.py plan

# 幂等生成 22 件内部凭据、备份口令与两个代次文件（已有文件一律跳过，绝不覆盖）
# 纯本地账号环境可显式附加 --local-auth-only 生成高熵 LDAP 占位凭据
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/bootstrap_authority_secrets.py \
  init-internal --local-auth-only
```

### 2.2 导入 4 件外部凭据并擦除暂存源

根据已启用的认证方式分批导入所需槽位。若已生成本地账号专用 LDAP 占位，保留占位时只导入其余三项；启用 AD 时再显式替换该槽。将外部凭据以 `root:root 0600` 放入 `root:root 0700` 的暂存目录（仅允许 `vendor_secret_name`、`vendor_secret_key`、`ldap_bind_password`、`redis_tls_server_key`）：

```bash
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/bootstrap_authority_secrets.py \
  import-external --staging-dir /secure/staging/external-secrets

# 轮换已有外部凭据时须显式指定 --replace-existing
# 导入成功后暂存源文件会被零字节全量覆写、fsync 后删除
```

### 2.3 生产契约完整性校验

旧版离线兼容检查允许只存在基础凭据。下列校验通过后，D132 仍需核实 36 个源文件齐备，
并对照新包装器的运行副本与挂载矩阵逐项签收。

```bash
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/bootstrap_authority_secrets.py verify
```

---

## 3. 生产持久化目录初始化

挂载核对完成后，`initialize_production_storage.py` 检查可用空间，并以 `root:root 0750` 设置平台根与 postgres、redis、runtime 三个分组目录。八个数据子目录均为 `0700`，其中七个对应 Compose bind，另一个为宿主备份目录；具体属主见[存储手册](../../deploy/storage.md)。初始化回执写入 `/etc/sms-platform/production-storage-state.json`。

```bash
# 默认五盘生产拓扑（单盘标准目录预生产/签收环境附加 --topology-profile single-disk-standard）
sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/initialize_production_storage.py plan

sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/initialize_production_storage.py apply

sudo /usr/bin/python3 /opt/sms-platform/deploy/scripts/initialize_production_storage.py verify
```

---

## 4. 宿主防火墙与外部 TLS 终结编排

1. 确认 `/etc/sms-platform/platform.env` 已显式启用外部 TLS 终结契约：`SMS_EXTERNAL_TLS_MODE=1` 且 `SMS_TRUSTED_PROXY_CIDRS=127.0.0.1/32,172.31.250.1/32`（`provision-host.sh` 会在应用前失败关闭核验）。复制 `deploy/host-baseline/host-baseline-manifest.example.json` 至 `/etc/sms-platform/host-baseline-manifest.json`（`root:root 0600`），按实际审批修改 `topology_profile`、`https_origin`（如 `https://sms.example.internal:18443`）、证书路径与私网 `allowed_vpn_cidrs`（如 `10.20.0.0/16`，严禁 `0.0.0.0/0` 或 `::/0`）。
2. 执行只读计划、语法预检原子应用与状态核验：

```bash
sudo /opt/sms-platform/deploy/provision-host.sh plan \
  --manifest /etc/sms-platform/host-baseline-manifest.json

sudo /opt/sms-platform/deploy/provision-host.sh apply \
  --manifest /etc/sms-platform/host-baseline-manifest.json

sudo /opt/sms-platform/deploy/provision-host.sh verify \
  --manifest /etc/sms-platform/host-baseline-manifest.json
```

`apply` 先将模板渲染至 `0700` 临时目录，调用 `/usr/sbin/nft -c -f` 与 `/usr/sbin/nginx -t -c` 通过语法预检后，才原子替换 `/etc/nftables.d/sms-platform.nft` 与 `/etc/nginx/conf.d/sms-platform-tls.conf`，并将逐文件 SHA-256 写入 `/etc/sms-platform/host-baseline-state.json`。生效重载与传输层验收：

```bash
sudo systemctl reload nftables nginx
python3 /opt/sms-platform/scripts/verify_web_transport.py \
  --http-base "http://sms.example.internal:18081" \
  --https-base "https://sms.example.internal:18443" \
  --min-certificate-days 14
```
