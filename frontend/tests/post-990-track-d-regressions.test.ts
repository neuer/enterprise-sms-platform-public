import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus, { ElMessage, ElMessageBox } from "element-plus"
import { createPinia, setActivePinia } from "pinia"
import { createMemoryHistory, createRouter } from "vue-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { SESSION_CLEARING_EVENT } from "../src/api/sessionEvents"
import { invalidateSessionGeneration } from "../src/api/sessionGeneration"
import { resetAccessSessionModule } from "../src/api/sessionTokens"
import AdminStepUpDialog from "../src/components/AdminStepUpDialog.vue"
import SecurityDailyConfigDialog from "../src/components/SecurityDailyConfigDialog.vue"
import { useOpsQueue } from "../src/composables/useOpsQueue"
import { useSessionStore } from "../src/stores/session"
import AppManagementView from "../src/views/AppManagementView.vue"
import ApprovalView from "../src/views/ApprovalView.vue"
import ConfigView from "../src/views/ConfigView.vue"
import LoginView from "../src/views/LoginView.vue"
import MessageView from "../src/views/MessageView.vue"
import OpsJobsTab from "../src/views/ops/OpsJobsTab.vue"
import OpsOutboxTab from "../src/views/ops/OpsOutboxTab.vue"
import OpsRawTab from "../src/views/ops/OpsRawTab.vue"
import OpsUncertainTab from "../src/views/ops/OpsUncertainTab.vue"
import OpsUnmatchedTab from "../src/views/ops/OpsUnmatchedTab.vue"
import ReplyView from "../src/views/ReplyView.vue"
import SecurityDailyView from "../src/views/SecurityDailyView.vue"
import TemplateView from "../src/views/TemplateView.vue"

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })
}

function deferred<T = Response>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function applyAdminSession(pinia = createPinia()) {
  setActivePinia(pinia)
  useSessionStore(pinia).apply("jwt-track-d", {
    account_id: 1,
    identity_id: 11,
    provider_code: "local",
    username: "admin",
    display_name: "系统管理员",
    dept: "平台部",
    role: "admin",
  })
  return pinia
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  resetAccessSessionModule()
  localStorage.clear()
  sessionStorage.clear()
  document.body.innerHTML = ""
})

