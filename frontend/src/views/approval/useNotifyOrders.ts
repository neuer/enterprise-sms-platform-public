import { ElMessage } from "element-plus"
import { computed, onMounted, ref, watch } from "vue"

import { ApiRequestError } from "../../api/client"
import {
  decideNotifyOrder,
  getNotifyOrders,
  type Decision,
  type NotifyGroup,
  type NotifyItem,
} from "../../api/notifyOrders"
import { useLatestRead } from "../../composables/useLatestRead"
import { usePolling } from "../../composables/usePolling"
import {
  isSessionAbortError,
  onSessionClearing,
  useSessionActionGuard,
  useSessionOriginGuard,
} from "../../composables/useSessionGenerationGuard"
import { copyText } from "../../lib/clipboard"
import { useConfirmActions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { formatNumber } from "../../lib/format"
import { DEFAULT_PAGE_SIZE, STATUS_LABELS } from "../../lib/labels"

type Action = Decision["action"]
type ReviewRef = Pick<NotifyItem, "order_no" | "generation" | "plan_digest">
const titles: Record<Action, string> = { approve: "通过并投递", reject: "驳回通知", cancel: "取消通知" }
const outcomes: Record<Action, string> = { approve: "approved", reject: "rejected", cancel: "cancelled" }
const orderPattern = /^[a-z0-9]{32}$/
const attentionStates = ["bridge_commit_unknown", "unknown_pending", "balance_blocked"] as const
export const fallbackNote = "仅当企微明确拒绝且复核通过时，才会使用备用短信。结果未知时不会切换。"

function matchesPlan(ref: ReviewRef, item?: NotifyItem | null): item is NotifyItem {
  return item?.order_no === ref.order_no && item.generation === ref.generation && item.plan_digest === ref.plan_digest
}

/** 在途订单优先提示待处置通道，保留原订单状态供核对。 */
export function notifyAttention(row: NotifyItem) {
  if (row.status !== "queued" && row.status !== "dispatching") return undefined
  return attentionStates.find((state) => row.legs.some((leg) => leg.status === state))
}

export function smsEstimate(row: NotifyItem): string {
  if (!row.sms_segments) return "不含短信"
  const count = formatNumber(row.sms_segments)
  return row.strategy === "fallback" ? `备用短信最多 ${count} 条` : `预计计费 ${count} 条短信`
}

export function useNotifyOrders() {
  const group = ref<NotifyGroup>("pending")
  const number = ref("")
  const applied = ref("")
  const rows = ref<NotifyItem[]>([])
  const selected = ref<NotifyItem | null>(null)
  const attention = computed(() => (selected.value ? notifyAttention(selected.value) : undefined))
  const total = ref(0)
  const page = ref(1)
  const now = ref(Date.now())
  const updated = ref(0)
  const error = ref("")
  const inputError = ref("")
  const pending = ref(false)
  const saving = ref<Action | null>(null)
  const checking = ref<ReviewRef | null>(null)
  const decisionNotice = computed<{ type: "warning" | "info"; text: string } | null>(() => {
    if (!checking.value) return null
    if (pending.value) return { type: "info", text: "提交结果待确认，正在按原单号核对…" }
    const item = rows.value[0]
    const status = matchesPlan(checking.value, item) ? item.approval_status : null
    if (status === "pending") {
      if (item && !item.can_decide && !item.can_cancel && Date.parse(item.expires_at) <= now.value) {
        return { type: "warning", text: "通知有效期已到，正在等待结案。请刷新核对最终状态。" }
      }
      return { type: "warning", text: "原单仍待审批，提交结果尚未确认。请先刷新核对，避免重复操作。" }
    }
    if (status && ["approved", "rejected", "expired", "cancelled"].includes(status)) {
      return { type: "info", text: `已按原单号核对，当前审批状态为“${STATUS_LABELS[status]}”。` }
    }
    return { type: "warning", text: "未能确认原审批结果，请刷新核对原单，避免重复操作。" }
  })
  const drawer = ref(false)
  const disabled = ref(false)
  const confirmation = useSessionActionGuard()
  const actionBusy = computed(() => pending.value || confirmation.pending.value || !!saving.value)
  const capture = useSessionOriginGuard()
  const read = useLatestRead()
  const { confirmAuditedAction } = useConfirmActions()
  const changed = computed(() => number.value.trim() !== applied.value)
  watch(number, (value) => {
    if (!value.trim() || orderPattern.test(value.trim())) inputError.value = ""
  })
  const expired = computed(() => selected.value != null && Date.parse(selected.value.expires_at) <= now.value)
  const outdated = computed(() => selected.value != null && Date.parse(selected.value.auth_expires_at) <= now.value)
  const close = () => {
    confirmation.invalidate()
    drawer.value = false
    selected.value = null
  }
  function open(row: NotifyItem) {
    if (pending.value || saving.value) return
    confirmation.invalidate()
    now.value = Date.now()
    selected.value = row
    drawer.value = true
  }
  async function load(silent = false): Promise<void> {
    if (saving.value || (silent && (pending.value || disabled.value))) return
    const signal = read.start()
    const current = capture()
    if (!silent) pending.value = true
    try {
      const data = await getNotifyOrders(group.value, applied.value, page.value, signal)
      if (signal.aborted || !current()) return
      if (page.value > 1 && data.items.length === 0 && data.total <= (page.value - 1) * DEFAULT_PAGE_SIZE) {
        page.value = Math.max(1, Math.ceil(data.total / DEFAULT_PAGE_SIZE))
        return await load(false)
      }
      error.value = ""
      disabled.value = false
      if (selected.value) {
        const found = data.items.find((x) => x.order_no === selected.value?.order_no)
        if (!found) close()
        else selected.value = found
      }
      rows.value = data.items
      total.value = data.total
      now.value = Date.now()
      updated.value = now.value
    } catch (cause) {
      if (signal.aborted || !current() || isSessionAbortError(cause)) return
      close()
      total.value = 0
      rows.value = []
      updated.value = 0
      disabled.value = cause instanceof ApiRequestError && cause.status === 404
      error.value = disabled.value ? "当前环境未开放通知追踪" : errorText(cause, "通知列表加载失败")
    } finally {
      if (!signal.aborted && current()) pending.value = false
    }
  }
  function search(next: NotifyGroup = group.value) {
    const value = number.value.trim()
    if (value && !orderPattern.test(value)) {
      inputError.value = "请输入完整的 32 位通知单号，仅限小写字母和数字"
      return
    }
    if (saving.value) return
    applyFilter(next, value)
  }
  function applyFilter(next: NotifyGroup, value: string, check: ReviewRef | null = null) {
    checking.value = check
    inputError.value = ""
    number.value = value
    applied.value = value
    group.value = next
    page.value = 1
    close()
    void load()
  }
  function clearNumber() {
    number.value = ""
    search()
  }
  function resetFilters() {
    if (saving.value) return
    applyFilter("pending", "")
  }
  async function copyOrderNo() {
    const value = selected.value?.order_no
    if (!value || !drawer.value) return
    const current = capture()
    const copied = await copyText(value)
    if (!current() || selected.value?.order_no !== value) return
    if (copied) ElMessage.success("通知单号已复制")
    else ElMessage.warning("复制失败，请选中通知单号手动复制")
  }
  async function decide(action: Action) {
    const row = selected.value
    const current = capture()
    if (!row || actionBusy.value || !row.generation) return
    const token = confirmation.begin()
    const fresh = () =>
      current() &&
      confirmation.isCurrent(token) &&
      !pending.value &&
      drawer.value &&
      matchesPlan(row, selected.value) &&
      selected.value.status === "pending_approval" &&
      selected.value.approval_status === "pending" &&
      (action === "cancel" ? selected.value.can_cancel : selected.value.can_decide) &&
      Date.now() < Date.parse(selected.value.expires_at) &&
      (action !== "approve" || Date.now() < Date.parse(selected.value.auth_expires_at))
    try {
      if (!fresh()) return
      const consequence =
        action === "approve"
          ? `将按当前计划投递给 ${formatNumber(row.recipient_cost)} 位收件人。${smsEstimate(row)}。${row.strategy === "fallback" ? fallbackNote : ""}`
          : "未发出的通知将停止投递，草稿占用将释放。"
      const confirmed = await confirmAuditedAction({
        title: titles[action],
        confirmText: titles[action],
        cancelText: action === "cancel" ? "返回详情" : "取消",
        isCurrent: fresh,
        body: `通知单 ${row.order_no}。${consequence}`,
        auditNote: "本次决策、操作人和通知单号将写入审计日志。",
        danger: action !== "approve",
      })
      if (!confirmed || !fresh()) return
    } finally {
      confirmation.finish(token)
    }
    saving.value = action
    checking.value = null
    read.cancel()
    pending.value = false
    let verify = false
    try {
      const receipt = await decideNotifyOrder(row.order_no, {
        action,
        expected_generation: row.generation,
        expected_plan_digest: row.plan_digest,
      })
      if (!current()) return
      verify = !matchesPlan(row, receipt) || receipt.approval_status !== outcomes[action]
      if (!verify) {
        // 精确查单时继续展示原单的最新状态，浏览待审队列时保留原筛选。
        if (group.value === "pending" && applied.value === row.order_no && !changed.value) group.value = "all"
        const label = action === "approve" ? "通知已通过并进入投递" : action === "reject" ? "通知已驳回" : "通知已取消"
        ElMessage.success(`${label} · 本次操作已记入审计`)
      }
    } catch (cause) {
      if (!current()) return
      if (cause instanceof ApiRequestError && [400, 401, 403, 404, 413, 422, 429].includes(cause.status)) {
        ElMessage.error(errorText(cause, "通知决策未获受理"))
      } else {
        verify = true
      }
    } finally {
      if (current()) {
        saving.value = null
        if (verify) {
          // 审批可能已经提交，待审列表里消失不能证明结果。仅重查原单，不重试写入。
          const { order_no, generation, plan_digest } = row
          rows.value = []
          total.value = updated.value = 0
          applyFilter("all", order_no, { order_no, generation, plan_digest })
        } else {
          if (selected.value?.order_no === row.order_no) close()
          void load()
        }
      }
    }
  }
  const refresh = usePolling(() => load(true), { intervalMs: 30000 })
  const tick = usePolling(
    () => {
      now.value = Date.now()
    },
    { intervalMs: 1000 },
  )
  onMounted(() => {
    void load()
    refresh.start()
    tick.start()
  })
  onSessionClearing(
    () => {
      refresh.stop()
      tick.stop()
      read.cancel()
      close()
      rows.value = []
      total.value = 0
      group.value = "pending"
      page.value = 1
      applied.value = ""
      number.value = ""
      inputError.value = ""
      disabled.value = false
      saving.value = null
      checking.value = null
      error.value = ""
      pending.value = false
      updated.value = 0
    },
    { runOnDispose: true },
  )
  return {
    group,
    number,
    applied,
    changed,
    rows,
    selected,
    attention,
    total,
    page,
    updated,
    error,
    inputError,
    pending,
    saving,
    decisionNotice,
    actionBusy,
    drawer,
    expired,
    outdated,
    close,
    open,
    load,
    clearNumber,
    resetFilters,
    copyOrderNo,
    search,
    decide,
  }
}
