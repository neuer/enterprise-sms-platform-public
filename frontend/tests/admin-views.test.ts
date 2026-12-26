import { flushPromises, mount, type VueWrapper } from "@vue/test-utils"
import ElementPlus, { ElMessage, ElMessageBox } from "element-plus"
import { createPinia, setActivePinia } from "pinia"
import { vi } from "vitest"

import AuditView from "../src/views/AuditView.vue"
import ConfigView from "../src/views/ConfigView.vue"
import { useSessionStore } from "../src/stores/session"

import AdminStepUpDialog from "../src/components/AdminStepUpDialog.vue"

async function approveStepUp(wrapper: VueWrapper) {
  await flushPromises()
  const controller = wrapper.findComponent(AdminStepUpDialog).props("controller")
  expect(controller.state.open).toBe(true)
  controller.state.password = "Synthetic@Password123"
  await controller.submit()
  await flushPromises()
}

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })
}

const configs = [
  {
    key: "vendor_qps",
    value: "5",
    value_type: "int",
    description: "厂商 QPS",
    group: "运行调度",
    sensitive: false,
    configured: true,
    beat_restart_required: false,
    updated_by: null,
    updated_at: "2026-07-12T08:00:00+08:00",
    default: "5",
    min_value: null,
    max_value: 1000,
  },
  {
    key: "report_poll_seconds",
    value: "60",
    value_type: "int",
    description: "报告轮询",
    group: "运行调度",
    sensitive: false,
    configured: true,
    beat_restart_required: true,
    updated_by: null,
    updated_at: "2026-07-12T08:00:00+08:00",
    default: "60",
    min_value: 10,
    max_value: 3600,
  },
  {
    key: "alert_wecom_webhook",
    value: null,
    value_type: "str",
    description: "企微 Webhook",
    group: "告警通知",
    sensitive: true,
    configured: true,
    beat_restart_required: false,
    updated_by: "admin01",
    updated_at: "2026-07-12T08:00:00+08:00",
    default: "",
    min_value: null,
    max_value: null,
  },
]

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
  tested_version: null,
  active_version: null,
  last_tested_at: null,
  last_test_status: null,
  bind_secret_available: true,
  ca_available: true,
}

const roleMappings = {
  revision: "a".repeat(64),
  mappings: [
    {
      external_group: "CN=SMS-Operators,OU=Groups,DC=example,DC=com",
      role: "operator",
    },
  ],
}

function configFetch(overrides?: (url: string, init: RequestInit) => ReturnType<typeof response> | undefined) {
  return vi.fn().mockImplementation((url: string, init: RequestInit = {}) => {
    if (url === "/api/v1/web/admin/step-up")
      return Promise.resolve(response({ token: "synthetic-grant", expires_in: 300 }))
    const overridden = overrides?.(url, init)
    if (overridden) return Promise.resolve(overridden)
    if (url === "/api/v1/web/admin/auth-providers/ad") return Promise.resolve(response(adProvider))
    if (url === "/api/v1/web/admin/auth-providers/ad/role-mappings") {
      return Promise.resolve(response(roleMappings))
    }
    if (url === "/api/v1/web/admin/configs") return Promise.resolve(response(configs))
    return Promise.resolve(response(undefined))
  })
}

const auditPage = {
  items: [
    {
      id: 9,
      correlation_id: "30000000-0000-4000-8000-000000000009",
      actor: "admin01",
      actor_subject_kind: "human",
      actor_account_id: 1,
      actor_identity_id: 10,
      actor_app_id: null,
      role: "admin",
      ip: "10.0.0.8",
      action: "config_update",
      object_type: "sys_config",
      object_id: "vendor_qps",
      before_val: { value: "5", note: "old" },
      after_val: { value: "8", enabled: true },
      created_at: "2026-07-12T08:00:00+08:00",
    },
  ],
  total: 1,
  page: 1,
  page_size: 20,
}

function auditFetch() {
  return vi.fn().mockImplementation((url: string) => {
    if (String(url).includes("/admin/audit-logs/actions")) {
      return Promise.resolve(response(["config_update", "user_create"]))
    }
    return Promise.resolve(response(auditPage))
  })
}

