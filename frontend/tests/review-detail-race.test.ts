import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus from "element-plus"
import { describe, expect, it, vi } from "vitest"
const ops = vi.hoisted(() => ({ listRawLogs: vi.fn(), replayRaw: vi.fn() }))
const confirm = vi.hoisted(() => vi.fn())
vi.mock("../src/lib/confirm", () => ({
  useConfirmActions: () => ({
    confirmAuditedAction: async (options: { isCurrent?: () => boolean }) =>
      (await confirm()) && (options.isCurrent?.() ?? true),
  }),
}))
vi.mock("../src/api/ops", () => ops)
import OpsRawTab from "../src/views/ops/OpsRawTab.vue"

describe("review: 管理与运维边界", () => {
  it.each([
    ["complete", "unattempted", "automatic", true],
    ["complete_too_large", "transient_failure", "manual", true],
    ["complete", "protocol_invalid", "never", false],
    ["truncated", "unattempted", "automatic", false],
    ["protocol_invalid", "unattempted", "manual", false],
    ["unknown_legacy", "unattempted", "manual", false],
    ["complete", "processed", "automatic", false],
    ["future", "unattempted", "automatic", false],
    ["complete", "future", "automatic", false],
    ["complete", "unattempted", "future", false],
  ])("RAW 资格 %s/%s/%s 的双布局展示", async (capture, parse, eligibility, allowed) => {
    ops.listRawLogs.mockResolvedValue({
      items: [
        {
          id: 901,
          source: "report",
          item_count: 0,
          custom_id_count: 0,
          processed: false,
          error: null,
          fetched_at: "2026-09-12T14:00:00+08:00",
          capture_state: capture,
          parse_state: parse,
          replay_eligibility: eligibility,
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    })
    const wrapper = mount(OpsRawTab, { props: { active: true }, global: { plugins: [ElementPlus] } })
    try {
      await flushPromises()
      const enabledReplay = wrapper
        .findAll("button")
        .filter((button) => button.text() === "重放" && button.attributes("disabled") === undefined)
      expect(enabledReplay.length).toBe(allowed ? 2 : 0)
    } finally {
      wrapper.unmount()
    }
  })
})
