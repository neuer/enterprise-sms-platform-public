import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { createApp, h, nextTick, type App } from "vue"

import type { NotifyItem } from "../src/api/notifyOrders"
import { SESSION_CLEARING_EVENT } from "../src/api/sessionEvents"
import { useNotifyOrders } from "../src/views/approval/useNotifyOrders"

const api = vi.hoisted(() => ({ getNotifyOrders: vi.fn(), decideNotifyOrder: vi.fn() }))
const confirm = vi.hoisted(() => ({ confirmAuditedAction: vi.fn() }))
vi.mock("../src/api/notifyOrders", () => api)
vi.mock("../src/lib/confirm", () => ({ useConfirmActions: () => confirm }))

function item(patch: Partial<NotifyItem> = {}): NotifyItem {
  return {
    order_no: "a".repeat(32),
    application: "演练应用",
    principal: "测试主体",
    category: "notice",
    strategy: "single",
    status: "pending_approval",
    approval_status: "pending",
    generation: 2,
    plan_digest: "b".repeat(64),
    recipient_cost: 1,
    sms_segments: 0,
    created_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 600000).toISOString(),
    auth_expires_at: new Date(Date.now() + 60000).toISOString(),
    decision_at: null,
    can_decide: true,
    can_cancel: false,
    excluded_self: false,
    reason_code: null,
    legs: [{ ordinal: 1, channel: "wecom_app", template_id: "12", template_version: 1, status: "blocked_approval" }],
    ...patch,
  }
}
let app: App
let vm: ReturnType<typeof useNotifyOrders>
const clear = () => window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))

describe("通知追踪和审批", () => {
  beforeEach(async () => {
    vi.resetAllMocks()
    api.getNotifyOrders.mockResolvedValue({ items: [item()], total: 1 })
    confirm.confirmAuditedAction.mockResolvedValue(true)
    app = createApp({
      setup() {
        vm = useNotifyOrders()
        return () => h("div")
      },
    })
    app.mount(document.createElement("div"))
    await nextTick()
    vm.open(vm.rows.value[0]!)
  })
  afterEach(() => app.unmount())

  it("绑定确认代次与摘要，重复提交只写一次", async () => {
    const row = vm.selected.value!
    await Promise.all([vm.decide("approve"), vm.decide("approve")])
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    expect(api.decideNotifyOrder).toHaveBeenCalledWith(row.order_no, {
      action: "approve",
      expected_generation: 2,
      expected_plan_digest: row.plan_digest,
    })
    expect(vm.drawer.value).toBe(false)
    expect(api.getNotifyOrders).toHaveBeenCalledTimes(2)
  })
  it.each([
    { can_decide: false, can_cancel: true, excluded_self: true },
    { approval_status: "approved" },
    { auth_expires_at: new Date(0).toISOString() },
    { expires_at: new Date(0).toISOString() },
    { generation: null },
  ])("不对无权或失效的审批发起确认 %#", async (patch) => {
    vm.open(item(patch))
    await vm.decide("approve")
    expect(confirm.confirmAuditedAction).not.toHaveBeenCalled()
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
  })
  it("确认期间权限变化会中止写入", async () => {
    const result = vm.decide("reject")
    vm.open(item({ can_decide: false }))
    await result
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
  })
  it("确认期间计划换代会中止写入", async () => {
    const result = vm.decide("reject")
    vm.open(item({ generation: 3 }))
    await result
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
  })
  it("清理会话会撤销待提交的意图且清空当前页", async () => {
    vm.number.value = item().order_no
    const result = vm.decide("approve")
    clear()
    await result
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
    expect(vm.selected.value).toBeNull()
    expect(vm.rows.value).toEqual([])
    expect(vm.number.value).toBe("")
    expect(vm.drawer.value).toBe(false)
  })
  it("清理后异步响应不回填", async () => {
    const pending = vm.load()
    clear()
    await pending
    expect(vm.total.value).toBe(0)
    expect(vm.rows.value).toEqual([])
  })
  it("允许当事人单独取消，关闭确认时不提交", async () => {
    vm.open(item({ can_decide: false, can_cancel: true, excluded_self: true }))
    confirm.confirmAuditedAction.mockResolvedValueOnce(false)
    await vm.decide("cancel")
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
    await vm.decide("cancel")
    expect(api.decideNotifyOrder).toHaveBeenCalledWith(item().order_no, expect.objectContaining({ action: "cancel" }))
  })
  it("部分单号不出站，合法查询重置页号", async () => {
    vm.page.value = 3
    vm.number.value = "abc"
    vm.search()
    expect(vm.inputError.value).toContain("完整")
    expect(api.getNotifyOrders).toHaveBeenCalledTimes(1)
    vm.number.value = " " + item().order_no + " "
    vm.search("all")
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("all", item().order_no, 1, expect.any(AbortSignal))
    await nextTick()
    expect(vm.inputError.value).toBe("")
  })
  it("加载失败后清空旧列表和详情", async () => {
    api.getNotifyOrders.mockRejectedValueOnce(new Error("加载中断"))
    await vm.load()
    expect(vm.error.value).toContain("加载中断")
    expect(vm.total.value).toBe(0)
    expect(vm.selected.value).toBeNull()
  })
})