function lastAuditQuery(fetch: ReturnType<typeof auditFetch>): string {
  const calls = fetch.mock.calls.filter((call) => String(call[0]).includes("/admin/audit-logs?"))
  return String(calls.at(-1)![0])
}

describe("审计与系统参数", () => {
  it("配置页只有运行参数与认证源两个页签", async () => {
    vi.stubGlobal("fetch", configFetch())
    const pinia = createPinia()
    setActivePinia(pinia)
    const session = useSessionStore()
    session.role = "admin"
    const wrapper = mount(ConfigView, { global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()

    expect(wrapper.findAll("[role='tab']").map((tab) => tab.text())).toEqual(["运行参数", "认证源"])
    wrapper.unmount()

    session.role = "viewer"
    const viewer = mount(ConfigView, { global: { plugins: [pinia, ElementPlus] } })
    await flushPromises()
    expect(viewer.findAll("[role='tab']").map((tab) => tab.text())).toEqual(["运行参数", "认证源"])
    viewer.unmount()
    vi.unstubAllGlobals()
  })

  it("分组编辑配置并对 beat 参数显示重启确认", async () => {
    const fetch = configFetch((url, init) => {
      if (url === "/api/v1/web/admin/configs" && init.method === "PUT") return response(configs)
      return undefined
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).toContain("系统参数")
    expect(wrapper.text()).toContain("由 beat 与 API 在启动时读取")
    expect(wrapper.text()).toContain("修改后需重启两个容器")
    expect(wrapper.text()).toContain("已配置，值不回显")
    await wrapper.get("[data-testid='config-report_poll_seconds'] input").setValue("90")
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("清除配置"))!
      .trigger("click")
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("保存变更"))!
      .trigger("click")
    await flushPromises()

    await approveStepUp(wrapper)
    expect(ElMessageBox.confirm).toHaveBeenCalled()
    const request = fetch.mock.calls.find(([url, init]) => url === "/api/v1/web/admin/configs" && init.method === "PUT")
    expect(JSON.parse(String(request?.[1].body))).toEqual({
      items: [
        { key: "report_poll_seconds", value: "90", expected_updated_at: "2026-07-12T08:00:00+08:00" },
        { key: "alert_wecom_webhook", value: "", expected_updated_at: "2026-07-12T08:00:00+08:00" },
      ],
    })
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("敏感参数清除与保存后实时刷新待保存计数", async () => {
    vi.stubGlobal(
      "fetch",
      configFetch((url, init) => {
        if (url === "/api/v1/web/admin/configs" && init.method === "PUT") return response(configs)
        return undefined
      }),
    )
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).toContain("0 项待保存")
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("清除配置"))!
      .trigger("click")
    expect(wrapper.text()).toContain("1 项待保存")

    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("保存变更"))!
      .trigger("click")
    await flushPromises()

    await approveStepUp(wrapper)
    expect(wrapper.text()).toContain("0 项待保存")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("支持按关键字搜索参数并展示数值范围与重置入口", async () => {
    vi.stubGlobal("fetch", configFetch())
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).toContain("范围 10 – 3600 · 默认 60")
    expect(wrapper.findAll(".config-item")).toHaveLength(3)

    await wrapper.get("[data-testid='config-search']").setValue("webhook")
    expect(wrapper.findAll(".config-item")).toHaveLength(1)
    expect(wrapper.text()).toContain("企微 Webhook")
    expect(wrapper.text()).not.toContain("报告轮询")

    await wrapper.get("[data-testid='config-search']").setValue("不存在的参数")
    expect(wrapper.findAll(".config-item")).toHaveLength(0)
    expect(wrapper.text()).toContain("没有匹配的系统参数")

    await wrapper.get("[data-testid='config-search']").setValue("")
    await wrapper.get("[data-testid='config-report_poll_seconds'] input").setValue("90")
    const reset = wrapper.get("[data-testid='config-reset-report_poll_seconds']")
    await reset.trigger("click")
    expect((wrapper.get("[data-testid='config-report_poll_seconds'] input").element as HTMLInputElement).value).toBe(
      "60",
    )
    expect(wrapper.find("[data-testid='config-reset-report_poll_seconds']").exists()).toBe(false)
    expect(wrapper.find("[data-testid='config-reset-alert_wecom_webhook']").exists()).toBe(false)
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("在运行参数之前展示不可变本地源与 AD 非敏感配置状态", async () => {
    vi.stubGlobal("fetch", configFetch())
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    expect(wrapper.text().indexOf("认证源")).toBeLessThan(wrapper.text().indexOf("运行调度"))
    expect(wrapper.get("[data-testid='local-provider']").text()).toContain("始终启用")
    expect(wrapper.get("[data-testid='local-provider']").text()).toContain("系统内置，不可修改")
    expect(wrapper.text()).toContain("AD 当前已停用")
    expect(wrapper.text()).toContain("草稿版本 v3")
    expect(wrapper.text()).toContain("Bind Secret 已就绪")
    expect(wrapper.text()).toContain("CA 证书已就绪")
    expect(wrapper.find("[data-testid='ad-bind-password']").exists()).toBe(false)
    expect(wrapper.find("input[type='password']").exists()).toBe(true) // 仅现有敏感运行参数
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("编辑 AD 草稿立即标记测试失效并以完整非敏感配置保存", async () => {
    const staleProvider = { ...adProvider, draft_version: 4, tested_version: 3, last_test_status: "success" }
    const fetch = configFetch((url, init) => {
      if (url === "/api/v1/web/admin/auth-providers/ad/draft" && init.method === "PUT") {
        return response(staleProvider)
      }
      return undefined
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    await wrapper.get("[data-testid='ad-server']").setValue("ldaps://new-ad.example.com:636")
    expect(wrapper.text()).toContain("配置已修改，需保存并重新测试")
    expect(wrapper.get("[data-testid='activate-ad']").attributes("disabled")).toBeDefined()
    await wrapper.get("[data-testid='save-ad-draft']").trigger("click")
    await flushPromises()
    await approveStepUp(wrapper)

    const request = fetch.mock.calls.find(([url]) => url.endsWith("/auth-providers/ad/draft"))
    const body = JSON.parse(String(request?.[1].body))
    expect(body.config.server).toBe("ldaps://new-ad.example.com:636")
    expect(body.config.bind_password).toBeUndefined()
    expect(wrapper.text()).toContain("草稿版本 v4")
    expect(wrapper.text()).toContain("当前草稿尚未通过测试")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("连接测试失败后不可启用，通过当前版本测试后才允许启用", async () => {
    let tests = 0
    const failure = { ...adProvider, tested_version: null, last_test_status: "failed" }
    const success = { ...adProvider, tested_version: 3, last_test_status: "success" }
    const active = { ...success, enabled: true, active_config: adConfig, active_version: 3 }
    let current: Record<string, unknown> = adProvider
    const fetch = configFetch((url) => {
      if (url === "/api/v1/web/admin/auth-providers/ad/test") {
        tests += 1
        current = tests === 1 ? failure : success
        return response({ success: tests === 2, result_code: tests === 1 ? "LDAP_CONNECTION_FAILED" : "OK" })
      }
      if (url === "/api/v1/web/admin/auth-providers/ad") return response(current)
      if (url === "/api/v1/web/admin/auth-providers/ad/activate") {
        current = active
        return response(active)
      }
      return undefined
    })
    vi.stubGlobal("fetch", fetch)
    const error = vi.spyOn(ElMessage, "error")
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    await wrapper.get("[data-testid='test-ad']").trigger("click")
    await flushPromises()
    expect(error).toHaveBeenCalledWith("连接测试失败：LDAP_CONNECTION_FAILED")
    expect(wrapper.get("[data-testid='activate-ad']").attributes("disabled")).toBeDefined()

    await wrapper.get("[data-testid='test-ad']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("当前草稿测试通过")
    expect(wrapper.get("[data-testid='activate-ad']").attributes("disabled")).toBeUndefined()
    await wrapper.get("[data-testid='activate-ad']").trigger("click")
    await flushPromises()
    await approveStepUp(wrapper)
    expect(wrapper.text()).toContain("AD 当前已启用")
    expect(wrapper.text()).toContain("生效版本 v3")
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("AD 已启用时仍允许发布通过测试的新草稿版本", async () => {
    const upgraded = {
      ...adProvider,
      enabled: true,
      active_config: adConfig,
      active_version: 2,
      draft_version: 3,
      tested_version: 3,
      last_test_status: "success",
    }
    vi.stubGlobal(
      "fetch",
      configFetch((url) => {
        if (url === "/api/v1/web/admin/auth-providers/ad") return response(upgraded)
        return undefined
      }),
    )
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    expect(wrapper.text()).toContain("草稿版本 v3")
    expect(wrapper.text()).toContain("生效版本 v2")
    expect(wrapper.text()).toContain("当前草稿测试通过")
    expect(wrapper.get("[data-testid='activate-ad']").attributes("disabled")).toBeUndefined()
    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("停用 AD 保留配置并可维护目录组角色映射", async () => {
    const enabled = {
      ...adProvider,
      enabled: true,
      active_config: adConfig,
      active_version: 3,
      tested_version: 3,
      last_test_status: "success",
    }
    const disabled = { ...enabled, enabled: false }
    const fetch = configFetch((url, init) => {
      if (url === "/api/v1/web/admin/auth-providers/ad") return response(enabled)
      if (url === "/api/v1/web/admin/auth-providers/ad/disable") return response(disabled)
      if (url === "/api/v1/web/admin/auth-providers/ad/role-mappings" && init.method === "PUT") {
        return response({
          revision: "b".repeat(64),
          mappings: [{ external_group: "CN=SMS-Admins,OU=Groups,DC=example,DC=com", role: "admin", dept: "平台部" }],
        })
      }
      return undefined
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    await flushPromises()

    await wrapper.get("[data-testid='disable-ad']").trigger("click")
    await flushPromises()
    await approveStepUp(wrapper)
    expect(ElMessageBox.confirm).toHaveBeenCalledWith(
      expect.objectContaining({
        children: expect.arrayContaining([
          expect.objectContaining({ children: expect.stringContaining("已有 AD 会话也将在后续认证校验时失效") }),
        ]),
      }),
      expect.anything(),
      expect.anything(),
    )
    expect(wrapper.text()).toContain("AD 当前已停用")
    expect(wrapper.text()).toContain("配置与角色映射均已保留")

    await wrapper.get("[data-testid='mapping-group-0']").setValue("CN=SMS-Admins,OU=Groups,DC=example,DC=com")
    await wrapper.get("[data-testid='mapping-dept-0']").setValue("平台部")
    await wrapper.getComponent("[data-testid='mapping-role-0']").setValue("admin")
    await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
    await flushPromises()
    await approveStepUp(wrapper)
    const request = fetch.mock.calls.find(([url, init]) => url.endsWith("/role-mappings") && init.method === "PUT")
    expect(JSON.parse(String(request?.[1].body))).toEqual({
      expected_revision: "a".repeat(64),
      mappings: [{ external_group: "CN=SMS-Admins,OU=Groups,DC=example,DC=com", role: "admin", dept: "平台部" }],
    })
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("角色映射冲突保留草稿，确认重载后使用新版本保存", async () => {
    let revision = "a".repeat(64)
    const fetch = configFetch((url, init) => {
      if (!url.endsWith("/role-mappings")) return undefined
      if (init.method === "PUT") {
        return response({ code: "STATE_CONFLICT", message: "角色映射已被其他操作修改", detail: null }, 409)
      }
      return response({ ...roleMappings, revision })
    })
    vi.stubGlobal("fetch", fetch)
    vi.spyOn(ElMessage, "error").mockImplementation(() => ({ close: vi.fn() }))
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never)
    const wrapper = mount(ConfigView, { global: { plugins: [createPinia(), ElementPlus] } })
    try {
      await flushPromises()
      await wrapper.get("[data-testid='mapping-dept-0']").setValue("尚未保存的部门")
      await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
      await flushPromises()
      await approveStepUp(wrapper)
      expect((wrapper.get("[data-testid='mapping-dept-0']").element as HTMLInputElement).value).toBe("尚未保存的部门")
      expect(ElMessage.error).toHaveBeenCalledWith("角色映射已被其他操作修改")
      revision = "b".repeat(64)
      await wrapper.get("[data-testid='reload-role-mappings']").trigger("click")
      await flushPromises()
      await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
      expect(ElMessage.error).toHaveBeenLastCalledWith(expect.stringContaining("授权部门不能为空"))
      await wrapper.get("[data-testid='mapping-dept-0']").setValue("合并后的部门")
      await wrapper.get("[data-testid='save-role-mappings']").trigger("click")
      await flushPromises()
      await approveStepUp(wrapper)
      const saves = fetch.mock.calls.filter(([url, init]) => url.endsWith("/role-mappings") && init.method === "PUT")
      expect(saves.map(([, init]) => JSON.parse(String(init.body)).expected_revision)).toEqual([
        "a".repeat(64),
        revision,
      ])
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
      vi.restoreAllMocks()
    }
  })

  it("检索审计并在 drawer 展示载荷差异与同链路追踪", async () => {
    const fetch = auditFetch()
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AuditView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain("审计日志")
    expect(wrapper.find(".audit-filter-bar").exists()).toBe(true)
    expect(wrapper.text()).toContain("不可变账本")
    expect(wrapper.text()).toContain("PII 边界")
    expect(wrapper.text()).toContain("config_update")
    expect(wrapper.find('input[placeholder="开始时间"]').exists()).toBe(true)
    expect(wrapper.find("[data-testid='audit-action']").exists()).toBe(true)
    expect(fetch.mock.calls.some((call) => String(call[0]).includes("/admin/audit-logs/actions"))).toBe(true)

    await wrapper.get("[data-testid='audit-actor']").setValue("admin01")
    await wrapper.get("[data-testid='audit-object-id']").setValue("vendor_qps")
    await wrapper.get("[data-testid='audit-more-filters']").trigger("click")
    await flushPromises()
    const correlationInput = document.querySelector<HTMLInputElement>("[data-testid='audit-correlation-id']")
    expect(correlationInput).toBeTruthy()
    correlationInput!.value = "30000000-0000-4000-8000-000000000009"
    correlationInput!.dispatchEvent(new Event("input"))
    await flushPromises()
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("查询"))!
      .trigger("click")
    await flushPromises()
    expect(lastAuditQuery(fetch)).toContain("actor=admin01")
    expect(lastAuditQuery(fetch)).toContain("object_id=vendor_qps")
    expect(lastAuditQuery(fetch)).toContain("correlation_id=30000000-0000-4000-8000-000000000009")

    await wrapper.get("[data-testid='audit-reset']").trigger("click")
    await flushPromises()
    expect(lastAuditQuery(fetch)).not.toContain("actor=admin01")
    expect(lastAuditQuery(fetch)).not.toContain("object_id")

    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("详情"))!
      .trigger("click")
    await flushPromises()
    expect(document.body.textContent).toContain("变更")
    expect(document.body.textContent).toContain("删除")
    expect(document.body.textContent).toContain("新增")
    expect(document.body.textContent).toContain("载荷受数据库 PII 约束保护")

    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(window, "isSecureContext", { value: true, configurable: true })
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true })
    document.querySelector<HTMLElement>("[data-testid='audit-copy-correlation']")!.click()
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith("30000000-0000-4000-8000-000000000009")

    document.querySelector<HTMLElement>("[data-testid='audit-trace-correlation']")!.click()
    await flushPromises()
    expect(lastAuditQuery(fetch)).toContain("correlation_id=30000000-0000-4000-8000-000000000009")
    expect(lastAuditQuery(fetch)).not.toContain("object_id")
    const form = wrapper.get("form.audit-filter-bar")
    expect(form.classes()).not.toContain("is-collapsed")
    const trigger = form.get("[data-testid='audit-more-filters']")
    expect(trigger.attributes("aria-expanded")).toBe("true")
    expect(form.get('[role="dialog"]').attributes("aria-label")).toBe("更多筛选")
    const field = form.get<HTMLInputElement>("#audit-correlation-id")
    field.element.focus()
    await field.trigger("keydown", { key: "Escape" })
    await flushPromises()
    expect(document.activeElement).toBe(trigger.element)
    expect(trigger.attributes("aria-expanded")).toBe("false")
    expect(field.element.value).toBe("30000000-0000-4000-8000-000000000009")

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("默认折叠 session_refresh，可勾选恢复完整账本；显式动作过滤时不折叠", async () => {
    const fetch = auditFetch()
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AuditView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    const params = () => new URL(lastAuditQuery(fetch), "http://localhost").searchParams
    expect(params().get("exclude_action")).toBe("session_refresh")

    const toggle = wrapper.get("[data-testid='audit-show-session-refresh']")
    await toggle.find("input").setValue(true)
    await flushPromises()
    expect(params().get("exclude_action")).toBeNull()

    await toggle.find("input").setValue(false)
    await flushPromises()
    expect(params().get("exclude_action")).toBe("session_refresh")

    // 显式选择动作（含 session_refresh 本身）时不再叠加排除，避免与动作过滤矛盾
    wrapper.findComponent({ name: "ElSelect" }).vm.$emit("update:modelValue", "session_refresh")
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("查询"))!
      .trigger("click")
    await flushPromises()
    expect(params().get("action")).toBe("session_refresh")
    expect(params().get("exclude_action")).toBeNull()

    // 重置恢复默认折叠口径
    await wrapper.get("[data-testid='audit-reset']").trigger("click")
    await flushPromises()
    expect(params().get("exclude_action")).toBe("session_refresh")
    expect(params().get("action")).toBeNull()

    wrapper.unmount()
    vi.unstubAllGlobals()
  })

  it("审计行点击与键盘 Enter 打开详情抽屉，时间范围按 ISO8601 +08:00 提交", async () => {
    const fetch = auditFetch()
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AuditView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    // 抽屉关闭时不可见
    expect(wrapper.find(".audit-drawer").isVisible()).toBe(false)

    // 键盘 Enter（焦点在操作列详情按钮时）
    const detailButton = wrapper.findAll("button").find((button) => button.text() === "详情")!
    expect(detailButton.attributes("aria-label")).toBe("查看审计事件 #9 的详情")
    await detailButton.trigger("keydown.enter")
    await flushPromises()
    expect(wrapper.find(".audit-drawer").isVisible()).toBe(true)
    expect(document.body.textContent).toContain("审计事件详情")

    const picker = wrapper.findComponent({ name: "ElDatePicker" })
    picker.vm.$emit("update:modelValue", ["2026-07-12 00:00:00", "2026-07-12 23:59:00"])
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("查询"))!
      .trigger("click")
    await flushPromises()
    expect(lastAuditQuery(fetch)).toContain("start=2026-07-12T00%3A00%3A00%2B08%3A00")
    expect(lastAuditQuery(fetch)).toContain("end=2026-07-12T23%3A59%3A00%2B08%3A00")
    wrapper.unmount()

    // 注：jsdom 下 el-drawer 关闭后无法重开（afterLeave 不发 update:modelValue），换全新挂载验证行点击
    const remount = mount(AuditView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()
    // 行点击打开（el-table row-click，ApprovalList 行点击模式的等价实现）
    await remount.find(".audit-table tbody tr").trigger("click")
    await flushPromises()
    expect(remount.find(".audit-drawer").isVisible()).toBe(true)
    remount.unmount()
    vi.unstubAllGlobals()
  })

  it("审计空态区分暂无事件与筛选无结果", async () => {
    const fetch = vi.fn().mockImplementation((url: string) => {
      if (String(url).includes("/admin/audit-logs/actions")) return Promise.resolve(response([]))
      return Promise.resolve(response({ items: [], total: 0, page: 1, page_size: 20 }))
    })
    vi.stubGlobal("fetch", fetch)
    const wrapper = mount(AuditView, {
      attachTo: document.body,
      global: { plugins: [createPinia(), ElementPlus] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain("暂无审计事件")

    await wrapper.get("[data-testid='audit-actor']").setValue("admin01")
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("查询"))!
      .trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("没有符合筛选条件的审计事件")

    await wrapper.get("[data-testid='audit-clear-filters']").trigger("click")
    await flushPromises()
    expect(wrapper.text()).toContain("暂无审计事件")
    expect(lastAuditQuery(fetch)).not.toContain("actor=")
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
})