describe("Track D 回归：会话清理与空串错误消除 (P2-10)", () => {
  it("OpsUnmatchedTab 导出创建在会话清理中止时不弹空白错误，且清理明文手机号与列表", async () => {
    const exportGate = deferred()
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        const url = String(input)
        if (url.includes("/unmatched-reports/export")) return exportGate.promise
        return Promise.resolve(
          jsonResponse({
            items: [
              {
                id: 1,
                vendor_task_id: "vt-1",
                custom_id: "cid-1",
                phone_mask: "138****8000",
                report_status: 1,
                report_desc: "DELIVRD",
                report_time: "2026-07-12T08:00:00+08:00",
                created_at: "2026-07-12T08:00:00+08:00",
              },
            ],
            total: 1,
            page: 1,
            page_size: 20,
          }),
        )
      }),
    )
    const errorToast = vi.spyOn(ElMessage, "error")
    const pinia = applyAdminSession()
    const wrapper = mount(OpsUnmatchedTab, {
      props: { active: true },
      global: { plugins: [pinia, ElementPlus] },
    })
    await flushPromises()

    await wrapper.get("[data-testid='ops-unmatched-phone']").setValue("13800138000")
    expect(wrapper.text()).toContain("138****8000")

    const exportBtn = wrapper.findAll("button").find((btn) => btn.text().includes("导出对账"))!
    const exporting = exportBtn.trigger("click")
    await flushPromises()

    useSessionStore(pinia).clear()
    exportGate.reject(new DOMException("会话已切换", "AbortError"))
    await exporting
    await flushPromises()

    expect(errorToast).not.toHaveBeenCalled()
    expect((wrapper.get("[data-testid='ops-unmatched-phone']").element as HTMLInputElement).value).toBe("")
    expect(wrapper.text()).not.toContain("138****8000")
    wrapper.unmount()
  })

  it("MessageView 与 ReplyView 在会话清理和卸载时清空明文手机号与查询结果", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        const url = String(input)
        if (url.includes("/replies")) {
          return Promise.resolve(
            jsonResponse({
              total: 1,
              items: [
                {
                  id: 5,
                  phone: "138****8000",
                  content: "TD",
                  batch_no: "BATCH-1",
                  reply_time: "2026-07-12T08:00:00+08:00",
                  blacklisted: false,
                },
              ],
            }),
          )
        }
        return Promise.resolve(
          jsonResponse({
            total: 1,
            badge: { blacklisted: false, blacklist_source: null, recv_30d: 3 },
            items: [
              {
                id: 7,
                batch_no: "BATCH-MSG-1",
                phone: "138****8000",
                category: "notice",
                content: "系统通知原文",
                status: "delivered",
                display_status: "delivered",
                sender: "admin",
                report_desc: null,
                report_time: null,
                created_at: "2026-07-12T08:00:00+08:00",
              },
            ],
          }),
        )
      }),
    )

    const pinia = applyAdminSession()
    const msgWrapper = mount(MessageView, { global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()
    await msgWrapper.get("[data-testid='message-filter-phone']").setValue("13800138000")
    await msgWrapper.get("form.message-search").trigger("submit")
    await flushPromises()
    expect(msgWrapper.text()).toContain("BATCH-MSG-1")
    expect(msgWrapper.find(".message-badge").exists()).toBe(true)

    const replyWrapper = mount(ReplyView, { global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()
    await replyWrapper.get("[data-testid='reply-filter-phone']").setValue("13800138000")
    expect(replyWrapper.text()).toContain("BATCH-1")

    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    await flushPromises()

    expect((msgWrapper.get("[data-testid='message-filter-phone']").element as HTMLInputElement).value).toBe("")
    expect(msgWrapper.find(".message-badge").exists()).toBe(false)
    expect(msgWrapper.text()).not.toContain("BATCH-MSG-1")

    expect((replyWrapper.get("[data-testid='reply-filter-phone']").element as HTMLInputElement).value).toBe("")
    expect(replyWrapper.text()).not.toContain("BATCH-1")

    msgWrapper.unmount()
    replyWrapper.unmount()
  })

  it("ApprovalView 与 SecurityDailyView 在会话清理时立即清空敏感详情、收件人与预览文本", async () => {
    const approvalItem = {
      id: 11,
      batch_no: "WB202608190011",
      category: "notice",
      applicant: "operator01",
      applicant_account_id: 4,
      dept: "业务一部",
      total: 120,
      segments: 1,
      estimated_segments: 120,
      scheduled_at: null,
      trigger_threshold: 100,
      trigger_threshold_source: "snapshot",
      status: "pending",
      approver: null,
      reason: null,
      expires_at: new Date(Date.now() + 3_600_000).toISOString(),
      decided_at: null,
      created_at: "2026-08-19T09:12:04+08:00",
      batch_status: "pending_approval",
      deferred_reason: null,
      generation: 1,
    }
    const dailyReport = {
      id: 21,
      report_date: "2026-07-15",
      period_start: "2026-07-15T00:00:00+08:00",
      period_end: "2026-07-15T23:59:59+08:00",
      status: "attention",
      generation_source: "manual",
      generation_status: "ready",
      delivery_status: "not_sent",
      generated_at: "2026-07-16T08:00:00+08:00",
      delivered_at: null,
      recipient_count: 1,
      retry_count: 0,
      last_error: null,
      last_error_at: null,
      updated_at: "2026-07-16T08:00:00+08:00",
      payload: null,
      timeline: [],
    }
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        const url = String(input)
        if (url.endsWith("/approvals/11")) {
          return jsonResponse({ ...approvalItem, content: "机密待审短信正文内容" })
        }
        if (url.includes("/approvals")) {
          return jsonResponse({
            total: 1,
            counts: { pending: 1, approved: 0, rejected: 0, expired: 0, pending_urgent: 0 },
            items: [approvalItem],
          })
        }
        if (url.endsWith("/security-daily/config")) {
          return jsonResponse({
            enabled: true,
            recipients: ["sec-lead@example.com"],
            resend_api_key_configured: true,
            config_version: 3,
            sender_domain: "reports.neuer.cn",
            sender_address: "security-daily@reports.neuer.cn",
          })
        }
        if (url.endsWith("/security-daily/overview")) {
          return jsonResponse({
            enabled: true,
            configuration_state: "ready",
            schedule_time: "08:00",
            timezone: "Asia/Shanghai",
            period_description: "汇总前一自然日",
            last_generated_at: "2026-07-16T08:00:00+08:00",
            last_delivered_at: null,
            next_scheduled_at: "2026-07-17T08:00:00+08:00",
            latest_failure: null,
            delivery_status: "not_sent",
            recipient_count: 1,
            resend_configured: true,
            sender_domain: "reports.neuer.cn",
            sender_address: "security-daily@reports.neuer.cn",
          })
        }
        if (url.endsWith("/security-daily/reports/21/preview")) {
          return jsonResponse({
            report_date: "2026-07-15",
            status: "attention",
            available: true,
            message: null,
            html: "",
            text: "机密安全日报纯文本预览",
            payload: null,
          })
        }
        if (url.endsWith("/security-daily/reports/21")) {
          return jsonResponse(dailyReport)
        }
        return jsonResponse({ items: [dailyReport], total: 1, page: 1, page_size: 20 })
      }),
    )

    Object.defineProperty(HTMLElement.prototype, "scrollTo", { configurable: true, value: vi.fn() })
    const pinia = applyAdminSession()
    const approvalWrapper = mount(ApprovalView, { global: { plugins: [pinia, ElementPlus] } })
    const dailyWrapper = mount(SecurityDailyView, {
      attachTo: document.body,
      global: { plugins: [pinia, ElementPlus] },
    })
    await flushPromises()

    const approvalVm = approvalWrapper.vm as unknown as {
      showDetail: (item: typeof approvalItem) => Promise<void>
      decisionReason: string
      detail: { content: string } | null
      drawerOpen: boolean
      items: unknown[]
      total: number
    }
    await approvalVm.showDetail(approvalItem)
    approvalVm.decisionReason = "敏感审批意见"
    expect(approvalVm.detail?.content).toBe("机密待审短信正文内容")

    const dailyVm = dailyWrapper.vm as unknown as {
      openReport: (id: number) => Promise<void>
      openPreview: () => Promise<void>
      openConfiguration: () => void
      drawerOpen: boolean
      previewOpen: boolean
      configOpen: boolean
      selected: unknown
      previewText: string
      reports: unknown[]
      total: number
    }
    await dailyVm.openReport(21)
    await dailyVm.openPreview()
    await dailyWrapper
      .findAll("button")
      .find((btn) => btn.text().includes("配置邮件"))!
      .trigger("click")
    await flushPromises()

    const configDialogVm = dailyWrapper.findComponent(SecurityDailyConfigDialog).vm as unknown as {
      configApiKey: string
      configRecipients: string
    }
    configDialogVm.configApiKey = "re_live_secret"
    expect(configDialogVm.configRecipients).toContain("sec-lead@example.com")
    expect(dailyVm.previewText).toBe("机密安全日报纯文本预览")

    useSessionStore(pinia).clear()
    await flushPromises()

    expect(approvalVm.drawerOpen).toBe(false)
    expect(approvalVm.detail).toBeNull()
    expect(approvalVm.decisionReason).toBe("")
    expect(approvalVm.items).toEqual([])
    expect(approvalVm.total).toBe(0)

    expect(dailyVm.configOpen).toBe(false)
    expect(dailyVm.drawerOpen).toBe(false)
    expect(dailyVm.previewOpen).toBe(false)
    expect(dailyVm.selected).toBeNull()
    expect(dailyVm.previewText).toBe("")
    expect(dailyVm.reports).toEqual([])
    expect(dailyVm.total).toBe(0)
    expect(configDialogVm.configApiKey).toBe("")
    expect(configDialogVm.configRecipients).toBe("")

    approvalWrapper.unmount()
    dailyWrapper.unmount()
  })
})

