import { computed, effectScope, nextTick, reactive, ref } from "vue"

import type { BillingPreview } from "../src/api/webMessages"
import { afterEach, vi } from "vitest"

const previewBilling = vi.hoisted(() => vi.fn())
vi.mock("../src/api/webMessages", () => ({ previewBilling }))

import { useSendPreview, type SendPreviewForm } from "../src/views/send/useSendPreview"

function harness(content: string) {
  const invalid = ref<string[]>([])
  const count = ref(1)
  const form = reactive<SendPreviewForm & { scheduledAt: string }>({
    category: "notice" as const,
    contentMode: "content" as const,
    content,
    signName: "",
    isTest: false,
    scheduledAt: "",
    consentConfirmed: false,
  })
  const preview = ref<BillingPreview | null>(null)
  const scope = effectScope()
  const api = scope.run(() =>
    useSendPreview({
      form,
      preview,
      contentPayload: () => ({ content: form.content }),
      previewCount: computed(() => count.value),
      recipientsReady: computed(() => count.value > 0 && invalid.value.length === 0),
      contentReady: computed(() => !!form.content),
      renderedTemplate: computed(() => ""),
      scheduledAtValue: computed(() => form.scheduledAt),
      isDisposed: () => false,
    }),
  )!
  return { form, preview, api, scope, invalid, count }
}

const approved = {
  final_length: 2,
  final_content: "原文",
  quota_cost: 1,
  est_segments: 1,
  next_segment_at: 69,
  segment_parts: [{ used: 2, capacity: 70, partial: true }],
  approval_required: true,
  unsubscribe_appended: false,
  deferred_reason: null,
  quota: null,
}

afterEach(() => {
  previewBilling.mockReset()
  vi.useRealTimers()
})

describe("预检请求代际", () => {
  it("号码数量相同，格式变坏时撤下旧计费和审批提示，修复后自动重新预检", async () => {
    vi.useFakeTimers()
    previewBilling.mockResolvedValue(approved)
    const { form, preview, api, invalid, scope } = harness("")
    form.content = "原文"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    expect(api.riskLines.value).toHaveLength(1)
    invalid.value = ["格式错误"]
    await nextTick()
    expect(preview.value).toBeNull()
    expect(api.riskLines.value).toEqual([])
    await vi.advanceTimersByTimeAsync(700)
    expect(previewBilling).toHaveBeenCalledTimes(1)
    invalid.value = []
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    expect(previewBilling).toHaveBeenCalledTimes(2)
    expect(preview.value?.final_content).toBe("原文")
    scope.stop()
  })

  it("在防抖窗口返回相同内容时，不接纳上一次未取消成功的响应", async () => {
    vi.useFakeTimers()
    let finish: (value: unknown) => void = () => undefined
    previewBilling
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve
          }),
      )
      .mockResolvedValueOnce({ ...approved, final_content: "新结果" })
    const { form, preview, api, scope } = harness("")
    form.content = "甲"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    const firstSignal = previewBilling.mock.calls[0][1] as AbortSignal
    form.content = "乙"
    await nextTick()
    form.content = "甲"
    await nextTick()
    finish(approved)
    await vi.advanceTimersByTimeAsync(100)
    expect(preview.value).toBeNull()
    expect(firstSignal.aborted).toBe(true)
    expect(api.previewLoading.value).toBe(false)
    await vi.advanceTimersByTimeAsync(500)
    expect(preview.value?.final_content).toBe("新结果")
    scope.stop()
  })

  it("编辑或预检失败后，不再用上次结果搭配新的号码数显示", async () => {
    vi.useFakeTimers()
    previewBilling.mockResolvedValueOnce(approved).mockRejectedValueOnce(new Error("暂不可用"))
    const { form, preview, api, count, scope } = harness("")
    form.content = "原文"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    expect(preview.value).not.toBeNull()
    count.value = 3
    await nextTick()
    expect(api.previewStale.value).toBe(true)
    expect(api.finalParts.value).toBeNull()
    expect(api.riskLines.value).toEqual([])
    await vi.advanceTimersByTimeAsync(600)
    expect(api.previewError.value).not.toBe("")
    expect(preview.value).toBeNull()
    scope.stop()
  })

  it("选定明确排期时不把此刻营销窗外解释为该批次会自动改期", async () => {
    vi.useFakeTimers()
    previewBilling.mockResolvedValue({ ...approved, approval_required: false, deferred_reason: "market_window" })
    const { form, api, scope } = harness("")
    form.category = "market"
    form.consentConfirmed = true
    form.content = "活动"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    expect(api.riskLines.value.map((row) => row.title)).toContain("当前处于营销时间窗外")
    form.scheduledAt = "2099-07-15T10:00:00+08:00"
    expect(api.riskLines.value.map((row) => row.title)).toEqual(["定时发送"])
    scope.stop()
  })

  it.each([
    { quota_cost: undefined },
    { segment_parts: [null] },
    { segment_parts: [{ capacity: 67, used: 68, partial: true }] },
    { approval_required: "false" },
    { quota: {} },
    { quota: { used: -1, limit: 100, remaining: 101 } },
    { quota: { used: 1, limit: 100, remaining: "99" } },
    { final_content: "" },
    { deferred_reason: true },
  ])("异常预检载荷不得渲染计费或审批信息 %j", async (bad) => {
    vi.useFakeTimers()
    previewBilling.mockResolvedValue({ ...approved, ...bad })
    const { form, preview, api, scope } = harness("")
    form.content = "原文"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    expect(preview.value).toBeNull()
    expect(api.previewError.value).toContain("预检结果不完整")
    expect(api.riskLines.value).toEqual([])
    scope.stop()
  })

  it("A→B→A 时旧取消不覆盖新的相同内容", async () => {
    vi.useFakeTimers()
    let rejectFirst: (error: unknown) => void = () => undefined
    previewBilling
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectFirst = reject
          }),
      )
      .mockResolvedValueOnce({
        ...approved,
        final_content: "A2",
        unsubscribe_appended: false,
        approval_required: false,
        deferred_reason: null,
      })
    const { form, preview, api, scope } = harness("")
    form.content = "A"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    form.content = "B"
    await nextTick()
    form.content = "A"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    rejectFirst(new DOMException("aborted", "AbortError"))
    await Promise.resolve()
    expect(api.previewError.value).toBe("")
    expect(preview.value?.final_content).toBe("A2")
    scope.stop()
    vi.useRealTimers()
  })
})
