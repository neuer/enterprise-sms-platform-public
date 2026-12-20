import { ElMessage } from "element-plus"
import { computed, ref, type ComputedRef, type Ref } from "vue"

import type { BatchItem } from "../../api/queries"
import { usePolling } from "../../composables/usePolling"
import { isSessionAbortError } from "../../composables/useSessionGenerationGuard"
import { errorText } from "../../lib/error"
import { formatDateTime, shanghaiCivilToApi } from "../../lib/time"
import { bindBatchConflict, type BatchConflictBind } from "./stateConflict"

type ConfirmOptions = {
  isCurrent?: () => boolean
  title: string
  body: string
  auditNote: string
  confirmText?: string
}

/** 批次取消/改期：确认后写请求，409 只刷新权威状态，不自动重试写入。 */
export function useBatchScheduleOps(deps: {
  selected: Ref<BatchItem | null>
  drawer: Ref<boolean>
  canWrite: ComputedRef<boolean>
  captureCurrent: () => () => boolean
  openToken: () => number
  startRead: () => AbortSignal
  getBatch: BatchConflictBind["getBatch"]
  reloadList: () => Promise<void>
  confirmAuditedAction: (options: ConfirmOptions) => Promise<boolean>
  cancelBatch: (batchNo: string) => Promise<unknown>
  rescheduleBatch: (batchNo: string, scheduledAt: string) => Promise<unknown>
}) {
  const detailUnconfirmed = ref(false)
  const detailRefreshPending = ref(false)
  const rescheduleOpen = ref(false)
  const scheduledAt = ref("")
  const rescheduling = ref(false)
  const cancelling = ref(false)
  const conflict = bindBatchConflict({
    token: deps.openToken,
    drawer: deps.drawer,
    selected: deps.selected,
    startRead: deps.startRead,
    rescheduleOpen,
    unconfirmed: detailUnconfirmed,
    pending: detailRefreshPending,
    getBatch: deps.getBatch,
    reloadList: deps.reloadList,
  })
  const nowMs = ref(Date.now())
  const dueAt = computed(() => Date.parse(deps.selected.value?.scheduled_at ?? ""))
  const beforeDue = computed(
    () => deps.drawer.value && deps.selected.value?.status === "scheduled" && dueAt.value > nowMs.value,
  )
  usePolling(
    () => {
      nowMs.value = Date.now()
      return false
    },
    { enabled: beforeDue, immediate: true, intervalMs: 1000 },
  ).start()
  const canScheduleOps = computed(
    () => beforeDue.value && deps.canWrite.value && !detailUnconfirmed.value && !detailRefreshPending.value,
  )
  const newTime = computed(() => shanghaiCivilToApi(scheduledAt.value || ""))
  const scheduleError = computed(() => {
    if (!beforeDue.value) return "原批次已到发送时间，请关闭弹窗并刷新批次详情。"
    if (!newTime.value) return "请选择有效的上海时间。"
    if (Date.parse(newTime.value) <= nowMs.value) return "请选择未来的发送时间。"
    return ""
  })

  function canStart(): boolean {
    nowMs.value = Date.now()
    return canScheduleOps.value && !cancelling.value && !rescheduling.value
  }

  function resetDetailFlags(): void {
    rescheduleOpen.value = false
    scheduledAt.value = ""
    detailUnconfirmed.value = false
    detailRefreshPending.value = false
  }

  /** 确认时重核排期。请求一旦发出，到点本身不会使服务端返回的结果失效。 */
  function captureDetail(target: BatchItem) {
    const batch = target.batch_no
    const original = target.scheduled_at
    const origin = deps.captureCurrent()
    const token = deps.openToken()
    const isCurrent = () =>
      origin() && token === deps.openToken() && deps.drawer.value && deps.selected.value?.batch_no === batch
    const canWrite = () =>
      isCurrent() &&
      deps.selected.value === target &&
      target.scheduled_at === original &&
      canScheduleOps.value &&
      dueAt.value > Date.now()
    return { batch, isCurrent, canWrite }
  }

  async function cancelSelected(): Promise<void> {
    if (!deps.selected.value || !canStart() || rescheduleOpen.value) return
    const { batch, isCurrent, canWrite } = captureDetail(deps.selected.value)
    const canConfirm = () => canWrite() && !rescheduleOpen.value
    cancelling.value = true
    try {
      const confirmed = await deps.confirmAuditedAction({
        isCurrent: canConfirm,
        title: "确认取消",
        body: `取消批次 ${batch}？配额将按规则回补。`,
        auditNote: "取消行为与操作人将写入审计日志。",
        confirmText: "确认取消",
      })
      if (!confirmed || !canConfirm()) return
      await deps.cancelBatch(batch)
      if (!isCurrent()) return
      deps.drawer.value = false
      ElMessage.success("批次已取消 · 本次操作已记入审计")
      await deps.reloadList()
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      if (await conflict.recoverIfConflict(error, batch)) return
      ElMessage.error(errorText(error, "取消失败"))
    } finally {
      cancelling.value = false
    }
  }

  function openReschedule(): void {
    if (!canStart() || rescheduleOpen.value) return
    scheduledAt.value = formatDateTime(deps.selected.value?.scheduled_at, "")
    rescheduleOpen.value = true
  }

  async function saveReschedule(): Promise<void> {
    if (!deps.selected.value || !rescheduleOpen.value || !canStart() || scheduleError.value) return
    const requested = newTime.value
    if (!requested) return
    const { batch, isCurrent, canWrite } = captureDetail(deps.selected.value)
    const canConfirm = () =>
      canWrite() && rescheduleOpen.value && newTime.value === requested && Date.parse(requested) > Date.now()
    rescheduling.value = true
    try {
      const confirmed = await deps.confirmAuditedAction({
        isCurrent: canConfirm,
        title: "确认改期",
        body: `批次 ${batch} 申请改到上海时间 ${formatDateTime(requested)}。已有审批记录的网页批次需要重新审批，营销短信可能顺延至允许发送的时间。`,
        auditNote: "改期行为与操作人将写入审计日志。",
        confirmText: "确认改期",
      })
      if (!confirmed || !canConfirm()) return
      await deps.rescheduleBatch(batch, requested)
      if (!isCurrent()) return
      rescheduleOpen.value = false
      deps.drawer.value = false
      ElMessage.success("批次已改期并重新执行审批判定 · 本次操作已记入审计")
      await deps.reloadList()
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      if (await conflict.recoverIfConflict(error, batch)) return
      ElMessage.error(errorText(error, "改期失败"))
    } finally {
      rescheduling.value = false
    }
  }

  return {
    detailUnconfirmed,
    detailRefreshPending,
    scheduleError,
    canScheduleOps,
    cancelling,
    rescheduling,
    rescheduleOpen,
    scheduledAt,
    resetDetailFlags,
    cancelSelected,
    openReschedule,
    saveReschedule,
    retrySelectedRead: conflict.retry,
  }
}
