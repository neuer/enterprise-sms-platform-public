import { ElMessage } from "element-plus"
import { computed, nextTick, reactive, ref, toRef, watch } from "vue"

import {
  generateSecurityDailyReport,
  getSecurityDailyOverview,
  getSecurityDailyReport,
  listSecurityDailyReports,
  previewSecurityDailyReport,
  retrySecurityDailyReport,
  sendSecurityDailyReport,
  type DeliveryStatus,
  type GenerationStatus,
  type SecurityDailyOverview,
  type SecurityDailyReport,
  type SecurityStatus,
} from "../../api/securityDaily"
import { useLatestRead } from "../../composables/useLatestRead"
import { usePagedList } from "../../composables/usePagedList"
import {
  isSessionAbortError,
  onSessionClearing,
  useSessionOriginGuard,
} from "../../composables/useSessionGenerationGuard"
import type { ConfirmAuditedActionOptions } from "../../lib/confirm"
import { DEFAULT_PAGE_SIZE } from "../../lib/labels"
import { apiErrorMessage } from "../../lib/securityDaily"
import {
  deliveryLabels,
  displayMoment,
  isHistoricSupersededSent,
  securityDailyGenerationMessage,
} from "../../lib/securityDailyDisplay"

export interface SecurityDailyWorkspaceOptions {
  confirmAuditedAction: (options: ConfirmAuditedActionOptions) => Promise<boolean>
  deliveryAcceptedMessage: string
}

