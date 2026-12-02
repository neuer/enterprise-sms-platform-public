import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus, { ElMessage } from "element-plus"
import { createPinia } from "pinia"
import { vi } from "vitest"

const chart = vi.hoisted(() => ({
  setOption: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
}))

vi.mock("echarts/core", () => ({ init: vi.fn(() => chart), use: vi.fn() }))
vi.mock("echarts/charts", () => ({ LineChart: {}, BarChart: {} }))
vi.mock("echarts/components", () => ({
  GridComponent: {},
  MarkLineComponent: {},
  TooltipComponent: {},
  LegendComponent: {},
}))
vi.mock("echarts/renderers", () => ({ CanvasRenderer: {} }))

import BalanceChart from "../src/components/BalanceChart.vue"
import TrendChart from "../src/components/TrendChart.vue"
import DashboardView from "../src/views/DashboardView.vue"
import { useSessionStore } from "../src/stores/session"
import type { UserRole } from "../src/api/auth"

const RouterLinkStub = {
  name: "RouterLink",
  props: { to: { type: [String, Object], required: true } },
  template: `<a :href="typeof to === 'string' ? to : '#'"><slot /></a>`,
}

function mountDashboard(role: UserRole = "admin") {
  const pinia = createPinia()
  useSessionStore(pinia).role = role
  return mount(DashboardView, {
    global: { plugins: [pinia, ElementPlus], stubs: { RouterLink: RouterLinkStub } },
  })
}

function response(body: unknown, ok = true) {
  return new Response(JSON.stringify(body), { status: ok ? 200 : 500, headers: { "Content-Type": "application/json" } })
}

const snapshot = {
  refreshed_at: "2026-07-12T08:00:00+08:00",
  categories: [
    { category: "verify", total: 3, total_segments: 3, delivered: 2, failed: 0, unknown: 1, success_rate: 1 },
    { category: "notice", total: 10, total_segments: 12, delivered: 8, failed: 2, unknown: 0, success_rate: 0.8 },
    { category: "market", total: 2, total_segments: 4, delivered: 1, failed: 1, unknown: 0, success_rate: 0.5 },
  ],
  overall_success_rate: 11 / 14,
  pending_approvals: 2,
  trend: [
    { stat_date: "2026-07-06", verify: 2, notice: 8, market: 1 },
    { stat_date: "2026-07-07", verify: 3, notice: 9, market: 2 },
    { stat_date: "2026-07-08", verify: 2, notice: 9, market: 1 },
    { stat_date: "2026-07-09", verify: 3, notice: 10, market: 2 },
    { stat_date: "2026-07-10", verify: 2, notice: 8, market: 1 },
    { stat_date: "2026-07-11", verify: 3, notice: 9, market: 2 },
    { stat_date: "2026-07-12", verify: 3, notice: 10, market: 2 },
  ],
  ui_policy: { test_send_max: 7 },
  operations: {
    current_balance: 9000,
    channel_monitor: {
      realtime_queue: 4,
      bulk_queue: 9,
      qps_used: 5,
      qps_rate: 8,
      reserved_realtime_qps: 3,
      stale: false,
    },
    balance_alert_threshold: 8800,
    balances: [
      { stat_date: "2026-07-11", balance: 9800 },
      { stat_date: "2026-07-12", balance: 9000 },
    ],
    alerts: [{ level: "warn", title: "余额较低", created_at: "2026-07-12T07:30:00+08:00" }],
    dispositions: { uncertain: 1, unmatched: 3, callback_dead: 4 },
    jobs: [
      { job_name: "poll_report", last_run_at: "2026-07-12T07:59:30+08:00", last_status: "success", stalled: false },
      { job_name: "poll_balance", last_run_at: "2026-07-12T09:20:00+08:00", last_status: "success", stalled: false },
      { job_name: "aggregate_stats", last_run_at: null, last_status: null, stalled: true },
    ],
  },
}

