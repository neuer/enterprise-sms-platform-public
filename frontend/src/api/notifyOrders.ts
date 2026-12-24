import { apiRequestAbs } from "./client"
import type { components } from "./types.gen"
import { DEFAULT_PAGE_SIZE } from "../lib/labels"

export type NotifyPage = components["schemas"]["NotifyReviewPage"]
export type NotifyItem = components["schemas"]["NotifyReviewItem"]
export type Decision = components["schemas"]["NotifyDecision"]
export type NotifyGroup = "pending" | "closed" | "all"
const root = "/api/v2/web/notify-orders"

export function getNotifyOrders(
  group: NotifyGroup,
  number: string,
  page: number,
  signal: AbortSignal,
): Promise<NotifyPage> {
  const params = new URLSearchParams({ group, page: String(page), size: String(DEFAULT_PAGE_SIZE) })
  if (number) params.set("order_no", number)
  return apiRequestAbs<NotifyPage>(`${root}?${params}`, { method: "GET", signal })
}
export function decideNotifyOrder(orderNo: string, decision: Decision): Promise<NotifyItem> {
  return apiRequestAbs<NotifyItem>(`${root}/${encodeURIComponent(orderNo)}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(decision),
  })
}
