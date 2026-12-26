import { createViewRouter } from "./view-router"
import { createPinia, setActivePinia } from "pinia"
import { useSessionStore } from "../src/stores/session"
import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus from "element-plus"
import { beforeEach, describe, expect, it, vi } from "vitest"
import type { SendResult, WebMessagePayload } from "../src/api/webMessages"
import { ApiRequestError } from "../src/api/client"

const api = vi.hoisted(() => ({
  listTemplates: vi.fn().mockResolvedValue([]),
  listSigns: vi.fn().mockResolvedValue([]),
  sendWebMessage: vi.fn(),
  previewBilling: vi.fn().mockResolvedValue(null),
}))
vi.mock("../src/api/webMessages", () => api)
vi.mock("../src/api/templates", () => ({ listTemplates: api.listTemplates }))
vi.mock("../src/api/signs", () => ({ listSigns: api.listSigns }))
import SendView from "../src/views/SendView.vue"

type Editor = {
  form: {
    content: string
    contentMode: "content" | "template"
    mobilesText: string
    remark: string
    scheduleEnabled: boolean
    scheduledAt: string
  }
  pastedMobiles: string[]
  busy: boolean
  sendResult: SendResult | null
  submit: () => Promise<void>
  resetForAnother: () => void
}
function result(batch = "synthetic-batch"): SendResult {
  return {
    batch_no: batch,
    status: "queued",
    accepted: 1,
    removed_duplicate: 0,
    removed_blacklist: 0,
    removed_freq_limit: 0,
    quota_cost: 1,
  } as SendResult
}
async function setup(router = createViewRouter()) {
  const wrapper = mount(SendView, { global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  const vm = wrapper.vm as unknown as Editor
  vm.form.content = "合成通知"
  vm.form.mobilesText = "199" + "0".repeat(7) + "1"
  await wrapper.vm.$nextTick()
  return { wrapper, vm }
}
beforeEach(() => {
  setActivePinia(createPinia())
  api.sendWebMessage.mockReset()
})

describe("提交快照与草稿生命周期", () => {
  it.each(["accepted", "unknown", "error"])("迟到的模板响应不覆盖已编辑的草稿与 %s 回执", async (end) => {
    const router = createViewRouter()
    await router.push("/send?template_id=7")
    let release!: () => void
    api.listTemplates.mockImplementationOnce(async () => {
      await new Promise<void>((resolve) => {
        release = resolve
      })
      if (end === "error") throw new Error("模板读取失败")
      return [{ id: 7, name: "通知", content: "模板正文", vendor_state: "approved", var_specs: [] }]
    })
    const { wrapper, vm } = await setup(router)
    try {
      if (end === "accepted") api.sendWebMessage.mockResolvedValueOnce(result())
      else api.sendWebMessage.mockRejectedValueOnce(new TypeError("Failed to fetch"))
      await vm.submit()
      release()
      await flushPromises()
      expect(vm.form.contentMode).toBe("content")
      expect(vm.form.content).toBe("合成通知")
      if (end !== "accepted") {
        expect(wrapper.text()).toContain("受理结果尚未确认")
        api.sendWebMessage.mockResolvedValueOnce(result())
        await vm.submit()
        expect(api.sendWebMessage.mock.calls[1][0]).toEqual(api.sendWebMessage.mock.calls[0][0])
      }
      expect(vm.sendResult?.batch_no).toBe("synthetic-batch")
    } finally {
      wrapper.unmount()
    }
  })

  it("模板和签名区分加载、失败与空列表，重试保留草稿", async () => {
    let release!: () => void
    const delayed = new Promise<void>((resolve) => {
      release = resolve
    })
    const unavailable = async () => {
      await delayed
      throw new TypeError("Failed to fetch")
    }
    api.listTemplates.mockImplementationOnce(unavailable)
    api.listSigns.mockImplementationOnce(unavailable)
    const { wrapper, vm } = await setup()
    try {
      vm.form.contentMode = "template"
      await wrapper.vm.$nextTick()
      expect(wrapper.text()).toContain("正在加载")
      expect(wrapper.text()).not.toContain("当前没有已审核模板")
      release()
      await flushPromises()
      expect(wrapper.text()).not.toContain("当前没有已审核模板")
      await wrapper.get('[data-testid="templates-retry"]').trigger("click")
      await wrapper.get('[data-testid="signs-retry"]').trigger("click")
      await flushPromises()
      expect(wrapper.text()).toContain("当前没有已审核模板")
      expect(wrapper.find('[data-testid="templates-retry"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="signs-retry"]').exists()).toBe(false)
      expect(vm.form.content).toBe("合成通知")
      expect(api.sendWebMessage).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })

  it("响应丢失后明确提示未知，人工确认复用冻结请求并展示服务端历史摘要", async () => {
    api.sendWebMessage.mockRejectedValueOnce(new TypeError("Failed to fetch"))
    const { wrapper, vm } = await setup()
    try {
      await vm.submit()
      await flushPromises()
      expect(wrapper.text()).toContain("受理结果尚未确认")
      expect(wrapper.get('[data-testid="send-button"]').text()).toContain("重试确认原请求")
      expect(wrapper.text()).not.toContain("未发送")
      expect(api.sendWebMessage).toHaveBeenCalledTimes(1)
      const original = api.sendWebMessage.mock.calls[0][0] as WebMessagePayload
      // 解析结果不是草稿身份；重试不能重新读取这个可变数组。
      vm.pastedMobiles.push("199" + "0".repeat(7) + "2")
      api.sendWebMessage.mockResolvedValueOnce({
        ...result("original-batch"),
        idempotent: true,
        scheduled_at: "2099-01-02T12:34:00+08:00",
      })
      await wrapper.get('[data-testid="send-button"]').trigger("click")
      await flushPromises()
      expect(api.sendWebMessage.mock.calls[1][0]).toEqual(original)
      expect(api.sendWebMessage.mock.calls[1][0].mobiles).toHaveLength(1)
      expect(vm.sendResult?.batch_no).toBe("original-batch")
      expect(wrapper.get('[data-testid="submitted-summary"]').text()).toContain("历史批次 · 2099-01-02 12:34")
    } finally {
      wrapper.unmount()
    }
  })

  it("原定时时间已过仍可确认未知请求；实质编辑后重新校验并明确旧请求未撤销", async () => {
    const clock = vi.spyOn(Date, "now").mockReturnValue(Date.parse("2099-01-01T12:00:00+08:00"))
    api.sendWebMessage.mockRejectedValue(new TypeError("Failed to fetch"))
    const { wrapper, vm } = await setup()
    try {
      vm.form.scheduleEnabled = true
      vm.form.scheduledAt = "2099-01-01 12:01:00"
      await vm.submit()
      clock.mockReturnValue(Date.parse("2099-01-01T12:02:00+08:00"))
      await vm.submit()
      expect(api.sendWebMessage).toHaveBeenCalledTimes(2)
      expect(api.sendWebMessage.mock.calls[1][0]).toEqual(api.sendWebMessage.mock.calls[0][0])
      vm.form.content = "新草稿"
      vm.form.remark = "再修改"
      await flushPromises()
      expect(wrapper.text()).toContain("修改不会撤销")
      expect(wrapper.get('[data-testid="send-button"]').text()).not.toContain("重试确认")
      await vm.submit()
      expect(api.sendWebMessage).toHaveBeenCalledTimes(2)
    } finally {
      clock.mockRestore()
      wrapper.unmount()
    }
  })

  it("受理结果取代预检并按服务端回执区分实际剔除原因，重置后恢复预检", async () => {
    api.sendWebMessage.mockResolvedValue({ ...result(), removed_blacklist: 1 })
    const { wrapper, vm } = await setup()
    try {
      vm.form.mobilesText += "\n199" + "0".repeat(7) + "2"
      await flushPromises()
      expect(wrapper.find('[data-testid="recipient-count"]').exists()).toBe(true)
      await vm.submit()
      await flushPromises()
      expect(wrapper.find('[data-testid="recipient-count"]').exists()).toBe(false)
      expect(wrapper.text()).not.toContain("等待服务端预检")
      expect(wrapper.get(".result-stats").text()).toContain("预扣 1 计费条")
      expect(wrapper.get('[data-testid="removed-breakdown"]').text()).toContain("黑名单 1")
      vm.resetForAnother()
      await flushPromises()
      expect(wrapper.find('[data-testid="send-result"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="recipient-count"]').exists()).toBe(true)
    } finally {
      wrapper.unmount()
    }
  })

  it("替换正文超限时阻止提交旧值，明确保留后可发送并直达对应批次", async () => {
    api.sendWebMessage.mockResolvedValue(result("accepted-batch"))
    const { wrapper, vm } = await setup()
    try {
      const input = wrapper.get<HTMLTextAreaElement>('[data-testid="send-content"]')
      await input.setValue("𠮷".repeat(501))
      await flushPromises()
      expect(input.element.value).toBe("合成通知")
      expect(input.attributes("aria-invalid")).toBe("true")
      expect(wrapper.get('[data-testid="send-button"]').attributes("disabled")).toBeDefined()
      await vm.submit()
      expect(api.sendWebMessage).not.toHaveBeenCalled()
      await wrapper.get('[data-testid="code-point-exceeded"] button').trigger("click")
      await vm.submit()
      await flushPromises()
      expect(api.sendWebMessage).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ content: "合成通知" }))
      await wrapper.get(".result-acts button").trigger("click")
      await flushPromises()
      expect(wrapper.vm.$router.currentRoute.value.fullPath).toBe("/batches?batch_no=accepted-batch")
    } finally {
      wrapper.unmount()
    }
  })

  it.each(["admin", "operator"] as const)("准入失败时按 %s 权限指引且保留待确认的草稿", async (role) => {
    useSessionStore().role = role
    api.sendWebMessage.mockRejectedValue(new ApiRequestError(503, "DEPENDENCY_UNAVAILABLE", "暂不可用"))
    const { wrapper, vm } = await setup()
    try {
      await vm.submit()
      await flushPromises()
      const link = wrapper.find('[data-testid="send-admission-ops-link"]')
      expect(wrapper.text()).toContain("重试确认原请求")
      if (role === "admin") {
        expect(link.attributes("href")).toBe("/ops?tab=queue")
        expect(link.attributes("target")).toBe("_blank")
        expect(link.attributes("rel")).toBe("noopener")
      } else {
        expect(link.exists()).toBe(false)
        expect(wrapper.text()).toContain("请联系管理员")
      }
    } finally {
      wrapper.unmount()
    }
  })

  it("明确的业务拒绝仍展示原错误并允许修改重试", async () => {
    api.sendWebMessage.mockRejectedValue(new ApiRequestError(422, "TEMPLATE_PARAM_MISMATCH", "模板参数不符"))
    const { wrapper, vm } = await setup()
    try {
      await vm.submit()
      await flushPromises()
      expect(wrapper.text()).toContain("模板参数不符")
      vm.form.content = "更正后的通知"
      await flushPromises()
      expect(wrapper.text()).not.toContain("模板参数不符")
      expect(wrapper.text()).not.toContain("受理结果尚未确认")
      expect(wrapper.get('[data-testid="send-button"]').text()).not.toContain("重试确认")
    } finally {
      wrapper.unmount()
    }
  })

  it("在途锁定全部输入、分段选择和重置，响应附带原提交摘要", async () => {
    let resolve!: (value: SendResult) => void
    api.sendWebMessage.mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done
        }),
    )
    const { wrapper, vm } = await setup()
    try {
      const sending = vm.submit()
      await wrapper.vm.$nextTick()
      for (const control of wrapper.findAll<HTMLInputElement>("input, textarea, select")) {
        expect(control.element.disabled).toBe(true)
      }
      for (const button of wrapper.findAll<HTMLButtonElement>(".filter-seg button")) {
        expect(button.element.disabled).toBe(true)
      }
      vm.resetForAnother()
      await vm.submit()
      expect(vm.form.content).toBe("合成通知")
      expect(api.sendWebMessage).toHaveBeenCalledTimes(1)
      const payload = api.sendWebMessage.mock.calls[0][0] as WebMessagePayload
      vm.pastedMobiles.push("199" + "0".repeat(7) + "2")
      expect(payload.mobiles).toHaveLength(1)
      expect(payload.category).toBe("notice")
      expect(payload).not.toHaveProperty("is_test")
      expect(payload).not.toHaveProperty("consent_confirmed")
      expect(payload).not.toHaveProperty("import_id")
      resolve(result())
      await sending
      await wrapper.vm.$nextTick()
      expect(wrapper.get('[data-testid="submitted-summary"]').text()).toContain("通知短信 · 立即受理")
    } finally {
      wrapper.unmount()
    }
  })

  it.each(["content", "remark"] as const)("草稿 %s 被程序变更后旧响应不得回填", async (field) => {
    let resolve!: (value: SendResult) => void
    api.sendWebMessage.mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done
        }),
    )
    const { wrapper, vm } = await setup()
    try {
      const sending = vm.submit()
      vm.form[field] = "新草稿"
      resolve(result())
      await sending
      expect(vm.sendResult).toBeNull()
      expect(vm.busy).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it("失败重试复用原键，修改草稿后才换键", async () => {
    api.sendWebMessage.mockRejectedValue(new Error("synthetic uncertain response"))
    const { wrapper, vm } = await setup()
    try {
      await vm.submit()
      await vm.submit()
      const calls = api.sendWebMessage.mock.calls
      expect(calls[0][0]).toEqual(calls[1][0])
      vm.form.content = "新合成通知"
      await vm.submit()
      expect(calls[2][0].biz_id).not.toBe(calls[1][0].biz_id)
    } finally {
      wrapper.unmount()
    }
  })

  it.each(["resolve", "reject"])("清除会话后旧 %s 不能恢复结果或解除新请求锁", async (ending) => {
    let resolve!: (value: SendResult) => void
    let reject!: (value: Error) => void
    api.sendWebMessage.mockImplementationOnce(
      () =>
        new Promise((done, fail) => {
          resolve = done
          reject = fail
        }),
    )
    const { wrapper, vm } = await setup()
    try {
      const first = vm.submit()
      useSessionStore().clear()
      expect(vm.form.content).toBe("")
      expect(vm.form.mobilesText).toBe("")
      vm.form.content = "新会话合成通知"
      vm.form.mobilesText = "199" + "0".repeat(7) + "2"
      let finish!: (value: SendResult) => void
      api.sendWebMessage.mockImplementationOnce(
        () =>
          new Promise((done) => {
            finish = done
          }),
      )
      const second = vm.submit()
      if (ending === "resolve") resolve(result("old"))
      else reject(new Error("old failure"))
      await first
      expect(vm.busy).toBe(true)
      expect(vm.sendResult).toBeNull()
      finish(result("new"))
      await second
      expect(vm.sendResult?.batch_no).toBe("new")
    } finally {
      wrapper.unmount()
    }
  })
})
