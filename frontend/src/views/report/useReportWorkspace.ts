import { computed, ref } from "vue"

import {
  createDetailExport,
  getReport,
  type ReportCategory,
  type ReportFilters,
  type ReportGranularity,
  type ReportGroupBy,
  type ReportResult,
  type ReportTrendMetric,
} from "../../api/reports"
import { useExportTask } from "../../composables/useExportTask"
import { usePagedList } from "../../composables/usePagedList"
import { DEFAULT_PAGE_SIZE } from "../../lib/labels"
import { countReportPeriods, daysAgoDateKey, shanghaiDateKey } from "../../lib/time"
import { useSessionStore } from "../../stores/session"
import { reportQuery, type ReportAudience } from "./reportModel"

export type SortProp = "period_start" | "total" | "total_segments" | "success_rate"

// 默认范围：Asia/Shanghai 日历口径的近 30 天（含今天）；旧实现 setDate+toISOString 存在时区 off-by-one。
// 每次调用重新求值，保证「重置」回到当下口径的近 30 天而不是模块加载时刻。
function defaultDateRange(): [string, string] {
  return [daysAgoDateKey(29), shanghaiDateKey()]
}

/** 统计报表状态与操作：承载筛选条件、聚合摘要派生、排序分页及明细导出任务。 */
export function useReportWorkspace() {
  const session = useSessionStore()

  const selectedDateRange = ref<[string, string]>(defaultDateRange())
  const dateRange = computed({
    get: () => selectedDateRange.value,
    set: (value: [string, string] | null) => {
      selectedDateRange.value = value ?? defaultDateRange()
    },
  })

  const granularity = ref<ReportGranularity>("day")
  const groupBy = ref<ReportGroupBy>("app")
  const category = ref<ReportCategory>("all")
  const audience = ref<ReportAudience>("all")
  const result = ref<ReportResult | null>(null)
  const {
    exportTask,
    exportBusy: exportLoading,
    exportError,
    exportTracking,
    start: startExportTask,
    retryTracking: retryExportTracking,
    download: downloadExportFile,
    passwordPrompt: exportPasswordPrompt,
    updateExportPassword,
    confirmExportPassword,
    cancelExportPassword,
  } = useExportTask({
    timeoutMessage: "导出结果等待超时（已超过 5 分钟）。同一任务仍在后台，可重新查询，不必再次创建。",
  })
  const decrypted = ref(false)
  const metric = ref<ReportTrendMetric>("total")
  const pageSize = DEFAULT_PAGE_SIZE
  /** 最后一次成功查询的条件快照；与当前表单不一致时提示「条件已变更」，不自动重查。 */
  const applied = ref<ReportFilters | null>(null)

  const canDecrypt = computed(() => result.value?.can_export_decrypted === true)

  const filters = computed<ReportFilters>(() =>
    reportQuery(
      {
        granularity: granularity.value,
        groupBy: groupBy.value,
        category: category.value,
        start: dateRange.value[0],
        end: dateRange.value[1],
      },
      audience.value,
    ),
  )
  const filtersDirty = computed(
    () => applied.value !== null && JSON.stringify(applied.value) !== JSON.stringify(filters.value),
  )

  /** 数据权限口径提示：admin/approver 全平台，operator/viewer 固定本部门。 */
  const scopeLabel = computed(() => {
    if (session.canDecrypt) return `全平台 · ${session.roleLabel}`
    if (session.role) return `本部门 · ${session.dept || "—"} · ${session.roleLabel}`
    return "数据权限口径加载中"
  })

  /** 报表与仪表盘消息统计都读 stat_daily（aggregate_stats 每 5 分钟滚动重建，含当日）。
      范围含今日时说明快照延迟，并给出批次列表入口；不把仪表盘说成实时进度。
      「应用」维度只含 API 应用发送（Web 手工发送 app_id 为空，按部门归集），同样需要明示。 */
  const reportHints = computed(() => {
    const hints: string[] = []
    if (dateRange.value[1] >= shanghaiDateKey()) {
      hints.push(
        "报表及仪表盘的消息数、受理计费估算与成功率为每 5 分钟聚合的统计快照，当日数据可能滞后。单批次状态请查看批次列表。",
      )
    }
    if (session.canApprove && !session.isAdmin) {
      hints.push(session.dept.trim() ? "报表覆盖全平台，明细导出仅限本部门。" : "当前账号缺少部门信息，无法导出。")
    }
    if (groupBy.value === "app") {
      hints.push("「应用」维度仅统计 API 应用发送，Web 手工发送按「部门」维度归集。明细导出包含 Web 手工发送。")
    }
    return hints
  })
  const dimLabel = computed(() => (result.value?.group_by === "dept" ? "部门" : "应用"))

  /** 周期级消息数汇总（纯加法），用于 KPI 的均值与峰值。 */
  const periodTotals = computed(() => {
    const trend = result.value?.trend
    if (!trend) return []
    return trend.periods.map((period, index): [string, number] => [
      period,
      trend.series.reduce((sum, series) => sum + (series.total[index] ?? 0), 0),
    ])
  })
  const periodAverage = computed(() => {
    const current = result.value
    if (!current) return null
    const periodCount = countReportPeriods(current.start, current.end, current.granularity)
    if (periodCount === null || periodCount < 1) return null
    return Math.round(current.summary.total / periodCount)
  })
  const periodPeak = computed(() => {
    if (periodTotals.value.length === 0) return null
    return periodTotals.value.reduce((max, entry) => (entry[1] > max[1] ? entry : max))
  })
  const segmentsPerMessage = computed(() => {
    const summary = result.value?.summary
    if (!summary || summary.total === 0) return "—"
    return (summary.total_segments / summary.total).toFixed(2)
  })
  const rangeDays = computed(() => {
    if (!result.value) return null
    const ms = Date.parse(result.value.end) - Date.parse(result.value.start)
    if (!Number.isFinite(ms) || ms < 0) return null
    return Math.round(ms / 86_400_000) + 1
  })
  const trendLegend = computed(() => result.value?.trend.series ?? [])

  const averageLabel = computed(() => {
    const grain = result.value?.granularity
    if (grain === "week") return "周均"
    if (grain === "month") return "月均"
    return "日均"
  })

  const sortState = ref<{ prop: SortProp; order: "ascending" | "descending" }>({
    prop: "period_start",
    order: "descending",
  })
  const reportTable = ref<{ sort: (prop: string, order: "ascending" | "descending") => void } | null>(null)
  let syncingSort = false

  const pagedItems = computed(() => result.value?.items ?? [])

  let requestedFilters: ReportFilters
  const {
    page,
    loading,
    errorMessage,
    load: loadPage,
  } = usePagedList({
    fetcher: async (currentPage, signal) => {
      const query = { ...requestedFilters }
      const next = await getReport(
        query,
        {
          page: currentPage,
          size: pageSize,
          sort: sortState.value.prop,
          order: sortState.value.order === "ascending" ? "asc" : "desc",
          metric: metric.value,
        },
        signal,
      )
      return { ...next, query }
    },
    errorMessage: "报表加载失败",
    onLoaded: (next) => {
      result.value = next
      applied.value = next.query
    },
  })

  async function load(query: ReportFilters = filters.value, requestedPage = 1): Promise<void> {
    requestedFilters = { ...query }
    page.value = requestedPage
    await loadPage()
  }

  function applySort(prop: SortProp, order: "ascending" | "descending"): void {
    if (prop === sortState.value.prop && order === sortState.value.order) return
    sortState.value = { prop, order }
    syncingSort = true
    reportTable.value?.sort(prop, order)
    syncingSort = false
    void load(applied.value ?? filters.value)
  }

  function onSortChange(event: { prop: SortProp; order: "ascending" | "descending" | null }): void {
    if (syncingSort) return
    const next = event.order
      ? { prop: event.prop, order: event.order }
      : { prop: "period_start" as const, order: "descending" as const }
    if (next.prop === sortState.value.prop && next.order === sortState.value.order) return
    sortState.value = next
    void load(applied.value ?? filters.value)
  }

  function onMobileSortField(value: string): void {
    applySort(value as SortProp, sortState.value.order)
  }

  function toggleSortOrder(): void {
    applySort(sortState.value.prop, sortState.value.order === "ascending" ? "descending" : "ascending")
  }

  function changePage(next: number): void {
    void load(applied.value ?? filters.value, next)
  }

  function changeMetric(next: ReportTrendMetric): void {
    if (metric.value === next) return
    metric.value = next
    void load(applied.value ?? filters.value, page.value)
  }

  function changeAudience(next: ReportAudience): void {
    if (audience.value === next) return
    audience.value = next
    const base = applied.value ?? filters.value
    void load(reportQuery(base, next), 1)
  }

  /** 恢复默认筛选（近 30 天 · 日粒度 · 按应用 · 全类别 · 全部发送）并立即重查；日期范围按当下重新求值。 */
  function resetFilters(): void {
    granularity.value = "day"
    groupBy.value = "app"
    category.value = "all"
    audience.value = "all"
    dateRange.value = defaultDateRange()
    void load()
  }

  async function createExport(): Promise<void> {
    await startExportTask(() => createDetailExport(filters.value, decrypted.value))
  }

  async function download(): Promise<void> {
    await downloadExportFile("sms-report")
  }

  return {
    dateRange,
    granularity,
    groupBy,
    category,
    audience,
    result,
    decrypted,
    metric,
    pageSize,
    canDecrypt,
    filters,
    filtersDirty,
    scopeLabel,
    reportHints,
    dimLabel,
    periodAverage,
    periodPeak,
    segmentsPerMessage,
    rangeDays,
    trendLegend,
    averageLabel,
    sortState,
    reportTable,
    pagedItems,
    page,
    loading,
    errorMessage,
    exportTask,
    exportLoading,
    exportError,
    exportTracking,
    retryExportTracking,
    exportPasswordPrompt,
    updateExportPassword,
    confirmExportPassword,
    cancelExportPassword,
    load,
    onSortChange,
    onMobileSortField,
    toggleSortOrder,
    changePage,
    changeMetric,
    changeAudience,
    resetFilters,
    createExport,
    download,
  }
}
