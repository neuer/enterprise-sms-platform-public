import { createViewRouter } from "./view-router"
import { flushPromises, mount } from "@vue/test-utils"
import ElementPlus, { ElMessage, ElMessageBox } from "element-plus"
import { createPinia, setActivePinia } from "pinia"
import { effectScope, nextTick } from "vue"
import { afterEach, describe, expect, it, vi } from "vitest"

import { SESSION_CLEARING_EVENT } from "../src/api/sessionEvents"
import { invalidateSessionGeneration, SessionGenerationStaleError } from "../src/api/sessionGeneration"
import { resetAccessSessionModule } from "../src/api/sessionTokens"
import AdminStepUpDialog from "../src/components/AdminStepUpDialog.vue"
import AppEditorDrawer from "../src/components/AppEditorDrawer.vue"
import UserCreateDrawer from "../src/components/UserCreateDrawer.vue"
import UserPasswordResetDrawer from "../src/components/UserPasswordResetDrawer.vue"
import { useApprovedResources } from "../src/composables/useApprovedResources"
import { useExportTask } from "../src/composables/useExportTask"
import { useSessionStore } from "../src/stores/session"
import AppManagementView from "../src/views/AppManagementView.vue"
import AuditView from "../src/views/AuditView.vue"
import BatchView from "../src/views/BatchView.vue"
import CallbackView from "../src/views/CallbackView.vue"
import ConfigView from "../src/views/ConfigView.vue"
import DashboardView from "../src/views/DashboardView.vue"
import OpsAlertsTab from "../src/views/ops/OpsAlertsTab.vue"
import SendView from "../src/views/SendView.vue"
import SensitiveWordView from "../src/views/SensitiveWordView.vue"
import SignView from "../src/views/SignView.vue"
import UserView from "../src/views/UserView.vue"

vi.mock("echarts/core", () => ({ init: vi.fn(), use: vi.fn() }))
vi.mock("echarts/charts", () => ({ BarChart: {}, LineChart: {} }))
vi.mock("echarts/components", () => ({ GridComponent: {}, TooltipComponent: {}, MarkLineComponent: {} }))
vi.mock("echarts/renderers", () => ({ CanvasRenderer: {} }))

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
  useSessionStore(pinia).apply("jwt-track-4", {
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

const adProviderFixture = {
  code: "ad",
  name: "企业 AD",
  kind: "ldap",
  enabled: false,
  draft_config: {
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
  },
  active_config: null,
  draft_version: 1,
  tested_version: null,
  active_version: null,
  last_tested_at: null,
  last_test_status: null,
  bind_secret_available: true,
  ca_available: true,
}

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  resetAccessSessionModule()
  localStorage.clear()
  sessionStorage.clear()
  document.body.innerHTML = ""
})

