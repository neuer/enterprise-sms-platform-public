import { flushPromises, mount, type VueWrapper } from "@vue/test-utils"
import ElementPlus, { ElMessageBox, ElPagination } from "element-plus"
import { createPinia } from "pinia"
import { vi } from "vitest"

import AdminStepUpDialog from "../src/components/AdminStepUpDialog.vue"
import AppManagementView from "../src/views/AppManagementView.vue"
import BlacklistView from "../src/views/BlacklistView.vue"
import SensitiveWordView from "../src/views/SensitiveWordView.vue"

vi.mock("../src/api/adminStepUp", async (original) => ({
  ...(await original<typeof import("../src/api/adminStepUp")>()),
  issueAdminStepUp: vi.fn().mockResolvedValue("synthetic-app-grant"),
}))

/** 现有业务场景显式完成新增认证；认证取消和真实 HTTP 绑定另有专门测试。 */
async function authorizeOpenDialog(wrapper: VueWrapper) {
  await flushPromises()
  const dialog = wrapper.findComponent(AdminStepUpDialog)
  if (!dialog.exists()) return
  const controller = dialog.props("controller")
  if (!controller.state.open) return
  controller.updatePassword("synthetic-password")
  await controller.submit()
  await flushPromises()
}

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })
}

/** ElMessageBox.confirm 的消息为 h() VNode（lib/confirm.ts confirm-dialog），递归提取文本用于断言。 */
function vnodeText(value: unknown): string {
  if (typeof value === "string") return value
  if (value == null) return ""
  if (typeof value === "object" && "children" in value) {
    const children = (value as { children?: unknown }).children
    if (typeof children === "string") return children
    if (Array.isArray(children)) return children.map(vnodeText).join("")
    return vnodeText(children)
  }
  return String(value)
}

const app = {
  id: 1,
  name: "app-iam",
  dept: "平台技术部",
  allowed_categories: ["verify"],
  default_sign: "青鸾平台",
  daily_quota: 10000,
  rate_limit_per_min: 60,
  recipient_limit_per_min: 10000,
  segment_limit_per_min: 10000,
  max_in_flight_chunks: 200,
  blacklist_check: true,
  freq_override: null,
  allowed_ips: [],
  ip_allowlist_exempt_until: null,
  unlimited_quota_exempt_until: null,
  admission_exempt_note: null,
  callback_url: null,
  callback_report_enabled: false,
  status: 1,
  api_key_prefix: "sk-7f3a9c2e",
  old_key_prefix: null,
  old_key_expires_at: null,
  callback_secret_configured: true,
  created_at: "2026-04-02T10:18:44+08:00",
  updated_at: "2026-04-02T10:18:44+08:00",
}

/** 今日用量联查的空响应（stat_daily 无记录）。 */
const EMPTY_USAGE = {
  total: 0,
  page: 1,
  size: 100,
  granularity: "day",
  group_by: "app",
  category: "all",
  start: "2026-08-21",
  end: "2026-08-21",
  can_export_decrypted: false,
  summary: { total: 0, total_segments: 0, delivered: 0, failed: 0, unknown: 0, success_rate: 0 },
  dim_summary: [],
  items: [],
}

