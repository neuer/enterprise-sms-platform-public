import { createViewRouter } from "./view-router"
import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus, { ElMessage, ElMessageBox, ElPagination, ElSelect } from "element-plus"
import { createPinia, setActivePinia } from "pinia"
import { vi } from "vitest"

import BatchView from "../src/views/BatchView.vue"
import MessageView from "../src/views/MessageView.vue"
import { useSessionStore } from "../src/stores/session"

function response(body: unknown) {
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } })
}

function mountBatch(pinia: ReturnType<typeof createPinia>) {
  return mount(BatchView, { global: { plugins: [pinia, ElementPlus, createViewRouter()] } })
}

describe("批次与号码查询", () => {
  it("更多筛选留在表单的键盘顺序内，Esc 收起并保留草稿", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
      .mockResolvedValueOnce(response([{ id: 7, name: "测试应用", dept: "平台部", status: 1 }]))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mount(BatchView, {
      attachTo: document.body,
      global: { plugins: [pinia, ElementPlus, createViewRouter()] },
    })
    try {
      await flushPromises()
      const form = wrapper.get("form.batch-filter-bar")
      const trigger = form.get("[data-testid='batch-more-filters']")
      await trigger.trigger("click")
      await vi.waitFor(() => expect(trigger.attributes("aria-expanded")).toBe("true"))
      const field = form.get<HTMLInputElement>("[data-testid='batch-dept-filter']")
      await field.setValue("平台部")
      const combo = form.get<HTMLInputElement>("input[aria-label='应用']")
      combo.element.focus()
      await combo.trigger("keydown", { key: "Enter", code: "Enter" })
      await vi.waitFor(() => expect(combo.attributes("aria-expanded")).toBe("true"))
      await combo.trigger("keydown", { key: "Escape", code: "Escape" })
      expect(combo.attributes("aria-expanded")).toBe("false")
      expect(trigger.attributes("aria-expanded")).toBe("true")
      await combo.trigger("keydown", { key: "Escape", code: "Escape" })
      await flushPromises()
      expect(document.activeElement).toBe(trigger.element)
      expect(trigger.attributes("aria-expanded")).toBe("false")
      expect(field.element.value).toBe("平台部")
      expect(fetch).toHaveBeenCalledTimes(2)
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })

  it("批次翻页时保护旧卡片，完成后允许在右侧抽屉加载掩码明细", async () => {
    const batch = {
      batch_no: "BATCH-1",
      category: "notice",
      channel: "web",
      app_name: null,
      creator: "operator-a",
      dept: "平台部",
      content: "系统通知",
      status: "completed",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 2,
      total: 2,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 1,
      failed: 1,
      unknown: 0,
      other: 0,
      cancelled: 0,
      rejected: 0,
      expired: 0,
      needs_review: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    let finishPage!: (value: Response) => void
    const nextPage = new Promise<Response>((resolve) => {
      finishPage = resolve
    })
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 21, items: [{ ...batch, batch_no: "OLD" }] }))
      .mockReturnValueOnce(nextPage)
      .mockResolvedValueOnce(response({ total: 21, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(
        response({
          total: 1,
          items: [
            {
              id: 9,
              phone: "138****8000",
              status: "delivered",
              vendor_task_id: "task-1",
              report_desc: "DELIVRD",
              report_time: "2026-07-12T08:01:00+08:00",
            },
          ],
        }),
      )
      .mockResolvedValueOnce(response({ phone: "13800138000" }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mountBatch(pinia)
    await flushPromises()
    expect(wrapper.find("form.batch-filter-bar").exists()).toBe(true)
    expect(wrapper.find(".filter-toolbar").exists()).toBe(false)
    expect(wrapper.find(".query-total").exists()).toBe(false)
    expect(wrapper.find(".query-table-card").exists()).toBe(false)
    expect(wrapper.text()).toContain("当前口径 · 系统管理员")
    expect(wrapper.text()).toContain("共 21 个批次 · 每页 20")
    expect(wrapper.text()).toContain("批次列表")
    const cards = wrapper.get(".query-mobile-list")
    await wrapper.get(".list-pagination .btn-next").trigger("click")
    await flushPromises()
    expect(cards.text()).toContain("OLD")
    expect(cards.attributes("aria-busy")).toBe("true")
    expect(cards.find(".el-loading-mask").exists()).toBe(true)
    expect(cards.get("article").element.hasAttribute("inert")).toBe(true)
    finishPage(new Response(null, { status: 503 }))
    await flushPromises()
    expect(wrapper.text()).not.toContain("OLD")
    expect(wrapper.find(".query-mobile-list").exists()).toBe(false)
    await wrapper.get(".batch-error button").trigger("click")
    await flushPromises()
    const fresh = wrapper.get(".query-mobile-list")
    expect(fresh.attributes("aria-busy")).toBe("false")
    expect(fresh.get("article").element.hasAttribute("inert")).toBe(false)
    expect(fresh.text()).not.toContain("OLD")
    expect(wrapper.text()).toContain("BATCH-1")
    const bars = wrapper.findAll('.compose[role="img"]')
    expect(bars).toHaveLength(2)
    for (const bar of bars) {
      expect(bar.attributes("aria-label")).toContain("送达 1，失败 1，未知 0，其他 0")
      expect(bar.findAll("i").map((part) => part.element.style.width)).toEqual([
        "0%",
        "0%",
        "50%",
        "50%",
        "0%",
        "0%",
        "0%",
      ])
    }
    expect(wrapper.find(".category-tag--notice").exists()).toBe(true)
    expect(wrapper.find(".status-tag--completed").exists()).toBe(true)
    const chips = wrapper.get("[data-testid='batch-status-chips']").text()
    for (const label of ["全部", "进行中", "待审批", "已排期", "余额阻断", "已完成", "其他终态"]) {
      expect(chips).toContain(label)
    }
    const detail = wrapper.findAll("button").find((item) => item.text().includes("查看详情"))
    await detail!.trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("138****8000")
    expect(wrapper.text()).toContain("operator-a")
    expect(wrapper.text()).toContain("计费条")
    expect(wrapper.text()).toContain("构成 = 占受理总数的份额，不是成功率")
    expect(wrapper.find(".batch-facts").exists()).toBe(true)
    expect(wrapper.get(".batch-hero .compose--lg").attributes("aria-label")).toBe(bars[0].attributes("aria-label"))
    expect(wrapper.find(".batch-meta").exists()).toBe(false)
    expect(wrapper.find(".el-alert").exists()).toBe(false)
    expect(wrapper.text()).not.toContain(`${Math.round((1 / 2) * 100)}%`)
    expect(wrapper.find(".status-tag--delivered").exists()).toBe(true)
    expect(wrapper.get("[data-testid='resend-failed']").text()).toContain("重发失败")
    await wrapper.get("[data-testid='batch-phone-decrypt-9']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("13800138000")
    expect(fetch.mock.calls[1][0]).toBe("/api/v1/web/batches?page=2&size=20")
    expect(fetch.mock.calls[2][0]).toBe("/api/v1/web/batches?page=2&size=20")
    expect(fetch.mock.calls[3][0]).toBe("/api/v1/messages/batches/BATCH-1")
    expect(fetch.mock.calls[4][0]).toBe("/api/v1/messages/batches/BATCH-1/details?page=1&size=20")
    vi.unstubAllGlobals()
  })

  it("抽屉内明细加载失败用浮层消息提示，不写入被遮挡的列表警告", async () => {
    const batch = {
      batch_no: "BATCH-2",
      category: "notice",
      channel: "web",
      app_name: null,
      creator: "operator-a",
      dept: "平台部",
      content: "系统通知",
      status: "completed",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 2,
      total: 2,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 1,
      failed: 1,
      unknown: 0,
      other: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ message: "明细服务暂不可用" }), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
      )
    vi.stubGlobal("fetch", fetch)
    const toast = vi.spyOn(ElMessage, "error")
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    const detail = wrapper.findAll("button").find((item) => item.text().includes("查看详情"))
    await detail!.trigger("click")
    await flushPromises()

    expect(toast).toHaveBeenCalledWith("明细服务暂不可用")
    expect(wrapper.find(".query-table-card .el-alert").exists()).toBe(false)
    toast.mockRestore()
    vi.unstubAllGlobals()
  })

  it("连点两个批次时抽屉只保留后一次打开的明细", async () => {
    const batch = (batch_no: string, creator: string) => ({
      batch_no,
      category: "notice",
      channel: "web",
      app_name: null,
      creator,
      dept: "平台部",
      content: "系统通知",
      status: "completed",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 2,
      total: 2,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 1,
      failed: 1,
      unknown: 0,
      other: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    })
    const first = batch("BATCH-A", "operator-a")
    const second = batch("BATCH-B", "operator-b")
    let releaseFirst: ((value: unknown) => void) | undefined
    const firstDetails = new Promise((resolve) => {
      releaseFirst = resolve
    })
    const fetch = vi.fn(async (input: string) => {
      const url = String(input)
      if (url.includes("/web/batches?")) return response({ total: 2, items: [first, second] })
      if (url.endsWith("/batches/BATCH-A")) return response(first)
      if (url.endsWith("/batches/BATCH-B")) return response(second)
      if (url.includes("/BATCH-A/details")) {
        await firstDetails
        return response({
          total: 1,
          items: [
            {
              id: 1,
              phone: "138****0001",
              status: "delivered",
              vendor_task_id: "task-a",
              report_desc: "DELIVRD",
              report_time: "2026-07-12T08:01:00+08:00",
            },
          ],
        })
      }
      if (url.includes("/BATCH-B/details")) {
        return response({
          total: 1,
          items: [
            {
              id: 2,
              phone: "138****0002",
              status: "failed",
              vendor_task_id: "task-b",
              report_desc: "FAIL",
              report_time: "2026-07-12T08:02:00+08:00",
            },
          ],
        })
      }
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    const openers = wrapper.findAll("button").filter((item) => item.text().includes("查看详情"))
    await openers[0].trigger("click")
    await openers[1].trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("138****0002")
    expect(wrapper.text()).toContain("operator-b")
    expect(wrapper.text()).not.toContain("138****0001")
    releaseFirst?.(undefined)
    await flushPromises()
    expect(wrapper.text()).toContain("138****0002")
    expect(wrapper.text()).not.toContain("138****0001")
    vi.unstubAllGlobals()
  })

  it.each([false, true])("深链详情只读取一次，手选行优先且关闭后不再重开（抢先选行 %s）", async (selectRow) => {
    const router = createViewRouter()
    await router.push("/batches?batch_no=LINK&source=send#results")
    const linked = {
      batch_no: "LINK",
      status: "pending_approval",
      channel: "web",
      category: "notice",
      content: "审批中",
      creator: "operator-a",
      total: 1,
      segments: 1,
      quota_cost: 1,
      pending: 1,
      sent: 0,
      delivered: 0,
      failed: 0,
      other: 0,
      unknown: 0,
      removed_freq_limit: 0,
      created_at: "2026-07-12T08:00:00+08:00",
      can_resend_failed: false,
      resend_block_reason: "receipts_pending",
    }
    const row = { ...linked, batch_no: "ROW" }
    let release!: () => void
    const delayed = new Promise<void>((resolve) => {
      release = resolve
    })
    const fetch = vi.fn(async (url: string) => {
      if (url.includes("/web/batches?")) return response({ total: 1, items: [row] })
      if (url.endsWith("/batches/LINK")) {
        await delayed
        return response(linked)
      }
      if (url.endsWith("/batches/ROW")) return response(row)
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "operator"
    const wrapper = mount(BatchView, { global: { plugins: [pinia, ElementPlus, router] } })
    try {
      await flushPromises()
      if (selectRow) {
        await wrapper.get('button[aria-label="查看批次 ROW 的详情"]').trigger("click")
        await flushPromises()
      }
      release()
      await flushPromises()
      const id = selectRow ? "ROW" : "LINK"
      const requests = fetch.mock.calls.map(([url]) => url)
      expect(requests.filter((url) => url.endsWith("/batches/LINK"))).toHaveLength(1)
      expect(requests.filter((url) => url.includes("/details?"))).toEqual([
        `/api/v1/messages/batches/${id}/details?page=1&size=20`,
      ])
      expect(wrapper.get(".batch-drawer-head code").text()).toBe(id)
      expect(wrapper.get('[data-testid="resend-block"]').text()).toContain("待处理或待回执")
      expect(router.currentRoute.value.query.batch_no).toBe(selectRow ? undefined : "LINK")
      wrapper.getComponent({ name: "ElDrawer" }).vm.$emit("update:modelValue", false)
      await flushPromises()
      expect(router.currentRoute.value.fullPath).toBe("/batches?source=send#results")
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })

  it("批次号模糊查询，抽屉明细支持状态筛选与分页", async () => {
    const batch = {
      batch_no: "BATCH-9",
      category: "notice",
      channel: "api",
      app_name: "通知应用",
      creator: "operator-b",
      dept: "平台部",
      content: "系统通知",
      status: "completed",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 21,
      total: 21,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 20,
      failed: 1,
      unknown: 0,
      other: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const message = {
      id: 9,
      phone: "138****8000",
      status: "delivered",
      vendor_task_id: "task-1",
      report_desc: "DELIVRD",
      report_time: "2026-07-12T08:01:00+08:00",
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, items: [batch] }))
      .mockResolvedValueOnce(response({ total: 1, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(response({ total: 21, items: [message] }))
      .mockResolvedValueOnce(response({ total: 1, items: [{ ...message, status: "failed" }] }))
      .mockResolvedValueOnce(response({ total: 1, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    await wrapper.find('input[placeholder="模糊匹配批次号"]').setValue("BATCH-9")
    await wrapper.find("form.batch-filter").trigger("submit")
    await flushPromises()
    expect(fetch.mock.calls[1][0]).toContain("/api/v1/web/batches?")
    expect(fetch.mock.calls[1][0]).toContain("batch_no=BATCH-9")

    await wrapper
      .findAll("button")
      .find((item) => item.text().includes("查看详情"))!
      .trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[3][0]).toBe("/api/v1/messages/batches/BATCH-9/details?page=1&size=20")
    expect(wrapper.text()).toContain("共 21 条")

    const detailSelect = wrapper
      .findAllComponents({ name: "ElSelect" })
      .find((item) => item.attributes("data-testid") === "batch-detail-status")!
    detailSelect.vm.$emit("update:modelValue", "failed")
    detailSelect.vm.$emit("change", "failed")
    await flushPromises()
    expect(fetch.mock.calls[4][0]).toBe("/api/v1/messages/batches/BATCH-9/details?page=1&size=20&display_status=failed")

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("抽屉明细翻页保留状态筛选", async () => {
    const batch = {
      batch_no: "BATCH-10",
      category: "notice",
      channel: "web",
      app_name: null,
      creator: "operator-c",
      dept: "平台部",
      content: "系统通知",
      status: "sending",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 40,
      total: 40,
      removed_freq_limit: 0,
      pending: 2,
      sent: 25,
      delivered: 10,
      failed: 0,
      unknown: 2,
      other: 1,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const message = {
      id: 9,
      phone: "138****8000",
      status: "sent",
      vendor_task_id: "task-1",
      report_desc: null,
      report_time: null,
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(response({ total: 40, items: [message] }))
      .mockResolvedValueOnce(response({ total: 25, items: [message] }))
      .mockResolvedValueOnce(response({ total: 25, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mountBatch(pinia)
    await flushPromises()
    await wrapper
      .findAll("button")
      .find((item) => item.text().includes("查看详情"))!
      .trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("仍有 27 条未终态（待处理 2 + 已提交 25）")
    const composition = wrapper.get(".batch-hero-nums").text()
    for (const expected of ["待处理2", "已提交25", "送达10", "失败0", "未知2", "其他1"]) {
      expect(composition).toContain(expected)
    }

    const detailSelect = wrapper
      .findAllComponents({ name: "ElSelect" })
      .find((item) => item.attributes("data-testid") === "batch-detail-status")!
    detailSelect.vm.$emit("update:modelValue", "sent")
    detailSelect.vm.$emit("change", "sent")
    await flushPromises()
    expect(fetch.mock.calls[3][0]).toBe("/api/v1/messages/batches/BATCH-10/details?page=1&size=20&display_status=sent")

    await wrapper.find(".batch-detail-pagination .btn-next").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[4][0]).toBe("/api/v1/messages/batches/BATCH-10/details?page=2&size=20&display_status=sent")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("定时批次详情提供取消和改期并调用现有后端端点", async () => {
    vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-07-12T09:00:00+08:00"))
    const batch = {
      batch_no: "BATCH-SCHEDULED",
      category: "market",
      channel: "web",
      app_name: null,
      creator: "operator01",
      dept: "业务一部",
      content: "营销通知",
      status: "scheduled",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 1,
      total: 1,
      removed_freq_limit: 0,
      pending: 1,
      sent: 0,
      delivered: 0,
      failed: 0,
      unknown: 0,
      other: 0,
      scheduled_at: "2026-07-13T08:00:00+08:00",
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
      .mockResolvedValueOnce(response(undefined))
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "operator"
    const wrapper = mountBatch(pinia)
    await flushPromises()
    await wrapper
      .findAll("button")
      .find((item) => item.text().includes("查看详情"))!
      .trigger("click")
    await flushPromises()

    expect(wrapper.get("[data-testid='cancel-batch']").text()).toContain("取消批次")
    expect(wrapper.get("[data-testid='reschedule-batch']").text()).toContain("改期")
    await wrapper.get("[data-testid='cancel-batch']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[3][0]).toBe("/api/v1/messages/batches/BATCH-SCHEDULED/cancel")
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("批次改期需两段式确认，成功提示带审计后缀", async () => {
    vi.spyOn(Date, "now").mockReturnValue(Date.parse("2026-07-12T09:00:00+08:00"))
    const batch = {
      batch_no: "BATCH-SCHEDULED",
      category: "market",
      channel: "web",
      app_name: null,
      creator: "operator01",
      dept: "业务一部",
      content: "营销通知",
      status: "scheduled",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 1,
      total: 1,
      removed_freq_limit: 0,
      pending: 1,
      sent: 0,
      delivered: 0,
      failed: 0,
      unknown: 0,
      other: 0,
      scheduled_at: "2026-07-13T08:00:00+08:00",
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
      .mockResolvedValueOnce(response(undefined))
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const confirmSpy = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "operator"
    const wrapper = mountBatch(pinia)
    await flushPromises()
    await wrapper
      .findAll("button")
      .find((item) => item.text().includes("查看详情"))!
      .trigger("click")
    await flushPromises()

    await wrapper.get("[data-testid='reschedule-batch']").trigger("click")
    await flushPromises()
    const picker = wrapper.get<HTMLInputElement>('input[aria-label="新的发送时间（上海时间）"]')
    await picker.setValue("2026-07-15 08:00:00")
    await flushPromises()
    const confirmButton = wrapper.findAll("button").find((item) => item.text() === "确认改期")!
    await confirmButton.trigger("click")
    await flushPromises()

    // 两段式确认：标题 + 审计提示段，确认后才发出改期请求
    expect(confirmSpy).toHaveBeenCalled()
    expect(confirmSpy.mock.calls[0]?.[1]).toBe("确认改期")
    const rescheduleCall = fetch.mock.calls.find(
      ([url, init]) => String(url).endsWith("/reschedule") && (init?.method ?? "GET") === "POST",
    )
    expect(rescheduleCall).toBeTruthy()
    expect(String(rescheduleCall![1]?.body)).toContain("2026-07-15T08:00:00+08:00")
    expect(document.body.textContent).toContain("批次已改期并重新执行审批判定 · 本次操作已记入审计")
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("状态分组 chips 展示分面计数并按组筛选", async () => {
    const batch = {
      batch_no: "BATCH-1",
      category: "notice",
      channel: "web",
      app_name: null,
      creator: "operator-a",
      dept: "平台部",
      content: "系统通知",
      status: "completed",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 2,
      total: 2,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 1,
      failed: 1,
      unknown: 0,
      other: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const counts = { queued: 1, sending: 2, balance_blocked: 1, completed: 5 }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, status_counts: counts, items: [batch] }))
      .mockResolvedValueOnce(response({ total: 3, status_counts: counts, items: [batch] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    expect(wrapper.get("[data-testid='batch-chip-active']").text()).toContain("3")
    expect(wrapper.get("[data-testid='batch-chip-all']").text()).toContain("9")
    expect(wrapper.get("[data-testid='batch-chip-balance_blocked']").classes()).toContain("hot")

    await wrapper.get("[data-testid='batch-chip-active']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[1][0]).toContain("status=queued%2Csending")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("批次状态横滑到末项后重置，全部按钮回到可视区且不多发查询", async () => {
    const fetch = vi.fn(async () => response({ total: 0, status_counts: {}, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mountBatch(pinia)
    try {
      await flushPromises()
      const bar = wrapper.get<HTMLElement>("[data-testid='batch-status-chips']").element
      const all = wrapper.get<HTMLButtonElement>("[data-testid='batch-chip-all']")
      const last = wrapper.get<HTMLButtonElement>("[data-testid='batch-chip-closed']")
      bar.getBoundingClientRect = () => new DOMRect(16, 100, 358, 44)
      all.element.getBoundingClientRect = () => new DOMRect(48 - bar.scrollLeft, 100, 60, 44)
      last.element.getBoundingClientRect = () => new DOMRect(591 - bar.scrollLeft, 100, 76, 44)
      bar.scrollLeft = 434
      await last.trigger("click")
      await flushPromises()
      expect(bar.scrollLeft).toBe(434)
      expect(last.attributes("aria-pressed")).toBe("true")
      await wrapper.get(".batch-filter-actions button:last-of-type").trigger("click")
      await flushPromises()
      expect(all.attributes("aria-pressed")).toBe("true")
      expect(all.element.getBoundingClientRect().left).toBeGreaterThanOrEqual(bar.getBoundingClientRect().left)
      expect(fetch).toHaveBeenCalledTimes(3)
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })

  it("筛选条件变更后提示需重新查询", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response({ total: 0, status_counts: {}, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    expect(wrapper.find("[data-testid='batch-filters-dirty']").exists()).toBe(false)
    await wrapper.find('input[placeholder="模糊匹配批次号"]').setValue("AB12")
    await wrapper.vm.$nextTick()
    expect(wrapper.find("[data-testid='batch-filters-dirty']").exists()).toBe(true)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("重发溯源链接按源批次号重新筛选", async () => {
    const batch = {
      batch_no: "BATCH-R",
      category: "market",
      channel: "api",
      app_name: "会员营销",
      creator: "operator-a",
      dept: "市场部",
      content: "营销内容",
      status: "completed",
      deferred_reason: null,
      resend_of: "BATCH-0",
      is_test: false,
      segments: 1,
      quota_cost: 5,
      total: 5,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 4,
      failed: 1,
      unknown: 0,
      other: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, status_counts: {}, items: [batch] }))
      .mockResolvedValueOnce(response(batch))
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
      .mockResolvedValueOnce(response({ total: 1, status_counts: {}, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mountBatch(pinia)
    await flushPromises()
    await wrapper
      .findAll("button")
      .find((item) => item.text().includes("查看详情"))!
      .trigger("click")
    await flushPromises()

    const trace = wrapper.findAll("button").find((item) => item.text().includes("BATCH-0 ↗"))!
    await trace.trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[3][0]).toContain("batch_no=BATCH-0")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("粘贴多个号码不可截成首个号码发起精确查询", async () => {
    const fetch = vi.fn()
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    const input = wrapper.get<HTMLInputElement>("[data-testid='message-filter-phone']")
    // jsdom 的 setValue 不执行原生 maxlength 截断，须同时检查实际输入元素。
    expect(input.attributes("maxlength")).toBeUndefined()
    await input.setValue(Array(2).fill("1".repeat(11)).join(","))
    await wrapper.get("form.message-search").trigger("submit")
    await flushPromises()
    expect(input.attributes("aria-invalid")).toBe("true")
    expect(wrapper.text()).toContain("手机号须为 11 位以 1 开头的数字")
    expect(fetch).not.toHaveBeenCalled()
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("号码列表保持掩码并允许 approver 在徽标条授权查看", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          total: 1,
          badge: { blacklisted: false, blacklist_source: null, recv_30d: 1 },
          items: [
            {
              id: 9,
              phone: "138****8000",
              status: "delivered",
              report_desc: "DELIVRD",
              report_time: "2026-07-12T08:01:00+08:00",
              created_at: "2026-07-12T08:00:00+08:00",
              batch_no: "BATCH-1",
              category: "notice",
              content: "系统通知",
              sender: "通知应用",
            },
          ],
        }),
      )
      .mockResolvedValueOnce(response({ phone: "13800138000" }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "approver"
    const wrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    expect(wrapper.get("form.message-search").classes()).toContain("message-filter-bar")
    expect(wrapper.get("form.message-search").classes()).not.toContain("filter-grid")
    expect(wrapper.findComponent({ name: "ElSegmented" }).exists()).toBe(false)
    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")
    await wrapper.find("form").trigger("submit")
    await flushPromises()

    expect(wrapper.text()).toContain("138****8000")
    expect(wrapper.text()).toContain("未在黑名单")
    expect(wrapper.find(".status-tag--delivered").exists()).toBe(true)
    expect(wrapper.text()).toContain("共 1 条 · 每页 20")
    expect(wrapper.text()).not.toContain("13800138000")
    expect(wrapper.text()).not.toContain("在途")
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/web/messages")
    expect(fetch.mock.calls[0][1]).toEqual(expect.objectContaining({ method: "POST" }))
    expect(JSON.parse(String(fetch.mock.calls[0][1].body))).toEqual({ phone: "13800138000", page: 1 })
    expect(String(fetch.mock.calls[0][0])).not.toContain("phone=")
    const toast = vi.spyOn(ElMessage, "success")
    await wrapper.get("[data-testid='message-phone-decrypt']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("13800138000")
    expect(wrapper.text()).toContain("已授权查看")
    expect(toast).toHaveBeenCalledWith("已解密 · 本次授权查看已记入审计")
    expect(fetch.mock.calls[1][0]).toBe("/api/v1/web/messages/9/phone/decrypt")
    toast.mockRestore()
    vi.unstubAllGlobals()
  })

  it("号码列表支持类别状态筛选、分页并展示失败回报", async () => {
    const fetch = vi.fn().mockImplementation(async () =>
      response({
        total: 45,
        badge: { blacklisted: false, blacklist_source: null, recv_30d: 45 },
        items: [
          {
            id: 9,
            phone: "138****8000",
            status: "failed",
            report_desc: "UNDELIV",
            report_time: "2026-07-12T08:01:00+08:00",
            created_at: "2026-07-12T08:00:00+08:00",
            batch_no: "BATCH-1",
            category: "notice",
            content: "系统通知",
            sender: "通知应用",
          },
        ],
      }),
    )
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")
    await wrapper.find("form").trigger("submit")
    await flushPromises()

    expect(wrapper.text()).toContain("UNDELIV")
    expect(wrapper.find(".report-desc").exists()).toBe(true)
    expect(wrapper.find(".status-tag--failed").exists()).toBe(true)

    const selects = wrapper.findAllComponents(ElSelect)
    selects[0].vm.$emit("update:modelValue", "notice")
    selects[0].vm.$emit("change", "notice")
    await flushPromises()
    selects[1].vm.$emit("update:modelValue", "failed")
    selects[1].vm.$emit("change", "failed")
    await flushPromises()

    expect(JSON.parse(String(fetch.mock.calls[1][1].body))).toEqual({
      phone: "13800138000",
      category: "notice",
      page: 1,
    })
    expect(JSON.parse(String(fetch.mock.calls[2][1].body))).toEqual({
      phone: "13800138000",
      category: "notice",
      display_status: "failed",
      page: 1,
    })
    expect(String(fetch.mock.calls[2][0])).not.toContain("?")

    await wrapper.getComponent(ElPagination).get("button.btn-next").trigger("click")
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(4)
    expect(JSON.parse(String(fetch.mock.calls[3][1].body))).toEqual({
      phone: "13800138000",
      category: "notice",
      display_status: "failed",
      page: 2,
    })
    vi.unstubAllGlobals()
  })

  it("重置号码搜索会清掉结果区隐藏的类别和状态", async () => {
    const fetch = vi.fn().mockImplementation(async () =>
      response({
        total: 1,
        badge: { blacklisted: false, blacklist_source: null, recv_30d: 1 },
        items: [
          {
            id: 9,
            phone: "138****8000",
            status: "delivered",
            report_desc: null,
            report_time: "2026-07-12T08:01:00+08:00",
            created_at: "2026-07-12T08:00:00+08:00",
            batch_no: "BATCH-1",
            category: "market",
            content: "营销通知",
            sender: "营销应用",
          },
        ],
      }),
    )
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "operator"
    const wrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")
    await wrapper.find("form").trigger("submit")
    await flushPromises()

    const selects = wrapper.findAllComponents(ElSelect)
    selects[0].vm.$emit("update:modelValue", "notice")
    selects[0].vm.$emit("change", "notice")
    await flushPromises()
    const callsBeforeReset = fetch.mock.calls.length
    await wrapper.get("[data-testid='message-reset']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls).toHaveLength(callsBeforeReset)
    expect(wrapper.text()).toContain("尚未查询")

    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")
    await wrapper.find("form").trigger("submit")
    await flushPromises()
    expect(JSON.parse(String(fetch.mock.calls.at(-1)?.[1].body))).toEqual({
      phone: "13800138000",
      page: 1,
    })
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("时间线展示号码徽标并将用户回复标为回声", async () => {
    const fetch = vi.fn().mockImplementation(async () =>
      response({
        badge: { blacklisted: true, blacklist_source: "reply_optout", recv_30d: 3 },
        truncated: true,
        events: [
          {
            ts: "2026-07-12T08:02:00+08:00",
            direction: "in",
            category: "notice",
            batch_no: "BATCH-1",
            content: "退订",
            status: null,
            sender: "用户",
          },
        ],
      }),
    )
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(MessageView, { global: { plugins: [createPinia(), ElementPlus] } })
    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")
    await wrapper.get("[data-testid='message-view-timeline']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/web/messages/timeline")
    expect(fetch.mock.calls[0][1]).toEqual(expect.objectContaining({ method: "POST" }))
    expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toEqual({ phone: "13800138000" })
    expect(String(fetch.mock.calls[0][0])).not.toContain("phone=")
    expect(wrapper.text()).toContain("已在黑名单")
    expect(wrapper.text()).toContain("近30日确认送达")
    expect(wrapper.text()).toContain("3 条")
    expect(wrapper.text()).toContain("↩ 用户回复")
    // 时间线按上海日历日分组（lib/time shanghaiDateKey）
    expect(wrapper.text()).toContain("2026-07-12")
    expect(wrapper.text()).toContain("仅显示最近 500 条")
    expect(wrapper.text()).toContain("来源 回复退订")
    expect(wrapper.text()).not.toContain("已入回复查询")
    expect(wrapper.text()).not.toContain("已触发退订")
    vi.unstubAllGlobals()
  })

  it("时间线视图授权查看复用首条消息 id 完成解密", async () => {
    const badge = { blacklisted: false, blacklist_source: null, recv_30d: 1 }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          badge,
          truncated: false,
          events: [
            {
              ts: "2026-07-12T08:02:00+08:00",
              direction: "out",
              category: "notice",
              batch_no: "BATCH-1",
              content: "系统通知",
              status: "delivered",
              sender: "通知应用",
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        response({
          total: 1,
          badge,
          items: [
            {
              id: 9,
              phone: "138****8000",
              status: "delivered",
              report_desc: null,
              report_time: null,
              created_at: "2026-07-12T08:02:00+08:00",
              batch_no: "BATCH-1",
              category: "notice",
              content: "系统通知",
              sender: "通知应用",
            },
          ],
        }),
      )
      .mockResolvedValueOnce(response({ phone: "13800138000" }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "admin"
    const wrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")
    await wrapper.get("[data-testid='message-view-timeline']").trigger("click")
    await flushPromises()

    await wrapper.get("[data-testid='message-phone-decrypt']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[1][0]).toBe("/api/v1/web/messages")
    expect(fetch.mock.calls[2][0]).toBe("/api/v1/web/messages/9/phone/decrypt")
    expect(wrapper.text()).toContain("13800138000")
    expect(wrapper.text()).toContain("已解密")
    vi.unstubAllGlobals()
  })

  it("批次行点击与键盘 Enter 均可打开详情抽屉，筛选选项文案来自共享标签", async () => {
    const batch = {
      batch_no: "BATCH-ROW",
      category: "notice",
      channel: "api",
      app_name: "通知应用",
      creator: "operator-a",
      dept: "平台部",
      content: "系统通知",
      status: "completed",
      deferred_reason: null,
      resend_of: null,
      is_test: false,
      segments: 1,
      quota_cost: 2,
      total: 2,
      removed_freq_limit: 0,
      pending: 0,
      sent: 0,
      delivered: 1,
      failed: 1,
      unknown: 0,
      other: 0,
      scheduled_at: null,
      created_at: "2026-07-12T08:00:00+08:00",
    }
    const fetch = vi.fn(async (input: string) => {
      const url = String(input)
      if (url.includes("/web/batches?")) return response({ total: 1, status_counts: {}, items: [batch] })
      if (url.includes("/batches/BATCH-ROW/details")) return response({ total: 0, items: [] })
      if (url.endsWith("/batches/BATCH-ROW")) return response(batch)
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    // 类别 / 渠道选项由 lib/labels 单点派生（全部 + 映射键序）
    const segTexts = (testid: string) =>
      wrapper
        .get(`[data-testid='${testid}']`)
        .findAll("button")
        .map((button) => button.text())
    expect(segTexts("batch-category-filter")).toEqual(["全部", "验证码", "通知", "营销"])
    expect(segTexts("batch-channel-filter")).toEqual(["全部", "API", "Web"])

    const detailButton = () => wrapper.findAll("button").find((item) => item.text().includes("查看详情"))!
    expect(detailButton().attributes("aria-label")).toBe("查看批次 BATCH-ROW 的详情")

    // 行点击打开抽屉（el-table row-click，ApprovalList 行点击模式在 el-table 上的等价实现）
    await wrapper.find(".query-table tbody tr").trigger("click")
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(wrapper.find(".batch-hero-nums").exists()).toBe(true)
    // 结果构成百分比仍为占受理总数的份额（formatPercent 展示层，非成功率口径）
    expect(wrapper.get(".batch-hero-nums").text()).toContain("50.0%")

    // 关闭后键盘 Enter 同样可达（焦点在操作列按钮时）
    await wrapper.find(".batch-drawer .el-drawer__close-btn").trigger("click")
    await flushPromises()
    await detailButton().trigger("keydown.enter")
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(5)
    expect(wrapper.find(".batch-hero-nums").exists()).toBe(true)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("批次查询时间范围按 ISO8601 +08:00 提交", async () => {
    const fetch = vi.fn(async (input: string) => {
      if (String(input).includes("/web/batches?")) return response({ total: 0, status_counts: {}, items: [] })
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mountBatch(pinia)
    await flushPromises()

    const picker = wrapper.findComponent({ name: "ElDatePicker" })
    picker.vm.$emit("update:modelValue", ["2026-07-12 00:00:00", "2026-07-12 23:59:00"])
    await wrapper.find("form.batch-filter").trigger("submit")
    await flushPromises()

    const url = String(fetch.mock.calls.at(-1)![0])
    expect(url).toContain("start=2026-07-12T00%3A00%3A00%2B08%3A00")
    expect(url).toContain("end=2026-07-12T23%3A59%3A00%2B08%3A00")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("号码查询时间范围按 ISO8601 +08:00 提交", async () => {
    const fetch = vi.fn().mockImplementation(async () => response({ total: 0, badge: null, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const pinia = createPinia()
    setActivePinia(pinia)
    useSessionStore().role = "viewer"
    const wrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    await wrapper.find('input[placeholder="输入 11 位手机号"]').setValue("13800138000")

    const picker = wrapper.findComponent({ name: "ElDatePicker" })
    picker.vm.$emit("update:modelValue", ["2026-07-12 00:00:00", "2026-07-12 23:59:00"])
    await wrapper.find("form").trigger("submit")
    await flushPromises()

    expect(JSON.parse(String(fetch.mock.calls.at(-1)![1].body))).toEqual({
      phone: "13800138000",
      start: "2026-07-12T00:00:00+08:00",
      end: "2026-07-12T23:59:00+08:00",
      page: 1,
    })
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
})
