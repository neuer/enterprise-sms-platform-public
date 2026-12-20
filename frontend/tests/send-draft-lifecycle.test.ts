import { effectScope, nextTick } from "vue"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ApiRequestError } from "../src/api/client"

const downloadImportInvalidFile = vi.hoisted(() => vi.fn())
const sendWebMessage = vi.hoisted(() => vi.fn())
const previewBilling = vi.hoisted(() => vi.fn())
const saveBlob = vi.hoisted(() => vi.fn())

vi.mock("../src/api/webMessages", () => ({
  downloadImportInvalidFile,
  sendWebMessage,
  uploadPhones: vi.fn(),
  previewBilling,
}))
vi.mock("../src/api/signs", () => ({ listSigns: vi.fn(async () => []) }))
vi.mock("../src/api/templates", () => ({ listTemplates: vi.fn(async () => []) }))
vi.mock("../src/lib/download", () => ({ saveBlob }))

import { useSendDraft } from "../src/views/send/useSendDraft"

function imported(importId: string) {
  return {
    import_id: importId,
    valid: 1,
    invalid: 1,
    duplicate: 0,
    blacklisted: 0,
    invalid_download_url: `/api/v1/web/messages/import/${importId}/invalid-file`,
    expires_at: "2026-10-26T08:00:00+08:00",
    status: "ready" as const,
    error: null,
  }
}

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
    [422, "CONSENT_REQUIRED", true],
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
    draft.form.scheduledAt = "2026-10-25T10:00:02+08:00"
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

  it("时钟轮询暂停时，首次提交仍会按导入包的到期时刻拦截", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-10-26T07:59:59+08:00"))
    const { scope, draft } = mountDraft()
    draft.form.source = "import"
    draft.form.content = "合成内容"
    draft.imported.value = imported("imp-a")
    draft.importState.value = "ready"
    await nextTick()
    expect(draft.sendDisabled.value).toBe(false)
    vi.setSystemTime(new Date(draft.imported.value.expires_at))
    await draft.submit()
    expect(sendWebMessage).not.toHaveBeenCalled()
    expect(draft.sendDisabled.value).toBe(true)
    expect(draft.importExpired.value).toBe(true)
    scope.stop()
  })

  it("导入包到期后仍可用原提交快照确认响应未知的批次", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-10-26T07:59:59+08:00"))
    const { scope, draft } = mountDraft()
    draft.form.source = "import"
    draft.form.content = "合成内容"
    draft.imported.value = imported("imp-a")
    draft.importState.value = "ready"
    sendWebMessage.mockRejectedValueOnce(new TypeError("offline")).mockResolvedValueOnce({
      batch_no: "B1",
      idempotent: true,
      status: "queued",
    })
    await draft.submit()
    expect(draft.submissionPhase.value).toBe("response-unknown")
    await vi.advanceTimersByTimeAsync(1500)
    expect(draft.importExpired.value).toBe(true)
    expect(draft.sendDisabled.value).toBe(false)
    await draft.submit()
    expect(sendWebMessage.mock.calls[1][0]).toEqual(sendWebMessage.mock.calls[0][0])
    expect(draft.submittedSummary.value).toContain("历史批次")
    scope.stop()
  })

  it("已消费导入包在实质编辑后不能再作为新批次提交", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-10-25T10:00:00+08:00"))
    const { scope, draft } = mountDraft()
    draft.form.source = "import"
    draft.form.content = "内容A"
    draft.imported.value = imported("imp-a")
    draft.importState.value = "ready"
    sendWebMessage.mockResolvedValue({
      batch_no: "B1",
      status: "scheduled",
      idempotent: false,
      scheduled_at: "2026-10-26T09:00:00+08:00",
      accepted_count: 1,
      rejected_count: 0,
      approval_required: false,
    })
    await draft.submit()
    expect(sendWebMessage).toHaveBeenCalledTimes(1)
    expect(draft.submittedSummary.value).toContain("2026-10-26")

    draft.form.content = "内容B"
    draft.form.scheduledAt = "2026-10-27T09:00:00+08:00"
    await nextTick()
    expect(draft.imported.value).toBeNull()
    expect(draft.consumedImportNotice.value).toContain("重新上传")
    await draft.submit()
    expect(sendWebMessage).toHaveBeenCalledTimes(1)
    scope.stop()
  })

  it("剔除清单的迟到响应在重置后不写文件也不报内部错误", async () => {
    let release: (value: Blob) => void = () => undefined
    downloadImportInvalidFile.mockImplementation(
      () =>
        new Promise((resolve) => {
          release = resolve
        }),
    )
    const { scope, draft } = mountDraft()
    draft.imported.value = imported("imp-a")
    const pending = draft.downloadInvalidFile()
    draft.resetImport()
    release(new Blob(["mask"]))
    await pending
    expect(saveBlob).not.toHaveBeenCalled()
    expect(draft.errorMessage.value).toBe("")
    scope.stop()
  })
})
