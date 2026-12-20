# 号码文件、试发和营销发送下线

适用于迁移至 `0003_retire_import_test_market` 的存量库。新装无旧任务需要清理。升级先执行正常的[发布和备份检查](../../MAINTENANCE.md#生产发布)。本文不授权修改生产数据、撤销凭据、删除目录或发送真实短信。

## 先切换客户端，再排空旧任务

1. 盘点 API 和 Web 调用方。新发送仅允许 API 的 verify、notice 以及 Web 的 notice。去掉 `import_id`、`is_test` 和 `consent_confirmed`，包括 false 值。既有营销业务不得改标通知。只持有营销授权的应用保留身份，发送权限为空。不要轮换无关应用的 Key。
2. 在获批维护窗口内停止新增号码上传、试发、营销及相关重发。无法按类别隔离时，先暂停新受理。继续由旧版完成必要的回执、对账及清理，禁止自动重发、绕过审批或为了迁移提前下发。先核实待审、预约和余额阻塞批次，由业务负责人沿原流程处置。旧业务键结果未知时按原批次查询，禁止改内容或换键重试。
3. 由旧版按原有效期和租约完成号码包清理。默认有效期 24 小时，实际以各包 `expires_at` 为准。核实源文件及剔除清单已按原流程清理。已消费且载荷已清理的绑定行可保留，`source_file` 可能仍是历史引用。若存在孤立文件，保护原卷并单独核实归属，禁止通过删除文件或改状态来跳过迁移。
4. 确认旧 API、beat、dispatcher 和 worker 已停写，禁止滚动混跑。核对旧队列中已投递的导入消息及执行租约，不得清空共享队列。保留普通通知、验证码、回执、导出和用量回补工作。

## 迁移前只读核对

由有权查看旧表的维护角色执行。仅记录数量、版本和时间，不记录手机号、内容、文件路径或配置值。下面五个计数都必须为零。遇到非零按上面的旧版流程处置并复核，未查明时停止升级。

```sql
SELECT 'import_phones' AS item, count(*) AS pending FROM import_phone
UNION ALL
SELECT 'import_payloads', count(*) FROM import_task
 WHERE state <> 'consumed' OR payload_purged_at IS NULL
    OR invalid_file IS NOT NULL OR parse_status <> 'ready'
UNION ALL
SELECT 'batches', count(*) FROM sms_batch
 WHERE (category = 'market' OR is_test)
   AND status NOT IN ('rejected','expired','cancelled','completed','completed_unknown')
UNION ALL
SELECT 'chunks', count(*) FROM sms_chunk c JOIN sms_batch b ON b.id=c.batch_id
 WHERE (b.category = 'market' OR b.is_test)
   AND c.status NOT IN ('submitted','failed','uncertain','unknown_terminal')
UNION ALL
SELECT 'resend_decisions', count(*)
  FROM sms_uncertain_resolution r JOIN sms_batch b ON b.id=r.batch_id
 WHERE (b.category = 'market' OR b.is_test) AND r.action='resend_new_batch'
   AND r.state NOT IN ('effect_applied','closed','approval_rejected','cancelled_before_effect');
```

有历史 `uncertain` 和 `unknown_terminal` 时保留原证据，由对账和获授权的处置流程跟进。分片未决不代表发送失败。已终结的历史批次不可重新下发。

## 迁移和核验

- 迁移在事务内加锁并复核前置条件。旧导入表、序列和九项配置归档仅作保留，运行角色不得访问。旧应用字段不再授予营销能力。只关闭匹配旧导入合同的未完成 Outbox 事件，`completed` 表示调度结束。其他消息、回执和原消费绑定均保留。
- 运行容器不再挂载旧 `importdata` 卷或 `runtime/imports`。宿主存储预检和旧资产接管仍识别该目录，避免误清理。独立留存的备份和旧卷受原加密及授权规则保护。
- 按[维护流程](../../MAINTENANCE.md)核验迁移 head、数据库角色、应用就绪与任务健康。确认旧上传、进度、剔除清单均无路由，发送和预览拒绝退役参数，列表和报表可查原分类，历史批次无重新下发入口。以隔离 Mock 的 [UAT 05 至 15](../UAT.md) 验证普通链路。
- 失败先确认事务回滚并保留停写。禁止直接 stamp、手改终态、自动 downgrade 或单独切回旧镜像。提交后如必须恢复，按[恢复手册](../../deploy/failover.md)配套恢复版本与备份，保持旧入口关闭并核对恢复窗口内的已发送事实，防止重复下发。