/** 安全日报工作台状态与操作：承载概览、列表筛选分页、详情预览与手动生成/投递流程。 */
export function useSecurityDailyWorkspace(options: SecurityDailyWorkspaceOptions) {
  const { confirmAuditedAction, deliveryAcceptedMessage } = options
  const captureOrigin = useSessionOriginGuard()

  const overview = ref<SecurityDailyOverview | null>(null)
  const detailLoading = ref(false)
  const delivering = ref(false)
  const previewLoading = ref(false)
  const overviewErrorMessage = ref("")
  const selected = ref<SecurityDailyReport | null>(null)
  const drawerOpen = ref(false)
  const previewText = ref("")
  const previewOpen = ref(false)
  const detailRead = useLatestRead()
  const previewRead = useLatestRead()

  watch(
    drawerOpen,
    (open) => {
      if (open) return
      detailRead.cancel()
      previewRead.cancel()
      selected.value = null
      detailLoading.value = false
      previewLoading.value = false
      previewOpen.value = false
      previewText.value = ""
    },
    { flush: "sync" },
  )
  watch(
    previewOpen,
    (open) => {
      if (!open) previewRead.cancel()
    },
    { flush: "sync" },
  )

  const configOpen = ref(false)
  const configLoading = ref(false)
  const generationLoading = ref(false)
  const filters = reactive({
    dateFrom: "",
    dateTo: "",
    status: "" as SecurityStatus | "",
    generationStatus: "" as GenerationStatus | "",
    deliveryStatus: "" as DeliveryStatus | "",
    page: 1,
    pageSize: DEFAULT_PAGE_SIZE,
  })
  const filtersCollapsed = ref(true)

  const filtering = computed(() =>
    Boolean(filters.dateFrom || filters.dateTo || filters.status || filters.generationStatus || filters.deliveryStatus),
  )
  const reportsEmptyTitle = computed(() => {
    if (!overview.value) return "暂无安全日报记录"
    if (!overview.value.enabled) return "安全日报尚未启用"
    if (overview.value.configuration_state !== "ready") return "安全日报配置不完整"
    return "暂无已生成安全日报"
  })
  const reportsEmptyDescription = computed(() => {
    if (!overview.value) return "概览暂不可用；刷新重试后，已生成的日报会出现在这里。"
    if (!overview.value.enabled) return "启用后才会按固定时间生成日报；可在「配置邮件」中完成启用与收件人配置。"
    if (overview.value.configuration_state !== "ready") return "请先完成安全日报配置，系统才会按固定时间生成日报。"
    const nextSchedule = overview.value.next_scheduled_at
      ? displayMoment(overview.value.next_scheduled_at)
      : "下一次调度时间"
    return `可点击「立即生成」新增一条前一自然日（北京时间）的记录并立即投递。${nextSchedule} 后自动任务也会按计划生成并发送一封；生成后可打开详情进行安全预览和手动投递。`
  })

  const {
    items: reports,
    total,
    loading,
    errorMessage: reportsErrorMessage,
    load: loadReports,
    cancel: cancelReports,
  } = usePagedList({
    page: toRef(filters, "page"),
    fetcher: (page, signal) =>
      listSecurityDailyReports(
        {
          dateFrom: filters.dateFrom || undefined,
          dateTo: filters.dateTo || undefined,
          status: filters.status || undefined,
          generationStatus: filters.generationStatus || undefined,
          deliveryStatus: filters.deliveryStatus || undefined,
          page,
          pageSize: filters.pageSize,
        },
        signal,
      ),
    errorMessage: "安全日报列表暂不可用，请刷新重试",
    formatError: (error) => apiErrorMessage(error, "安全日报列表暂不可用，请刷新重试"),
    clearOnLoad: true,
    clearOnError: true,
    pageSize: filters.pageSize,
  })

  const overviewRead = useLatestRead()
  async function loadOverview(): Promise<void> {
    const signal = overviewRead.start()
    overviewErrorMessage.value = ""
    overview.value = null
    try {
      overview.value = await getSecurityDailyOverview(signal)
    } catch (error) {
      if (signal.aborted || isSessionAbortError(error)) return
      overview.value = null
      overviewErrorMessage.value = apiErrorMessage(error, "安全日报概览暂不可用，请刷新重试")
    }
  }

  /** 报告日期先校验起止先后再重查；seg 点选与「查询」按钮共用同一入口。 */
  function search(): void {
    if (filters.dateFrom && filters.dateTo && filters.dateFrom > filters.dateTo) {
      ElMessage.warning("起始日期不能晚于结束日期")
      return
    }
    filters.page = 1
    void loadReports()
  }

  function resetFilters(): void {
    filters.dateFrom = ""
    filters.dateTo = ""
    filters.status = ""
    filters.generationStatus = ""
    filters.deliveryStatus = ""
    filters.page = 1
    void loadReports()
  }

  /** 状态 seg 点选即重查，与回调任务、用户与角色页同一语言。 */
  function setStatus(value: SecurityStatus | ""): void {
    if (value === filters.status) return
    filters.status = value
    search()
  }

  function setGenerationStatus(value: GenerationStatus | ""): void {
    if (value === filters.generationStatus) return
    filters.generationStatus = value
    search()
  }

  function setDeliveryStatus(value: DeliveryStatus | ""): void {
    if (value === filters.deliveryStatus) return
    filters.deliveryStatus = value
    search()
  }

  function openConfiguration(): void {
    configOpen.value = true
  }

  async function refresh(): Promise<void> {
    await Promise.all([loadOverview(), loadReports()])
  }

  async function openReport(reportId: number): Promise<void> {
    const signal = detailRead.start()
    const isCurrent = captureOrigin()
    previewRead.cancel()
    selected.value = null
    previewText.value = ""
    previewLoading.value = false
    detailLoading.value = true
    drawerOpen.value = true
    previewOpen.value = false
    // el-drawer 关闭后保留 DOM 与滚动位置，重新打开时先回到顶部，避免详情从中间开始显示
    void nextTick(() => {
      document.querySelector<HTMLElement>(".el-drawer__body")?.scrollTo({ top: 0 })
    })
    try {
      const report = await getSecurityDailyReport(reportId, signal)
      if (signal.aborted || !isCurrent()) return
      selected.value = report
    } catch (error) {
      if (signal.aborted || !isCurrent() || isSessionAbortError(error)) return
      ElMessage.error(apiErrorMessage(error, "日报详情暂不可用，请刷新重试"))
      drawerOpen.value = false
    } finally {
      if (!signal.aborted) detailLoading.value = false
    }
  }

  async function generateReport(): Promise<void> {
    const isCurrent = captureOrigin()
    if (
      !(await confirmAuditedAction({
        title: "确认立即生成",
        body: "将汇总前一自然日（北京时间）的脱敏结构化证据并新增一条日报记录，不覆盖历史记录；生成完成后立即提交邮件投递，该日已有处理中的投递请求时将被拒绝。",
        auditNote: "立即生成行为与操作人将写入审计日志。",
        confirmText: "立即生成并投递",
      }))
    )
      return
    try {
      generationLoading.value = true
      const report = await generateSecurityDailyReport()
      if (!isCurrent()) return
      await refresh()
      if (!isCurrent()) return
      await openReport(report.id)
      if (!isCurrent()) return
      if (report.generation_status === "ready") {
        ElMessage.success(securityDailyGenerationMessage(report))
      } else {
        ElMessage.warning(securityDailyGenerationMessage(report))
      }
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) {
        ElMessage.error(apiErrorMessage(error, "安全日报生成失败，请刷新重试"))
      }
    } finally {
      generationLoading.value = false
    }
  }

  async function openPreview(): Promise<void> {
    if (!selected.value || previewLoading.value) return
    const reportId = selected.value.id
    const signal = previewRead.start()
    const isCurrent = captureOrigin()
    previewLoading.value = true
    try {
      const preview = await previewSecurityDailyReport(reportId, signal)
      if (signal.aborted || !isCurrent()) return
      previewText.value = preview.available ? preview.text : (preview.message ?? "数据不可用")
      previewOpen.value = true
    } catch (error) {
      if (signal.aborted || !isCurrent() || isSessionAbortError(error)) return
      ElMessage.error(apiErrorMessage(error, "预览暂不可用，请刷新重试"))
    } finally {
      if (!signal.aborted) previewLoading.value = false
    }
  }

  async function requestDelivery(action: "send" | "retry"): Promise<void> {
    if (!selected.value || delivering.value) return
    const report = selected.value
    const isCurrent = captureOrigin()
    const operation = action === "retry" ? "重试投递" : "手动投递"
    if (
      !(await confirmAuditedAction({
        title: `确认${operation}`,
        isCurrent: () => selected.value === report,
        body: `确认${operation} ${report.report_date} 的安全日报？邮件正文只来自已脱敏结构化报告，投递由独立投递器（mailer）执行并回写状态，同日重复投递有幂等保护。`,
        auditNote: `${operation}行为、操作人与日报 id 将写入审计日志。`,
        confirmText: `确认${operation}`,
      }))
    )
      return
    try {
      delivering.value = true
      if (action === "retry") {
        await retrySecurityDailyReport(report.id)
      } else {
        await sendSecurityDailyReport(report.id)
      }
      if (!isCurrent()) return
      ElMessage.success(deliveryAcceptedMessage)
      await refresh()
      if (!isCurrent()) return
      if (drawerOpen.value && selected.value?.id === report.id) await openReport(report.id)
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) {
        ElMessage.error(apiErrorMessage(error, "投递请求失败，请刷新重试"))
      }
    } finally {
      delivering.value = false
    }
  }

  function canSend(report: SecurityDailyReport): boolean {
    return Boolean(
      overview.value?.configuration_state === "ready" &&
      report.generation_status === "ready" &&
      report.delivery_status === "not_sent",
    )
  }

  function canRetry(report: SecurityDailyReport): boolean {
    return Boolean(
      overview.value?.configuration_state === "ready" &&
      report.generation_status === "ready" &&
      report.delivery_status === "failed" &&
      !(report.last_error ?? "").startsWith(deliveryLabels.unknown) &&
      !isHistoricSupersededSent(report),
    )
  }

  function openRow(row: SecurityDailyReport): void {
    void openReport(row.id)
  }

  onSessionClearing(
    () => {
      overviewRead.cancel()
      cancelReports()
      detailRead.cancel()
      previewRead.cancel()
      configOpen.value = false
      drawerOpen.value = false
      previewOpen.value = false
      detailLoading.value = false
      previewLoading.value = false
      selected.value = null
      previewText.value = ""
      overview.value = null
      overviewErrorMessage.value = ""
      reportsErrorMessage.value = ""
      reports.value = []
      total.value = 0
    },
    { runOnDispose: true },
  )

  return {
    overview,
    detailLoading,
    delivering,
    previewLoading,
    overviewErrorMessage,
    selected,
    drawerOpen,
    previewText,
    previewOpen,
    configOpen,
    configLoading,
    generationLoading,
    filters,
    filtersCollapsed,
    filtering,
    reportsEmptyTitle,
    reportsEmptyDescription,
    reports,
    total,
    loading,
    reportsErrorMessage,
    loadReports,
    loadOverview,
    search,
    resetFilters,
    setStatus,
    setGenerationStatus,
    setDeliveryStatus,
    openConfiguration,
    refresh,
    generateReport,
    openReport,
    openPreview,
    requestDelivery,
    canSend,
    canRetry,
    openRow,
  }
}