describe("Track D 回归：前端状态竞争与 UI 残留 (P2-11)", () => {
  it("ConfigAuthProviderPanel 测试期间禁用表单，且在途脏编辑或会话切换不被旧测试结果覆盖", async () => {
    const testGate = deferred()
    const adConfig = {
      server: "ldaps://ad.example.com:636",
      base_dn: "DC=example,DC=com",
      bind_dn: "CN=sms-bind,OU=Service,DC=example,DC=com",
      user_search_filter: "(sAMAccountName={username})",
      username_attribute: "sAMAccountName",
      display_name_attribute: "displayName",
      dept_attribute: "department",
      subject_attribute: "objectGUID",
      group_attribute: "memberOf",
      connect_timeout_s: 5,
      receive_timeout_s: 8,
    }
    const adProvider = {
      code: "ad",
      name: "企业 AD",
      kind: "ldap",
      enabled: false,
      draft_config: adConfig,
      active_config: null,
      draft_version: 3,
      tested_version: 3,
      active_version: null,
      last_tested_at: null,
      last_test_status: "success",
      bind_secret_available: true,
      ca_available: true,
    }
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        const url = String(input)
        if (url.endsWith("/auth-providers/ad/test")) return testGate.promise
        if (url.endsWith("/auth-providers/ad")) return Promise.resolve(jsonResponse(adProvider))
        if (url.endsWith("/auth-providers/ad/role-mappings")) {
          return Promise.resolve(jsonResponse({ revision: "a".repeat(64), mappings: [] }))
        }
        return Promise.resolve(jsonResponse([]))
      }),
    )

    const pinia = applyAdminSession()
    const wrapper = mount(ConfigView, { global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()

    const testingPromise = wrapper.get("[data-testid='test-ad']").trigger("click")
    await flushPromises()

    const providerForm = wrapper.findComponent({ name: "ElForm" })
    expect(providerForm.props("disabled")).toBe(true)
    const serverInput = wrapper.get("[data-testid='ad-server']")
    expect((serverInput.element as HTMLInputElement).disabled).toBe(true)

    // 模拟在途产生了新的脏编辑（如并发回调触发 markProviderDirty），旧连接测试响应到达后不得覆盖新输入也不得将 providerDirty 置回 false
    const panelVm = wrapper.findComponent({ name: "ConfigAuthProviderPanel" }).vm as unknown as {
      adForm: { server: string }
      markProviderDirty: () => void
    }
    panelVm.adForm.server = "ldaps://edited-during-test.example.com:636"
    panelVm.markProviderDirty()
    await flushPromises()

    testGate.resolve(jsonResponse({ success: true, result_code: "OK" }))
    await testingPromise
    await flushPromises()

    expect((serverInput.element as HTMLInputElement).value).toBe("ldaps://edited-during-test.example.com:636")
    expect(wrapper.text()).toContain("配置已修改，需保存并重新测试")
    wrapper.unmount()
  })

  it("LoginView 在 loading 阶段禁用重新开始，并发 openConversation 与卸载后改密恢复均受守卫保护", async () => {
    const firstProviders = deferred()
    const secondProviders = deferred()
    const changeGate = deferred()
    let providerCalls = 0
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        const url = String(input)
        if (url.endsWith("/auth/providers")) {
          providerCalls += 1
          return providerCalls === 1 ? firstProviders.promise : secondProviders.promise
        }
        if (url.endsWith("/auth/login")) {
          return Promise.resolve(
            jsonResponse({ change_token: "change-once", expires_in: 600, next_action: "change_password" }),
          )
        }
        if (url.endsWith("/auth/password-policy")) {
          return Promise.resolve(
            jsonResponse({
              min_length: 12,
              max_length: 128,
              required_character_classes: 3,
              forbid_username: true,
              description: "12–128 位",
            }),
          )
        }
        if (url.endsWith("/auth/password/initial")) return changeGate.promise
        return Promise.resolve(jsonResponse(null))
      }),
    )

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/login", component: LoginView, meta: { public: true } },
        { path: "/dashboard", component: { template: "<div>仪表盘</div>" } },
      ],
    })
    await router.push("/login")
    await router.isReady()
    const wrapper = mount(LoginView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), router, ElementPlus] },
    })
    await flushPromises()

    // loading 阶段头部「重新开始」按钮必须禁用
    const restartBtn = wrapper.get("button.login-restart")
    expect(restartBtn.attributes("disabled")).toBeDefined()

    // 若编程式并发触发第二次 openConversation，第一次过期响应不得重复追加欢迎气泡
    const vm = wrapper.vm as unknown as { openConversation: () => Promise<void> }
    const secondOpen = vm.openConversation()
    firstProviders.resolve(jsonResponse([{ code: "local", name: "本地账号", auth_flow: "password" }]))
    await flushPromises()
    expect(wrapper.text()).not.toContain("你好，我是青鸾。")

    secondProviders.resolve(jsonResponse([{ code: "local", name: "本地账号", auth_flow: "password" }]))
    await secondOpen
    await flushPromises()
    expect(wrapper.findAll(".login-bubble").filter((b) => b.text() === "你好，我是青鸾。")).toHaveLength(1)

    // 进入首次改密并在 initialPasswordChangeRequest 在途时卸载组件，恢复后不得报错或污染状态
    await wrapper.get("[data-testid='provider-local']").trigger("click")
    await flushPromises()
    await wrapper.get("[data-testid='login-username']").setValue("admin")
    await wrapper.get("form").trigger("submit")
    await flushPromises()
    await wrapper.get("[data-testid='login-password']").setValue("Temp@Password123")
    await wrapper.get("form").trigger("submit")
    await flushPromises()
    await wrapper.get("[data-testid='login-password']").setValue("New@Password123")
    await wrapper.get("form").trigger("submit")
    await flushPromises()
    await wrapper.get("[data-testid='login-password']").setValue("New@Password123")
    const confirmSubmit = wrapper.get("form").trigger("submit")
    await flushPromises()

    wrapper.unmount()
    changeGate.resolve(jsonResponse(null))
    await confirmSubmit
    await flushPromises()
  })

  it("TemplateView 删除当前详情抽屉打开的模板后立即关闭抽屉并清空 detail", async () => {
    const tpl = {
      id: 1,
      name: "待审模板",
      content: "通知{1}",
      var_specs: [{ pos: 1, max_len: 10 }],
      dept: "平台部",
      vendor_template_id: null,
      vendor_state: "pending",
      vendor_reject_reason: null,
    }
    let deleted = false
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: string, init?: RequestInit) => {
        if (init?.method === "DELETE") {
          deleted = true
          return new Response(null, { status: 204 })
        }
        return jsonResponse(deleted ? [] : [tpl])
      }),
    )
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    vi.spyOn(ElMessage, "success").mockImplementation(() => ({ close: () => undefined }))

    const pinia = applyAdminSession()
    const wrapper = mount(TemplateView, { attachTo: document.body, global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()

    await wrapper.get("[data-testid='template-detail-1']").trigger("click")
    await flushPromises()
    const vm = wrapper.vm as unknown as { detailOpen: boolean; detail: unknown }
    expect(vm.detailOpen).toBe(true)
    expect(vm.detail).toBeTruthy()

    await wrapper.get("[data-testid='template-detail-delete']").trigger("click")
    await flushPromises()

    expect(vm.detailOpen).toBe(false)
    expect(vm.detail).toBeNull()
    wrapper.unmount()
  })
})

