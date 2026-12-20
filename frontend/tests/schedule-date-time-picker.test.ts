import { mount } from "@vue/test-utils"
import ElementPlus from "element-plus"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import ScheduleDateTimePicker from "../src/components/ScheduleDateTimePicker.vue"

function mountPicker(modelValue: string) {
  const wrapper = mount(ScheduleDateTimePicker, {
    props: { disabled: false, label: "定时发送", placeholder: "上海时间", modelValue },
    global: {
      plugins: [ElementPlus],
      stubs: {
        ElPopover: {
          name: "PopoverStub",
          template: "<div><slot name='reference' /><slot /></div>",
          methods: { hide: vi.fn() },
        },
      },
    },
  })
  async function show() {
    wrapper.getComponent({ name: "PopoverStub" }).vm.$emit("before-enter")
    await wrapper.vm.$nextTick()
  }
  const clock = wrapper.get<HTMLInputElement>('input[type="time"]')
  const apply = wrapper.findAll("button").find((button) => button.text() === "确定")!
  return { wrapper, clock, apply, show }
}

describe("排期日历", () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2028-02-29T00:30:00+08:00"))
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it("按上海日期标记今天并禁选过去的日期，确认时保留秒", async () => {
    const { wrapper, clock, apply, show } = mountPicker("")
    try {
      await show()
      expect(wrapper.get(".shanghai-today").text()).toBe("29")
      expect(wrapper.findAll("td.disabled").some((cell) => cell.text() === "28")).toBe(true)
      expect(clock.element.value).toBe("00:00:00")
      await clock.setValue("12:03:04")
      expect(wrapper.emitted("update:modelValue")).toBeUndefined()
      await apply.trigger("click")
      expect(wrapper.emitted("update:modelValue")).toEqual([["2028-02-29 12:03:04"]])
    } finally {
      wrapper.unmount()
    }
  })

  it("重新打开舍弃未确认改动，跨浏览器夏令时缺口保留上海时分，并拒绝缺时或失权提交", async () => {
    const { wrapper, clock, apply, show } = mountPicker("2030-03-09 02:30:11")
    try {
      await show()
      await clock.setValue("")
      expect(apply.element.disabled).toBe(true)
      await clock.trigger("keydown.enter")
      expect(wrapper.emitted("update:modelValue")).toBeUndefined()
      await show()
      expect(clock.element.value).toBe("02:30:11")
      const next = wrapper.findAll("td.available").find((cell) => cell.text() === "10")!
      await next.trigger("click")
      await clock.trigger("keydown.enter")
      expect(wrapper.emitted("update:modelValue")).toEqual([["2030-03-10 02:30:11"]])
      await wrapper.setProps({ disabled: true })
      expect(apply.element.disabled).toBe(true)
      await clock.trigger("keydown.enter")
      expect(wrapper.emitted("update:modelValue")).toHaveLength(1)
    } finally {
      wrapper.unmount()
    }
  })
})
