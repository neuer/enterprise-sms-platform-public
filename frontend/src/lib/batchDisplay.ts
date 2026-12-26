import type { BatchItem } from "../api/queries"

// 渠道映射只保留这一处事实源；下拉选项由它派生。
export const channelLabel: Record<string, string> = { api: "API", web: "Web" }

/** 批次号过长时缩写为首 2 位 + 末 4 位。 */
export function shortBatchNo(value: string): string {
  return value.length > 12 ? `${value.slice(0, 2)}…${value.slice(-4)}` : value
}

/** 从未下发且批次已终止的条数。不计入待处理。 */
export function terminalUnsent(row: BatchItem): number {
  return row.cancelled + row.rejected + row.expired + row.needs_review
}

/** 未终态条数（待处理 + 已提交）。 */
export function activeOf(row: BatchItem): number {
  return row.pending + row.sent
}

/** 构成份额宽度：占受理总数的百分比，不是成功率。 */
export function composePct(part: number, row: BatchItem): string {
  return row.total > 0 ? `${(part / row.total) * 100}%` : "0%"
}

/** 构成条的读屏文案。 */
export function describeCompose(row: BatchItem): string {
  return `待处理 ${row.pending}，待回执 ${row.sent}，送达 ${row.delivered}，失败 ${row.failed}，未知 ${row.unknown}，其他 ${row.other}，已取消未下发 ${row.cancelled}，已驳回未下发 ${row.rejected}，已过期未下发 ${row.expired}，待核对 ${row.needs_review}，占受理总数 ${row.total}`
}
