import { computed, ref, watch, type ComputedRef, type Ref } from "vue"

import { ApiRequestError } from "../../api/client"
import { previewBilling, type BillingPreview } from "../../api/webMessages"
import type { FinalContentParts, RiskLine } from "../../components/SendPrecheckCards.vue"
import { isSessionAbortError, useSessionOriginGuard } from "../../composables/useSessionGenerationGuard"
import { errorText } from "../../lib/error"

/** 预检依赖的发送表单字段；与页面 form 同一 reactive 对象，只读。 */
export interface SendPreviewForm {
  signName: string
}

export interface SendPreviewOptions {
  form: SendPreviewForm
  /** 跨组件共享的预检结果；重置草稿时由调用方直接置空。 */
  preview: Ref<BillingPreview | null>
  contentPayload: () => { content: string } | { template_id: number; template_params: string[] }
  previewCount: ComputedRef<number>
  recipientsReady: ComputedRef<boolean>
  contentReady: ComputedRef<boolean>
  scheduledAtValue: ComputedRef<string>
  isDisposed: () => boolean
}

/**
 * 人工发送自动预检：表单关键字段 600ms 防抖触发，竞态以指纹裁决，过期显式标记；
 * 同时派生最终内容构成与风险合规行。每次调用新建状态，不在模块级持有任何草稿。
 */
export function useSendPreview(options: SendPreviewOptions) {
  const { form, preview, contentPayload, previewCount, recipientsReady, contentReady } = options
  const { scheduledAtValue, isDisposed } = options
  const captureOrigin = useSessionOriginGuard()
  const previewLoading = ref(false)
  const previewError = ref("")
  const previewRejected = ref(false)

  const previewKey = computed(() =>
    JSON.stringify({
      ...contentPayload(),
      signName: form.signName,
      count: previewCount.value,
    }),
  )
  const previewStale = ref(false)
  let previewTimer: number | undefined
  // 预检请求真实取消：代际区分内容相同的两次请求，避免 A→B→A 把旧取消当成当前结果。
  let previewAbort: AbortController | undefined
  let previewGeneration = 0

  const previewReady = computed(() => contentReady.value && recipientsReady.value)

  function isValidPreview(value: BillingPreview | null): value is BillingPreview {
    const nonnegative = (n: number) => Number.isSafeInteger(n) && n >= 0
    const positive = (n: number) => Number.isSafeInteger(n) && n > 0
    const quota = value?.quota
    return (
      !!value &&
      positive(value.final_length) &&
      positive(value.est_segments) &&
      positive(value.quota_cost) &&
      positive(value.next_segment_at) &&
      typeof value.approval_required === "boolean" &&
      typeof value.final_content === "string" &&
      value.final_content.length > 0 &&
      Array.isArray(value.segment_parts) &&
      value.segment_parts.length === value.est_segments &&
      value.segment_parts.every(
        (part) =>
          part &&
          positive(part.capacity) &&
          positive(part.used) &&
          part.used <= part.capacity &&
          typeof part.partial === "boolean",
      ) &&
      (quota == null ||
        (nonnegative(quota.limit) &&
          nonnegative(quota.used) &&
          (quota.remaining === null || nonnegative(quota.remaining))))
    )
  }

  function isCurrentPreview(generation: number, controller: AbortController, key: string): boolean {
    return (
      !isDisposed() &&
      generation === previewGeneration &&
      previewAbort === controller &&
      !controller.signal.aborted &&
      previewReady.value &&
      key === previewKey.value
    )
  }

  function retirePreview(): void {
    previewGeneration += 1
    previewAbort?.abort()
    previewAbort = undefined
  }

  async function runPreview(key: string): Promise<void> {
    const isCurrent = captureOrigin()
    const generation = ++previewGeneration
    previewAbort?.abort()
    const controller = new AbortController()
    previewAbort = controller
    previewLoading.value = true
    previewError.value = ""
    try {
      const result = await previewBilling(
        {
          category: "notice",
          ...contentPayload(),
          sign_name: form.signName || undefined,
          accepted_count: previewCount.value,
        },
        controller.signal,
      )
      if (!isCurrentPreview(generation, controller, key) || !isCurrent()) return
      if (isValidPreview(result)) {
        preview.value = result
        previewRejected.value = false
      } else previewError.value = "预检结果不完整"
    } catch (error) {
      if (!isCurrentPreview(generation, controller, key) || !isCurrent() || isSessionAbortError(error)) return
      // 只拦截与发送共用的明确校验拒绝。重试中的网络异常不能推翻上次拒绝。
      if (
        error instanceof ApiRequestError &&
        ((error.status === 400 && error.code === "INVALID_PARAM") ||
          (error.status === 422 && error.code === "TEMPLATE_PARAM_MISMATCH"))
      ) {
        previewRejected.value = true
      }
      previewError.value = errorText(error, "预检失败")
    } finally {
      if (isCurrentPreview(generation, controller, key)) {
        previewLoading.value = false
        previewStale.value = false
      }
    }
  }

  // 就绪性可能在人数不变时变化。先取消并撤下上次结果，不能把旧计费与新人数组合。
  watch([previewKey, previewReady], ([key, ready]) => {
    clearPreviewTimer()
    abortPreview()
    previewStale.value = ready && (preview.value !== null || previewStale.value)
    preview.value = null
    if (!ready || isDisposed()) return
    previewTimer = window.setTimeout(() => {
      if (!isDisposed() && previewReady.value && key === previewKey.value) void runPreview(key)
    }, 600)
  })

  function retryPreview(): void {
    if (isDisposed() || !previewReady.value || !previewError.value || previewLoading.value) return
    clearPreviewTimer()
    void runPreview(previewKey.value)
  }

  // 最终内容按构成拆分：签名 + 正文；对不上时整体平铺，不伪造高亮。
  const finalParts = computed<FinalContentParts | null>(() => {
    const current = preview.value
    if (!current) return null
    const text = current.final_content
    let sign = ""
    if (form.signName.trim()) {
      const raw = form.signName.trim()
      const formatted = raw.startsWith("【") && raw.endsWith("】") ? raw : `【${raw}】`
      if (text.startsWith(formatted)) sign = formatted
    }
    return { sign, body: text.slice(sign.length) }
  })

  // ── 风险与合规行 ──
  const riskLines = computed<RiskLine[]>(() => {
    const lines: RiskLine[] = []
    if (preview.value?.approval_required) {
      lines.push({
        tone: "warn",
        title: "达到通知审批阈值",
        desc: scheduledAtValue.value
          ? "审批通过后按预约时间发送，驳回后自动回补配额。"
          : "审批通过后进入发送队列，驳回后自动回补配额。",
      })
    }
    if (scheduledAtValue.value) {
      lines.push({
        tone: "info",
        title: "定时发送",
        desc: "到点前可在批次列表改期或取消。",
      })
    }
    return lines
  })

  /** 卸载或会话清理时取消在途预检请求，并作废其代际。 */
  function abortPreview(): void {
    retirePreview()
    previewLoading.value = false
    previewError.value = ""
    previewRejected.value = false
  }

  /** 卸载时清除待触发的防抖定时器。 */
  function clearPreviewTimer(): void {
    window.clearTimeout(previewTimer)
  }

  return {
    previewLoading,
    previewError,
    previewRejected,
    previewStale,
    finalParts,
    riskLines,
    abortPreview,
    clearPreviewTimer,
    retryPreview,
  }
}
