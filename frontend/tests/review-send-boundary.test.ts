import { createViewRouter } from "./view-router"
import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus from "element-plus"
import { describe, expect, it, vi } from "vitest"

const api = vi.hoisted(() => ({
  sendWebMessage: vi.fn().mockRejectedValue(new Error("synthetic request stopped")),
  previewBilling: vi.fn().mockResolvedValue(null),
  uploadPhones: vi.fn(),
  downloadImportInvalidFile: vi.fn(),
}))
vi.mock("../src/api/webMessages", () => api)
vi.mock("../src/api/templates", () => ({ listTemplates: vi.fn().mockResolvedValue([]) }))
vi.mock("../src/api/signs", () => ({ listSigns: vi.fn().mockResolvedValue([]) }))
vi.mock("../src/api/dashboard", () => ({
  getDashboard: vi.fn().mockResolvedValue({ ui_policy: { test_send_max: 5 } }),
}))
import SendView from "../src/views/SendView.vue"

describe("review: 定时发送安全边界", () => {
  it.each(["", "invalid date", "2099-02-29 14:00:00", "2099-09-12 24:00:00"])(
    "无效排期 %s 不得发送或被自动换日",
    async (scheduledAt) => {
      api.sendWebMessage.mockClear()
      const wrapper = mount(SendView, { global: { plugins: [ElementPlus, createViewRouter()] } })
      try {
        await flushPromises()
        const vm = wrapper.vm as unknown as {
          form: { mobilesText: string; content: string; scheduleEnabled: boolean; scheduledAt: string }
          submit: () => Promise<void>
        }
        vm.form.mobilesText = "199" + "0".repeat(7) + "1"
        vm.form.content = "隔离审查合成通知"
        vm.form.scheduleEnabled = true
        await wrapper.vm.$nextTick()
        const input = wrapper.get<HTMLInputElement>('input[aria-label="定时发送时间（上海时间）"]')
        await input.setValue("2099-01-01 12:00:00")
        await input.setValue(scheduledAt)
        await input.trigger("keydown.enter")
        await input.trigger("blur")
        expect(input.element.value).toBe(scheduledAt)
        expect(wrapper.find('[data-testid="schedule-invalid-hint"]').exists()).toBe(true)
        await vm.submit()
        expect(api.sendWebMessage).not.toHaveBeenCalled()
        // 洛杉矶本地夏令时的缺口仍然是有效的上海时间。
        await input.setValue("2099-03-08 02:30:49")
        await input.trigger("blur")
        await vm.submit()
        expect(api.sendWebMessage.mock.calls.at(-1)?.[0].scheduled_at).toBe("2099-03-08T02:30:49+08:00")
        api.sendWebMessage.mockClear()
        await input.setValue("")
        await vm.submit()
        expect(api.sendWebMessage).not.toHaveBeenCalled()
        vm.form.scheduleEnabled = false
        await vm.submit()
        expect(api.sendWebMessage.mock.calls.at(-1)?.[0].scheduled_at).toBeUndefined()
        expect(api.sendWebMessage).toHaveBeenCalledTimes(1)
      } finally {
        wrapper.unmount()
      }
    },
  )
})