const incompleteSnapshot = {
  ...snapshot,
  refreshed_at: "2026-07-12T08:01:00+08:00",
  operations: {
    ...snapshot.operations,
    channel_monitor: {
      ...snapshot.operations.channel_monitor,
      realtime_queue: null,
      bulk_queue: null,
      qps_used: null,
      stale: true,
      degraded_reason: "snapshot_incomplete" as const,
    },
  },
}

describe("仪表盘", () => {
  it.each(["admin", "approver", "operator", "viewer"] as const)("%s 的审批入口与角色权限一致", async (role) => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(async () => response(snapshot)),
    )
    sessionStorage.setItem("sms_token", "jwt")
    const wrapper = mountDashboard(role)
    await flushPromises()

    const metric = wrapper.get("[data-testid='metric-approvals']")
    const canApprove = role === "admin" || role === "approver"
    expect(metric.element.tagName).toBe(canApprove ? "A" : "DIV")
    expect(metric.attributes("href")).toBe(canApprove ? "/approvals" : undefined)
    expect(metric.find(".kpi-go").exists()).toBe(canApprove)
    expect(metric.text()).toContain("2")
    if (!canApprove) {
      expect(metric.attributes("tabindex")).toBeUndefined()
      expect(metric.text()).toContain("审批操作由审批人或管理员处理")
    }
    wrapper.unmount()
  })

  it("零消息不伪造分类占比，有消息时只显示实际非零分类", async () => {
    const zero = {
      ...snapshot,
      categories: snapshot.categories.map((item) => ({ ...item, total: 0, total_segments: 0 })),
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response(zero))
      .mockResolvedValueOnce(
        response({
          ...zero,
          categories: zero.categories.map((item) => ({ ...item, total: item.category === "notice" ? 9 : 0 })),
        }),
      )
    vi.stubGlobal("fetch", fetch)
    sessionStorage.setItem("sms_token", "jwt")
    const wrapper = mountDashboard()
    await flushPromises()

    expect(wrapper.get(".category-strip").attributes("aria-label")).toBe("今日暂无消息")
    expect(wrapper.findAll(".category-strip span")).toHaveLength(0)
    await wrapper.get(".dashboard-refresh .el-button").trigger("click")
    await flushPromises()
    const segments = wrapper.findAll(".category-strip span")
    expect(segments).toHaveLength(1)
    expect(segments[0].attributes("title")).toBe("通知 9")
    expect(wrapper.get(".category-strip").attributes("aria-label")).toBe("分类消息量")
    wrapper.unmount()
  })

  it("展示服务端统计、处置计数和任务健康", async () => {
    const fetch = vi.fn().mockImplementation(async () => response(snapshot))
    vi.stubGlobal("fetch", fetch)
    sessionStorage.setItem("sms_token", "jwt")

    const wrapper = mountDashboard()
    await flushPromises()

    expect(wrapper.get("[data-testid='metric-messages']").attributes("href")).toBe("/reports")
    expect(wrapper.get("[data-testid='metric-success']").attributes("href")).toBe("/reports")
    expect(wrapper.get("[data-testid='metric-approvals']").attributes("href")).toBe("/approvals")
    expect(wrapper.get("[data-testid='metric-balance']").attributes("href")).toBe("/ops?tab=queue")
    expect(wrapper.get("[data-testid='channel-monitor-link']").attributes("href")).toBe("/ops?tab=queue")
    expect(wrapper.get("[data-testid='disposition-uncertain']").attributes("href")).toBe("/ops?tab=uncertain")
    expect(wrapper.get("[data-testid='disposition-unmatched']").attributes("href")).toBe("/ops?tab=unmatched")
    expect(wrapper.get("[data-testid='disposition-callback_dead']").attributes("href")).toBe("/ops?tab=callbacks")
    expect(wrapper.text()).toContain("业务成果")
    expect(wrapper.text()).toContain("运行健康")
    expect(wrapper.text()).toContain("当前告警")
    expect(wrapper.text()).toContain("今日消息")
    expect(wrapper.text()).toContain("15")
    expect(wrapper.text()).toContain("19 计费条")
    expect(wrapper.text()).toContain("78.6%")
    expect(wrapper.text()).toContain("80.0%")
    expect(wrapper.text()).toContain("9,000")
    expect(wrapper.text()).toContain("告警阈值 8,800")
    expect(wrapper.text()).toContain("日均消耗 ≈ 800")
    expect(wrapper.text()).toContain("预计可用约 11 天")
    expect(wrapper.text()).toContain("余额轮询")
    expect(wrapper.text()).toContain("正常 · 09:20")
    expect(wrapper.text()).toContain("4")
    expect(wrapper.text()).toContain("5 / 8")
    expect(wrapper.text()).not.toContain("令牌容量未接入当前 API")
    expect(wrapper.get("[data-testid='balance-spark']").attributes("height")).toBe("64")
    const trendOption = chart.setOption.mock.calls
      .map((call) => call[0])
      .find((option) => Array.isArray(option.series) && option.series.length === 3)
    expect(trendOption.series.map((serie: { name: string }) => serie.name)).toEqual(["验证码", "通知", "营销"])
    expect(trendOption.series[0].stack).toBe("total")
    expect(trendOption.series[0].data).toEqual([2, 3, 2, 3, 2, 3, 3])
    expect(wrapper.text()).toContain("余额较低")
    expect(wrapper.text()).toContain("uncertain")
    expect(wrapper.text()).toContain("2 / 3")
    expect(wrapper.text()).toContain("正常")
    expect(wrapper.text()).toContain("aggregate_stats")
    expect(wrapper.text()).toContain("聚合最近三日的消息统计并写入每日统计数据")
    expect(wrapper.findAll(".job-alert")).toHaveLength(1)
    expect(fetch).toHaveBeenCalledWith("/api/v1/web/reports/dashboard", expect.objectContaining({ method: "GET" }))

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("请求失败时提供可重试错误态", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(async () => response({ message: "仪表盘暂不可用" }, false)),
    )
    const wrapper = mountDashboard()
    await flushPromises()
    expect(wrapper.text()).toContain("仪表盘暂不可用")
    expect(wrapper.text()).toContain("重新加载")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("成功后轮询失败时保留最后值并把通道标记为陈旧", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response(snapshot))
      .mockResolvedValueOnce(response({ message: "Redis 快照超时" }, false))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mountDashboard()
    await flushPromises()

    await wrapper.get(".dashboard-refresh .el-button").trigger("click")
    await flushPromises()

    expect(wrapper.get("[data-testid='channel-monitor']").classes()).toContain("monitor-stale")
    expect(wrapper.text()).toContain("数据暂不可用")
    expect(wrapper.text()).toContain("4")
    expect(wrapper.text()).toContain("Redis 快照超时")
    expect(wrapper.text()).toContain("最近成功")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("服务端快照字段缺失时显示降级原因和最近成功时间", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(snapshot)).mockResolvedValueOnce(response(incompleteSnapshot))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mountDashboard()
    await flushPromises()

    await wrapper.get(".dashboard-refresh .el-button").trigger("click")
    await flushPromises()

    expect(wrapper.get("[data-testid='channel-monitor']").classes()).toContain("monitor-stale")
    expect(wrapper.text()).toContain("Redis 运行快照字段不完整")
    expect(wrapper.text()).toContain("最近成功")
    expect(wrapper.text()).toContain("重新加载")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("快照恢复后轮询重新显示 LIVE", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(incompleteSnapshot)).mockResolvedValueOnce(response(snapshot))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mountDashboard()
    await flushPromises()

    expect(wrapper.text()).toContain("Redis 运行快照字段不完整")
    await wrapper.get(".dashboard-refresh .el-button").trigger("click")
    await flushPromises()

    expect(wrapper.get("[data-testid='channel-monitor']").classes()).not.toContain("monitor-stale")
    expect(wrapper.text()).toContain("LIVE")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("连接升级前后端时把新增运行字段降级为未知而不是崩溃", async () => {
    const { operations: _operations, ...viewerSnapshot } = snapshot
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(async () => response(viewerSnapshot)),
    )

    const wrapper = mountDashboard()
    await flushPromises()

    expect(wrapper.find("[data-testid='channel-monitor']").exists()).toBe(false)
    expect(wrapper.text()).not.toContain("9,000")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("轮询内容未变时跳过快照替换与余额广播，内容变化后正常更新", async () => {
    vi.useFakeTimers()
    const fetch = vi.fn().mockImplementation(async () => response(snapshot))
    vi.stubGlobal("fetch", fetch)
    const balanceEvents: CustomEvent[] = []
    const listener = (event: Event) => balanceEvents.push(event as CustomEvent)
    window.addEventListener("sms:dashboard-balance", listener)

    const wrapper = mountDashboard()
    await flushPromises()
    const setOptionCalls = chart.setOption.mock.calls.length
    expect(balanceEvents).toHaveLength(1)

    // 10s 轮询返回相同内容（仅 refreshed_at 不同）：不替换快照、不重画图表、不重复广播
    await vi.advanceTimersByTimeAsync(10_000)
    await flushPromises()
    expect(chart.setOption.mock.calls.length).toBe(setOptionCalls)
    expect(balanceEvents).toHaveLength(1)

    // 内容变化（余额不同）→ 替换快照并再次广播
    const changed = JSON.parse(JSON.stringify(snapshot)) as typeof snapshot
    changed.refreshed_at = "2026-07-12T08:02:00+08:00"
    changed.operations.current_balance = 8000
    fetch.mockImplementation(async () => response(changed))
    await vi.advanceTimersByTimeAsync(10_000)
    await flushPromises()
    expect(balanceEvents).toHaveLength(2)
    expect(balanceEvents[1].detail).toEqual({ currentBalance: 8000 })
    expect(wrapper.text()).toContain("8,000")

    window.removeEventListener("sms:dashboard-balance", listener)
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it("卸载取消在途仪表盘读取，取消不产生失败提示", async () => {
    const signals: AbortSignal[] = []
    const fetch = vi.fn(
      (url: string, init?: RequestInit) =>
        new Promise((_, reject) => {
          const signal = init?.signal as AbortSignal
          signals.push(signal)
          signal?.addEventListener("abort", () => reject(signal.reason), { once: true })
        }),
    )
    vi.stubGlobal("fetch", fetch)
    const errorToast = vi.spyOn(ElMessage, "error")
    const wrapper = mountDashboard()
    await flushPromises()
    expect(signals).toHaveLength(1)

    wrapper.unmount()
    await flushPromises()
    expect(signals[0].aborted).toBe(true)
    expect(errorToast).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("指标内容未变时仍推进顶栏最后刷新时间", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response(snapshot))
      .mockResolvedValueOnce(response({ ...snapshot, refreshed_at: "2026-07-12T09:29:45+08:00" }))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mountDashboard()
    await flushPromises()
    expect(wrapper.get(".dashboard-refresh time").text()).toContain("08:00:00")

    await wrapper.get(".dashboard-refresh .el-button").trigger("click")
    await flushPromises()
    expect(wrapper.get(".dashboard-refresh time").text()).toContain("09:29:45")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
})

describe("余额图表", () => {
  it("用 64px sparkline 画出 14 日余额走势", () => {
    const wrapper = mount(BalanceChart, {
      props: { points: snapshot.operations.balances },
    })
    const spark = wrapper.get("[data-testid='balance-spark']")
    expect(spark.attributes("height")).toBe("64")
    expect(wrapper.get("polyline").attributes("points")).toContain(",")
    expect(wrapper.get("polygon").attributes("points")).toContain("280,64")
    wrapper.unmount()
  })
})

describe("发送趋势图", () => {
  it("按类目渲染七日堆叠柱并在卸载时释放", async () => {
    const wrapper = mount(TrendChart, { props: { points: snapshot.trend } })
    await flushPromises()
    const option = chart.setOption.mock.calls.at(-1)?.[0]
    expect(option.series).toHaveLength(3)
    expect(option.series.map((serie: { name: string }) => serie.name)).toEqual(["验证码", "通知", "营销"])
    expect(option.series[0].stack).toBe("total")
    expect(option.xAxis.data).toHaveLength(7)
    wrapper.unmount()
    expect(chart.dispose).toHaveBeenCalled()
  })
})
