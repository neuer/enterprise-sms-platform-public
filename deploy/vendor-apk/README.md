# 保留的 Alpine 安全更新

基础镜像继续使用固定的多架构 index digest。该目录保留基础镜像之外必需的
Alpine 官方签名包，分别覆盖 x86_64 和 aarch64。构建根据基础层的实际架构选择，
核对 SHA256SUMS、验证基础层已有信任库中的签名，并在 BuildKit 禁网步骤安装。
安装不查询镜像站、不添加签名密钥、不允许未信任包。只读 bind mount 不进入最终层。

`manifest.json` 记录包名、版本、架构、上游仓库、许可证标识及取得日期；二进制统一去重存放在 `pool/{x86_64,aarch64}/` 共享池中，各镜像组件仅保留 `SHA256SUMS` 哈希清单。
包来源为 Alpine 官方 dl-cdn 镜像；当前保留的 API/Web/PostgreSQL 包使用 v3.24/main，Redis 包使用 v3.21/main。
保留原始 APK 字节与其中的元数据，禁止解包重签或以其他架构包代替。

Python/PostgreSQL 基础层固定到 Alpine 3.24.3，Redis 7 基础层固定到 Alpine 3.21.9，
分别包含 musl 1.2.6-r3 / 1.2.5-r12 与 zlib 1.3.2-r1 安全修复。
Redis 新基础层已包含 libcrypto3/libssl3 3.3.7-r2，另以 1.37.0-r15 覆盖 busybox/busybox-binsh/ssl_client（修复 CVE-2026-140044）。
后端锁文件及 pyasn1 >=0.6.5 的依赖下限同时修复 ASN.1 解码拒绝服务问题。
独立 mailer 与 API 使用同一 Python 基础层，共用 api 目录的保留包。
两者都以 sqlite-libs 3.54.1-r0 覆盖基础层的 3.53.4-r0，修复 CVE-2026-119373、CVE-2026-119374 和 CVE-2026-119379。
API 与 PostgreSQL 基础层自带的 krb5-libs 由 1.22.3-r0 覆盖；API（含共享基础层的 mailer）、
Web 与 PostgreSQL 均保留 libcrypto3/libssl3 3.5.10-r0（修复 CVE-2026-124709）及 busybox/busybox-binsh/ssl_client 1.37.0-r32（修复 CVE-2026-140044）。
Web 与 PostgreSQL 另保留 libxslt 1.1.43-r4 和 libxml2 2.13.9-r5，后者修复基础层 2.13.9-r2 的已知漏洞。

更新时，在目标固定 digest 的原生架构容器中查看仓库候选，取得精确版本并执行
`apk verify`，然后更新包、SHA256SUMS 和 manifest。每个组件两种架构必须同时验证。
若旧包被上游清理，已有 Git 提交仍保留构建输入；不得临时去掉版本约束继续发布。
基础 digest 升级后若已包含修复，应删除确已多余的覆盖包并重跑相同验收。

验收包括损坏/缺包失败关闭、两架构断网安装、真实最终镜像冷构建、核心四镜像
G2 与发布 Trivy/SBOM。依赖变更所需的同 SHA 独立重建另行执行；Release Gate 自身只做一次候选构建。扫描必须覆盖最终应用依赖，不能以基础镜像
扫描代替。已保留的包不保证未来无漏洞；每日 CI 和发布门禁使用更新的漏洞数据库。
新增漏洞时重新执行上述更新流程，不使用忽略未修复漏洞或降低严重性阈值的方法通过。

mailer 由独立 Compose 部署，单独保留最终镜像扫描与 SHA 证据；核心发布 manifest、
离线索引和回退仍严格包含 api/web/postgres/redis 四个镜像。共享测试更新对未分类
部署资产继续失败关闭，本目录的存在不授权修改数据镜像或执行部署。
