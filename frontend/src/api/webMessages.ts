import { apiRequest } from "./client"
import type { paths } from "./types.gen"

// 预览仅在可用时提供部门配额摘要。
export type BillingPreview = Required<
  paths["/api/v1/web/billing/preview"]["post"]["responses"]["200"]["content"]["application/json"]
>
export type SegmentPart = BillingPreview["segment_parts"][number]
export type QuotaSummary = NonNullable<BillingPreview["quota"]>

export interface WebMessagePayload {
  category: "notice"
  biz_id: string
  mobiles: string[]
  content?: string
  template_id?: number
  template_params?: string[]
  sign_name?: string
  scheduled_at?: string
  remark?: string
}

/**
 * `/api/v1/web/messages/send` 200 响应；字段与状态枚举（含 completed_unknown 等
 * 全部批次终态）以 openapi.yaml 为准，required 字段不得再标可选。
 */
export type SendResult = paths["/api/v1/web/messages/send"]["post"]["responses"]["200"]["content"]["application/json"]

export async function previewBilling(
  payload: Omit<WebMessagePayload, "mobiles" | "scheduled_at" | "remark" | "biz_id"> & {
    accepted_count: number
  },
  signal?: AbortSignal,
): Promise<BillingPreview> {
  return apiRequest<BillingPreview>("/billing/preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  })
}

export async function sendWebMessage(payload: WebMessagePayload): Promise<SendResult> {
  return apiRequest<SendResult>("/messages/send", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  })
}
