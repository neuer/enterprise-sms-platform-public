import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus from "element-plus"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { createApp, h, nextTick, type App } from "vue"

import { ApiRequestError } from "../src/api/client"
import type { NotifyItem } from "../src/api/notifyOrders"
import { SESSION_CLEARING_EVENT } from "../src/api/sessionEvents"
import NotifyOrdersView from "../src/views/NotifyOrdersView.vue"
import { notifyAttention, useNotifyOrders } from "../src/views/approval/useNotifyOrders"

const api = vi.hoisted(() => ({ getNotifyOrders: vi.fn(), decideNotifyOrder: vi.fn() }))
const confirm = vi.hoisted(() => ({ confirmAuditedAction: vi.fn() }))
const clipboard = vi.hoisted(() => ({ copyText: vi.fn() }))
vi.mock("../src/api/notifyOrders", () => api)
vi.mock("../src/lib/confirm", () => ({ useConfirmActions: () => confirm }))
vi.mock("../src/lib/clipboard", () => clipboard)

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
    api.decideNotifyOrder.mockResolvedValue(item({ status: "queued", approval_status: "approved" }))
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

  it.each([
    ["queued", "unknown_pending", "unknown_pending"],
    ["dispatching", "bridge_commit_unknown", "bridge_commit_unknown"],
    ["queued", "balance_blocked", "balance_blocked"],
    ["queued", "ready", undefined],
    ["pending_approval", "blocked_approval", undefined],
    ["completed_unknown", "unknown_terminal", undefined],
    ["delivered", "delivered", undefined],
  ] as const)("订单 %s 遇到通道 %s 时显示处置提示且保留原状态", (status, legStatus, expected) => {
    const row = item({ status })
    row.legs[0]!.status = legStatus
    expect(notifyAttention(row)).toBe(expected)
    expect(row.status).toBe(status)
    expect(row.legs[0]!.status).toBe(legStatus)
  })

  it("主通道结果不明时，已取消的备用腿不遮盖警示，刷新结案后清除提示", async () => {
    const row = item({ status: "queued", strategy: "fallback", approval_status: "approved", can_decide: false })
    row.legs[0]!.status = "unknown_pending"
    row.legs.push({ ...row.legs[0]!, ordinal: 2, channel: "sms", status: "cancelled" })
    vm.open(row)
    expect(vm.attention.value).toBe("unknown_pending")
    await vm.decide("approve")
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
    api.getNotifyOrders.mockResolvedValue({ items: [{ ...row, status: "completed_unknown" }], total: 1 })
    await vm.load(true)
    expect(vm.attention.value).toBeUndefined()
    expect(vm.selected.value?.status).toBe("completed_unknown")
  })

  it("绑定确认代次与摘要，重复提交只写一次", async () => {
    const row = vm.selected.value!
    await Promise.all([vm.decide("approve"), vm.decide("approve")])
    expect(confirm.confirmAuditedAction).toHaveBeenCalledTimes(1)
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    expect(api.decideNotifyOrder).toHaveBeenCalledWith(row.order_no, {
      action: "approve",
      expected_generation: 2,
      expected_plan_digest: row.plan_digest,
    })
    expect(vm.drawer.value).toBe(false)
    expect(api.getNotifyOrders).toHaveBeenCalledTimes(2)
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("pending", "", 1, expect.any(AbortSignal))
  })
  it.each([
    [new TypeError("Failed to fetch"), "approved", "已通过"],
    [new ApiRequestError(409, "STATE_CONFLICT", "审批已处理"), "rejected", "已驳回"],
    [new ApiRequestError(503, "UNAVAILABLE", "请稍后核对"), "cancelled", "已取消"],
    [new DOMException("请求超时", "TimeoutError"), "expired", "已过期"],
  ] as const)("无法确认提交时跨范围只读核对原单 %#", async (failure, status, label) => {
    const prior = vm.selected.value!
    vm.page.value = 3
    api.decideNotifyOrder.mockRejectedValueOnce(failure)
    api.getNotifyOrders.mockResolvedValueOnce({
      items: [item({ status: status === "approved" ? "queued" : status, approval_status: status, can_decide: false })],
      total: 1,
    })
    await vm.decide("approve")
    await nextTick()
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    expect(api.getNotifyOrders).toHaveBeenCalledTimes(2)
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("all", prior.order_no, 1, expect.any(AbortSignal))
    expect(vm.applied.value).toBe(prior.order_no)
    expect(vm.group.value).toBe("all")
    expect(vm.drawer.value).toBe(false)
    expect(vm.decisionNotice.value?.text).toContain(label)
    expect(vm.decisionNotice.value?.text).not.toContain("您已")
    vm.clearNumber()
    expect(vm.decisionNotice.value).toBeNull()
  })
  it.each([
    undefined,
    item({ order_no: "e".repeat(32), approval_status: "approved" }),
    item({ generation: 3, approval_status: "approved" }),
    item({ plan_digest: "c".repeat(64), approval_status: "approved" }),
    item({ approval_status: "rejected" }),
  ])("决策回包缺失或与本次计划不符，不能直接报成功 %#", async (reply) => {
    api.decideNotifyOrder.mockResolvedValueOnce(reply)
    await vm.decide("approve")
    await nextTick()
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("all", item().order_no, 1, expect.any(AbortSignal))
    expect(vm.decisionNotice.value?.text).toContain("仍待审批")
    expect(vm.decisionNotice.value?.type).toBe("warning")
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
  })
  it("截止后决策冲突只读复查，区分等待结案和已经过期", async () => {
    api.decideNotifyOrder.mockRejectedValueOnce(new ApiRequestError(409, "STATE_CONFLICT", "通知请求冲突"))
    const ended = item({ expires_at: new Date(0).toISOString(), can_decide: false })
    api.getNotifyOrders.mockResolvedValueOnce({ items: [ended], total: 1 })
    await vm.decide("reject")
    await nextTick()
    expect(vm.decisionNotice.value?.type).toBe("warning")
    expect(vm.decisionNotice.value?.text).toContain("等待结案")
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("all", ended.order_no, 1, expect.any(AbortSignal))
    vm.open(vm.rows.value[0]!)
    await vm.decide("reject")
    api.getNotifyOrders.mockResolvedValueOnce({
      items: [{ ...ended, status: "expired", approval_status: "expired" }],
      total: 1,
    })
    await vm.load(true)
    expect(vm.decisionNotice.value?.text).toContain("已过期")
    expect(vm.decisionNotice.value?.type).toBe("info")
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
  })
  it("复核读数不属于原计划时标明未确认，清理会话后不再保留提示", async () => {
    api.decideNotifyOrder.mockRejectedValueOnce(new TypeError("Failed to fetch"))
    api.getNotifyOrders.mockResolvedValueOnce({
      items: [item({ approval_status: "approved", generation: 3 })],
      total: 1,
    })
    await vm.decide("approve")
    await nextTick()
    expect(vm.decisionNotice.value?.text).toContain("未能确认")
    expect(vm.decisionNotice.value?.text).not.toContain("已通过")
    clear()
    expect(vm.decisionNotice.value).toBeNull()
    expect(vm.number.value).toBe("")
  })
  it.each([
    ["approve", "approved", "queued"],
    ["reject", "rejected", "rejected"],
    ["cancel", "cancelled", "cancelled"],
  ] as const)("按单号查待审单并%s成功后在全部状态中保留原单", async (action, approval_status, status) => {
    const row = item({ can_decide: action !== "cancel", can_cancel: action === "cancel" })
    api.getNotifyOrders.mockResolvedValueOnce({ items: [row], total: 1 })
    vm.number.value = row.order_no
    vm.search()
    await nextTick()
    vm.open(vm.rows.value[0]!)
    const final = item({ status, approval_status, can_decide: false })
    api.decideNotifyOrder.mockResolvedValueOnce(final)
    api.getNotifyOrders.mockResolvedValueOnce({ items: [final], total: 1 })
    await vm.decide(action)
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("all", row.order_no, 1, expect.any(AbortSignal))
    expect(vm.rows.value).toEqual([final])
    expect(vm.decisionNotice.value).toBeNull()
  })
  it("明确拒绝保留当前筛选，不误报结果未知", async () => {
    api.decideNotifyOrder.mockRejectedValueOnce(new ApiRequestError(403, "FORBIDDEN", "当前短信额度不足"))
    await vm.decide("approve")
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("pending", "", 1, expect.any(AbortSignal))
    expect(vm.decisionNotice.value).toBeNull()
  })
  it.each([
    ["reject", "rejected"],
    ["cancel", "cancelled"],
  ] as const)("收到对应的%s回执时只刷新原列表", async (action, status) => {
    vm.open(item({ can_decide: action === "reject", can_cancel: action === "cancel" }))
    api.decideNotifyOrder.mockResolvedValueOnce(item({ status, approval_status: status }))
    await vm.decide(action)
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("pending", "", 1, expect.any(AbortSignal))
    expect(vm.decisionNotice.value).toBeNull()
  })
  it("提交后切换会话，迟到的请求失败不能用新身份查旧单", async () => {
    let fail!: (error: Error) => void
    api.decideNotifyOrder.mockReturnValueOnce(
      new Promise((_, reject) => {
        fail = reject
      }),
    )
    const result = vm.decide("approve")
    await nextTick()
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    clear()
    fail(new Error("请求超时"))
    await result
    expect(api.getNotifyOrders).toHaveBeenCalledTimes(1)
    expect(vm.decisionNotice.value).toBeNull()
    expect(vm.rows.value).toHaveLength(0)
  })
  it("切换筛选后迟到的读回结果不会再提示", async () => {
    let finish!: (value: unknown) => void
    api.decideNotifyOrder.mockRejectedValueOnce(new Error("请求超时"))
    api.getNotifyOrders.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    await vm.decide("approve")
    const signal = api.getNotifyOrders.mock.lastCall?.[3] as AbortSignal
    expect(vm.decisionNotice.value?.text).toContain("正在")
    vm.number.value = ""
    vm.search("pending")
    expect(signal.aborted).toBe(true)
    finish({ items: [item({ approval_status: "approved", status: "queued" })], total: 1 })
    await nextTick()
    expect(vm.decisionNotice.value).toBeNull()
    expect(vm.rows.value[0]?.status).toBe("pending_approval")
  })
  it("核对读失败后可重查，始终不自动重提决策", async () => {
    api.decideNotifyOrder.mockRejectedValueOnce(new Error("请求超时"))
    api.getNotifyOrders.mockRejectedValueOnce(new Error("查询失败"))
    await vm.decide("approve")
    await nextTick()
    expect(vm.error.value).toContain("查询失败")
    expect(vm.decisionNotice.value?.text).toContain("未能确认")
    expect(vm.rows.value).toHaveLength(0)
    api.getNotifyOrders.mockResolvedValueOnce({
      items: [item({ approval_status: "rejected", status: "rejected" })],
      total: 1,
    })
    await vm.load()
    expect(vm.decisionNotice.value?.text).toContain("已驳回")
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
  })
  it.each([
    { can_decide: false, can_cancel: true, excluded_self: true },
    { approval_status: "approved" },
    { status: "cancelled" },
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
  it("关掉详情再打开同一单时，旧确认不能代替新确认", async () => {
    const result = vm.decide("approve")
    vm.close()
    vm.open(vm.rows.value[0]!)
    await result
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
    await vm.decide("approve")
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
  })
  it("确认期间轮询取得更短的授权截止时间，以当前详情为准", async () => {
    let resolve!: (ok: boolean) => void
    confirm.confirmAuditedAction.mockReturnValueOnce(
      new Promise<boolean>((done) => {
        resolve = done
      }),
    )
    const result = vm.decide("approve")
    api.getNotifyOrders.mockResolvedValueOnce({
      items: [item({ auth_expires_at: new Date(0).toISOString() })],
      total: 1,
    })
    await vm.load(true)
    expect(vm.outdated.value).toBe(true)
    resolve(true)
    await result
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
    await vm.decide("reject")
    expect(api.decideNotifyOrder).toHaveBeenCalledWith(item().order_no, expect.objectContaining({ action: "reject" }))
  })
  it("切换范围期间无法再打开上一页的条目或提交", async () => {
    const prior = vm.rows.value[0]!
    api.getNotifyOrders.mockResolvedValueOnce({ items: [], total: 0 })
    vm.search("closed")
    vm.open(prior)
    expect(vm.drawer.value).toBe(false)
    await vm.decide("reject")
    expect(confirm.confirmAuditedAction).not.toHaveBeenCalled()
    expect(vm.rows.value).toHaveLength(0)
  })
  it("备用短信的确认说明明确限制触发条件和条数", async () => {
    vm.open(item({ strategy: "fallback", sms_segments: 3 }))
    confirm.confirmAuditedAction.mockResolvedValueOnce(false)
    await vm.decide("approve")
    const body = confirm.confirmAuditedAction.mock.calls[0]![0].body
    expect(body).toContain("明确拒绝")
    expect(body).toContain("最多 3 条")
    expect(body).toContain("未知")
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
  it("仅复制当前详情的通知单号，关闭后不再读取", async () => {
    clipboard.copyText.mockResolvedValue(true)
    await vm.copyOrderNo()
    vm.close()
    await vm.copyOrderNo()
    expect(clipboard.copyText).toHaveBeenCalledExactlyOnceWith(item().order_no)
  })
  it("清空单号后保留审批范围，并忽略被替换的查询结果", async () => {
    let finish!: () => void
    api.getNotifyOrders.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = () => resolve({ items: [item()], total: 1 })
      }),
    )
    vm.number.value = item().order_no
    vm.search("closed")
    const signal = api.getNotifyOrders.mock.calls.at(-1)![3] as AbortSignal
    api.getNotifyOrders.mockResolvedValueOnce({ items: [], total: 0 })
    vm.clearNumber()
    expect(signal.aborted).toBe(true)
    finish()
    await nextTick()
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("closed", "", 1, expect.any(AbortSignal))
    expect(vm.pending.value).toBe(false)
    expect(vm.applied.value).toBe("")
    expect(vm.rows.value).toEqual([])
  })
  it("允许当事人单独取消，关闭确认时不提交", async () => {
    vm.open(item({ can_decide: false, can_cancel: true, excluded_self: true }))
    confirm.confirmAuditedAction.mockResolvedValueOnce(false)
    await vm.decide("cancel")
    expect(confirm.confirmAuditedAction).toHaveBeenCalledWith(
      expect.objectContaining({ confirmText: "取消通知", cancelText: "返回详情" }),
    )
    expect(api.decideNotifyOrder).not.toHaveBeenCalled()
    expect(vm.drawer.value).toBe(true)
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
  it("超长单号不截取查询，修正输入后清除错误和空格", async () => {
    vm.number.value = item().order_no + "x"
    vm.search()
    expect(vm.inputError.value).toContain("完整")
    expect(api.getNotifyOrders).toHaveBeenCalledTimes(1)
    vm.number.value = " " + item().order_no + " "
    await nextTick()
    expect(vm.inputError.value).toBe("")
    vm.search("all")
    expect(vm.number.value).toBe(item().order_no)
  })
  it("清理会话会同时清除筛选、页码和输入错误", () => {
    vm.page.value = 3
    vm.group.value = "all"
    vm.number.value = "abc"
    vm.search()
    clear()
    expect(vm.page.value).toBe(1)
    expect(vm.group.value).toBe("pending")
    expect(vm.inputError.value).toBe("")
    expect(vm.updated.value).toBe(0)
  })
  it("加载失败后清空旧列表和详情", async () => {
    api.getNotifyOrders.mockRejectedValueOnce(new Error("加载中断"))
    await vm.load()
    expect(vm.error.value).toContain("加载中断")
    expect(vm.updated.value).toBe(0)
    expect(vm.total.value).toBe(0)
    expect(vm.selected.value).toBeNull()
  })
})

describe("NotifyOrdersView 视图结构与交互一致性", () => {
  afterEach(() => {
    clear()
    vi.unstubAllGlobals()
  })

  it("桌面端渲染方案 A 检索条、表格行激活开 560 抽屉及自定义头部与审计底栏", async () => {
    vi.resetAllMocks()
    const row = item({ strategy: "fallback", sms_segments: 2, can_decide: true, can_cancel: true })
    api.getNotifyOrders.mockResolvedValue({ items: [row], total: 1 })
    clipboard.copyText.mockResolvedValue(true)
    confirm.confirmAuditedAction.mockResolvedValue(true)
    api.decideNotifyOrder.mockResolvedValue(item({ status: "queued", approval_status: "approved", can_decide: false }))

    const wrapper = mount(NotifyOrdersView, { global: { plugins: [ElementPlus] } })
    await flushPromises()

    expect(wrapper.get(".notify-heading .eyebrow").text()).toBe("GOVERNANCE / 通知追踪")
    expect(wrapper.find(".notify-filter-bar").exists()).toBe(true)
    expect(wrapper.find(".notify-table").exists()).toBe(true)
    expect(wrapper.text()).toContain("最多 2")

    // 键盘 Enter 激活单号按钮打开 560px 详情抽屉
    await wrapper.get(".notify-order-link").trigger("keydown.enter")
    await flushPromises()
    const drawer = wrapper.getComponent({ name: "ElDrawer" })
    expect(drawer.props("modelValue")).toBe(true)
    expect(drawer.props("size")).toBe("min(560px, 92vw)")
    expect(wrapper.find(".notify-drawer-head").exists()).toBe(true)
    expect(wrapper.find(".notify-fact-grid").exists()).toBe(true)
    expect(wrapper.find(".notify-editor-foot").exists()).toBe(true)

    await wrapper.get("[data-testid='notify-copy-order']").trigger("click")
    await flushPromises()
    expect(clipboard.copyText).toHaveBeenCalledWith(row.order_no)

    await wrapper.get("[data-testid='notify-approve']").trigger("click")
    await flushPromises()
    expect(api.decideNotifyOrder).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it("移动端 760px 渲染卡片列表，空态与非法单号提示、重置按钮符合两行规约", async () => {
    vi.resetAllMocks()
    vi.stubGlobal("matchMedia", (query: string) =>
      Object.assign(new EventTarget(), {
        matches: query === "(max-width: 760px)",
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
      }),
    )
    api.getNotifyOrders
      .mockResolvedValueOnce({ items: [item()], total: 1 })
      .mockResolvedValueOnce({ items: [], total: 0 })
      .mockResolvedValueOnce({ items: [], total: 0 })

    const wrapper = mount(NotifyOrdersView, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    expect(wrapper.find(".notify-table").exists()).toBe(false)
    expect(wrapper.find(".notify-mobile-list").exists()).toBe(true)

    // 非法单号内联提示，不出站
    const input = wrapper.get("[data-testid='notify-order-input']")
    await input.setValue("bad-id")
    await wrapper.get(".notify-filter-bar").trigger("submit")
    expect(wrapper.get("#notify-number-error").text()).toContain("32 位")

    // 合法单号无结果时展示 EmptyState 与清空单号入口
    await input.setValue(item().order_no)
    await wrapper.get(".notify-filter-bar").trigger("submit")
    await flushPromises()
    expect(wrapper.find(".empty-state").exists()).toBe(true)
    expect(wrapper.text()).toContain("当前范围内未找到该通知单")

    // 重置复位到 pending 空单号
    await wrapper.get("[data-testid='notify-reset']").trigger("click")
    await flushPromises()
    expect(api.getNotifyOrders).toHaveBeenLastCalledWith("pending", "", 1, expect.any(AbortSignal))
    expect(wrapper.get(".empty-state strong").text()).toBe("当前没有待审批通知")
    wrapper.unmount()
  })
})