describe("Track D 回归：登出与会话退役在途写操作不误弹「会话已切换」(P3-2)", () => {
  it("应用启用预检、认证源操作、审批决策、安全日报生成与运维写操作被会话退役中止时不弹错误 Toast", async () => {
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const errorToast = vi.spyOn(ElMessage, "error")

    // 1. useOpsQueue.recover 在登出代际失效中止时不弹 Toast
    const resumeGate = deferred()
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string, init?: RequestInit) => {
        if (String(input).includes("/queue/resume") && init?.method === "POST") return resumeGate.promise
        return Promise.resolve(
          jsonResponse({ realtime_code: "999", bulk_code: null, balance: 20000, threshold: 10000 }),
        )
      }),
    )
    const queue = useOpsQueue()
    await queue.load()
    const recovering = queue.recover()
    await flushPromises()
    invalidateSessionGeneration()
    resumeGate.reject(new DOMException("会话已切换", "AbortError"))
    await recovering
    expect(errorToast).not.toHaveBeenCalled()

    // 2. AppManagementView.enable 在 getApp 预检阶段遭遇会话退役中止时不弹 Toast
    const getAppGate = deferred()
    const disabledApp = {
      id: 2,
      name: "app-disabled",
      dept: "平台部",
      allowed_categories: ["notice"],
      default_sign: null,
      daily_quota: 1000,
      rate_limit_per_min: 60,
      recipient_limit_per_min: 1000,
      segment_limit_per_min: 1000,
      max_in_flight_chunks: 50,
      allow_market_api_bulk: false,
      blacklist_check: true,
      freq_override: null,
      allowed_ips: ["10.0.0.0/8"],
      ip_allowlist_exempt_until: null,
      unlimited_quota_exempt_until: null,
      admission_exempt_note: null,
      callback_url: null,
      callback_report_enabled: false,
      status: 0,
      api_key_prefix: "revoked0",
      old_key_prefix: null,
      old_key_expires_at: null,
      callback_secret_configured: false,
      created_at: "2026-04-02T10:18:44+08:00",
      updated_at: "2026-04-02T10:18:44+08:00",
    }
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string) => {
        const url = String(input)
        if (url.endsWith("/admin/apps/2")) return getAppGate.promise
        if (url.endsWith("/admin/configs")) return Promise.resolve(jsonResponse([]))
        if (url.includes("/reports/stats")) {
          return Promise.resolve(jsonResponse({ total: 0, items: [], summary: {}, dim_summary: [] }))
        }
        return Promise.resolve(jsonResponse([disabledApp]))
      }),
    )
    const appPinia = applyAdminSession()
    const appWrapper = mount(AppManagementView, { global: { plugins: [appPinia, ElementPlus] } })
    await flushPromises()
    const enabling = (appWrapper.vm as unknown as { enable: (item: typeof disabledApp) => Promise<void> }).enable(
      disabledApp,
    )
    await flushPromises()
    invalidateSessionGeneration()
    getAppGate.reject(new DOMException("会话已切换", "AbortError"))
    await enabling
    expect(errorToast).not.toHaveBeenCalled()
    appWrapper.unmount()

    // 3. ConfigAuthProviderPanel 保存草稿、ApprovalView 决策、SecurityDailyView 生成、Ops 各 Tab 写操作遭遇会话切换中止时不弹 Toast
    const writeGate = deferred()
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string, init?: RequestInit) => {
        const url = String(input)
        const method = init?.method ?? "GET"
        if (url.endsWith("/admin/step-up")) {
          return Promise.resolve(jsonResponse({ token: "grant-1", expires_in: 300 }))
        }
        if (method === "POST" || method === "PUT") {
          return writeGate.promise
        }
        if (url.endsWith("/admin/configs")) {
          return Promise.resolve(jsonResponse([]))
        }
        if (url.endsWith("/auth-providers/ad")) {
          return Promise.resolve(
            jsonResponse({
              code: "ad",
              name: "企业 AD",
              kind: "ldap",
              enabled: false,
              draft_config: {
                server: "ldaps://ad.example.com:636",
                base_dn: "DC=example,DC=com",
                bind_dn: "CN=sms-bind",
                user_search_filter: "(sAMAccountName={username})",
                username_attribute: "sAMAccountName",
                display_name_attribute: "displayName",
                dept_attribute: "department",
                subject_attribute: "objectGUID",
                group_attribute: "memberOf",
                connect_timeout_s: 5,
                receive_timeout_s: 8,
              },
              active_config: null,
              draft_version: 1,
              tested_version: null,
              active_version: null,
              last_tested_at: null,
              last_test_status: null,
              bind_secret_available: true,
              ca_available: true,
            }),
          )
        }
        if (url.endsWith("/auth-providers/ad/role-mappings")) {
          return Promise.resolve(jsonResponse({ revision: "a".repeat(64), mappings: [] }))
        }
        if (url.includes("/approvals")) {
          return Promise.resolve(
            jsonResponse({
              total: 1,
              counts: { pending: 1, approved: 0, rejected: 0, expired: 0, pending_urgent: 0 },
              items: [
                {
                  id: 31,
                  batch_no: "WB31",
                  category: "notice",
                  applicant: "op",
                  applicant_account_id: 9,
                  dept: "一部",
                  total: 100,
                  segments: 1,
                  estimated_segments: 100,
                  scheduled_at: null,
                  trigger_threshold: 100,
                  trigger_threshold_source: "snapshot",
                  status: "pending",
                  approver: null,
                  reason: null,
                  expires_at: new Date(Date.now() + 3_600_000).toISOString(),
                  decided_at: null,
                  created_at: "2026-08-19T09:12:04+08:00",
                  batch_status: "pending_approval",
                  deferred_reason: null,
                  generation: 1,
                },
              ],
            }),
          )
        }
        if (url.endsWith("/security-daily/overview")) {
          return Promise.resolve(
            jsonResponse({
              enabled: true,
              configuration_state: "ready",
              schedule_time: "08:00",
              timezone: "Asia/Shanghai",
              period_description: "汇总前一自然日",
              last_generated_at: null,
              last_delivered_at: null,
              next_scheduled_at: null,
              latest_failure: null,
              delivery_status: null,
              recipient_count: 1,
              resend_configured: true,
              sender_domain: "reports.neuer.cn",
              sender_address: "security-daily@reports.neuer.cn",
            }),
          )
        }
        if (url.includes("/jobs")) {
          return Promise.resolve(
            jsonResponse([
              {
                job_name: "poll_report",
                last_run_at: null,
                last_status: null,
                last_duration_ms: null,
                last_items: 0,
                success_rate_24h: 0,
                stalled: false,
              },
            ]),
          )
        }
        if (url.includes("/outbox/events")) {
          return Promise.resolve(
            jsonResponse({
              items: [
                {
                  id: "evt-dead-1",
                  event_type: "usage.release",
                  aggregate_type: "usage_reservation",
                  aggregate_id: "agg-1",
                  task_name: "app.tasks.outbox.release_usage",
                  queue: "realtime",
                  state: "dead",
                  attempts: 5,
                  max_attempts: 5,
                  failure_count: 5,
                  last_error: "Timeout",
                  next_attempt_at: "2026-07-12T08:00:00+08:00",
                  created_at: "2026-07-12T08:00:00+08:00",
                  updated_at: "2026-07-12T08:00:00+08:00",
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
            }),
          )
        }
        if (url.endsWith("/admin/outbox")) {
          return Promise.resolve(
            jsonResponse({
              pending: 0,
              published: 0,
              processing: 0,
              dead: 1,
              failed_attempts: 5,
              oldest_age_seconds: 1,
            }),
          )
        }
        if (url.includes("/raw-logs")) {
          return Promise.resolve(
            jsonResponse({
              items: [
                {
                  id: 41,
                  source: "report",
                  item_count: 1,
                  custom_id_count: 1,
                  processed: false,
                  error: "Err",
                  fetched_at: "2026-07-12T08:00:00+08:00",
                  capture_state: "complete",
                  parse_state: "unattempted",
                  replay_eligibility: "manual",
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
            }),
          )
        }
        if (url.includes("/chunks/uncertain")) {
          return Promise.resolve(
            jsonResponse({
              items: [
                {
                  chunk_id: 51,
                  batch_no: "B51",
                  custom_id: "C51",
                  phone_count: 1,
                  vendor_code: null,
                  uncertain_since: "2026-07-12T08:00:00+08:00",
                  age_seconds: 90000,
                  status: "unknown_terminal",
                  resolution_id: null,
                  resolution_action: null,
                  resolution_state: null,
                  proposer_account_id: null,
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
            }),
          )
        }
        return Promise.resolve(jsonResponse({ items: [], total: 0, page: 1, page_size: 20 }))
      }),
    )

    const pinia = applyAdminSession()
    const configWrapper = mount(ConfigView, { global: { plugins: [pinia, ElementPlus] } })
    const approvalWrapper = mount(ApprovalView, { global: { plugins: [pinia, ElementPlus] } })
    const dailyWrapper = mount(SecurityDailyView, { global: { plugins: [pinia, ElementPlus] } })
    const jobsWrapper = mount(OpsJobsTab, { props: { active: true }, global: { plugins: [pinia, ElementPlus] } })
    const outboxWrapper = mount(OpsOutboxTab, { props: { active: true }, global: { plugins: [pinia, ElementPlus] } })
    const rawWrapper = mount(OpsRawTab, { props: { active: true }, global: { plugins: [pinia, ElementPlus] } })
    const uncertainWrapper = mount(OpsUncertainTab, {
      props: { active: true },
      global: { plugins: [pinia, ElementPlus] },
    })
    await flushPromises()

    const saveDraftFlight = configWrapper.get("[data-testid='save-ad-draft']").trigger("click")
    await flushPromises()
    const stepUpCtrl = configWrapper.findComponent(AdminStepUpDialog).props("controller")
    stepUpCtrl.updatePassword("Synthetic@Password123")
    await stepUpCtrl.submit()
    await flushPromises()

    ;(
      approvalWrapper.vm as unknown as {
        onQuick: (item: { id: number; generation: number }, action: "approve") => void
      }
    ).onQuick({ id: 31, generation: 1 }, "approve")
    const genFlight = (dailyWrapper.vm as unknown as { generateReport: () => Promise<void> }).generateReport()
    const jobFlight = jobsWrapper.get("[data-testid='job-trigger-poll_report']").trigger("click")
    const outboxFlight = outboxWrapper.get("[data-testid='outbox-retry-evt-dead-1']").trigger("click")
    const rawFlight = rawWrapper
      .findAll("button")
      .find((b) => b.text() === "重放")!
      .trigger("click")
    const uncertainFlight = uncertainWrapper.get("[data-testid='uncertain-propose-keep_unknown']").trigger("click")
    await flushPromises()

    useSessionStore(pinia).clear()
    writeGate.reject(new DOMException("会话已切换", "AbortError"))
    await Promise.all([saveDraftFlight, genFlight, jobFlight, outboxFlight, rawFlight, uncertainFlight])
    await flushPromises()

    expect(errorToast).not.toHaveBeenCalled()

    configWrapper.unmount()
    approvalWrapper.unmount()
    dailyWrapper.unmount()
    jobsWrapper.unmount()
    outboxWrapper.unmount()
    rawWrapper.unmount()
    uncertainWrapper.unmount()
  })
})
