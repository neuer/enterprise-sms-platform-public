import { afterEach, expect, it, vi } from "vitest"

import { ApiRequestError } from "../src/api/client"
import { uploadPhones } from "../src/api/webMessages"

const importId = "c0a80101-0000-4000-8000-000000000201"

function failedImport(error: string) {
  return {
    import_id: importId,
    valid: 0,
    invalid: 0,
    duplicate: 0,
    blacklisted: 0,
    invalid_download_url: null,
    expires_at: "2026-10-24T09:00:00+08:00",
    status: "failed",
    error,
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

const ready = { ...failedImport(""), valid: 2, error: null, status: "ready" }
const otherId = "c0a80101-0000-4000-8000-000000000002"

it.each([
  { status: "cancelled" },
  { import_id: "" },
  { import_id: [importId] },
  { error: "IMPORT_PARSE_FAILED" },
  { valid: -1 },
  { blacklisted: false },
  { invalid: 0.1 },
  { duplicate: null },
  { expires_at: "bad" },
  { expires_at: [ready.expires_at] },
  { expires_at: "2026-10-24T09:00:00" },
  { invalid_download_url: `/api/v1/web/messages/import/${otherId}/invalid-file` },
])("不把异常导入结果变成可提交的号码包 %j", async (override) => {
  const fetch = vi.fn(async () => Response.json({ ...ready, ...override }))
  vi.stubGlobal("fetch", fetch)
  await expect(uploadPhones(new File(["x"], "numbers.csv"))).rejects.toMatchObject({
    code: "IMPORT_RESPONSE_INVALID",
  })
  expect(fetch).toHaveBeenCalledTimes(1)
})

it.each(["processing", "ready"])("轮询 %s 响应必须仍属于最初登记的任务", async (status) => {
  vi.useFakeTimers()
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ ...ready, status: "pending" }, { status: 202 }))
    .mockResolvedValueOnce(Response.json({ ...ready, import_id: otherId, status }))
    .mockResolvedValueOnce(Response.json({ ...ready, import_id: otherId }))
  vi.stubGlobal("fetch", fetch)
  const checked = expect(uploadPhones(new File(["x"], "numbers.csv"))).rejects.toMatchObject({
    code: "IMPORT_RESPONSE_INVALID",
  })
  await vi.advanceTimersByTimeAsync(1000)
  await checked
  expect(fetch).toHaveBeenCalledTimes(2)
  expect(fetch.mock.calls[1][0]).toBe(`/api/v1/web/messages/import/${importId}`)
})

it("导入失败把机器码留在 code，界面文案不再是原始枚举", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(failedImport("IMPORT_TOO_LARGE")), { status: 200 })),
  )
  try {
    await uploadPhones(new File(["13800000000\n"], "numbers.csv", { type: "text/csv" }))
    expect.unreachable()
  } catch (error) {
    expect(error).toBeInstanceOf(ApiRequestError)
    const failed = error as ApiRequestError
    expect(failed.code).toBe("IMPORT_TOO_LARGE")
    expect(failed.message).toContain("文件大小或号码行数超过上限")
    expect(failed.message).not.toContain("IMPORT_TOO_LARGE")
  }
})

it("未知导入错误不回显原始载荷", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify(failedImport("Traceback (most recent call last): secret")), { status: 200 }),
    ),
  )
  await expect(uploadPhones(new File(["x"], "numbers.csv", { type: "text/csv" }))).rejects.toMatchObject({
    message: "号码文件处理失败，请重新上传或稍后再试。",
  })
})
