import { ElMessage } from "element-plus"
import { computed, onMounted, ref } from "vue"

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
  useSessionOriginGuard,
} from "../../composables/useSessionGenerationGuard"
import { useConfirmActions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { DEFAULT_PAGE_SIZE } from "../../lib/labels"

type Action = Decision["action"]
const titles: Record<Action, string> = { approve: "通过并投递", reject: "驳回通知", cancel: "取消通知" }

export function useNotifyOrders() {
  const group = ref<NotifyGroup>("pending")
  const number = ref("")
  const applied = ref("")
  const rows = ref<NotifyItem[]>([])
  const selected = ref<NotifyItem | null>(null)
  const total = ref(0)
  const page = ref(1)
  const now = ref(Date.now())
  const updated = ref(0)
  const error = ref("")
  const inputError = ref("")
  const pending = ref(false)
  const saving = ref<Action | null>(null)
  const drawer = ref(false)
  const disabled = ref(false)
  const capture = useSessionOriginGuard()
  const read = useLatestRead()
  const { confirmAuditedAction } = useConfirmActions()
  const changed = computed(() => number.value.trim() !== applied.value)
  const expired = computed(() => selected.value != null && Date.parse(selected.value.expires_at) <= now.value)
  const outdated = computed(() => selected.value != null && Date.parse(selected.value.auth_expires_at) <= now.value)
  const close = () => {
    drawer.value = false
    selected.value = null
  }
  function open(row: NotifyItem) {
    if (saving.value) return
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
      updated.value = Date.now()
    } catch (cause) {
      if (signal.aborted || !current() || isSessionAbortError(cause)) return
      close()
      total.value = 0
      rows.value = []
      disabled.value = cause instanceof ApiRequestError && cause.status === 404
      error.value = disabled.value ? "当前环境未开放通知追踪" : errorText(cause, "通知列表加载失败")
    } finally {
      if (!signal.aborted && current()) pending.value = false
    }
  }
  function search(next: NotifyGroup = group.value) {
    const value = number.value.trim()
    if (value && !/^[a-z0-9]{32}$/.test(value)) {
      inputError.value = "请输入完整的 32 位通知单号"
      return
    }
    if (saving.value) return
    inputError.value = ""
    applied.value = value
    group.value = next
    page.value = 1
    close()
    void load()
  }
  async function decide(action: Action) {
    const row = selected.value
    const current = capture()
    if (!row || saving.value || !row.generation) return
    const fresh = () =>
      current() &&
      drawer.value &&
      selected.value?.order_no === row.order_no &&
      selected.value.generation === row.generation &&
      selected.value.plan_digest === row.plan_digest &&
      selected.value.approval_status === "pending" &&
      (action === "cancel" ? selected.value.can_cancel : selected.value.can_decide) &&
      Date.now() < Date.parse(row.expires_at) &&
      (action !== "approve" || Date.now() < Date.parse(row.auth_expires_at))
    if (!fresh()) return
    const consequence =
      action === "approve"
        ? `将按已确认的计划开始投递。${row.sms_segments ? `预计最多计费 ${row.sms_segments} 条短信。` : "不包含短信费用。"}`
        : "未发出的通知将停止投递，草稿占用将释放。"
    const confirmed = await confirmAuditedAction({
      title: titles[action],
      confirmText: titles[action],
      isCurrent: fresh,
      body: `通知单 ${row.order_no}。${consequence}`,
      auditNote: "本次决策、操作人和通知单号将写入审计日志。",
      danger: action !== "approve",
    })
    if (!confirmed || !fresh() || saving.value) return
    saving.value = action
    read.cancel()
    pending.value = false
    try {
      await decideNotifyOrder(row.order_no, {
        action,
        expected_generation: row.generation,
        expected_plan_digest: row.plan_digest,
      })
      if (!current()) return
      ElMessage.success("通知决策已提交，操作已记入审计")
    } catch (cause) {
      if (!current() || isSessionAbortError(cause)) return
      ElMessage.error(errorText(cause, "未能确认决策结果，请刷新核实后再操作"))
    } finally {
      if (current()) {
        saving.value = null
        if (selected.value?.order_no === row.order_no) close()
        void load()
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
      applied.value = ""
      number.value = ""
      saving.value = null
      error.value = ""
      pending.value = false
      updated.value = 0
    },
    { runOnDispose: true },
  )
  return {
    group,
    number,
    changed,
    rows,
    selected,
    total,
    page,
    updated,
    error,
    inputError,
    pending,
    saving,
    drawer,
    expired,
    outdated,
    close,
    open,
    load,
    search,
    decide,
  }
}
