/**
 * 跨页面共享文案单点：消息类别、角色、分页默认值、状态标签、厂商审核状态。
 * 各视图/组件禁止再维护同名映射，新增取值在此扩展。
 */

/** 消息类别联合类型单点；CATEGORY_LABELS 经 satisfies 与此类型保持同步。 */
export type MessageCategory = "verify" | "notice" | "market"

export const CATEGORY_LABELS: Record<string, string> = {
  verify: "验证码",
  notice: "通知",
  market: "营销",
} satisfies Record<MessageCategory, string>

export const ROLE_LABELS: Record<string, string> = {
  admin: "系统管理员",
  approver: "审批人",
  operator: "操作员",
  viewer: "只读用户",
}

/** 权限提示中的角色列表统一走中文标签，按传入顺序以「 / 」连接。 */
export function roleNames(roles: readonly string[]): string {
  return roles.map((role) => ROLE_LABELS[role] ?? role).join(" / ")
}

export const DEFAULT_PAGE_SIZE = 20

/**
 * 批次 / 明细 / 分片状态中文标签唯一事实源（StatusTag 与列表页共用）；
 * sent/other 为消息明细状态，submitted 为分片状态，dead 为回调终止态。
 */
export const STATUS_LABELS: Record<string, string> = {
  dispatching: "投递中",
  accepted_by_provider: "服务商已受理",
  partial_delivered: "部分送达",
  blocked_approval: "等待审批",
  blocked_dependency: "等待主通道结果",
  blocked_quota: "等待额度",
  ready: "等待投递",
  executing: "执行中",
  bridging: "正在提交短信",
  dispatched_sms: "已交短信队列",
  awaiting_report: "等待回执",
  bridge_commit_unknown: "短信提交待核实",
  rejected_safe: "服务商明确拒绝",
  rejected_policy: "策略拒绝",
  unknown_pending: "结果待核实",
  pending: "待处理",
  pending_approval: "待审批",
  scheduled: "已排期",
  queued: "排队中",
  sending: "发送中",
  submitted: "已提交",
  sent: "已提交",
  completed: "已完成",
  completed_unknown: "完成(含未知)",
  delivered: "已送达",
  approved: "已通过",
  failed: "失败",
  rejected: "已驳回",
  cancelled: "已取消",
  expired: "已过期",
  uncertain: "结果未知",
  unknown_terminal: "未知终态",
  split_capacity_blocked: "拆分容量阻塞",
  balance_blocked: "余额阻断",
  unknown: "未知",
  dead: "终止重试",
  other: "其他",
  needs_review: "待核对",
}

/** 厂商审核状态主标签；draft 为模板特有的平台草稿态（签名无此态）。 */
export const VENDOR_REVIEW_LABELS: Record<string, string> = {
  draft: "草稿",
  pending: "待审核",
  approved: "已通过",
  rejected: "已拒绝",
}

/** 平台送审后厂商侧的三态；模板另有 draft 平台草稿态，由视图自行兜底。仅文件内使用，不对外导出。 */
type VendorReviewState = "pending" | "approved" | "rejected"

/** 厂商审核状态副行；tone=verm 时视图以警示色呈现（驳回原因）。 */
export interface VendorReviewSub {
  text: string
  tone?: "verm"
}

/**
 * 厂商审核状态副行：approved/pending 按厂商编号区分待同步/提交中，
 * rejected 直接显示驳回原因。模板与签名视图共用，仅厂商编号字段不同。
 */
export function vendorReviewSub(
  vendorState: VendorReviewState,
  vendorId: string | null,
  rejectReason: string | null,
): VendorReviewSub {
  switch (vendorState) {
    case "approved":
      return { text: vendorId ? `厂商 #${vendorId}` : "厂商编号待同步" }
    case "pending":
      return { text: vendorId ? `厂商审核中 · #${vendorId}` : "提交厂商中…" }
    case "rejected":
      return { text: rejectReason || "厂商未附驳回原因", tone: "verm" }
  }
}

/** 固定键集合派生下拉选项，调用方决定是否附加「全部」。 */
export function statusOptionsOf<K extends string>(keys: readonly K[]): { value: K; label: string }[] {
  return keys.map((value) => ({ value, label: STATUS_LABELS[value] ?? value }))
}
export const CATEGORY_OPTIONS = (["verify", "notice", "market"] as const).map((value) => ({
  value,
  label: CATEGORY_LABELS[value],
}))
export const MESSAGE_STATUS_OPTIONS = statusOptionsOf([
  "pending",
  "sent",
  "delivered",
  "failed",
  "unknown",
  "other",
] as const)
export const DISPLAY_STATUS_OPTIONS = statusOptionsOf([
  "pending",
  "sent",
  "delivered",
  "failed",
  "unknown",
  "other",
  "cancelled",
  "rejected",
  "expired",
  "needs_review",
] as const)
export const BLACKLIST_SOURCE_LABELS: Record<string, string> = {
  manual: "人工加入",
  reply_optout: "回复退订",
  import: "导入",
}

export const EXPORT_STATUS_LABELS: Record<string, string> = {
  pending: "等待生成",
  running: "生成中",
  done: "已完成",
  failed: "生成失败",
} satisfies Record<"pending" | "running" | "done" | "failed", string>

export const RAW_SOURCE_LABELS: Record<string, string> = {
  report: "状态报告",
  reply: "回复",
} satisfies Record<"report" | "reply", string>

/** 把标签映射转成选择器选项列表；keys 限定取值子集与顺序，缺省按映射自身键序。 */
export function toOptions(labels: Record<string, string>, keys?: string[]): Array<{ value: string; label: string }> {
  return (keys ?? Object.keys(labels)).map((value) => ({ value, label: labels[value] ?? value }))
}

export const NOTIFY_CHANNEL: Record<string, string> = {
  sms: "短信",
  wecom_app: "企微应用",
  wecom_bot: "企微机器人",
  email: "邮件",
  webhook: "业务 Webhook",
}
export const NOTIFY_STRATEGY: Record<string, string> = { single: "单通道", parallel: "并行投递", fallback: "主备投递" }
export const NOTIFY_REASON: Record<string, string> = {
  FILTERED: "收件人已被过滤",
  BLACKLISTED: "命中黑名单",
  FREQUENCY_LIMIT: "已达到频控上限",
  QUOTA_EXCEEDED: "可用额度不足",
  POLICY_DENIED: "授权或策略不再允许发送",
  POST_CHECK_FAILED: "投递前复核未通过",
  DELIVERY_FAILED: "投递失败",
  RESULT_UNKNOWN: "结果未确定，请勿重复发送",
  CANCELLED: "已取消",
  EXPIRED: "超出有效期",
  APPROVAL_REJECTED: "审批驳回",
  PROVIDER_NOT_ACCEPTED: "服务商明确拒绝",
  LOCAL_STALL: "本地处理超时",
}
