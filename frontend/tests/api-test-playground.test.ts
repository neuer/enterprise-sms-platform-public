import { readFileSync } from "node:fs"
import { runInNewContext } from "node:vm"
import { expect, it, vi } from "vitest"

/** 直接运行随镜像发布的自包含页面，只注入本地 DOM 和模拟请求。 */
function playground() {
  const source = readFileSync("public/api-test.html", "utf8")
  const document = new DOMParser().parseFromString(source, "text/html")
  const field = (id: string) => document.querySelector<HTMLInputElement>(`#${id}`)!
  const fill = (id: string, value: string) => {
    field(id).value = value
    field(id).dispatchEvent(new Event("input"))
  }
  const request = vi.fn(async (_path: string, _init: RequestInit) =>
    Response.json({ code: "UNAUTHORIZED" }, { status: 401 }),
  )
  field("sendFeedback").scrollIntoView = vi.fn()
  runInNewContext(document.querySelector("script")!.textContent!, {
    document,
    window: new EventTarget(),
    fetch: request,
    AbortController,
    setTimeout,
    clearTimeout,
  })
  return { field, fill, request }
}

it("清空测试台密钥也恢复密码掩码，下一次输入默认不可见", () => {
  const { field, fill } = playground()
  fill("apiKey", "fixture")
  field("toggleKey").click()
  expect(field("apiKey").type).toBe("text")
  field("clearKey").click()
  expect(field("apiKey").value).toBe("")
  expect(field("apiKey").type).toBe("password")
  expect(field("toggleKey").textContent).toBe("显示")
})

it("按提示填写 API 地址不会拼接两次版本号，发送校验失败会替换旧的成功提示", async () => {
  const { field, fill, request } = playground()
  fill("apiBase", field("apiBase").placeholder)
  field("selfCheck").click()
  await vi.waitFor(() => expect(field("sendFeedback").textContent).toContain("自检通过"))
  expect(request.mock.calls[0][0]).toBe("/api/v1/messages/send")
  field("sendBtn").click()
  expect(field("sendFeedback").textContent).toContain("请至少输入一个手机号")
  expect(field("statusLine").textContent).toBe(field("sendFeedback").textContent)
  expect(request).toHaveBeenCalledTimes(1)
})

function readyToSend() {
  const page = playground()
  const { fill } = page
  fill("apiKey", "fixture")
  fill("content", "测试通知")
  fill("mobiles", "1".padEnd(11, "0"))
  fill("bizId", "fixture")
  return page
}

it.each([
  ["bizId", "biz_id", 32],
  ["content", "content", 500],
] as const)("%s 按码点校验，拒绝超限且保留完整输入，边界值原样送出", (id, key, limit) => {
  const { field, fill, request } = readyToSend()
  expect(field(id).hasAttribute("maxlength")).toBe(false)
  const boundary = "a".repeat(limit - 1) + "🦢"
  fill(id, boundary + "x")
  field("sendBtn").click()
  expect(field(id).value).toBe(boundary + "x")
  expect(field("sendFeedback").textContent).toContain(String(limit))
  expect(request).not.toHaveBeenCalled()
  fill(id, boundary)
  field("sendBtn").click()
  expect(request).toHaveBeenCalledTimes(1)
  expect(JSON.parse(String(request.mock.calls[0][1].body))[key]).toBe(boundary)
})

it("不自动删改业务键首尾空白，阻止与相邻业务键合并", () => {
  const { field, fill, request } = readyToSend()
  for (const raw of [" fixture", "fixture ", "x".repeat(32) + " "]) {
    fill("bizId", raw)
    field("sendBtn").click()
    expect(field("bizId").value).toBe(raw)
    expect(field("sendFeedback").textContent).toContain("biz_id")
  }
  expect(request).not.toHaveBeenCalled()
})

it.each([
  { text: "", params: [] },
  { text: "甲,,乙", params: ["甲", "", "乙"] },
  { text: ",甲, ", params: ["", "甲", ""] },
])("模板参数按输入位置传递，保留空位 $text", ({ text, params }) => {
  const { field, fill, request } = readyToSend()
  field("modeTemplate").click()
  fill("templateId", "12")
  fill("templateParams", text)
  field("sendBtn").click()
  expect(JSON.parse(String(request.mock.calls[0][1].body)).template_params).toEqual(params)
})

it("切换到模板时拒绝超界 ID，合法长 ID 不舍入为其他模板", () => {
  const { field, fill, request } = readyToSend()
  field("modeTemplate").click()
  expect(field("modeTemplate").getAttribute("aria-pressed")).toBe("true")
  fill("templateId", "9223372036854775808")
  field("sendBtn").click()
  expect(request).not.toHaveBeenCalled()
  fill("templateId", "9007199254740993")
  field("sendBtn").click()
  expect(request.mock.calls[0][1].body).toContain('"template_id":9007199254740993,')
})