describe("Track 4 回归：角色映射 Step-Up 本地预检 (P2-2)", () => {
  it("目录组和各角色的授权部门均在 Step-Up 前校验", async () => {
    const fetchMock = vi.fn((input: string) => {
      const url = String(input)
      if (url.endsWith("/auth-providers/ad")) return Promise.resolve(jsonResponse(adProviderFixture))
      if (url.endsWith("/auth-providers/ad/role-mappings")) {
        return Promise.resolve(
          jsonResponse({
            revision: "r".repeat(64),
            mappings: [{ external_group: "CN=SMS-Ops,DC=example,DC=com", role: "operator", dept: "" }],
          }),
        )
      }
      return Promise.resolve(jsonResponse([]))
    })
    vi.stubGlobal("fetch", fetchMock)
    const errorSpy = vi.spyOn(ElMessage, "error").mockImplementation(() => ({ close: vi.fn() }))

    const pinia = applyAdminSession()
    const wrapper = mount(ConfigView, { global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()
    const stepUpCtrl = wrapper.findComponent(AdminStepUpDialog).props("controller")

    // 1. 空白目录组
    await wrapper.get("[data-testid='mapping-group-0']").setValue("   ")
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    expect(stepUpCtrl.state.open).toBe(false)
    expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining("不能为空"))

    // 2. 长度超过 255
    await wrapper.get("[data-testid='mapping-group-0']").setValue("G".repeat(256))
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    expect(stepUpCtrl.state.open).toBe(false)
    expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining("255"))

    // 3. 含手机号模式
    await wrapper.get("[data-testid='mapping-group-0']").setValue("CN=Team-13800138000,OU=Dept")
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    expect(stepUpCtrl.state.open).toBe(false)
    expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining("手机号"))

    // 4. 审批人缺少部门
    await wrapper.get("[data-testid='mapping-group-0']").setValue("CN=SMS-Approvers,DC=example,DC=com")
    await wrapper.getComponent("[data-testid='mapping-role-0']").setValue("approver")
    await wrapper.get("[data-testid='mapping-dept-0']").setValue("   ")
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    expect(stepUpCtrl.state.open).toBe(false)
    expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining("部门"))

    // 5. 大小写不敏感重复目录组
    await wrapper.get("[data-testid='mapping-dept-0']").setValue("风控部")
    const addBtn = wrapper.findAll("button").find((btn) => btn.text() === "添加映射")!
    await addBtn.trigger("click")
    await wrapper.get("[data-testid='mapping-group-1']").setValue("  cn=sms-approvers,dc=example,dc=com ")
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    expect(stepUpCtrl.state.open).toBe(false)
    expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining("重复"))

    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/admin/step-up"))).toBe(false)

    const secondGroup = wrapper.get("[data-testid='mapping-group-1']")
    const secondDept = wrapper.get("[data-testid='mapping-dept-1']")
    await secondGroup.setValue("CN=Group-123456789012,DC=example,DC=com")
    for (const role of ["viewer", "operator", "admin"]) {
      await wrapper.getComponent("[data-testid='mapping-role-1']").setValue(role)
      await secondDept.setValue("   ")
      await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
      expect(stepUpCtrl.state.open).toBe(false)
      expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining("第 2 条角色映射的授权部门"))
    }
    for (const [dept, hint] of [
      ["𠮷".repeat(129), "128"],
      ["团队-1" + "2".repeat(10), "手机号"],
      ["团队-1" + "２".repeat(10), "手机号"],
    ]) {
      await secondDept.setValue(dept)
      await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
      expect(stepUpCtrl.state.open).toBe(false)
      expect(errorSpy).toHaveBeenLastCalledWith(expect.stringContaining(hint))
    }
    // 按 Unicode 码点计算两项边界，连续 12 位数字不作为独立号码。
    await secondGroup.setValue("𠮷".repeat(255))
    await secondDept.setValue("𠮷".repeat(116) + "123456789012")
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    await flushPromises()
    expect(stepUpCtrl.state.open).toBe(true)
    stepUpCtrl.cancel()
    wrapper.unmount()
  })
})

