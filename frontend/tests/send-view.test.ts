import { createViewRouter } from "./view-router"
import { flushPromises, mount } from "@vue/test-utils"
import type { VueWrapper } from "@vue/test-utils"
import ElementPlus from "element-plus"
import { createMemoryHistory, createRouter } from "vue-router"
import { vi } from "vitest"

import BillingSegments from "../src/components/BillingSegments.vue"
import SendView from "../src/views/SendView.vue"

function mountSend() {
  return mount(SendView, { global: { plugins: [ElementPlus, createViewRouter()] } })
}

describe("人工发送工作台", () => {
  it("测试发送显示后端运行策略中的号码上限", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (url: string) =>
          new Response(
            JSON.stringify(String(url).endsWith("/reports/dashboard") ? { ui_policy: { test_send_max: 7 } } : []),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
      ),
    )
    const wrapper = mountSend()
    await flushPromises()

    expect(wrapper.text()).toContain("≤7 个号码")
    expect(wrapper.text()).not.toContain("号码上限以系统参数为准")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("BillingSegments 只按服务端分段数据渲染", () => {
    const wrapper = mount(BillingSegments, {
      props: {
        parts: [
          { used: 67, capacity: 67, partial: false },
          { used: 13, capacity: 67, partial: true },
        ],
      },
    })

    const parts = wrapper.findAll("[data-testid='segment-part']")
    expect(parts).toHaveLength(2)
    expect(parts[0].attributes("title")).toContain("67/67")
    expect(parts[1].attributes("title")).toContain("13/67")
    // 设计规范：末段斜纹填充，恒显 1 个灰色 ghost 块提示下一段边界
    expect(wrapper.findAll(".segment-fill.partial")).toHaveLength(1)
    expect(wrapper.findAll(".segment-ghost")).toHaveLength(1)
    wrapper.unmount()
  })

  it("粘贴号码格式无效时即时提示并禁止提交", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockImplementation(
          async () =>
            new Response(JSON.stringify([]), { status: 200, headers: { "Content-Type": "application/json" } }),
        ),
    )
    const wrapper = mountSend()
    const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string } }
    vm.form.content = "维护通知"
    // 10 位号码不满足 ^1\d{10}$，服务端必然 400；客户端必须先行拦截并说明原因。
    vm.form.mobilesText = "13800138000\n1376660000"
    await wrapper.vm.$nextTick()

    const hint = wrapper.get("[data-testid='invalid-mobiles-hint']")
    expect(hint.text()).toContain("1 个号码格式无效")
    expect(hint.text()).toContain("1376660000")
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeDefined()

    vm.form.mobilesText = "13800138000\n13766600001"
    await wrapper.vm.$nextTick()
    expect(wrapper.find("[data-testid='invalid-mobiles-hint']").exists()).toBe(false)
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeUndefined()
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("营销发送未勾选同意时禁止提交", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockImplementation(
          async () =>
            new Response(JSON.stringify([]), { status: 200, headers: { "Content-Type": "application/json" } }),
        ),
    )
    const wrapper = mountSend()

    await wrapper.get("[data-testid='category-market']").trigger("click")

    expect(wrapper.get("[data-testid='market-consent']").text()).toContain("已同意接收营销信息")
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeDefined()
    expect(wrapper.text()).toContain("勾选行为与操作人将写入审计日志")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("只提供已审核模板并按变量规格生成渲染预览", async () => {
    const templates = [
      {
        id: 7,
        name: "登录验证码",
        content: "验证码{1}，{2}分钟内有效",
        var_specs: [
          { pos: 1, max_len: 6 },
          { pos: 2, max_len: 2 },
        ],
        dept: "业务一部",
        vendor_template_id: "T7",
        vendor_state: "approved",
        vendor_reject_reason: null,
      },
      {
        id: 8,
        name: "未审核模板",
        content: "草稿{1}",
        var_specs: [{ pos: 1, max_len: 4 }],
        dept: "业务一部",
        vendor_template_id: null,
        vendor_state: "pending",
        vendor_reject_reason: null,
      },
    ]
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockImplementation(
          async () =>
            new Response(JSON.stringify(templates), { status: 200, headers: { "Content-Type": "application/json" } }),
        ),
    )
    const wrapper = mountSend()
    await flushPromises()
    ;(wrapper.vm as unknown as { form: { contentMode: string } }).form.contentMode = "template"
    await wrapper.vm.$nextTick()

    const options = wrapper.findAllComponents({ name: "ElOption" }).map((item) => item.props("label"))
    expect(options).toContain("登录验证码")
    expect(options).not.toContain("未审核模板")
    const select = wrapper.findComponent({ name: "ElSelect" }) as VueWrapper
    select.vm.$emit("update:modelValue", "7")
    select.vm.$emit("change", "7")
    await wrapper.vm.$nextTick()
    expect(wrapper.findAll("[data-testid='template-param']")).toHaveLength(2)
    expect(wrapper.text()).toContain("模板渲染预览")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("模板管理跳转的 template_id query 预选已审核模板", async () => {
    const templates = [
      {
        id: 7,
        name: "登录验证码",
        content: "验证码{1}，{2}分钟内有效",
        var_specs: [
          { pos: 1, max_len: 6 },
          { pos: 2, max_len: 2 },
        ],
        dept: "业务一部",
        vendor_template_id: "T7",
        vendor_state: "approved",
        vendor_reject_reason: null,
      },
      {
        id: 8,
        name: "未审核模板",
        content: "草稿{1}",
        var_specs: [{ pos: 1, max_len: 4 }],
        dept: "业务一部",
        vendor_template_id: null,
        vendor_state: "pending",
        vendor_reject_reason: null,
      },
    ]
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockImplementation(
          async () =>
            new Response(JSON.stringify(templates), { status: 200, headers: { "Content-Type": "application/json" } }),
        ),
    )
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/send", component: SendView }],
    })
    await router.push({ path: "/send", query: { template_id: "7" } })
    await router.isReady()
    const wrapper = mount(SendView, {
      global: {
        plugins: [ElementPlus, router],
      },
    })
    await flushPromises()

    const vm = wrapper.vm as unknown as { form: { contentMode: string; templateId: string } }
    expect(vm.form.contentMode).toBe("template")
    expect(vm.form.templateId).toBe("7")
    await wrapper.vm.$nextTick()
    expect(wrapper.findAll("[data-testid='template-param']")).toHaveLength(2)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("template_id query 指向未通过审核或不存在的模板时不预选", async () => {
    const templates = [
      {
        id: 8,
        name: "未审核模板",
        content: "草稿{1}",
        var_specs: [{ pos: 1, max_len: 4 }],
        dept: "业务一部",
        vendor_template_id: null,
        vendor_state: "pending",
        vendor_reject_reason: null,
      },
    ]
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockImplementation(
          async () =>
            new Response(JSON.stringify(templates), { status: 200, headers: { "Content-Type": "application/json" } }),
        ),
    )
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/send", component: SendView }],
    })
    await router.push({ path: "/send", query: { template_id: "8" } })
    await router.isReady()
    const wrapper = mount(SendView, {
      global: {
        plugins: [ElementPlus, router],
      },
    })
    await flushPromises()

    const vm = wrapper.vm as unknown as { form: { contentMode: string; templateId: string } }
    expect(vm.form.contentMode).toBe("content")
    expect(vm.form.templateId).toBe("")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("剔除清单使用带 Bearer 的按钮下载而不是裸链接", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    const importId = "c0a80101-0000-4000-8000-000000000001"
    const imported = {
      import_id: importId,
      valid: 1,
      invalid: 1,
      duplicate: 0,
      blacklisted: 0,
      invalid_download_url: `/api/v1/web/messages/import/${importId}/invalid-file`,
      expires_at: new Date(Date.now() + 3600_000).toISOString(),
      status: "ready" as const,
      error: null,
    }
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/v1/web/templates")
        return new Response(JSON.stringify([]), { status: 200, headers: { "Content-Type": "application/json" } })
      if (url === imported.invalid_download_url)
        return new Response("masked", { status: 200, headers: { "Content-Type": "text/csv" } })
      expect(init?.method).toBe("POST")
      return new Response(JSON.stringify(imported), { status: 200, headers: { "Content-Type": "application/json" } })
    })
    vi.stubGlobal("fetch", fetch)
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: vi.fn(() => "blob:masked"),
        revokeObjectURL: vi.fn(),
      }),
    )
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined)
    const wrapper = mountSend()
    ;(wrapper.vm as unknown as { form: { source: string } }).form.source = "import"
    await wrapper.vm.$nextTick()
    const upload = wrapper.findComponent({ name: "ElUpload" })
    await (upload.props("httpRequest") as (options: object) => Promise<void>)({
      file: new File(["phone"], "phones.csv"),
      onSuccess: vi.fn(),
    })
    await flushPromises()

    const download = wrapper.get("[data-testid='download-invalid']")
    expect(download.element.tagName).toBe("BUTTON")
    await download.trigger("click")
    await flushPromises()
    expect(fetch).toHaveBeenCalledWith(
      imported.invalid_download_url,
      expect.objectContaining({ headers: expect.objectContaining({ Authorization: expect.any(String) }) }),
    )
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("网络重试复用同一幂等键，修改内容后轮换新键", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    const sentBodies: Array<{ biz_id: string; remark?: string }> = []
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      const target = String(url)
      if (target.endsWith("/templates") || target.endsWith("/reports/dashboard")) {
        return new Response(
          JSON.stringify(target.endsWith("/reports/dashboard") ? { ui_policy: { test_send_max: 5 } } : []),
          { status: 200, headers: { "Content-Type": "application/json" } },
        )
      }
      if (target.endsWith("/messages/send")) {
        sentBodies.push(JSON.parse(String(init?.body)) as { biz_id: string })
        if (sentBodies.length === 1) {
          return new Response(JSON.stringify({ code: "INTERNAL_ERROR", message: "网络丢失", detail: null }), {
            status: 500,
            headers: { "Content-Type": "application/json" },
          })
        }
        return new Response(
          JSON.stringify({
            batch_no: "b1",
            status: "queued",
            accepted: 1,
            removed_duplicate: 0,
            removed_blacklist: 0,
            removed_freq_limit: 0,
            est_segments: 1,
            quota_cost: 1,
            idempotent: false,
            deferred_reason: null,
            scheduled_at: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        )
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { "Content-Type": "application/json" } })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mountSend()
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      form: { category: string; mobilesText: string; content: string }
    }
    vm.form.category = "notice"
    vm.form.mobilesText = "13800138000"
    vm.form.content = "维护通知"
    await wrapper.vm.$nextTick()

    const remark = "𠮷".repeat(200)
    const remarkInput = wrapper.get<HTMLInputElement>("input[placeholder^='发送备注']")
    expect(remarkInput.element.hasAttribute("maxlength")).toBe(false)
    await remarkInput.setValue(remark)
    await wrapper.get("[data-testid='send-button']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='send-button']").trigger("click")
    await flushPromises()

    expect(sentBodies).toHaveLength(2)
    expect(sentBodies.map((payload) => payload.remark)).toEqual([remark, remark])
    expect(sentBodies[0].biz_id).toBe(sentBodies[1].biz_id)
    // 契约 biz_id 最长 32 字符：UUID 必须去掉连字符，否则服务端 400 INVALID_PARAM。
    expect(sentBodies[0].biz_id).toMatch(/^[0-9a-f]{32}$/)

    vm.form.content = "维护通知（改期）"
    await wrapper.vm.$nextTick()
    await wrapper.get("[data-testid='send-button']").trigger("click")
    await flushPromises()

    expect(sentBodies).toHaveLength(3)
    expect(sentBodies[2].biz_id).not.toBe(sentBodies[0].biz_id)
    wrapper.unmount()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it.each([
    {
      name: "普通受理",
      result: {
        batch_no: "b-new",
        status: "queued" as const,
        accepted: 1,
        removed_duplicate: 0,
        removed_blacklist: 0,
        removed_freq_limit: 0,
        est_segments: 1,
        quota_cost: 1,
        idempotent: false,
        deferred_reason: null,
        scheduled_at: null,
      },
      expected: "批次 b-new 已受理，状态：排队中",
      unexpected: ["queued", "幂等命中", "窗外转定时"],
    },
    {
      name: "幂等命中",
      result: {
        batch_no: "b-hit",
        status: "queued" as const,
        accepted: 1,
        removed_duplicate: 0,
        removed_blacklist: 0,
        removed_freq_limit: 0,
        est_segments: 1,
        quota_cost: 1,
        idempotent: true,
        deferred_reason: null,
        scheduled_at: null,
      },
      expected: "本次为幂等命中，返回历史批次，未重复发送",
      unexpected: ["queued"],
    },
    {
      name: "窗外转定时",
      result: {
        batch_no: "b-defer",
        status: "scheduled" as const,
        accepted: 1,
        removed_duplicate: 0,
        removed_blacklist: 0,
        removed_freq_limit: 0,
        est_segments: 1,
        quota_cost: 1,
        idempotent: false,
        deferred_reason: "market_window",
        scheduled_at: "2026-09-06T10:00:00+08:00",
      },
      expected: "超出营销发送时间窗，已转为定时发送",
      unexpected: ["scheduled", "market_window"],
    },
  ])("成功提示：$name 使用中文并区分幂等与转定时", async ({ result, expected, unexpected }) => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const target = String(url)
        if (target.endsWith("/templates") || target.endsWith("/reports/dashboard")) {
          return new Response(
            JSON.stringify(target.endsWith("/reports/dashboard") ? { ui_policy: { test_send_max: 5 } } : []),
            { status: 200, headers: { "Content-Type": "application/json" } },
          )
        }
        if (target.endsWith("/messages/send")) {
          return new Response(JSON.stringify(result), { status: 200, headers: { "Content-Type": "application/json" } })
        }
        return new Response(JSON.stringify({}), { status: 200, headers: { "Content-Type": "application/json" } })
      }),
    )
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      form: { category: string; mobilesText: string; content: string }
    }
    vm.form.category = "notice"
    vm.form.mobilesText = "13800138000"
    vm.form.content = "维护通知"
    await wrapper.vm.$nextTick()
    await wrapper.get("[data-testid='send-button']").trigger("click")
    await flushPromises()

    expect(wrapper.text()).toContain(expected)
    expect(wrapper.text()).toContain(`批次 ${result.batch_no} 已受理`)
    for (const phrase of unexpected) {
      expect(wrapper.text()).not.toContain(phrase)
    }
    wrapper.unmount()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  const basePreview = {
    final_length: 12,
    est_segments: 1,
    quota_cost: 2,
    segment_parts: [{ used: 12, capacity: 70, partial: true }],
    next_segment_at: 59,
    approval_required: false,
    unsubscribe_appended: false,
    final_content: "【平台】维护通知",
    deferred_reason: null,
    quota: { used: 3412, limit: 20000, remaining: 16588 } as {
      used: number
      limit: number
      remaining: number | null
    } | null,
  }

  function stubPreviewFetch(previewBody: unknown, previewStatus = 200) {
    return vi.fn(async (url: string) => {
      const target = String(url)
      if (target.endsWith("/billing/preview")) {
        return new Response(JSON.stringify(previewBody), {
          status: previewStatus,
          headers: { "Content-Type": "application/json" },
        })
      }
      if (target.endsWith("/reports/dashboard")) {
        return new Response(JSON.stringify({ ui_policy: { test_send_max: 5 } }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      }
      return new Response(JSON.stringify([]), { status: 200, headers: { "Content-Type": "application/json" } })
    })
  }

  it("自动预检展示最终内容、计费算式与配额摘要", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    vi.stubGlobal("fetch", stubPreviewFetch(basePreview))
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string; signName: string } }
    vm.form.mobilesText = "13800138000\n13800138001"
    vm.form.content = "维护通知"
    vm.form.signName = "平台"
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(650)
    await flushPromises()

    expect(wrapper.get("[data-testid='final-content']").text()).toBe("【平台】维护通知")
    expect(wrapper.text()).toContain("2 号码 × 1 计费条 =")
    expect(wrapper.text()).toContain("3,412 / 20,000")
    expect(wrapper.get("[data-testid='send-button']").text()).toContain("立即发送")
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it("同人数号码格式变坏或大文本解析期间，立即撤下上次的计费、审批和配额", async () => {
    vi.useFakeTimers()
    const request = stubPreviewFetch({ ...basePreview, approval_required: true })
    const calls = () => request.mock.calls.filter(([url]) => String(url).endsWith("/billing/preview")).length
    vi.stubGlobal("fetch", request)
    const wrapper = mountSend()
    try {
      await flushPromises()
      const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string } }
      const valid = ["1" + "3".repeat(10), "1" + "5".repeat(10)].join("\n")
      vm.form.mobilesText = valid
      vm.form.content = "维护通知"
      await wrapper.vm.$nextTick()
      await vi.advanceTimersByTimeAsync(650)
      await flushPromises()
      expect(wrapper.text()).toContain("达到通知审批阈值")
      expect(wrapper.text()).toContain("3,412 / 20,000")
      for (const [index, text] of [valid.slice(0, -1), valid + " ".repeat(2_100)].entries()) {
        vm.form.mobilesText = text
        await wrapper.vm.$nextTick()
        expect(wrapper.find("[data-testid='final-content']").exists()).toBe(false)
        expect(wrapper.text()).not.toContain("3,412 / 20,000")
        expect(wrapper.text()).not.toContain("达到通知审批阈值")
        expect(wrapper.get("[data-testid='send-button']").text()).not.toContain("提交审批")
        await vi.advanceTimersByTimeAsync(700)
        expect(calls()).toBe(1 + index)
        if (!index) vm.form.mobilesText = valid
        await wrapper.vm.$nextTick()
        await vi.advanceTimersByTimeAsync(650)
        await flushPromises()
        expect(calls()).toBe(2 + index)
        expect(wrapper.text()).toContain("达到通知审批阈值")
      }
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
      vi.unstubAllGlobals()
    }
  })

  it("营销预检明确拒绝后，重新预检成功才解除同一草稿的发送禁用", async () => {
    vi.useFakeTimers()
    const request = stubPreviewFetch({ code: "INVALID_PARAM", message: "请补齐退订语", detail: null }, 400)
    vi.stubGlobal("fetch", request)
    const wrapper = mountSend()
    try {
      await flushPromises()
      const vm = wrapper.vm as unknown as { form: Record<string, unknown> }
      Object.assign(vm.form, {
        category: "market",
        content: "活动通知",
        consentConfirmed: true,
        mobilesText: "1" + "3".repeat(10),
      })
      await wrapper.vm.$nextTick()
      await vi.advanceTimersByTimeAsync(650)
      await flushPromises()
      const button = wrapper.get("[data-testid='send-button']")
      expect(wrapper.get(".preview-error").text()).toContain("请补齐退订语")
      expect(button.attributes("disabled")).toBeDefined()
      request.mockImplementation(stubPreviewFetch({ code: "DEPENDENCY_UNAVAILABLE", message: "暂不可用" }, 503))
      await wrapper.get(".preview-error button").trigger("click")
      await flushPromises()
      expect(button.attributes("disabled")).toBeDefined()
      request.mockImplementation(
        stubPreviewFetch({ ...basePreview, unsubscribe_appended: true, final_content: "活动通知回T退订" }),
      )
      await wrapper.get(".preview-error button").trigger("click")
      expect(button.attributes("disabled")).toBeDefined()
      await flushPromises()
      expect(button.attributes("disabled")).toBeUndefined()
      expect(request.mock.calls.some(([url]) => String(url).endsWith("/messages/send"))).toBe(false)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
      vi.unstubAllGlobals()
    }
  })

  it("异常预检响应只提示重新预检，重试不会提交短信", async () => {
    vi.useFakeTimers()
    const request = stubPreviewFetch({ ...basePreview, quota_cost: null })
    vi.stubGlobal("fetch", request)
    const wrapper = mountSend()
    try {
      await flushPromises()
      const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string } }
      vm.form.mobilesText = "1" + "3".repeat(10)
      vm.form.content = "维护通知"
      await wrapper.vm.$nextTick()
      await vi.advanceTimersByTimeAsync(650)
      await flushPromises()
      expect(wrapper.text()).toContain("预检结果不完整")
      expect(wrapper.text()).not.toContain("等待服务端预检")
      request.mockImplementation(stubPreviewFetch({ ...basePreview, quota_cost: 1 }))
      await wrapper.get(".preview-error button").trigger("click")
      await flushPromises()
      expect(wrapper.find(".preview-error").exists()).toBe(false)
      expect(wrapper.get("[data-testid='final-content']").text()).toBe(basePreview.final_content)
      expect(request.mock.calls.filter(([url]) => String(url).endsWith("/billing/preview"))).toHaveLength(2)
      expect(request.mock.calls.some(([url]) => String(url).endsWith("/messages/send"))).toBe(false)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
      vi.unstubAllGlobals()
    }
  })

  it("窗外营销测试发送显示立即发送，关闭测试后才显示安排发送", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    vi.stubGlobal("fetch", stubPreviewFetch({ ...basePreview, deferred_reason: "market_window" }))
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      form: {
        mobilesText: string
        content: string
        category: "notice" | "market"
        consentConfirmed: boolean
        isTest: boolean
      }
    }
    vm.form.category = "market"
    vm.form.consentConfirmed = true
    vm.form.isTest = true
    vm.form.mobilesText = "13800138000"
    vm.form.content = "活动通知"
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(650)
    await flushPromises()

    const button = wrapper.get("[data-testid='send-button']")
    expect(button.text()).toContain("立即发送")
    expect(button.text()).not.toContain("安排发送")

    vm.form.isTest = false
    await wrapper.vm.$nextTick()
    expect(button.text()).not.toContain("安排发送")
    await vi.advanceTimersByTimeAsync(650)
    await flushPromises()
    expect(button.text()).toContain("安排发送")
    expect(wrapper.text()).toContain("当前处于营销时间窗外")
    expect(wrapper.text()).not.toContain("当前处于营销时间窗外（默认 08:00–21:00）")
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it("配额投影不可用时降级展示而不阻断预检", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    vi.stubGlobal("fetch", stubPreviewFetch({ ...basePreview, quota: null }))
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string } }
    vm.form.mobilesText = "13800138000"
    vm.form.content = "维护通知"
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(650)
    await flushPromises()

    expect(wrapper.text()).toContain("配额投影暂不可确认")
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeUndefined()
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it("文件导入展示解析状态并回填四类计数", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-08-20T09:40:58+08:00"))
    const importId = "c0a80101-0000-4000-8000-000000000009"
    const readyBody = {
      import_id: importId,
      valid: 3,
      invalid: 1,
      duplicate: 1,
      blacklisted: 0,
      invalid_download_url: `/api/v1/web/messages/import/${importId}/invalid-file`,
      expires_at: "2026-08-20T09:41:00+08:00",
      status: "ready",
      error: null,
    }
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      const target = String(url)
      if (target.endsWith("/messages/import") && init?.method === "POST") {
        return new Response(JSON.stringify({ ...readyBody, valid: 0, status: "pending" }), {
          status: 202,
          headers: { "Content-Type": "application/json" },
        })
      }
      if (target.endsWith(`/messages/import/${importId}`)) {
        return new Response(JSON.stringify(readyBody), { status: 200, headers: { "Content-Type": "application/json" } })
      }
      if (target.endsWith("/reports/dashboard")) {
        return new Response(JSON.stringify({ ui_policy: { test_send_max: 5 } }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      }
      return new Response(JSON.stringify([]), { status: 200, headers: { "Content-Type": "application/json" } })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mountSend()
    await flushPromises()
    ;(wrapper.vm as unknown as { form: { source: string } }).form.source = "import"
    await wrapper.vm.$nextTick()
    const upload = wrapper.findComponent({ name: "ElUpload" })
    const request = upload.props("httpRequest") as (options: object) => Promise<void>
    const pending = request({ file: new File(["phone"], "phones.csv"), onSuccess: vi.fn() })
    await wrapper.vm.$nextTick()
    expect(wrapper.get("[data-testid='import-parsing']").text()).toContain("phones.csv")
    await vi.advanceTimersByTimeAsync(300)
    await pending
    await flushPromises()

    const ready = wrapper.get("[data-testid='import-ready']")
    expect(ready.text()).toContain("有效")
    expect(ready.text()).toContain("3")
    expect(ready.text()).toContain("格式无效")
    expect(ready.text()).toContain("2026-08-20 09:41")
    expect(ready.text()).not.toContain("24 小时")
    const draft = wrapper.vm as unknown as { form: { content: string }; submit: () => Promise<void> }
    draft.form.content = "通知"
    await wrapper.vm.$nextTick()
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeUndefined()
    await vi.advanceTimersByTimeAsync(2100)
    expect(ready.text()).toContain("已过期")
    expect(wrapper.get("[data-testid='download-invalid']").attributes("disabled")).toBeDefined()
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeDefined()
    await draft.submit()
    expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/messages/send"))).toBe(false)
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it("营销窗内显示提示行且达审批阈值时主按钮呈审批语义", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    vi.stubGlobal("fetch", stubPreviewFetch({ ...basePreview, approval_required: true }))
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      form: { category: string; mobilesText: string; content: string; consentConfirmed: boolean }
    }
    vm.form.category = "market"
    vm.form.mobilesText = "13800138000\n13800138001"
    vm.form.content = "维护通知"
    vm.form.consentConfirmed = true
    await wrapper.vm.$nextTick()
    await vi.advanceTimersByTimeAsync(650)
    await flushPromises()

    expect(wrapper.text()).toContain("当前处于营销时间窗内")
    expect(wrapper.text()).not.toContain("当前处于营销时间窗内（08:00–21:00）")
    expect(wrapper.text()).toContain("以服务端配置的时间窗为准")
    const button = wrapper.get("[data-testid='send-button']")
    expect(button.classes()).toContain("approval")
    expect(button.text()).toContain("提交审批")
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it("粘贴预检按去重后口径预估计费", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    vi.stubGlobal("matchMedia", (query: string) =>
      Object.assign(new EventTarget(), { matches: query === "(max-width: 760px)" }),
    )
    const bodies: Array<{ accepted_count: number }> = []
    const base = stubPreviewFetch(basePreview)
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).endsWith("/billing/preview")) {
          bodies.push(JSON.parse(String(init?.body)) as { accepted_count: number })
        }
        return base(url)
      }),
    )
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string } }
    vm.form.mobilesText = "13800138000\n13800138001\n13800138000"
    vm.form.content = "维护通知"
    await wrapper.vm.$nextTick()
    await vi.waitFor(() => expect(bodies.at(-1)?.accepted_count).toBe(2))
    expect(wrapper.get("[data-testid='audience-removed']").text()).toMatch(/重复\s*1/)
    const jump = wrapper.get("[data-testid='send-jumpbar']")
    expect(jump.text()).toMatch(/2\s*个号码/)
    expect(jump.text()).toContain("查看发送确认")
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })

  it("测试发送超出号码上限即时提示并禁止提交", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async (url: string) =>
          new Response(
            JSON.stringify(String(url).endsWith("/reports/dashboard") ? { ui_policy: { test_send_max: 1 } } : []),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
      ),
    )
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      form: { mobilesText: string; content: string; isTest: boolean; scheduledAt: string }
    }
    vm.form.mobilesText = "13800138000\n13800138001"
    vm.form.content = "维护通知"
    vm.form.scheduledAt = "2026-08-20T09:00:00+08:00"
    vm.form.isTest = true
    await wrapper.vm.$nextTick()

    expect(wrapper.get("[data-testid='test-limit-hint']").text()).toContain("最多 1 个号码")
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeDefined()
    // 测试发送与定时互斥：勾选即清除已选时间
    expect(vm.form.scheduledAt).toBe("")

    vm.form.isTest = false
    await wrapper.vm.$nextTick()
    expect(wrapper.find("[data-testid='test-limit-hint']").exists()).toBe(false)
    expect(wrapper.get("[data-testid='send-button']").attributes("disabled")).toBeUndefined()
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("大文本粘贴的号码统计在 300ms 防抖后刷新", async () => {
    vi.useFakeTimers()
    vi.stubGlobal("fetch", stubPreviewFetch(basePreview))
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { mobilesText: string } }
    const mobiles = Array.from({ length: 300 }, (_, index) => `139${String(index).padStart(8, "0")}`)

    // 300 行约 3,600 字，超过同步解析阈值进入防抖路径
    vm.form.mobilesText = mobiles.join("\n")
    await wrapper.vm.$nextTick()
    expect(wrapper.find("[data-testid='phone-stats']").exists()).toBe(false)

    await vi.advanceTimersByTimeAsync(299)
    expect(wrapper.find("[data-testid='phone-stats']").exists()).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    const stats = wrapper.get("[data-testid='phone-stats']").text()
    expect(stats).toContain("300")
    expect(stats).toContain("格式无效")
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it("防抖窗口内提交时强制落盘最新号码解析", async () => {
    sessionStorage.setItem("sms_token", "jwt")
    vi.useFakeTimers()
    const sentBodies: Array<{ mobiles?: string[] }> = []
    const base = stubPreviewFetch(basePreview)
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const target = String(url)
        if (target.endsWith("/messages/send")) {
          sentBodies.push(JSON.parse(String(init?.body)) as { mobiles?: string[] })
          return new Response(
            JSON.stringify({
              batch_no: "b-big",
              status: "queued",
              accepted: 301,
              removed_duplicate: 0,
              removed_blacklist: 0,
              removed_freq_limit: 0,
              est_segments: 1,
              quota_cost: 301,
              idempotent: false,
              deferred_reason: null,
              scheduled_at: null,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          )
        }
        return base(url)
      }),
    )
    const wrapper = mountSend()
    await flushPromises()
    const vm = wrapper.vm as unknown as { form: { mobilesText: string; content: string } }
    vm.form.content = "维护通知"

    // 先小文本同步解析，按钮处于可提交状态
    vm.form.mobilesText = "13800138000"
    await wrapper.vm.$nextTick()
    expect(wrapper.get("[data-testid='phone-stats']").text()).toMatch(/共\s*1/)

    // 追加大文本进入防抖路径；不等 300ms 防抖直接提交
    const appended = Array.from({ length: 300 }, (_, index) => `139${String(index).padStart(8, "0")}`)
    vm.form.mobilesText = ["13800138000", ...appended].join("\n")
    await wrapper.vm.$nextTick()
    expect(wrapper.get("[data-testid='phone-stats']").text()).toMatch(/共\s*1/)

    await wrapper.get("[data-testid='send-button']").trigger("click")
    await flushPromises()

    // 提交路径 flush 待定防抖：payload 必须包含全部 301 个最新号码，而不是窗口前的 1 个
    expect(sentBodies).toHaveLength(1)
    expect(sentBodies[0].mobiles).toHaveLength(301)
    expect(sentBodies[0].mobiles?.at(-1)).toBe("13900000299")
    expect(wrapper.get("[data-testid='phone-stats']").text()).toMatch(/共\s*301/)
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    sessionStorage.removeItem("sms_token")
  })
})
