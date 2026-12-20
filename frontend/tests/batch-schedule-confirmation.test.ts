import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { computed, effectScope, ref, shallowRef, type EffectScope } from "vue"

import type { BatchItem } from "../src/api/queries"
import { useBatchScheduleOps } from "../src/views/batch/useBatchScheduleOps"

let scope: EffectScope
beforeEach(() => {
  scope = effectScope()
  vi.useFakeTimers()
  vi.setSystemTime(new Date("2026-10-10T10:00:00+08:00"))
})
afterEach(() => {
  scope.stop()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

function setup() {
  const selected = shallowRef({
    batch_no: "BATCH-ORIGINAL",
    status: "scheduled",
    scheduled_at: "2026-10-11T03:00:00Z",
  } as BatchItem)
  const drawer = ref(true)
  const canWrite = ref(true)
  let token = 1
  let release!: (result: boolean) => void
  const pending = new Promise<boolean>((resolve) => {
    release = resolve
  })
  const confirm = vi.fn((_options: { body: string }) => pending)
  const cancel = vi.fn(async () => {})
  const reschedule = vi.fn(async () => {})
  const reload = vi.fn(async () => {})
  const ops = scope.run(() =>
    useBatchScheduleOps({
      selected,
      drawer,
      canWrite: computed(() => canWrite.value),
      captureCurrent: () => () => true,
      openToken: () => token,
      startRead: () => new AbortController().signal,
      getBatch: async () => selected.value,
      reloadList: reload,
      confirmAuditedAction: confirm,
      cancelBatch: cancel,
      rescheduleBatch: reschedule,
    }),
  )!
  return { ...ops, selected, drawer, canWrite, newDetail: () => ++token, confirm, release, cancel, reschedule, reload }
}

it("改期确认绑定上海钟面时间，确认期间连续点击只发一次", async () => {
  const ops = setup()
  ops.openReschedule()
  expect(ops.scheduledAt.value).toBe("2026-10-11 11:00:00")
  ops.scheduledAt.value = "2026-10-12 17:08:43"
  const pending = [ops.saveReschedule(), ops.saveReschedule(), ops.cancelSelected()]
  expect(ops.rescheduling.value).toBe(true)
  expect(ops.confirm).toHaveBeenCalledTimes(1)
  expect(ops.confirm.mock.calls[0]?.[0].body).toContain("2026-10-12 17:08:43")
  expect(ops.confirm.mock.calls[0]?.[0].body).toContain("上海")
  expect(ops.reschedule).not.toHaveBeenCalled()
  ops.release(true)
  await Promise.all(pending)
  expect(ops.reschedule).toHaveBeenCalledTimes(1)
  expect(ops.reschedule).toHaveBeenCalledWith("BATCH-ORIGINAL", "2026-10-12T17:08:43+08:00")
  expect(ops.cancel).not.toHaveBeenCalled()
  expect(ops.reload).toHaveBeenCalledTimes(1)
  expect(ops.rescheduling.value).toBe(false)
})

it.each(["date", "dialog", "drawer", "token", "permission", "deadline", "target", "newTime"])(
  "改期确认等待期间发生 %s 变化会阻止过时的写请求",
  async (change) => {
    const ops = setup()
    ops.openReschedule()
    ops.scheduledAt.value = "2026-10-10 10:00:02"
    const saving = ops.saveReschedule()
    expect(ops.confirm).toHaveBeenCalledTimes(1)
    if (change === "date") ops.scheduledAt.value = "2026-10-12 09:00:00"
    if (change === "dialog") ops.rescheduleOpen.value = false
    if (change === "drawer") ops.drawer.value = false
    if (change === "token") ops.newDetail()
    if (change === "permission") ops.canWrite.value = false
    if (change === "deadline") vi.setSystemTime(new Date("2026-10-11T03:00:00Z"))
    if (change === "newTime") vi.setSystemTime(new Date("2026-10-10T10:00:02+08:00"))
    if (change === "target") ops.selected.value = { ...ops.selected.value, batch_no: "BATCH-NEXT" }
    ops.release(true)
    await saving
    expect(ops.reschedule).not.toHaveBeenCalled()
    expect(ops.reload).not.toHaveBeenCalled()
    expect(ops.rescheduling.value).toBe(false)
  },
)

it.each(["", "invalid", "2026-02-30 10:00:00", "2027-02-30 10:00:00", "2026-10-10 10:00:00"])(
  "不确认缺失、无效或已到点的新排期 %s",
  async (value) => {
    const ops = setup()
    ops.openReschedule()
    ops.scheduledAt.value = value
    ops.release(true)
    await ops.saveReschedule()
    expect(ops.confirm).not.toHaveBeenCalled()
    expect(ops.reschedule).not.toHaveBeenCalled()
  },
)

it("等待取消确认时不允许改期，原批次到点后也不能继续取消", async () => {
  const ops = setup()
  const pending = ops.cancelSelected()
  ops.openReschedule()
  expect(ops.rescheduleOpen.value).toBe(false)
  vi.setSystemTime(new Date("2026-10-11T03:00:00Z"))
  ops.release(true)
  await pending
  expect(ops.cancel).not.toHaveBeenCalled()
  expect(ops.cancelling.value).toBe(false)
})

it("新的详情读取会关闭旧改期弹窗，未在弹窗内的提交无效", async () => {
  const ops = setup()
  ops.openReschedule()
  ops.newDetail()
  ops.resetDetailFlags()
  expect(ops.rescheduleOpen.value).toBe(false)
  ops.scheduledAt.value = "2026-10-12 09:00:00"
  ops.release(true)
  await ops.saveReschedule()
  expect(ops.confirm).not.toHaveBeenCalled()
})
