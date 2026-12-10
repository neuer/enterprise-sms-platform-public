# 上下文绑定密文与历史数据恢复

业务写入和读取均使用绑定上下文的 v2 密文。数据库读取默认 `allow_legacy=False`，导出和导入文件读取默认 `reject_legacy=True`。旧密钥版本和旧格式是两个不同条件：保留历史密钥可以读取用它产生的 v2 密文，不能使普通业务入口接受通用 AAD、SMSX1 或 SMSI1。

## 数据库密文绑定

AES-GCM 的附加认证数据（AAD）包含域、上下文表、列、对象标识、格式版本和密钥版本。投影表复制密文时沿用来源的上下文。隔离恢复探针对照下列 15 个持久列检查历史密钥引用与抽样解密。[恢复探针](../backend/scripts_support/recovery_crypto_probe.py)

| 持久列 | 域 | AAD 使用的表、列和对象标识 |
|---|---|---|
| `sms_message.phone_enc`、`import_phone.phone_enc`、`blacklist.phone_enc` | `phone` | 各自的表和列、同行 `phone_hmac` |
| `reply_event.phone_enc`、`sms_reply.phone_enc` | `phone` | `reply_event.phone_enc`、同行 `phone_hmac` |
| `unmatched_report.phone_enc`、`report_event.phone_enc` | `phone` | `unmatched_report.phone_enc`、同行 `phone_hmac` |
| `sms_batch.send_content_enc`、`sms_batch.display_content_enc` | `sms-content`、`sms-display-content` | 各自的表和列、`batch_no` |
| `app.callback_secret_enc`、`callback_task.callback_secret_enc` | `callback-secret` | `app.callback_secret_enc`、不可变的应用名 |
| `raw_vendor_log.payload_enc` | `vendor-raw` | 同表同列、`source:payload_sha256` |
| `reply_event.content_enc` | `reply-content` | 同表同列、`event_key` |
| `sms_template.name_enc`、`sms_template.content_enc` | `sms-template-name`、`sms-template-content` | 各自的表和列、模板 ID 的十进制字符串 |

导出文件使用 SMSX2，每帧绑定 `export-frame / export_task.file_ciphertext` 及 `task_id:lease_id:frame_index:kind`。导入暂存使用 SMSI2，每帧绑定 `import-file / import_task.import_phone_stage` 及 `import_id:frame_index:frame_type:expected_size`。[导出文件](../backend/app/services/export_file.py) · [导入暂存](../backend/app/services/import_file.py)

## 历史数据处置

1. 从批准的加密备份进入隔离恢复流程，保留 AES/HMAC keyring 的全部历史版本。恢复探针在明确的兼容路径读取抽样旧密文。抽样成功只证明探针可以验证所选数据。[备份与恢复](../deploy/backup-restore.md)
2. 发现通用 AAD 或旧文件格式时，记录涉及的表、版本和数量。仓库提供受控解密原语，未提供生产批量重加密命令。需要转换存量数据时，应先在隔离副本验证专用迁移，核对来源上下文、HMAC、摘要及投影引用。同一事务按原主键、旧密文和旧版本检查每笔更新，失败回滚。保留密钥直到备份和仍需恢复的数据均已核验。
3. 旧 SMSX1 无法从常规下载入口读取。仍需该导出且源数据可用时，由具备当前权限的用户重新创建任务，生成 SMSX2。旧 SMSI1 不能交给常规解析任务，需重新上传受控来源文件。明文不得写入中间文件、日志、审计、队列或错误详情。

数据转换后的发布与回退版本均须支持已写入的格式。发现认证失败、缺少历史密钥或上下文无法确定时，保留原密文，停止处置。
