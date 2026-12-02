import { ElMessage } from "element-plus"
import { computed, reactive, ref } from "vue"

import { listApps, type ManagedApp } from "../../api/apps"
import {
  listCallbacks,
  recoverFinishedCallback,
  retryCallback,
  type CallbackEvent,
  type CallbackStatus,
  type CallbackTask,
} from "../../api/callbacks"
import { ApiRequestError } from "../../api/client"
import { useLatestRead } from "../../composables/useLatestRead"
import { usePagedList } from "../../composables/usePagedList"
import { isSessionAbortError, onSessionClearing } from "../../composables/useSessionGenerationGuard"
import type { ConfirmAuditedActionOptions } from "../../lib/confirm"
import { errorText } from "../../lib/error"

export interface CallbackWorkspaceOptions {
  confirmAuditedAction: (options: ConfirmAuditedActionOptions) => Promise<boolean>
  captureCurrent: () => () => boolean
  retrySuccessMessage: string
}

const STATUS_META: Record<CallbackStatus, { label: string; type: "warning" | "success" | "danger" | "info" }> = {
  pending: { label: "待投递", type: "info" },
  retrying: { label: "重试中", type: "warning" },
  done: { label: "已完成", type: "success" },
  dead: { label: "终止重试", type: "danger" },
}

export const CALLBACK_STATUS_SEG_OPTIONS = [
  { label: "全部", value: "" as CallbackStatus | "", key: "all" },
  { label: "待投递", value: "pending" as CallbackStatus, key: "pending" },
  { label: "重试中", value: "retrying" as CallbackStatus, key: "retrying" },
  { label: "已完成", value: "done" as CallbackStatus, key: "done" },
  { label: "终止重试", value: "dead" as CallbackStatus, key: "dead" },
]

export const CALLBACK_EVENT_SEG_OPTIONS = [
  { label: "全部", value: "" as CallbackEvent | "", key: "all" },
  { label: "批次终态", value: "batch.finished" as CallbackEvent, key: "batch" },
  { label: "明细报告", value: "message.report" as CallbackEvent, key: "report" },
]

export function callbackEventLabel(value: CallbackTask["event"]): string {
  return value === "batch.finished" ? "批次终态" : "明细报告"
}

export function callbackStatusLabel(value: CallbackStatus): string {
  return STATUS_META[value].label
}

export function callbackStatusType(value: CallbackStatus): "warning" | "success" | "danger" | "info" {
  return STATUS_META[value].type
}

/** 回调任务工作台状态与操作：承载分页检索、应用选项加载、详情抽屉同步与手动重推/补发。 */
export function useCallbackWorkspace(options: CallbackWorkspaceOptions) {
  const { confirmAuditedAction, captureCurrent, retrySuccessMessage } = options

  const deadTotal = ref(0)
  const apps = ref<ManagedApp[]>([])
  const retryingId = ref<number | null>(null)
  const selected = ref<CallbackTask | null>(null)
  const detailOpen = ref(false)
  const filters = reactive({
    status: "" as CallbackStatus | "",
    appId: null as number | null,
    event: "" as CallbackEvent | "",
    batchNo: "",
  })
  const filtersCollapsed = ref(true)

  const filtering = computed(() => Boolean(filters.status || filters.appId || filters.event || filters.batchNo.trim()))

  /** 抽屉选中行随每次重查同步：重推成功或筛选变化导致行离开当前列表时即收起抽屉。 */
  function syncSelected(): void {
    if (!detailOpen.value || !selected.value) return
    const fresh = items.value.find((task) => task.id === selected.value!.id)
    if (fresh) {
      selected.value = fresh
    } else {
      detailOpen.value = false
    }
  }

  const {
    items,
    total,
    page,
    loading,
    errorMessage,
    load,
    search,
    reset: resetFilters,
    cancel: cancelList,
  } = usePagedList({
    fetcher: (page, signal) =>
      listCallbacks(
        {
          status: filters.status,
          appId: filters.appId,
          event: filters.event,
          batchNo: filters.batchNo,
          page,
        },
        signal,
      ),
    errorMessage: "回调任务加载失败",
    onLoaded: (result) => {
      deadTotal.value = result.dead_total
      syncSelected()
    },
    resetFilters: () => {
      filters.status = ""
      filters.appId = null
      filters.event = ""
      filters.batchNo = ""
    },
  })

  const appsRead = useLatestRead()
  async function loadApps(): Promise<void> {
    const signal = appsRead.start()
    try {
      const result = await listApps(signal)
      if (signal.aborted) return
      apps.value = result
    } catch (error) {
      if (signal.aborted || isSessionAbortError(error)) return
      apps.value = []
      ElMessage.warning("应用列表加载失败，筛选可稍后重试")
    }
  }

  /** 状态 / 事件 seg 点选即重查，与用户与角色、黑名单页同一语言。 */
  function setStatus(value: CallbackStatus | ""): void {
    filters.status = value
    search()
  }

  function setEvent(value: CallbackEvent | ""): void {
    filters.event = value
    search()
  }

  function openDetail(item: CallbackTask): void {
    selected.value = item
    detailOpen.value = true
  }

  async function retry(item: CallbackTask): Promise<void> {
    item = { ...item }
    if (retryingId.value !== null) return
    const isCurrent = captureCurrent()
    retryingId.value = item.id
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认手动重推",
          body: `将把 CB-${item.id}（${item.app_name} · ${callbackEventLabel(item.event)}）重置为待投递并清零重试计数，dispatcher 随即按应用当前回调配置重新投递；应用已停用或回调 URL / 密钥已变更时重推将被拒绝。`,
          auditNote: "重推行为、操作人与任务 id 将写入审计日志。",
          confirmText: "重推任务",
        }))
      )
        return
      await retryCallback(item.id)
      if (!isCurrent()) return
      ElMessage.success(retrySuccessMessage)
      await load()
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      ElMessage.error(errorText(error, "手动重推失败"))
      if (error instanceof ApiRequestError && error.status === 409) await load()
    } finally {
      retryingId.value = null
    }
  }

  async function recover(item: CallbackTask): Promise<void> {
    if (retryingId.value !== null) return
    const isCurrent = captureCurrent()
    retryingId.value = item.id
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认补发新事件",
          body: `将按当前批次汇总为 CB-${item.id} 创建一条新的批次终态，使用新的事件 ID。旧事件不会被改写。应用需仍启用且回调配置完整，否则不会创建。`,
          auditNote: "补发行为、操作人与新旧任务 id 将写入审计日志。",
          confirmText: "补发新事件",
        }))
      )
        return
      const result = await recoverFinishedCallback(item.id)
      if (!isCurrent()) return
      ElMessage.success(
        result.created ? "已补发新的批次终态事件 · 本次操作已记入审计" : "该历史事件已经补发过，未再次创建",
      )
      await load()
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      ElMessage.error(errorText(error, "补发新事件失败"))
    } finally {
      retryingId.value = null
    }
  }

  onSessionClearing(
    () => {
      appsRead.cancel()
      cancelList()
      detailOpen.value = false
      selected.value = null
    },
    { runOnDispose: true },
  )

  return {
    deadTotal,
    apps,
    retryingId,
    selected,
    detailOpen,
    filters,
    filtersCollapsed,
    filtering,
    items,
    total,
    page,
    loading,
    errorMessage,
    load,
    search,
    resetFilters,
    loadApps,
    setStatus,
    setEvent,
    openDetail,
    retry,
    recover,
  }
}