describe("Track 4 回归：登出等待窗口会话中止与代际守卫 (P2-10)", () => {
  it("useExportTask 与 useApprovedResources 捕获会话中止时静默返回不置错误态", async () => {
    const scope = effectScope()
    const exportCtrl = scope.run(() => useExportTask({ timeoutMessage: "超时" }))!
    const created = await exportCtrl.start(() => Promise.reject(new DOMException("会话已切换", "AbortError")))
    expect(created).toBe(false)
    expect(exportCtrl.exportError.value).toBe("")
    expect(exportCtrl.exportTracking.value).toBe("idle")

    const onError = vi.fn()
    const approvedCtrl = scope.run(() =>
      useApprovedResources<{ vendor_state: string }>(() => Promise.reject(new SessionGenerationStaleError()), onError),
    )!
    await approvedCtrl.load()
    expect(approvedCtrl.unavailable.value).toBe(false)
    expect(onError).not.toHaveBeenCalled()
    scope.stop()
  })

  it("UserView、BatchView 与 SignView 读写操作在登出中止时不弹错误且 SignView 清空 detail", async () => {
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const errorSpy = vi.spyOn(ElMessage, "error")
    const userWriteGate = deferred()
    const batchDetailGate = deferred()
    const signWriteGate = deferred()

    vi.stubGlobal(
      "fetch",
      vi.fn((input: string, init?: RequestInit) => {
        const url = String(input)
        const method = init?.method ?? "GET"
        if (url.endsWith("/sessions/revoke") && method === "POST") return userWriteGate.promise
        if (url.endsWith("/batches/B100") && method === "GET") return batchDetailGate.promise
        if (url.endsWith("/signs/1/sync") && method === "POST") return signWriteGate.promise
        if (url.includes("/admin/users?")) {
          return Promise.resolve(
            jsonResponse({
              items: [
                {
                  account_id: 8,
                  identity_id: 18,
                  provider_code: "local",
                  username: "op1",
                  display_name: "操作员",
                  dept: "一部",
                  role: "operator",
                  role_override: true,
                  status: 1,
                  identity_status: 1,
                  credential_status: "active",
                  temporary_password_expires_at: null,
                  source_groups: [],
                  sync_status: "local",
                  last_synced_at: null,
                  last_login_at: null,
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
            }),
          )
        }
        if (url.includes("/web/batches?")) {
          return Promise.resolve(
            jsonResponse({
              items: [
                {
                  batch_no: "B100",
                  category: "notice",
                  channel: "web",
                  dept: "一部",
                  content: "通知",
                  status: "scheduled",
                  scheduled_at: "2099-01-01T10:00:00+08:00",
                  total: 10,
                  delivered: 0,
                  failed: 0,
                  quota_cost: 10,
                  is_test: false,
                  created_at: "2026-07-12T08:00:00+08:00",
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
              status_counts: {},
            }),
          )
        }
        if (url.endsWith("/signs")) {
          return Promise.resolve(
            jsonResponse([
              { id: 1, name: "青鸾通知", vendor_sign_id: "20", vendor_state: "pending", vendor_reject_reason: null },
            ]),
          )
        }
        return Promise.resolve(jsonResponse({ items: [], total: 0, page: 1, page_size: 20 }))
      }),
    )

    const pinia = applyAdminSession()
    const userWrapper = mount(UserView, { global: { plugins: [pinia, ElementPlus] } })
    const batchWrapper = mount(BatchView, { global: { plugins: [pinia, ElementPlus, createViewRouter()] } })
    const signWrapper = mount(SignView, { attachTo: document.body, global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()

    await signWrapper.get("[data-testid='sign-detail-1']").trigger("click")
    await flushPromises()
    const signVm = signWrapper.vm as unknown as { detail: unknown; detailOpen: boolean }
    expect(signVm.detail).toBeTruthy()

    const revokeFlight = userWrapper.get("[data-testid='revoke-8']").trigger("click")
    const openBatchFlight = batchWrapper.find(".query-table tbody tr").trigger("click")
    const syncSignFlight = signWrapper.get("[data-testid='sign-sync-1']").trigger("click")
    await flushPromises()

    invalidateSessionGeneration()
    const abortErr = new DOMException("会话已切换", "AbortError")
    userWriteGate.reject(abortErr)
    batchDetailGate.reject(abortErr)
    signWriteGate.reject(abortErr)
    await Promise.all([revokeFlight, openBatchFlight, syncSignFlight])
    await flushPromises()

    expect(errorSpy).not.toHaveBeenCalled()

    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    await flushPromises()
    expect(signVm.detailOpen).toBe(false)
    expect(signVm.detail).toBeNull()

    userWrapper.unmount()
    batchWrapper.unmount()
    signWrapper.unmount()
  })

  it("独立使用 useLatestRead 的各视图在登出等待窗口中止读取时不污染错误态或弹警告", async () => {
    const pendingGates: Array<ReturnType<typeof deferred<Response>>> = []
    vi.stubGlobal(
      "fetch",
      vi.fn(() => {
        const gate = deferred()
        pendingGates.push(gate)
        return gate.promise
      }),
    )
    const errorSpy = vi.spyOn(ElMessage, "error")
    const warnSpy = vi.spyOn(ElMessage, "warning")

    const pinia = applyAdminSession()
    const wrappers = [
      mount(ConfigView, { global: { plugins: [pinia, ElementPlus] } }),
      mount(SensitiveWordView, { global: { plugins: [pinia, ElementPlus] } }),
      mount(OpsAlertsTab, { props: { active: true }, global: { plugins: [pinia, ElementPlus] } }),
      mount(DashboardView, {
        global: {
          plugins: [pinia, ElementPlus],
          stubs: { RouterLink: { template: "<a><slot /></a>" } },
        },
      }),
      mount(AppManagementView, { global: { plugins: [pinia, ElementPlus] } }),
      mount(CallbackView, { global: { plugins: [pinia, ElementPlus] } }),
      mount(AuditView, { global: { plugins: [pinia, ElementPlus] } }),
    ]
    await flushPromises()
    expect(pendingGates.length).toBeGreaterThan(0)

    // 模拟 session.logout() 已调用 invalidateSessionGeneration() 中止所有 sessionController，但 SESSION_CLEARING_EVENT 尚未派发
    invalidateSessionGeneration()
    for (const gate of pendingGates) {
      gate.reject(new DOMException("会话已切换", "AbortError"))
    }
    await flushPromises()

    expect(errorSpy).not.toHaveBeenCalled()
    expect(warnSpy).not.toHaveBeenCalled()
    for (const wrapper of wrappers) {
      expect(wrapper.text()).not.toContain("会话已切换")
      expect(wrapper.text()).not.toContain("加载失败")
      wrapper.unmount()
    }
  })
})

describe("Track 4 回归：草稿清理中止请求与定时器 (P3-2) 及管理页敏感态即时擦除 (P3-3)", () => {
  it("SendView 会话清理同步中止在途预览与预检防抖定时器，且登出中止不写错误", async () => {
    vi.useFakeTimers()
    let previewSignal: AbortSignal | undefined
    let previewCalls = 0
    const previewGate = deferred()

    vi.stubGlobal(
      "fetch",
      vi.fn((input: string, init?: RequestInit) => {
        const url = String(input)
        if (url.includes("/billing/preview")) {
          previewCalls += 1
          previewSignal = init?.signal ?? undefined
          return previewGate.promise
        }
        return Promise.resolve(jsonResponse([]))
      }),
    )

    const pinia = applyAdminSession()
    const wrapper = mount(SendView, { global: { plugins: [pinia, ElementPlus, createViewRouter()] } })
    await flushPromises()

    const vm = wrapper.vm as unknown as {
      form: { mobilesText: string; content: string }
      previewError: string
      previewLoading: boolean
      errorMessage: string
      clearSessionDraft: () => void
    }

    // 1. 触发一次在途 previewBilling 请求
    vm.form.mobilesText = "13800138000"
    vm.form.content = "首条内容"
    await nextTick()
    await vi.advanceTimersByTimeAsync(600)
    await flushPromises()
    expect(previewCalls).toBe(1)
    expect(previewSignal?.aborted).toBe(false)

    // 2. 再次修改内容，挂起一个新的 600ms 预检防抖定时器（尚未触发第二次请求）
    vm.form.content = "待防抖的新内容"
    await nextTick()

    // 3. 触发会话清理
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(previewSignal?.aborted).toBe(true)

    previewGate.reject(new DOMException("会话已切换", "AbortError"))
    await vi.advanceTimersByTimeAsync(1_000)
    await flushPromises()

    expect(previewCalls).toBe(1)
    expect(vm.form.mobilesText).toBe("")
    expect(vm.form.content).toBe("")
    expect(vm.previewLoading).toBe(false)
    expect(vm.previewError).toBe("")
    expect(vm.errorMessage).toBe("")
    wrapper.unmount()
  })

  it("AppManagementView、SensitiveWordView 与 UserView 在 SESSION_CLEARING_EVENT 时立即关闭敏感弹窗并擦除密钥草稿", async () => {
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith("/admin/step-up")) return Promise.resolve(jsonResponse({ token: "grant-1", expires_in: 300 }))
        if (url.endsWith("/rotate-key") && init?.method === "POST") {
          return Promise.resolve(
            jsonResponse({ api_key: "smsk_test_one_time_value", old_key_expires_at: "2026-08-01T00:00:00+08:00" }),
          )
        }
        if (url.endsWith("/admin/apps")) {
          return Promise.resolve(
            jsonResponse([
              {
                id: 1,
                name: "app-core",
                dept: "平台部",
                allowed_categories: ["notice"],
                default_sign: null,
                daily_quota: 1000,
                rate_limit_per_min: 60,
                recipient_limit_per_min: 1000,
                segment_limit_per_min: 1000,
                max_in_flight_chunks: 50,
                blacklist_check: true,
                freq_override: null,
                allowed_ips: ["10.0.0.0/8"],
                ip_allowlist_exempt_until: null,
                unlimited_quota_exempt_until: null,
                admission_exempt_note: null,
                callback_url: "https://cb.internal/sms",
                callback_report_enabled: false,
                status: 1,
                api_key_prefix: "smsk_12",
                old_key_prefix: null,
                old_key_expires_at: null,
                callback_secret_configured: true,
                created_at: "2026-07-01T08:00:00+08:00",
                updated_at: "2026-07-01T08:00:00+08:00",
              },
            ]),
          )
        }
        if (url.endsWith("/admin/configs")) {
          return Promise.resolve(
            jsonResponse([
              { key: "key_grace_hours", value: "72" },
              { key: "sensitive_hit_action", value: "block", updated_at: "2026-07-01T08:00:00+08:00" },
            ]),
          )
        }
        if (url.includes("/admin/users?")) {
          return Promise.resolve(
            jsonResponse({
              items: [
                {
                  account_id: 9,
                  identity_id: 19,
                  provider_code: "local",
                  username: "local.op",
                  display_name: "本地操作员",
                  dept: "一部",
                  role: "operator",
                  role_override: true,
                  status: 1,
                  identity_status: 1,
                  credential_status: "active",
                  temporary_password_expires_at: null,
                  source_groups: [],
                  sync_status: "local",
                  last_synced_at: null,
                  last_login_at: null,
                },
              ],
              total: 1,
              page: 1,
              page_size: 20,
            }),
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
        return Promise.resolve(
          jsonResponse({ items: [], total: 0, page: 1, page_size: 20, summary: {}, dim_summary: [] }),
        )
      }),
    )

    const pinia = applyAdminSession()
    const appWrapper = mount(AppManagementView, { attachTo: document.body, global: { plugins: [pinia, ElementPlus] } })
    const sensitiveWrapper = mount(SensitiveWordView, {
      attachTo: document.body,
      global: { plugins: [pinia, ElementPlus] },
    })
    const userWrapper = mount(UserView, { attachTo: document.body, global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()

    // 1. AppManagementView：展示一次性轮换密钥，并打开编辑抽屉与接入示例
    await appWrapper.get("[data-testid='app-detail-1']").trigger("click")
    await flushPromises()
    await appWrapper.get("[data-testid='rotate-key-1']").trigger("click")
    await flushPromises()
    const appStepUp = appWrapper.findComponent(AdminStepUpDialog).props("controller")
    appStepUp.updatePassword("Synthetic@Password123")
    await appStepUp.submit()
    await flushPromises()
    expect(document.body.textContent).toContain("smsk_test_one_time_value")
    await appWrapper.get("[data-testid='edit-app-1']").trigger("click")
    await appWrapper.get("[data-testid='demo-script-1']").trigger("click")
    await flushPromises()

    // 2. SensitiveWordView：打开抽屉填入敏感词草稿
    await sensitiveWrapper.get("[data-testid='sensitive-add-open']").trigger("click")
    await flushPromises()
    await sensitiveWrapper.get("[data-testid='sensitive-words']").setValue("机密敏感词A\n机密敏感词B")

    // 3. UserView：打开创建账号抽屉与重置密码抽屉并填入临时密码草稿
    await userWrapper.get("[data-testid='create-local-user']").trigger("click")
    await userWrapper.get("[data-testid='create-password']").setValue("TempCreate@123")
    await userWrapper.get("[data-testid='reset-password-9']").trigger("click")
    await userWrapper.get("[data-testid='reset-password-input']").setValue("TempReset@123")
    await flushPromises()

    // 触发会话清理事件
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    await flushPromises()

    const appVm = appWrapper.vm as unknown as {
      secretOpen: boolean
      secretValue: string
      drawerOpen: boolean
      detailOpen: boolean
      demoOpen: boolean
    }
    expect(appVm.secretOpen).toBe(false)
    expect(appVm.secretValue).toBe("")
    expect(appVm.drawerOpen).toBe(false)
    expect(appVm.detailOpen).toBe(false)
    expect(appVm.demoOpen).toBe(false)
    expect(document.body.textContent).not.toContain("smsk_test_one_time_value")
    const editorVm = appWrapper.findComponent(AppEditorDrawer).vm as unknown as { form: { callback_url: string } }
    expect(editorVm.form.callback_url).toBe("")

    const sensitiveVm = sensitiveWrapper.vm as unknown as { drawerOpen: boolean; wordsText: string }
    expect(sensitiveVm.drawerOpen).toBe(false)
    expect(sensitiveVm.wordsText).toBe("")

    const userVm = userWrapper.vm as unknown as {
      createDrawerOpen: boolean
      roleDrawerOpen: boolean
      resetDrawerOpen: boolean
      selected: unknown
    }
    expect(userVm.createDrawerOpen).toBe(false)
    expect(userVm.roleDrawerOpen).toBe(false)
    expect(userVm.resetDrawerOpen).toBe(false)
    expect(userVm.selected).toBeNull()
    const createDrawerVm = userWrapper.findComponent(UserCreateDrawer).vm as unknown as {
      createForm: { temporary_password: string }
    }
    const resetDrawerVm = userWrapper.findComponent(UserPasswordResetDrawer).vm as unknown as {
      resetPasswordDraft: string
    }
    expect(createDrawerVm.createForm.temporary_password).toBe("")
    expect(resetDrawerVm.resetPasswordDraft).toBe("")

    appWrapper.unmount()
    sensitiveWrapper.unmount()
    userWrapper.unmount()
  })
})
