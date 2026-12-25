import { ElMessage } from "element-plus"
import { computed, ref } from "vue"

import {
  decideApproval,
  getApproval,
  listApprovals,
  type ApprovalAction,
  type ApprovalCounts,
  type ApprovalDetail,
  type ApprovalListItem,
  type ApprovalSort,
  type ApprovalStatus,
} from "../../api/approvals"
import { ApiRequestError } from "../../api/client"
import type { ApprovalCategory as Category } from "../../api/approvals"
import { useLatestRead } from "../../composables/useLatestRead"
import { usePagedList } from "../../composables/usePagedList"
import { usePolling } from "../../composables/usePolling"
import {
  isSessionAbortError,
  onSessionClearing,
  useSessionOriginGuard,
} from "../../composables/useSessionGenerationGuard"
import {
  APPROVAL_REASON_MAX,
  REVIEW_STALE_TEXT,
  approvalWindow,
  captureReview,
  formatSchedule,
  laneLabel,
  outcomeText,
  previewDecision,
  reviewDrifted,
  type ApprovalReview,
} from "../../lib/approvalReview"
import { exceedsCodePoints } from "../../lib/codePoints"
import { useConfirmActions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { DEFAULT_PAGE_SIZE } from "../../lib/labels"
import { formatDurationHms } from "../../lib/time"
import { useApprovalBadgeStore } from "../../stores/approvalBadge"
import { useSessionStore } from "../../stores/session"

// 与 stores/approvalBadge.ts:7 的角标轮询间隔同值（30s）；调整需双向同步两处。
const POLL_INTERVAL_MS = 30_000
const TICK_INTERVAL_MS = 1_000

/** 审批工作台状态与操作：承载分页筛选、按需解密详情、审阅漂移检测、决策提交与轮询。 */
export function useApprovalWorkspace(fetchApprovalDetail: typeof getApproval = getApproval) {
  const session = useSessionStore()
  const approvalBadge = useApprovalBadgeStore()
  const { confirmAuditedAction } = useConfirmActions()
  const captureOrigin = useSessionOriginGuard()

  const status = ref<ApprovalStatus>("pending")
  const category = ref<Category | "">("")
  const dept = ref("")
  const q = ref("")
  const sort = ref<ApprovalSort>("expires_asc")
  const counts = ref<ApprovalCounts>({
    pending: 0,
    approved: 0,
    rejected: 0,
    expired: 0,
    pending_urgent: 0,
  })
  const decidingId = ref<number | null>(null)
  const now = ref(Date.now())

  const drawerOpen = ref(false)
  const selected = ref<ApprovalListItem | null>(null)
  const detail = ref<ApprovalDetail | null>(null)
  const detailLoading = ref(false)
  const review = ref<ApprovalReview | null>(null)
  const reviewStale = ref(false)
  const decisionReason = ref("")
  const lastUpdatedAt = ref<string | null>(null)

  const canApprove = computed(() => session.canApprove)
  const decisionReasonTrimmed = computed(() => decisionReason.value.trim())
  const selectedWindow = computed(() => selected.value && approvalWindow(selected.value, now.value))

  const canDecideSelected = computed(
    () =>
      canApprove.value &&
      selected.value !== null &&
      review.value !== null &&
      selectedWindow.value?.open === true &&
      selected.value.applicant_account_id != null &&
      selected.value.applicant_account_id !== session.accountId,
  )

  const selectedCountdown = computed(() => {
    if (!selected.value?.expires_at || selected.value.status !== "pending") return null
    const remaining = selectedWindow.value?.remaining
    if (remaining === undefined || Number.isNaN(remaining)) return null
    if (remaining <= 0) return "已截止"
    return formatDurationHms(remaining)
  })

  const detailRead = useLatestRead()
  let detailToken = 0
  let listEpoch = 0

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
    fetcher: (currentPage, signal) => {
      listEpoch = approvalBadge.epoch
      return listApprovals(
        {
          status: status.value,
          page: currentPage,
          size: DEFAULT_PAGE_SIZE,
          category: category.value || undefined,
          dept: dept.value,
          q: q.value,
          sort: sort.value,
        },
        signal,
      )
    },
    errorMessage: "审批列表加载失败",
    onLoaded: (result) => {
      counts.value = result.counts
      approvalBadge.syncFromList(
        result.counts.pending,
        { category: category.value, dept: dept.value, q: q.value },
        listEpoch,
      )
      lastUpdatedAt.value = new Date().toISOString()
      if (review.value && reviewDrifted(review.value, result.items)) reviewStale.value = true
    },
    /** 清空状态/类别/部门/申请人筛选；排序随状态位回到 pending 默认的临期优先。 */
    resetFilters: () => {
      status.value = "pending"
      category.value = ""
      dept.value = ""
      q.value = ""
      sort.value = "expires_asc"
    },
  })

  function onStatusChange(value: string | number): void {
    const next = String(value) as ApprovalStatus
    status.value = next
    sort.value = next === "pending" ? "expires_asc" : "decided_desc"
    search()
  }

  async function showDetail(item: ApprovalListItem): Promise<void> {
    selected.value = item
    detail.value = null
    review.value = null
    reviewStale.value = false
    decisionReason.value = ""
    drawerOpen.value = true
    const token = ++detailToken
    const snapshot = captureReview(item)
    const signal = detailRead.start()
    const isCurrent = captureOrigin()
    detailLoading.value = true
    try {
      const result = await fetchApprovalDetail(item.id, signal)
      if (signal.aborted || token !== detailToken || !isCurrent()) return
      if (!result || reviewDrifted(snapshot, [result]) || reviewDrifted(snapshot, items.value)) {
        closeDrawer()
        onStaleReview(item)
        return
      }
      detail.value = result
      review.value = snapshot
    } catch (error) {
      if (signal.aborted || token !== detailToken || !isCurrent() || isSessionAbortError(error)) return
      closeDrawer()
      if (error instanceof ApiRequestError && error.status === 409) {
        ElMessage.warning("该审批单已被处理或状态已变化，列表已刷新")
      } else if (error instanceof ApiRequestError && error.status === 404) {
        ElMessage.warning("该审批单已不存在，列表已刷新")
      } else {
        ElMessage.error(errorText(error, "审批详情加载失败，请稍后重试"))
      }
      void load({ silent: true })
    } finally {
      if (token === detailToken) detailLoading.value = false
    }
  }

  function closeDrawer(): void {
    detailRead.cancel()
    drawerOpen.value = false
    detailLoading.value = false
    selected.value = null
    detail.value = null
    review.value = null
    reviewStale.value = false
    decisionReason.value = ""
    detailToken += 1
  }

  async function submitDecision(
    id: number,
    action: ApprovalAction,
    reason: string | undefined,
    expectedGeneration: number,
  ): Promise<void> {
    if (decidingId.value !== null) return
    const target = items.value.find((item) => item.id === id)
    if (
      !canApprove.value ||
      !target ||
      target.generation !== expectedGeneration ||
      !approvalWindow(target, Date.now()).open ||
      target.applicant_account_id == null ||
      target.applicant_account_id === session.accountId
    )
      return
    const isCurrent = captureOrigin()
    const closeMatchingDrawer = () => {
      if (selected.value?.id === id && selected.value.generation === expectedGeneration) closeDrawer()
    }
    decidingId.value = id
    try {
      const outcome = await decideApproval(id, action, expectedGeneration, reason)
      if (!isCurrent()) return
      if (action === "approve") {
        ElMessage.success(`审批已通过，${outcomeText(outcome, laneLabel(target.category))} · 本次操作已记入审计`)
      } else {
        ElMessage.success("审批已驳回，配额将由服务端幂等回补 · 本次操作已记入审计")
      }
      closeMatchingDrawer()
      await load({ silent: true })
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      if (error instanceof ApiRequestError && error.status === 409) {
        ElMessage.warning("该审批单已被处理或状态已变化，列表已刷新")
        closeMatchingDrawer()
        await load({ silent: true })
      } else if (error instanceof ApiRequestError && error.status === 403) {
        ElMessage.error(error.message || "不能审批本人提交的审批单")
      } else {
        ElMessage.error(errorText(error, "审批操作失败，请稍后重试"))
      }
    } finally {
      if (isCurrent()) decidingId.value = null
    }
  }

  function onQuick(item: ApprovalListItem, action: ApprovalAction, reason?: string): void {
    void submitDecision(item.id, action, reason, item.generation)
  }

  function onStaleReview(item: ApprovalListItem): void {
    if (selected.value?.id === item.id) reviewStale.value = true
    ElMessage.warning(REVIEW_STALE_TEXT)
    void load({ silent: true })
  }

  async function submitDrawerDecision(action: ApprovalAction): Promise<void> {
    const target = selected.value
    const snapshot = review.value
    if (!target || !snapshot || reviewStale.value || !canDecideSelected.value || decidingId.value !== null) return
    const reason = decisionReasonTrimmed.value
    if (action === "reject" && !reason) return
    if (exceedsCodePoints(reason, APPROVAL_REASON_MAX)) return
    if (
      !(await confirmAuditedAction({
        isCurrent: () =>
          selected.value === target &&
          canDecideSelected.value &&
          !reviewStale.value &&
          review.value === snapshot &&
          decisionReasonTrimmed.value === reason,
        title: action === "approve" ? "确认通过" : "确认驳回",
        body:
          action === "approve"
            ? `通过批次 ${target.batch_no}？${previewDecision(target, formatSchedule(snapshot.scheduledAt))}。`
            : `驳回批次 ${target.batch_no}？配额将由服务端幂等回补。`,
        auditNote: "审批决策与操作人将写入审计日志。",
        confirmText: action === "approve" ? "确认通过" : "确认驳回",
        danger: action === "reject",
      }))
    )
      return
    await submitDecision(target.id, action, reason || undefined, snapshot.generation)
  }

  const tickActive = computed(() => {
    if (status.value === "pending" && items.value.some((item) => item.expires_at !== null)) return true
    return Boolean(selected.value && selected.value.status === "pending" && selected.value.expires_at !== null)
  })

  const listPolling = usePolling(() => load({ silent: true }), { intervalMs: POLL_INTERVAL_MS })
  const tickPolling = usePolling(
    () => {
      now.value = Date.now()
    },
    { intervalMs: TICK_INTERVAL_MS, immediate: true, enabled: tickActive },
  )

  function startWorkspace(): void {
    void load()
    listPolling.start()
    tickPolling.start()
  }

  onSessionClearing(
    () => {
      cancelList()
      decidingId.value = null
      closeDrawer()
      items.value = []
      total.value = 0
      errorMessage.value = ""
    },
    { runOnDispose: true },
  )

  return {
    session,
    status,
    category,
    dept,
    q,
    sort,
    counts,
    decidingId,
    now,
    drawerOpen,
    selected,
    detail,
    detailLoading,
    decisionReason,
    decisionReasonTrimmed,
    canDecideSelected,
    selectedCountdown,
    lastUpdatedAt,
    review,
    reviewStale,
    items,
    total,
    page,
    loading,
    errorMessage,
    load,
    search,
    resetFilters,
    onStatusChange,
    showDetail,
    closeDrawer,
    onQuick,
    onStaleReview,
    submitDrawerDecision,
    startWorkspace,
  }
}