describe("管理员治理页面", () => {
  it("应用用量遍历有界明细页，不把Top5排行误当全部应用", async () => {
    const apps = Array.from({ length: 101 }, (_, index) => ({ ...app, id: index + 1, name: `app-${index + 1}` }))
    const rows = apps.map((item) => ({
      period_start: "2026-08-21",
      dim_value: String(item.id),
      dim_label: item.name,
      total: 1,
      total_segments: item.id === 101 ? 7654 : 1,
      delivered: 1,
      failed: 0,
      unknown: 0,
      success_rate: 1,
    }))
    const fetch = vi.fn(async (url: string) => {
      if (url.includes("/reports/stats?")) {
        const query = new URL(url, "http://localhost").searchParams
        const page = Number(query.get("page"))
        expect(query.get("size")).toBe("100")
        return response({ ...EMPTY_USAGE, total: 101, page, items: rows.slice((page - 1) * 100, page * 100) })
      }
      if (url.endsWith("/admin/apps")) return response(apps)
      if (url.endsWith("/admin/configs")) return response([{ key: "key_grace_hours", value: "72" }])
      return response([])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()
    expect(fetch.mock.calls.filter(([url]) => url.includes("/reports/stats?"))).toHaveLength(2)
    expect(wrapper.text()).toContain("7,654")
    wrapper.unmount()
    vi.unstubAllGlobals()
  }, 60_000)
  it.each(["总数增加", "总数减少", "重复应用", "缺少行", "页大小变化"])(
    "应用用量分页出现%s时整体显示不可用，不把遗漏应用显示为零",
    async (scenario) => {
      const apps = Array.from({ length: 102 }, (_, index) => ({ ...app, id: index + 1, name: `app-${index + 1}` }))
      const rows = apps.map((item) => ({
        period_start: "2026-08-21",
        dim_value: String(item.id),
        dim_label: item.name,
        total: 1,
        total_segments: 7654,
        delivered: 1,
        failed: 0,
        unknown: 0,
        success_rate: 1,
      }))
      let completeSecondPage!: (value: Response) => void
      const secondPage = new Promise<Response>((resolve) => {
        completeSecondPage = resolve
      })
      const fetch = vi.fn(async (url: string) => {
        if (url.includes("/reports/stats?")) {
          const page = Number(new URL(url, "http://localhost").searchParams.get("page"))
          if (page === 2) return secondPage
          return new Response(
            JSON.stringify({ ...EMPTY_USAGE, total: scenario === "总数增加" ? 101 : 102, items: rows.slice(0, 100) }),
          )
        }
        if (url.endsWith("/admin/apps")) return new Response(JSON.stringify(apps))
        if (url.endsWith("/admin/configs"))
          return new Response(JSON.stringify([{ key: "key_grace_hours", value: "72" }]))
        return new Response("[]")
      })
      vi.stubGlobal("fetch", fetch)
      const wrapper = mount(AppManagementView, { global: { plugins: [createPinia(), ElementPlus] } })
      try {
        await flushPromises()
        expect(fetch.mock.calls.filter(([url]) => url.includes("/reports/stats?"))).toHaveLength(2)
        // 第二页在途时不发布第一页，也不把尚未读到的应用显示为零。
        expect(wrapper.find(".apps-quota-cell").exists()).toBe(false)
        completeSecondPage(
          new Response(
            JSON.stringify({
              ...EMPTY_USAGE,
              page: 2,
              total: scenario === "总数减少" ? 101 : 102,
              size: scenario === "页大小变化" ? 20 : 100,
              items: scenario === "缺少行" ? rows.slice(100, 101) : rows.slice(99, 101),
            }),
          ),
        )
        await flushPromises()
        expect(wrapper.find(".apps-quota-cell").exists()).toBe(false)
        expect(wrapper.text()).not.toContain("7,654")
        await wrapper.get("[data-testid='app-detail-102']").trigger("click")
        await flushPromises()
        expect(wrapper.text()).toContain("今日用量统计暂不可用")
      } finally {
        wrapper.unmount()
        vi.unstubAllGlobals()
      }
    },
    60_000,
  )
  it("敏感词分页只查词库，外部策略变更通过主动刷新读取且错误不阻塞列表", async () => {
    let policy = "block"
    let failPolicy = false
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return failPolicy
          ? response({ code: "UNAVAILABLE", message: "策略暂不可用" }, 503)
          : response([{ key: "sensitive_hit_action", value: policy, updated_at: app.updated_at }])
      }
      return response({ total: 125, items: [{ id: 9, word: "旧词条", created_at: null }] })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(SensitiveWordView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()
    expect(wrapper.get("[data-testid='sensitive-policy-block']").classes()).toContain("on")
    const configReads = () => fetch.mock.calls.filter(([url]) => url.endsWith("/admin/configs")).length
    expect(configReads()).toBe(1)
    policy = "audit"
    wrapper.findComponent(ElPagination).vm.$emit("current-change", 2)
    await flushPromises()
    expect(configReads()).toBe(1)
    expect(wrapper.get("[data-testid='sensitive-policy-block']").classes()).toContain("on")
    await wrapper.get("[data-testid='sensitive-policy-refresh']").trigger("click")
    await flushPromises()
    expect(configReads()).toBe(2)
    expect(wrapper.get("[data-testid='sensitive-policy-audit']").classes()).toContain("on")
    failPolicy = true
    await wrapper.get("[data-testid='sensitive-policy-refresh']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("策略暂不可用")
    expect(wrapper.get("[data-testid='sensitive-policy-block']").attributes("disabled")).toBeDefined()
    expect(wrapper.text()).toContain("125")
    expect(wrapper.find("[data-testid='sensitive-delete-9']").exists()).toBe(true)
    fetch.mockResolvedValueOnce(response({ code: "UNAVAILABLE", message: "词库暂不可用" }, 503))
    wrapper.findComponent(ElPagination).vm.$emit("current-change", 3)
    await flushPromises()
    expect(wrapper.find(".sensitive-results").exists()).toBe(false)
    const retry = wrapper.findAll(".sensitive-alert button")
    expect(retry.map((button) => button.text())).toEqual(["重新加载策略", "重新加载词库"])
    await retry[1].trigger("click")
    await flushPromises()
    expect(fetch.mock.calls.at(-1)?.[0]).toContain("page=3")
    expect(wrapper.find("[data-testid='sensitive-delete-9']").exists()).toBe(true)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
  it("应用管理以筛选条加账本表格呈现，密钥操作收进详情抽屉", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/rotate-key")) {
        return response({ api_key: "once-only-key", old_key_expires_at: "2026-07-13T08:00:00+08:00" })
      }
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain("app-iam")
    expect(wrapper.find("[data-testid='app-table']").exists()).toBe(true)
    expect(wrapper.find(".apps-filter-bar").exists()).toBe(true)
    expect(wrapper.text()).toContain("接口全量返回 · 前端过滤")
    expect(wrapper.find(".app-card-grid").exists()).toBe(false)
    expect(wrapper.find(".managed-app-card").exists()).toBe(false)
    expect(wrapper.text()).toContain("共 1 个应用 · 启用 1 · 停用 0")
    expect(wrapper.text()).toContain("读写：系统管理员 · 今日消耗取自每日统计汇总")
    expect(wrapper.get("[data-testid='new-app']").text()).toContain("新建应用")
    // 行内只留「详情」，轮换/作废/停用全部收进详情抽屉
    expect(wrapper.find("[data-testid='rotate-key-1']").exists()).toBe(false)
    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("#1 · 平台技术部 · 创建于 2026-04-02 10:18:44")
    expect(wrapper.get("[data-testid='edit-app-1']").text()).toContain("编辑配置")
    expect(wrapper.get("[data-testid='demo-script-1']").text()).toContain("接入示例")
    expect(wrapper.get("[data-testid='rotate-callback-1']").text()).toContain("轮换回调密钥")
    expect(wrapper.get("[data-testid='disable-app-1']").text()).toContain("停用应用")
    await wrapper.get("[data-testid='rotate-key-1']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(document.body.textContent).toContain("once-only-key")
    await wrapper.get("[data-testid='secret-close']").trigger("click")
    await flushPromises()
    expect(document.body.textContent).not.toContain("once-only-key")
    expect(wrapper.find(".one-time-secret").text()).toBe("")
    expect(wrapper.findComponent({ name: "ElDialog" }).props("destroyOnClose")).toBe(true)
    expect(fetch).toHaveBeenCalledWith(
      "/api/v1/web/admin/apps/1/rotate-key",
      expect.objectContaining({ method: "POST" }),
    )
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("宽限期跨小时和自然到期时同步刷新列表与已开详情，不发出作废请求", async () => {
    vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] })
    const grace = {
      ...app,
      old_key_prefix: "old-demo",
      old_key_expires_at: new Date(Date.now() + 3_601_000).toISOString(),
    }
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) return response([])
      if (url.includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([grace])
    })
    vi.stubGlobal("fetch", fetch)
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    try {
      await flushPromises()
      await wrapper.get("[data-testid='app-detail-1']").trigger("click")
      await flushPromises()
      expect(wrapper.text()).toContain("旧 Key 宽限 · 余 2h")
      const calls = fetch.mock.calls.length
      await vi.advanceTimersByTimeAsync(1000)
      expect(wrapper.text()).toContain("旧 Key 宽限 · 余 1h")
      await vi.advanceTimersByTimeAsync(3_599_999)
      expect(wrapper.get("[data-testid='revoke-old-key-1']").text()).toBe("立即作废")
      await wrapper.get("[data-testid='revoke-old-key-1']").trigger("click")
      await flushPromises()
      expect(wrapper.getComponent(AdminStepUpDialog).props("controller").state.open).toBe(true)
      await vi.advanceTimersByTimeAsync(1)
      await authorizeOpenDialog(wrapper)
      expect(wrapper.text()).toContain("单 Key 运行")
      expect(wrapper.text()).not.toContain("旧 Key 宽限")
      expect(wrapper.text()).not.toContain("old-demo")
      expect(wrapper.find("[data-testid='revoke-old-key-1']").exists()).toBe(false)
      expect(fetch).toHaveBeenCalledTimes(calls)
    } finally {
      wrapper.unmount()
      confirm.mockRestore()
      vi.useRealTimers()
      vi.unstubAllGlobals()
    }
  })

  it("密钥列呈现前缀与三态标签，宽限入口仅旧 Key 存在时出现", async () => {
    const graceApp = {
      ...app,
      id: 2,
      name: "app-mall",
      api_key_prefix: "sk-mall88ab",
      old_key_prefix: "sk-old99cd",
      old_key_expires_at: new Date(Date.now() + 41.2 * 3_600_000).toISOString(),
      callback_url: "https://gw-mall.example.internal/sms/callback",
      callback_report_enabled: true,
    }
    const disabledApp = {
      ...app,
      id: 3,
      name: "app-legacy",
      status: 0 as const,
      api_key_prefix: "revoked0",
    }
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/revoke-old-key") && init?.method === "POST") return response(undefined, 204)
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app, graceApp, disabledApp])
    })
    vi.stubGlobal("fetch", fetch)
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain("sk-7f3a9c2e••••")
    expect(wrapper.text()).toContain("单 Key 运行")
    expect(wrapper.text()).toContain("sk-mall88ab••••")
    expect(wrapper.text()).toContain("旧 Key 宽限 · 余 42h")
    expect(wrapper.text()).toContain("已随停用吊销")
    expect(wrapper.text()).not.toContain("revoked0••••")
    expect(wrapper.text()).toContain("gw-mall.example.internal/sms/callback")
    expect(wrapper.text()).toContain("明细回调 开启 · 密钥已配置")
    expect(wrapper.text()).toContain("共 3 个应用 · 启用 2 · 停用 1")

    // 无旧 Key 的应用不提供作废入口
    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    expect(wrapper.find("[data-testid='revoke-old-key-1']").exists()).toBe(false)

    // 宽限期中的应用提供作废入口，确认提示旧前缀与原到期时间
    await wrapper.get("[data-testid='app-detail-2']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='revoke-old-key-2']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(confirm).toHaveBeenCalledWith(
      expect.objectContaining({ type: "div" }),
      "立即作废旧 Key？",
      expect.objectContaining({ type: "warning", confirmButtonText: "确认作废" }),
    )
    const revokeMessage = vnodeText(confirm.mock.calls.at(-1)?.[0])
    expect(revokeMessage).toContain("sk-old99cd••••")
    expect(revokeMessage).toContain("到期，作废后立即失效")
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/revoke-old-key"))).toHaveLength(1)

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("详情抽屉呈现运行概览、密钥回调与策略三段事实", async () => {
    const usage = {
      ...EMPTY_USAGE,
      total: 1,
      items: [
        {
          period_start: "2026-08-21",
          dim_value: "1",
          dim_label: "app-iam",
          total: 41203,
          total_segments: 41203,
          delivered: 40629,
          failed: 574,
          unknown: 0,
          success_rate: 0.9861,
        },
      ],
    }
    const configured = {
      ...app,
      daily_quota: 50000,
      blacklist_check: false,
      freq_override: { verify_per_minute: 2, verify_per_day: 10 },
      callback_url: "https://callback.internal/sms",
      callback_report_enabled: true,
    }
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(usage)
      return response([configured])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    // 列表今日消耗列：消耗 / 配额 + 进度条（82.4% > 80% 琥珀）
    expect(wrapper.text()).toContain("41,203")
    expect(wrapper.text()).toContain("/ 50,000")
    const bar = wrapper.get(".apps-quota-bar i")
    expect(bar.classes()).toContain("warn")

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()

    expect(wrapper.text()).toContain("运行概览 · 今日")
    expect(wrapper.text()).toContain("成功率 98.6%（送达 /（送达 + 失败），未知不入分母）")
    expect(wrapper.text()).toContain("每分钟限流")
    expect(wrapper.text()).toContain("频控覆盖")
    expect(wrapper.text()).toContain("验证码 2/分")
    expect(wrapper.text()).toContain("验证码 10/日")
    expect(wrapper.text()).toContain("密钥与回调")
    expect(wrapper.text()).toContain("https://callback.internal/sms")
    expect(wrapper.text()).toContain("已配置")
    expect(wrapper.text()).toContain("策略")
    expect(wrapper.text()).toContain("默认签名")
    expect(wrapper.text()).toContain("青鸾平台")
    expect(wrapper.text()).toContain("黑名单检查")
    expect(wrapper.text()).toContain("关闭")
    expect(wrapper.text()).toContain("来源 IP 白名单")
    expect(wrapper.text()).toContain("全网放行")

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("今日用量联查失败时单元格显示占位符而不拖垮列表", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response({ code: "INTERNAL_ERROR" }, 500)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain("app-iam")
    expect(wrapper.text()).toContain("—")
    expect(wrapper.find(".apps-quota-bar").exists()).toBe(false)

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("今日用量统计暂不可用")

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("轮换 API Key 需二次确认并在请求中阻止重复提交", async () => {
    const otherApp = { ...app, id: 2, name: "app-oa" }
    let resolveRotation!: (value: ReturnType<typeof response>) => void
    const rotationResponse = new Promise<ReturnType<typeof response>>((resolve) => {
      resolveRotation = resolve
    })
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/rotate-key")) return rotationResponse
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app, otherApp])
    })
    vi.stubGlobal("fetch", fetch)
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    const rotateButton = wrapper.get("[data-testid='rotate-key-1']")
    const callbackButton = wrapper.get("[data-testid='rotate-callback-1']")
    const newAppButton = wrapper.get("[data-testid='new-app']")
    await rotateButton.trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()

    expect(confirm).toHaveBeenCalledWith(
      expect.objectContaining({ type: "div" }),
      "确认轮换 API Key",
      expect.objectContaining({
        type: "warning",
        confirmButtonText: "确认轮换",
        cancelButtonText: "取消",
      }),
    )
    const rotateMessage = vnodeText(confirm.mock.calls[0][0])
    expect(rotateMessage).toContain("新 Key 仅展示一次")
    expect(rotateMessage).toContain("72 小时宽限期")
    expect(rotateButton.attributes("disabled")).toBeDefined()
    expect(callbackButton.attributes("disabled")).toBeDefined()
    expect(newAppButton.attributes("disabled")).toBeDefined()
    await callbackButton.trigger("click")
    // 轮换进行中新建应用与另一应用的轮换入口都被单飞守卫禁用
    await wrapper.get("[data-testid='app-detail-2']").trigger("click")
    await flushPromises()
    const otherRotateButton = wrapper.get("[data-testid='rotate-key-2']")
    expect(otherRotateButton.attributes("disabled")).toBeDefined()
    await otherRotateButton.trigger("click")
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/rotate-key"))).toHaveLength(1)
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/rotate-callback-secret"))).toHaveLength(0)

    resolveRotation(
      response({
        api_key: "current-final-key",
        old_key_expires_at: "2026-07-13T08:00:00+08:00",
      }),
    )
    await flushPromises()

    expect(document.body.textContent).toContain("这是当前最终 API Key")
    expect(document.body.textContent).toContain("复制并安全保存")
    expect(document.body.textContent).toContain("旧 Key 宽限期至 2026-07-13 08:00:00")
    expect(otherRotateButton.attributes("disabled")).toBeDefined()
    expect(newAppButton.attributes("disabled")).toBeDefined()
    await wrapper.get("[data-testid='secret-close']").trigger("click")
    await flushPromises()
    expect(wrapper.get("[data-testid='rotate-key-2']").attributes("disabled")).toBeUndefined()
    expect(newAppButton.attributes("disabled")).toBeUndefined()

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("新建应用表单默认仅通知并展示最坏发送能力", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    await wrapper.get("[data-testid='new-app']").trigger("click")
    await flushPromises()
    expect(wrapper.get("[data-testid='worst-case-capacity']").text()).toContain("10,000")
    expect(wrapper.text()).toContain("默认仅通知")
    expect(wrapper.text()).not.toContain("产品默认")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("取消 API Key 轮换确认不产生写请求", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockRejectedValue("cancel")
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='rotate-key-1']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()

    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/rotate-key"))).toHaveLength(0)
    expect(wrapper.get("[data-testid='rotate-key-1']").attributes("disabled")).toBeUndefined()

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("取消回调密钥轮换确认不产生写请求", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockRejectedValue("cancel")
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='rotate-callback-1']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()

    expect(confirm).toHaveBeenCalledWith(
      expect.objectContaining({ type: "div" }),
      "确认轮换回调密钥",
      expect.objectContaining({ type: "warning" }),
    )
    expect(vnodeText(confirm.mock.calls[0][0])).toContain("回调密钥")
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/rotate-callback-secret"))).toHaveLength(0)
    expect(wrapper.get("[data-testid='rotate-callback-1']").attributes("disabled")).toBeUndefined()

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("一次性密钥弹窗支持复制到剪贴板，关闭后清空", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (url.endsWith("/rotate-callback-secret")) {
        return response({ callback_secret: "cb-secret-once" })
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined)
    Object.defineProperty(window.navigator, "clipboard", { value: { writeText }, configurable: true })
    Object.defineProperty(window, "isSecureContext", { value: true, configurable: true })
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='rotate-callback-1']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(document.body.textContent).toContain("cb-secret-once")

    await wrapper.get("[data-testid='secret-copy']").trigger("click")
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith("cb-secret-once")

    await wrapper.get("[data-testid='secret-close']").trigger("click")
    await flushPromises()
    expect(document.body.textContent).not.toContain("cb-secret-once")

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("停用确认逐条列出后果，启用先取权威配置再仅改状态", async () => {
    const disabledApp = {
      ...app,
      id: 2,
      name: "app-oa",
      status: 0 as const,
      api_key_prefix: "revoked0",
      old_key_prefix: null,
      old_key_expires_at: null,
    }
    let apps = [app, disabledApp]
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/admin/apps/2/rotate-key") && init?.method === "POST") {
        apps = [app, { ...app, id: 2, name: disabledApp.name, api_key_prefix: "freshkey" }]
        return response({
          api_key: "synthetic-rotated",
          old_key_expires_at: new Date(Date.now() + 60_000).toISOString(),
        })
      }
      if (url.endsWith("/admin/apps/2") && init?.method === "PUT") {
        const enabledApp = { ...disabledApp, status: 1 as const }
        apps = [app, enabledApp]
        return response(enabledApp)
      }
      if (url.endsWith("/admin/apps/2") && init?.method === "GET") return response(disabledApp)
      if (url.endsWith("/admin/configs")) {
        return response([{ key: "key_grace_hours", value: "72" }])
      }
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response(apps)
    })
    vi.stubGlobal("fetch", fetch)
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    // 停用确认逐条列出后果
    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    expect(wrapper.find("[data-testid='enable-app-1']").exists()).toBe(false)
    await wrapper.get("[data-testid='disable-app-1']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(confirm).toHaveBeenCalledWith(
      expect.objectContaining({ type: "div" }),
      "停用应用 app-iam？",
      expect.objectContaining({ type: "warning", confirmButtonText: "确认停用" }),
    )
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/admin/apps/1"))).toHaveLength(1)

    // 停用应用的详情抽屉提供启用入口
    await wrapper.get("[data-testid='app-detail-2']").trigger("click")
    await flushPromises()
    expect(wrapper.find("[data-testid='disable-app-2']").exists()).toBe(false)
    expect(wrapper.get("[data-testid='enable-app-2']").text()).toContain("启用")
    await wrapper.get("[data-testid='enable-app-2']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()

    // 启用流程：先 GET 权威配置，再 PUT 仅改 status
    const calls = fetch.mock.calls
    const order = fetch.mock.invocationCallOrder
    const getIndex = calls.findIndex(([url, init]) => String(url).endsWith("/admin/apps/2") && init?.method === "GET")
    const putIndex = calls.findIndex(([url, init]) => String(url).endsWith("/admin/apps/2") && init?.method === "PUT")
    expect(getIndex).toBeGreaterThanOrEqual(0)
    expect(putIndex).toBeGreaterThanOrEqual(0)
    expect(order[getIndex]).toBeLessThan(order[putIndex])
    expect(JSON.parse(String(calls[putIndex]?.[1]?.body))).toEqual({
      dept: disabledApp.dept,
      allowed_categories: disabledApp.allowed_categories,
      default_sign: disabledApp.default_sign,
      daily_quota: disabledApp.daily_quota,
      rate_limit_per_min: disabledApp.rate_limit_per_min,
      recipient_limit_per_min: disabledApp.recipient_limit_per_min,
      segment_limit_per_min: disabledApp.segment_limit_per_min,
      max_in_flight_chunks: disabledApp.max_in_flight_chunks,
      blacklist_check: disabledApp.blacklist_check,
      freq_override: disabledApp.freq_override,
      allowed_ips: disabledApp.allowed_ips,
      ip_allowlist_exempt_until: disabledApp.ip_allowlist_exempt_until,
      unlimited_quota_exempt_until: disabledApp.unlimited_quota_exempt_until,
      admission_exempt_note: disabledApp.admission_exempt_note,
      callback_url: disabledApp.callback_url,
      callback_report_enabled: disabledApp.callback_report_enabled,
      status: 1,
    })
    expect(wrapper.find("[data-testid='enable-app-2']").exists()).toBe(false)
    expect(wrapper.get("[data-testid='disable-app-2']").text()).toContain("停用")
    expect(vnodeText(confirm.mock.calls.at(-1)?.[0])).toContain("轮换")
    expect(wrapper.text()).not.toContain("revoked0")
    expect(wrapper.get(".apps-key-line").text()).toContain("需轮换")
    expect(wrapper.get(".apps-key-cell .apps-key-tag--revoked").text()).toContain("需轮换")

    await wrapper.get("[data-testid='rotate-key-2']").trigger("click")
    await authorizeOpenDialog(wrapper)
    expect(vnodeText(confirm.mock.calls.at(-1)?.[0])).not.toContain("宽限期")
    expect(wrapper.text()).toContain("synthetic-rotated")
    expect(wrapper.text()).not.toContain("旧 Key 宽限期至")
    expect(wrapper.get(".apps-key-line").text()).toContain("freshkey")
    expect(wrapper.find("[data-testid='revoke-old-key-2']").exists()).toBe(false)

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("仅对已授权迁移应用提示长期来源权限与撤销条件", async () => {
    const fetch = vi.fn(async (url: string) =>
      response(String(url).endsWith("/signs") ? [] : [{ ...app, catalog_unrestricted_source: true }]),
    )
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='edit-app-1']").trigger("click")
    await flushPromises()
    expect(wrapper.get(".apps-editor-drawer").text()).toContain("长期允许所有来源")
    expect(wrapper.get(".apps-editor-drawer").text()).toContain("长期授权将撤销")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("新建抽屉按三段分组并对危险默认值就地警示", async () => {
    const fetch = vi.fn().mockImplementation(async () => response([app]))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    await wrapper.get("[data-testid='new-app']").trigger("click")
    await flushPromises()

    const drawer = wrapper.get(".apps-editor-drawer")
    expect(drawer.text()).toContain("基本信息")
    expect(drawer.text()).toContain("配额与策略")
    expect(drawer.text()).toContain("安全与回调")
    expect(drawer.text()).toContain("日配额为 0 表示不限量")
    expect(drawer.text()).toContain("白名单为空表示全网放行")
    expect(drawer.text()).toContain("保存即记审计（app_create）")
    expect(drawer.get("[data-testid='save-app']").text()).toContain("创建应用")

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("默认签名仅从已通过签名中选择，遗留值与清单失败均有明确呈现", async () => {
    const signs = [
      { id: 1, name: "青鸾平台", vendor_sign_id: "sgn-1", vendor_state: "approved", vendor_reject_reason: null },
      { id: 2, name: "青鸾商城", vendor_sign_id: null, vendor_state: "pending", vendor_reject_reason: null },
    ]
    const legacyApp = { ...app, id: 2, name: "app-legacy", default_sign: "旧签名" }
    const fetch = vi.fn(async (url: string) => {
      if (String(url).endsWith("/signs")) return response(signs)
      return response([app, legacyApp])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    // 编辑 default_sign 为已通过签名的应用：选项只含已通过，pending 不出现
    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='edit-app-1']").trigger("click")
    await flushPromises()
    const select = wrapper.get("[data-testid='default-sign-select']")
    expect(select.attributes("placeholder")).toBeUndefined()
    await select.trigger("click")
    await flushPromises()
    const optionTexts = Array.from(document.body.querySelectorAll(".el-select-dropdown__item")).map(
      (el) => el.textContent ?? "",
    )
    expect(optionTexts.some((text) => text.includes("【青鸾平台】"))).toBe(true)
    expect(optionTexts.some((text) => text.includes("青鸾商城"))).toBe(false)
    // 当前值已通过 → 不出现遗留标注
    expect(optionTexts.some((text) => text.includes("遗留值"))).toBe(false)
    // 关闭下拉与编辑抽屉
    await select.trigger("click")
    await flushPromises()
    await wrapper.find(".apps-editor-drawer .el-drawer__close-btn").trigger("click")
    await flushPromises()

    // 编辑遗留值应用：下拉中遗留项被单独标注
    await wrapper.get("[data-testid='app-detail-2']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='edit-app-2']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='default-sign-select']").trigger("click")
    await flushPromises()
    const legacyOptions = Array.from(document.body.querySelectorAll(".el-select-dropdown__item")).map(
      (el) => el.textContent ?? "",
    )
    expect(legacyOptions.some((text) => text.includes("【旧签名】（未通过审核的遗留值）"))).toBe(true)

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("签名清单加载失败时表单不阻塞并就地提供重试", async () => {
    const fetch = vi.fn(async (url: string) => {
      if (String(url).endsWith("/signs")) return response({ code: "INTERNAL_ERROR" }, 500)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain("app-iam")

    await wrapper.get("[data-testid='new-app']").trigger("click")
    await flushPromises()
    const drawer = wrapper.get(".apps-editor-drawer")
    expect(drawer.text()).toContain("签名清单加载失败")
    await drawer.get("[data-testid='signs-retry']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/signs")).length).toBeGreaterThanOrEqual(2)

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("频控覆盖只接受验证码的两个频控键和正整数", async () => {
    const fetch = vi.fn().mockImplementation(async () => response([app]))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    await wrapper.get("[data-testid='new-app']").trigger("click")
    await flushPromises()
    const drawer = wrapper.get(".apps-editor-drawer")
    const textInputs = drawer.findAll("input[type='text']")
    await textInputs[0].setValue("new-app")
    await textInputs[1].setValue("平台部")

    const overrideInput = wrapper.get("[data-testid='freq-override']")
    expect(overrideInput.attributes("placeholder")).toContain("verify_per_minute")
    expect(overrideInput.attributes("placeholder")).not.toContain("verify_minute")

    for (const invalid of [
      '{"market_per_day":1}',
      '{"verify_minute":2}',
      '{"verify_per_minute":true}',
      '{"verify_per_minute":0}',
      '{"verify_per_minute":1.5}',
    ]) {
      await overrideInput.setValue(invalid)
      await wrapper.get("[data-testid='save-app']").trigger("click")
      await authorizeOpenDialog(wrapper)
      await flushPromises()
      expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0)
    }

    await overrideInput.setValue('{"verify_per_minute":2}')
    await wrapper.get("[data-testid='save-app']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1)

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("来源 IP 白名单按行解析并随应用创建提交", async () => {
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        return response({ id: 2, api_key: "once-only-key", callback_secret: null })
      }
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    await wrapper.get("[data-testid='new-app']").trigger("click")
    await flushPromises()
    const drawer = wrapper.get(".apps-editor-drawer")
    const textInputs = drawer.findAll("input[type='text']")
    await textInputs[0].setValue("new-app")
    await textInputs[1].setValue("平台部")
    await wrapper.get("[data-testid='allowed-ips-input']").setValue("203.0.113.7\n10.0.0.0/8 \n")
    await wrapper.get("[data-testid='save-app']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()

    const createCall = fetch.mock.calls.find(([, init]) => init?.method === "POST")
    expect(createCall).toBeDefined()
    expect(JSON.parse(String(createCall?.[1]?.body))).toEqual(
      expect.objectContaining({
        name: "new-app",
        allowed_ips: ["203.0.113.7", "10.0.0.0/8"],
      }),
    )
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("接入示例展示多语言 demo 脚本并支持复制", async () => {
    const approvedTemplate = {
      id: 12,
      name: "工单通知",
      content: "尊敬的{1}，您的工单{2}已创建",
      var_specs: [
        { pos: 1, max_len: 10 },
        { pos: 2, max_len: 20 },
      ],
      dept: "平台技术部",
      vendor_template_id: "T123",
      vendor_state: "approved",
      vendor_reject_reason: null,
    }
    const fetch = vi.fn(async (url: string) => {
      if (String(url).endsWith("/web/templates")) return response([approvedTemplate])
      if (String(url).includes("/reports/stats")) return response(EMPTY_USAGE)
      return response([app])
    })
    vi.stubGlobal("fetch", fetch)
    const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined)
    Object.defineProperty(window.navigator, "clipboard", { value: { writeText }, configurable: true })
    Object.defineProperty(window, "isSecureContext", { value: true, configurable: true })
    const wrapper = mount(AppManagementView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='demo-script-1']").trigger("click")
    await flushPromises()

    expect(document.body.textContent).toContain("接入示例 · app-iam")
    expect(wrapper.find("[data-testid='demo-template-select']").exists()).toBe(true)
    expect(wrapper.get("[data-testid='demo-template-info']").text()).toContain("尊敬的{1}，您的工单{2}已创建")
    const curlBody = wrapper.get("[data-testid='demo-script-body-curl']")
    // 必须用双引号包裹，shell 才会展开 $SMS_API_KEY；单引号会把字面量发给服务端。
    expect(curlBody.text()).toContain('-H "X-Api-Key: $SMS_API_KEY"')
    expect(curlBody.text()).toContain('"category":"verify"')
    expect(curlBody.text()).toContain('"template_id":12')
    expect(curlBody.text()).toContain('"template_params":["示例参数1","示例参数2"]')
    expect(curlBody.text()).toContain("138****8000")

    const tabs = wrapper.findAll(".el-tabs__item")
    const pythonTab = tabs.find((tab) => tab.text().includes("Python"))
    expect(pythonTab).toBeDefined()
    await pythonTab!.trigger("click")
    await flushPromises()
    const pythonBody = wrapper.get("[data-testid='demo-script-body-python']")
    expect(pythonBody.text()).toContain("import requests")
    expect(pythonBody.text()).toContain('os.environ["SMS_API_KEY"]')
    expect(pythonBody.text()).toContain('send_template(["138****8000"], 12, ["示例参数1", "示例参数2"]')

    await wrapper.get("[data-testid='demo-copy']").trigger("click")
    await flushPromises()
    expect(writeText).toHaveBeenCalled()
    expect(writeText.mock.calls[0][0]).toContain("template_id")
    expect(writeText.mock.calls[0][0]).toContain("SMS_API_KEY")

    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("黑名单只展示掩码，添加收进抽屉并支持批量添加和删除", async () => {
    const item = {
      phone_hmac: "a".repeat(64),
      phone_mask: "138****8000",
      source: "manual",
      remark: "投诉",
      created_at: null,
    }
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(response({ total: 1, items: [item] }))
      .mockResolvedValueOnce(response({ added: 2, updated: 0, items: [item] }))
      .mockResolvedValueOnce(response({ total: 1, items: [item] }))
      .mockResolvedValueOnce(response(undefined, 204))
      .mockResolvedValueOnce(response({ total: 0, items: [] }))
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(BlacklistView, { attachTo: document.body, global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    expect(wrapper.find(".blacklist-mobile-list").exists()).toBe(true)
    expect(String(fetch.mock.calls[0][0])).toContain("/api/v1/web/admin/blacklist?page=1&size=20")
    expect(wrapper.get("[data-testid='mobile-blacklist-delete-aaaaaaaa']").text()).toContain("移出")
    expect(wrapper.text()).toContain("138****8000")
    expect(wrapper.find(".phone-mask").exists()).toBe(true)
    expect(wrapper.text()).not.toContain("13800138000")

    // 添加收进抽屉：页头主按钮唤起，textarea 实时预检
    await wrapper.get("[data-testid='blacklist-add-open']").trigger("click")
    await flushPromises()
    const textarea = document.querySelector(".el-drawer textarea") as HTMLTextAreaElement
    expect(textarea).toBeTruthy()
    textarea.value = "13800138000\n13900139000"
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()
    expect(document.body.textContent).toContain("有效 2")
    ;(document.querySelector("[data-testid='blacklist-add']") as HTMLElement).click()
    await flushPromises()
    expect(JSON.parse(String(fetch.mock.calls[1][1].body))).toEqual({
      phones: ["13800138000", "13900139000"],
      source: "manual",
      remark: null,
    })

    await wrapper.get("[data-testid='blacklist-delete-aaaaaaaa']").trigger("click")
    await flushPromises()
    expect(fetch.mock.calls[3][0]).toBe(`/api/v1/web/admin/blacklist/${"a".repeat(64)}`)
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("黑名单添加抽屉实时预检：批内去重计数、格式错误行号并禁用提交", async () => {
    const fetch = vi.fn(async () => response({ total: 0, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(BlacklistView, { attachTo: document.body, global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    await wrapper.get("[data-testid='blacklist-add-open']").trigger("click")
    await flushPromises()
    const submit = document.querySelector("[data-testid='blacklist-add']") as HTMLButtonElement
    expect(submit.disabled).toBe(true)

    const textarea = document.querySelector(".el-drawer textarea") as HTMLTextAreaElement
    textarea.value = "13800138000\n12345\n13800138000"
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()

    expect(document.body.textContent).toContain("有效 1")
    expect(document.body.textContent).toContain("批内去重 1")
    expect(document.body.textContent).toContain("格式错误 1（第 2 行）")
    expect(document.body.textContent).toContain("第 2 行格式错误，应为 11 位手机号")
    expect(submit.disabled).toBe(true)
    // 预检不触发任何写请求
    expect(fetch).toHaveBeenCalledTimes(1)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("黑名单大文本粘贴防抖解析，防抖窗口内提交强制落盘最新结果", async () => {
    vi.useFakeTimers()
    const fetch = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return response({ added: 301, updated: 0, items: [] })
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(BlacklistView, { attachTo: document.body, global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    await wrapper.get("[data-testid='blacklist-add-open']").trigger("click")
    await flushPromises()
    const textarea = document.querySelector(".el-drawer textarea") as HTMLTextAreaElement

    // 300 行 ≈ 3,600 字，超过同步解析阈值进入防抖路径：窗口内不解析、不上屏
    const phones = Array.from({ length: 300 }, (_, index) => `139${String(index).padStart(8, "0")}`)
    textarea.value = phones.join("\n")
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()
    expect(document.querySelector("[data-testid='blacklist-parse']")).toBeNull()

    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    expect(document.body.textContent).toContain("有效 300")

    // 防抖窗口内直接提交：flush 落盘最新文本，追加的号码一并进入请求
    textarea.value = [...phones, "13700000001"].join("\n")
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()
    ;(document.querySelector("[data-testid='blacklist-add']") as HTMLElement).click()
    await flushPromises()
    const postCall = fetch.mock.calls.find(([, init]) => init?.method === "POST")
    const submitted = JSON.parse(String(postCall?.[1]?.body)).phones as string[]
    expect(submitted).toHaveLength(301)
    expect(submitted).toContain("13700000001")
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it("黑名单来源筛选点选即重查，重置恢复全部", async () => {
    const fetch = vi.fn(async (_url: string) => response({ total: 0, items: [] }))
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(BlacklistView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()
    expect(String(fetch.mock.calls[0][0])).not.toContain("source=")

    await wrapper.get("[data-testid='blacklist-source-reply_optout']").trigger("click")
    await flushPromises()
    expect(String(fetch.mock.calls[1][0])).toContain("source=reply_optout")

    await wrapper.get("[data-testid='blacklist-reset']").trigger("click")
    await flushPromises()
    expect(String(fetch.mock.calls[2][0])).not.toContain("source=")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("敏感词以词条墙呈现，添加收进抽屉并支持批量添加和删除", async () => {
    const config = {
      key: "sensitive_hit_action",
      value: "block",
      value_type: "str",
      description: "敏感词策略",
      group: "发送策略",
      sensitive: false,
      configured: true,
      beat_restart_required: false,
      updated_by: null,
      updated_at: app.updated_at,
      default: "block",
      min_value: null,
      max_value: null,
    }
    const word = { id: 1, word: "测试敏感词", created_at: null }
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/admin/configs")) return response([config])
      if (url.endsWith("/admin/sensitive-words") && init?.method === "POST")
        return response({ added: 2, skipped: 1, items: [] })
      if (url.includes("/admin/sensitive-words/")) return response(undefined, 204)
      return response({ total: 1, items: [word] })
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(SensitiveWordView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    // 词条墙单一 DOM：无 el-table、无移动端卡片列表
    expect(wrapper.get("[data-testid='sensitive-wall']").text()).toContain("测试敏感词")
    expect(wrapper.findComponent({ name: "ElTable" }).exists()).toBe(false)
    expect(wrapper.find(".sensitive-mobile-list").exists()).toBe(false)
    expect(String(fetch.mock.calls[0][0])).toContain("/api/v1/web/admin/sensitive-words?page=1&size=60")
    expect(wrapper.text()).toContain("共 1 条 · 每页 60")

    // 添加收进抽屉：页头主按钮唤起，textarea 实时预检
    await wrapper.get("[data-testid='sensitive-add-open']").trigger("click")
    await flushPromises()
    const textarea = document.querySelector(".el-drawer textarea") as HTMLTextAreaElement
    expect(textarea).toBeTruthy()
    textarea.value = "诈骗\n赌博\n诈骗"
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()
    expect(document.body.textContent).toContain("有效 2")
    expect(document.body.textContent).toContain("批内去重 1")
    ;(document.querySelector("[data-testid='sensitive-add']") as HTMLElement).click()
    await flushPromises()
    const postCall = fetch.mock.calls.find(([, init]) => init?.method === "POST")
    expect(postCall?.[0]).toBe("/api/v1/web/admin/sensitive-words")
    expect(JSON.parse(String(postCall?.[1]?.body))).toEqual({ words: ["诈骗", "赌博"] })

    // 词条 × 删除
    await wrapper.get("[data-testid='sensitive-delete-1']").trigger("click")
    await flushPromises()
    expect(
      fetch.mock.calls.some(
        ([url, init]) => String(url).endsWith("/admin/sensitive-words/1") && init?.method === "DELETE",
      ),
    ).toBe(true)
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("敏感词添加抽屉实时预检：批内去重计数、超长线号并禁用提交", async () => {
    const config = {
      key: "sensitive_hit_action",
      value: "block",
      value_type: "str",
      description: "敏感词策略",
      group: "发送策略",
      sensitive: false,
      configured: true,
      beat_restart_required: false,
      updated_by: null,
      updated_at: app.updated_at,
      default: "block",
      min_value: null,
      max_value: null,
    }
    const fetch = vi.fn(async (url: string, _init?: RequestInit) => {
      if (url.endsWith("/admin/configs")) return response([config])
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(SensitiveWordView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='sensitive-add-open']").trigger("click")
    await flushPromises()
    const submit = document.querySelector("[data-testid='sensitive-add']") as HTMLButtonElement
    expect(submit.disabled).toBe(true)

    const textarea = document.querySelector(".el-drawer textarea") as HTMLTextAreaElement
    textarea.value = `诈骗\n${"超".repeat(65)}\n诈骗`
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()

    expect(document.body.textContent).toContain("有效 1")
    expect(document.body.textContent).toContain("批内去重 1")
    expect(document.body.textContent).toContain("超长 1（第 2 行）")
    expect(document.body.textContent).toContain("第 2 行敏感词超过 64 字")
    expect(submit.disabled).toBe(true)
    // 预检不触发任何写请求
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("敏感词大文本粘贴防抖解析，防抖落盘后才上屏计数", async () => {
    vi.useFakeTimers()
    const config = {
      key: "sensitive_hit_action",
      value: "block",
      value_type: "str",
      description: "敏感词策略",
      group: "发送策略",
      sensitive: false,
      configured: true,
      beat_restart_required: false,
      updated_by: null,
      updated_at: app.updated_at,
      default: "block",
      min_value: null,
      max_value: null,
    }
    const fetch = vi.fn(async (url: string, _init?: RequestInit) => {
      if (url.endsWith("/admin/configs")) return response([config])
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(SensitiveWordView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='sensitive-add-open']").trigger("click")
    await flushPromises()
    const textarea = document.querySelector(".el-drawer textarea") as HTMLTextAreaElement

    // 400 词 ≈ 2,800 字，超过同步解析阈值进入防抖路径：窗口内不解析、不上屏
    const words = Array.from({ length: 400 }, (_, index) => `敏感词${index}`)
    textarea.value = words.join("\n")
    textarea.dispatchEvent(new Event("input"))
    await flushPromises()
    expect(document.querySelector("[data-testid='sensitive-parse']")).toBeNull()

    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    expect(document.body.textContent).toContain("有效 400")
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0)
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it("敏感词命中策略 seg 切换写入配置，失败回退原值", async () => {
    const config = {
      key: "sensitive_hit_action",
      value: "block",
      value_type: "str",
      description: "敏感词策略",
      group: "发送策略",
      sensitive: false,
      configured: true,
      beat_restart_required: false,
      updated_by: null,
      updated_at: app.updated_at,
      default: "block",
      min_value: null,
      max_value: null,
    }
    let failPut = false
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/admin/configs") && init?.method === "PUT") {
        if (failPut) return response({ code: "INTERNAL_ERROR" }, 500)
        return response([{ ...config, value: "audit" }])
      }
      if (url.endsWith("/admin/configs")) return response([config])
      return response({ total: 0, items: [] })
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(SensitiveWordView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.get("[data-testid='sensitive-policy-block']").classes()).toContain("on")
    await wrapper.get("[data-testid='sensitive-policy-audit']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(fetch).toHaveBeenCalledWith(
      "/api/v1/web/admin/configs",
      expect.objectContaining({
        method: "PUT",
        body: JSON.stringify({
          items: [{ key: "sensitive_hit_action", value: "audit", expected_updated_at: app.updated_at }],
        }),
      }),
    )
    expect(wrapper.get("[data-testid='sensitive-policy-audit']").classes()).toContain("on")

    // 写入失败回退原值
    failPut = true
    await wrapper.get("[data-testid='sensitive-policy-block']").trigger("click")
    await authorizeOpenDialog(wrapper)
    await flushPromises()
    expect(wrapper.get("[data-testid='sensitive-policy-audit']").classes()).toContain("on")
    expect(wrapper.get("[data-testid='sensitive-policy-block']").classes()).not.toContain("on")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
})
