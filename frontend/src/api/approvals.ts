import { apiRequest } from "./client"
import type { Page } from "./pagination"
import type { components } from "./types.gen"
export type ApprovalCategory = "notice" | "market"

export type ApprovalStatus = components["schemas"]["ApprovalListItem"]["status"]

export type ApprovalSort = "expires_asc" | "created_desc" | "decided_desc"

export type ApprovalAction = "approve" | "reject"

export type ApprovalCounts = components["schemas"]["ApprovalCounts"]

// 仅历史审批记录可能出现营销类别。
export type ApprovalListItem = components["schemas"]["ApprovalListItem"] & { category: ApprovalCategory }
export type ApprovalDetail = components["schemas"]["ApprovalDetail"] & { category: ApprovalCategory }

export interface ApprovalQuery {
  status: ApprovalStatus
  page?: number
  size?: number
  category?: ApprovalCategory
  dept?: string
  q?: string
  sort?: ApprovalSort
}

export interface ApprovalPage extends Page<ApprovalListItem> {
  counts: ApprovalCounts
}

export type DecisionOutcome = components["schemas"]["DecisionOutcome"]

export async function listApprovals(query: ApprovalQuery, signal?: AbortSignal): Promise<ApprovalPage> {
  const params = new URLSearchParams({ status: query.status })
  if (query.page !== undefined) params.set("page", String(query.page))
  if (query.size !== undefined) params.set("size", String(query.size))
  if (query.category) params.set("category", query.category)
  if (query.dept?.trim()) params.set("dept", query.dept.trim())
  if (query.q?.trim()) params.set("q", query.q.trim())
  if (query.sort) params.set("sort", query.sort)
  return apiRequest<ApprovalPage>(`/approvals?${params}`, { method: "GET", signal })
}

export async function getApproval(id: number, signal?: AbortSignal): Promise<ApprovalDetail> {
  return apiRequest<ApprovalDetail>(`/approvals/${id}`, { method: "GET", signal })
}

export async function decideApproval(
  id: number,
  action: ApprovalAction,
  expectedGeneration: number,
  reason?: string,
): Promise<DecisionOutcome> {
  return apiRequest<DecisionOutcome>(`/approvals/${id}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      action,
      reason: reason || null,
      expected_generation: expectedGeneration,
    }),
  })
}
