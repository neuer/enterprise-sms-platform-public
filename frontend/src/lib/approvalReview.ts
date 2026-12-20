import type { ApprovalListItem, DecisionOutcome } from "../api/approvals"
import type { Category } from "../api/webMessages"
import { formatDateTime } from "./time"

export const APPROVAL_REASON_MAX = 256

/** 打开确认时冻结的审阅版本。轮询到的新对象不能替换它。 */
export interface ApprovalReview {
  id: number
  batchNo: string
  applicantId: number | null
  generation: number
  scheduledAt: string | null
  expiresAt: string
  status: ApprovalListItem["status"]
  batchStatus: string
}

export function captureReview(item: ApprovalListItem): ApprovalReview {
  return {
    id: item.id,
    batchNo: item.batch_no,
    applicantId: item.applicant_account_id,
    generation: item.generation,
    scheduledAt: item.scheduled_at,
    expiresAt: item.expires_at,
    status: item.status,
    batchStatus: item.batch_status,
  }
}

export function reviewDrifted(review: ApprovalReview, items: readonly ApprovalListItem[]): boolean {
  const latest = items.find((item) => item.id === review.id)
  return (
    !latest ||
    latest.generation !== review.generation ||
    latest.batch_no !== review.batchNo ||
    latest.applicant_account_id !== review.applicantId ||
    latest.scheduled_at !== review.scheduledAt ||
    latest.expires_at !== review.expiresAt ||
    latest.status !== review.status ||
    latest.batch_status !== review.batchStatus
  )
}

/** 以当前时刻重新检查，避免确认框跨过截止时间或后台标签页暂停计时。 */
export function approvalWindow(item: ApprovalListItem, now: number) {
  const remaining = Date.parse(item.expires_at) - now
  const open =
    item.status === "pending" &&
    item.batch_status === "pending_approval" &&
    Number.isInteger(item.generation) &&
    item.generation > 0 &&
    remaining > 0
  return { remaining, open }
}

export const REVIEW_STALE_TEXT = "审批状态或发送计划已变化，请刷新列表后重新核对"

export function formatSchedule(value: string | null): string {
  return value ? formatDateTime(value) : "立即发送"
}

export function deciderLabel(item: Pick<ApprovalListItem, "approver" | "status">): string | null {
  if (item.approver) return item.approver
  if (item.status === "expired") return "系统自动"
  return null
}

export function drawerStatusLine(status: string, countdown: string | null, label: string): string {
  if (status === "pending" && countdown) return `${label} · ${countdown === "已截止" ? countdown : "剩 " + countdown}`
  return label
}

export function laneLabel(category: Category): string {
  return category === "market" ? "批量通道" : "实时通道"
}

export function previewDecision(item: ApprovalListItem, schedule: string): string {
  if (item.scheduled_at) return `通过后 → 已排期 · ${schedule}`
  return `通过后 → 排队中 · ${laneLabel(item.category)}`
}

export function outcomeText(outcome: DecisionOutcome, lane: string): string {
  if (outcome.batch_status === "scheduled") {
    return outcome.deferred_reason === "market_window"
      ? "当前处于营销时间窗外，批次已改派为定时发送"
      : "批次已进入定时发送计划"
  }
  if (outcome.batch_status === "queued") return `批次已进入发送队列（${lane}）`
  return "批次已受理进入发送流程"
}
