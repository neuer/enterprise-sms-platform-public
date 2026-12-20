import { effectScope, nextTick } from "vue"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ApiRequestError } from "../src/api/client"

const sendWebMessage = vi.hoisted(() => vi.fn())
const previewBilling = vi.hoisted(() => vi.fn())

vi.mock("../src/api/webMessages", () => ({
  sendWebMessage,
  previewBilling,
}))
vi.mock("../src/api/signs", () => ({ listSigns: vi.fn(async () => []) }))
vi.mock("../src/api/templates", () => ({ listTemplates: vi.fn(async () => []) }))

import { useSendDraft } from "../src/views/send/useSendDraft"

function mountDraft() {
  const scope = effectScope()
  const draft = scope.run(() => useSendDraft())!
  return { scope, draft }
}

afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe("发送草稿生命周期", () => {
  it.each([
    [400, "INVALID_PARAM", true],
    [422, "TEMPLATE_PARAM_MISMATCH", true],
    [503, "DEPENDENCY_UNAVAILABLE", false],
  ] as const)("预检返回 %i %s 时只拦截当前草稿的确定性校验错误", async (status, code, rejected) => {
    vi.useFakeTimers()
    const { scope, draft } = mountDraft()
    try {
      previewBilling.mockRejectedValueOnce(new ApiRequestError(status, code, "预检请求失败"))
      draft.form.content = "通知"
      draft.form.mobilesText = "1" + "3".repeat(10)
      await nextTick()
      await vi.advanceTimersByTimeAsync(650)
      expect(draft.previewError.value).not.toBe("")
      expect(draft.sendDisabled.value).toBe(rejected)
      if (rejected) {
        await draft.submit()
        expect(sendWebMessage).not.toHaveBeenCalled()
        draft.form.content = "修正后的通知"
        await nextTick()
        expect(draft.sendDisabled.value).toBe(false)
      }
    } finally {
      scope.stop()
    }
  })

  it("首次发送响应未知时，迟到的预检拒绝不妨碍按原幂等键确认", async () => {
    vi.useFakeTimers()
    const { scope, draft } = mountDraft()
    try {
      draft.form.content = "通知"
      draft.form.mobilesText = "1" + "3".repeat(10)
      previewBilling.mockRejectedValueOnce(new ApiRequestError(400, "INVALID_PARAM", "内容不符合当前配置"))
      sendWebMessage.mockRejectedValueOnce(new TypeError("offline")).mockResolvedValueOnce({
        batch_no: "B1",
        idempotent: true,
        status: "queued",
      })
      await nextTick()
      await draft.submit()
      await vi.advanceTimersByTimeAsync(650)
      expect(draft.previewError.value).not.toBe("")
      expect(draft.submissionPhase.value).toBe("response-unknown")
      expect(draft.sendDisabled.value).toBe(false)
      await draft.submit()
      expect(sendWebMessage.mock.calls[1][0]).toEqual(sendWebMessage.mock.calls[0][0])
    } finally {
      scope.stop()
    }
  })

  it("定时跨过当前时刻后禁用发送，提交瞬间再次用当前时间拦截", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-10-25T10:00:00+08:00"))
    const { scope, draft } = mountDraft()
    draft.form.content = "通知"
    draft.form.mobilesText = "13800138000"
    draft.form.scheduleEnabled = true
    draft.form.scheduledAt = "2026-10-25 10:00:02"
    await nextTick()
    expect(draft.scheduleInPast.value).toBe(false)

    vi.setSystemTime(new Date("2026-10-25T10:00:03+08:00"))
    await draft.submit()
    expect(sendWebMessage).not.toHaveBeenCalled()
    expect(draft.errorMessage.value).toContain("未来")

    await vi.advanceTimersByTimeAsync(1000)
    expect(draft.scheduleInPast.value).toBe(true)
    expect(draft.sendDisabled.value).toBe(true)
    scope.stop()
  })
})
