import type { BatchItem } from "../api/queries"

/** 与后端重发资格同一套原因。只展示枚举，不拼接号码。 */

const RESEND_BLOCK_TEXT: Record<string, string> = {
  send_type_retired: "历史营销和试发批次不可重发或补发",
  receipts_pending: "仍有待处理或待回执的号码，暂不能重发",
  source_terminated: "批次已终止，未下发号码不能重发",
  not_terminal: "批次尚未完成，暂不能重发",
  supplement_required: "已有重发未覆盖全部失败号码。请补发未覆盖号码，不要更换业务号",
  coverage_needs_review: "已有重发无法唯一对应原失败号码，需要人工核对",
  nothing_uncovered: "没有未覆盖的失败号码",
  preview_stale: "补发预览中的号码已不再是失败，请重新预览",
}

export function resendBlockText(reason: string | null | undefined): string | null {
  if (!reason) return null
  return RESEND_BLOCK_TEXT[reason] ?? "当前不能重发"
}

/** 已覆盖时仍可由服务端幂等核对原批次；仅调整提示，不在前端授予重发资格。 */
export function hasCoveredResend(batch: BatchItem): boolean {
  return !!batch.resend_child_batch_no && batch.resend_uncovered_failed === 0
}
