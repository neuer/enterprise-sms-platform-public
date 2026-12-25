import { readdirSync, readFileSync, statSync } from "node:fs"
import { resolve } from "node:path"

import { readViewSource } from "./view-source"
import { readThemeCss, readWorkspaceCss } from "./workspace-css"

const read = (path: string) => readFileSync(resolve(process.cwd(), path), "utf8")

function listFiles(dir: string, ext: string): string[] {
  const base = resolve(process.cwd(), dir)
  return readdirSync(base).flatMap((entry) => {
    const full = `${dir}/${entry}`
    return statSync(resolve(base, entry)).isDirectory() ? listFiles(full, ext) : entry.endsWith(ext) ? [full] : []
  })
}

const views = listFiles("src/views", ".vue").map((path) => ({ path, source: read(path) }))
const allVueComponents = [
  ...views,
  ...listFiles("src/components", ".vue").map((path) => ({ path, source: read(path) })),
]

describe("跨页面一致性契约", () => {
  it("每张 el-table 都有两行空态：自带 #empty 插槽，或只在有数据/加载中时渲染", () => {
    const offenders: string[] = []
    for (const { path, source } of allVueComponents) {
      for (const match of source.matchAll(/<el-table\b([^>]*)>([\s\S]*?)<\/el-table>/g)) {
        const before = source.slice(Math.max(0, (match.index ?? 0) - 240), match.index)
        const gated = /v-if="[^"]*(?:\.length|loading)[^"]*"[^<]*>\s*$/.test(before) || /\sv-if="/.test(match[1])
        if (!match[2].includes("#empty") && !gated) offenders.push(path)
      }
    }
    expect(offenders).toEqual([])
  })

  it("所有工作区页面的 page-heading 均包含 eyebrow 眉题，且字号与弱化色由 shared.css 单点承载", () => {
    const offenders: string[] = []
    for (const { path, source } of views) {
      const heading = /<(header|section|div)[^>]*class="[^"]*page-heading[^"]*"[\s\S]*?<\/\1>/.exec(source)
      if (heading && !heading[0].includes('class="eyebrow"')) offenders.push(path)
    }
    expect(offenders).toEqual([])
    const shared = read("src/styles/workspace/shared.css")
    expect(shared).toMatch(/\.page-heading \.eyebrow\s*\{[^}]*color:\s*var\(--tx-3\)/s)
    expect(shared).toMatch(/\.page-heading p:not\(\.eyebrow\)\s*\{[^}]*font-size:\s*var\(--fs-sm\)/s)
  })

  it("权限提示不直接展示角色代码，统一经 labels.ts 的 roleNames 输出中文角色名", () => {
    const offenders = views.filter(({ source }) =>
      /[读写]：[^<{]*\b(?:admin|operator|approver|viewer)\b/.test(source.slice(source.indexOf("\n<template>"))),
    )
    expect(offenders.map(({ path }) => path)).toEqual([])
  })

  it("页头操作按钮只用默认或实心主按钮，不混用 plain 描边", () => {
    const offenders: string[] = []
    for (const { path, source } of views) {
      const heading = /<(header|section|div)[^>]*class="[^"]*page-heading[^"]*"[\s\S]*?<\/\1>/.exec(source)
      if (!heading) continue
      for (const button of heading[0].matchAll(/<el-button\b([^>]*)>/g)) {
        if (/\splain\b/.test(button[1])) offenders.push(path)
      }
    }
    expect(offenders).toEqual([])
  })

  it("筛选条时间范围共用同一宽度，字号由 workspace/element.css 日期选择器单点承载", () => {
    const workspace = readWorkspaceCss().replace(/\/\*[\s\S]*?\*\//g, "")
    expect(workspace).toMatch(
      /\.batch-filter-dates,\s*\.message-filter-dates,\s*\.reply-filter-dates,\s*\.ops-dates,\s*\.audit-dates\s*\{\s*--el-date-editor-datetimerange-width:\s*272px;/,
    )
    expect(workspace).not.toMatch(/-dates\s+\.el-range-(?:input|separator)\s*\{[^}]*font-size/)
    for (const path of [
      "src/views/BatchView.vue",
      "src/views/MessageView.vue",
      "src/views/ReplyView.vue",
      "src/views/AuditView.vue",
      "src/views/ops/OpsUnmatchedTab.vue",
      "src/views/ops/OpsAlertsTab.vue",
    ]) {
      expect(read(path), path).toContain('format="YYYY-MM-DD HH:mm"')
    }
  })

  it("面板标题行只给标题块设 grid，不误伤同行的 FilterSeg", () => {
    const workspace = readWorkspaceCss()
    expect(workspace).not.toMatch(/\.panel-title div\s*\{/)
    expect(workspace).toContain(".panel-title > div:not(.filter-seg)")
  })

  it("表格行悬停统一走不透明的 --row-hover 令牌，固定列不透出横向滚动内容", () => {
    const theme = readThemeCss()
    expect(theme).toMatch(/--row-hover:\s*color-mix\(in srgb, var\(--panel\) \d+%, var\(--tx-hi\)\);/)
    const workspace = readWorkspaceCss().replace(/\/\*[\s\S]*?\*\//g, "")
    const hoverValues = [
      ...[...workspace.matchAll(/--el-table-row-hover-bg-color:\s*([^;]+);/g)].map((m) => m[1]),
      ...[...workspace.matchAll(/tr:hover\s*\{[^}]*background:\s*([^;]+);/g)].map((m) => m[1]),
    ]
    expect(hoverValues.length).toBeGreaterThan(0)
    expect(hoverValues.filter((value) => value.trim() !== "var(--row-hover)")).toEqual([])
  })

  it("el-table 加载态用 v-loading 指令，el-table 没有 loading prop", () => {
    const offenders = allVueComponents.filter(({ source }) => /<el-table\b[^>]*\s:loading=/.test(source))
    expect(offenders.map(({ path }) => path)).toEqual([])
  })

  it("窄屏下状态列与操作列固定在右侧，不被横向滚动挤出视口", () => {
    for (const path of [
      "src/views/BatchView.vue",
      "src/views/AppManagementView.vue",
      "src/views/NotifyOrdersView.vue",
    ]) {
      expect(readViewSource(path), path).toMatch(/<el-table-column label="状态" width="\d+" fixed="right"/)
    }
    for (const path of [
      "src/views/BatchView.vue",
      "src/views/AppManagementView.vue",
      "src/views/NotifyOrdersView.vue",
      "src/views/CallbackView.vue",
      "src/views/AuditView.vue",
      "src/views/ops/OpsAlertsTab.vue",
      "src/views/ops/OpsRawTab.vue",
      "src/views/ops/OpsUncertainTab.vue",
      "src/views/ops/OpsJobsTab.vue",
      "src/views/ops/OpsOutboxTab.vue",
    ]) {
      expect(readViewSource(path), path).toMatch(/<el-table-column label="(?:操作|处置)"[^>]+\bfixed="right"/)
    }
  })

  it("el-select 占位色接入主题令牌，不沿用 Element 默认浅灰", () => {
    expect(readThemeCss()).toContain("--el-text-color-placeholder: var(--tx-3);")
  })

  it("无可见标签的筛选与弹窗控件带 aria-label，装饰性令牌格对读屏隐藏", () => {
    expect(read("src/views/ReportView.vue")).toContain('class="report-pill-select" aria-label="类别"')
    expect(read("src/views/SendView.vue")).toContain('aria-label="签名"')
    expect(read("src/views/CallbackView.vue")).toContain('aria-label="应用"')
    expect(read("src/views/AuditView.vue")).toContain('aria-label="动作"')
    expect(read("src/views/AuditView.vue")).toContain('aria-label="稳定账号 ID"')
    expect(read("src/views/AuditView.vue")).toContain('aria-label="关联 ID"')
    expect(read("src/views/MessageView.vue")).toContain('aria-label="类别筛选"')
    expect(read("src/views/MessageView.vue")).toContain('aria-label="状态筛选"')
    expect(read("src/components/BatchDetailDrawer.vue")).toContain('aria-label="号码明细状态筛选"')
    expect(read("src/components/ApprovalList.vue")).toContain('aria-label="快捷通过审批意见"')
    expect(read("src/components/ApprovalList.vue")).toContain('aria-label="快捷驳回审批意见"')
    expect(read("src/components/AdminStepUpDialog.vue")).toContain('aria-label="当前账号密码"')
    expect(read("src/components/ExportPasswordDialog.vue")).toContain('aria-label="当前认证源密码"')
    expect(read("src/components/ApiDemoDialog.vue")).toContain('id="demo-template-select"')
    expect(read("src/components/AppEditorDrawer.vue")).toContain('aria-label="空白名单豁免到期时间"')
    expect(read("src/views/config/ConfigAuthProviderPanel.vue")).toContain("目录组 DN")
    expect(read("src/views/ops/OpsQueueTab.vue")).toContain('aria-label="强制恢复模式（绕过余额与暂停原因守卫）"')
    const config = read("src/views/ConfigView.vue")
    expect(config.match(/:aria-label="item\.key"/g)?.length).toBe(3)
    expect(read("src/components/ChannelMonitor.vue")).toContain('<div class="token-grid" aria-hidden="true">')
  })

  it("小字警示色特异性高于 contrast.css，且琥珀审批主按钮使用高对比 --on-amber 令牌", () => {
    const theme = readThemeCss()
    expect(theme.match(/--on-amber:/g)?.length).toBe(2)
    const workspace = readWorkspaceCss()
    expect(workspace).toContain(".workspace .reply-phone-error")
    expect(workspace).toContain(".workspace .message-phone-error")
    expect(workspace).toContain(".workspace .cell-deferred")
    expect(workspace).toContain("--el-button-text-color: var(--on-amber)")
  })

  it("配置保存条的计数文字样式只作用于直接子 span，不染到主按钮内部文字", () => {
    const workspace = readWorkspaceCss()
    expect(workspace).toContain(".config-savebar > span {")
    expect(workspace).not.toMatch(/\.config-savebar span\b/)
  })

  it("字号只取 --fs-* 档位令牌，不再散写 px（登录页 clamp 流式标题除外）", () => {
    const theme = readThemeCss()
    const scale = [...theme.matchAll(/--fs-[\w-]+:\s*([\d.]+)px;/g)].map((match) => Number(match[1]))
    expect(scale).toEqual([10, 10.5, 11, 12, 12.5, 13, 14, 16, 18, 19, 20, 26, 32])
    const styles = [
      ...listFiles("src/styles", ".css").map((path) => ({ path, css: read(path) })),
      ...[...listFiles("src/components", ".vue"), ...listFiles("src/views", ".vue")].map((path) => ({
        path,
        css: read(path).split("<style").slice(1).join("<style"),
      })),
    ]
    const offenders = styles.flatMap(({ path, css }) =>
      [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/font(?:-size)?:[^;{}]*?\b[\d.]+px[^;{}]*;/g)]
        .map((match) => match[0])
        .filter((declaration) => !declaration.includes("clamp("))
        .map((declaration) => `${path}: ${declaration}`),
    )
    expect(offenders).toEqual([])
  })

  it("font 简写不混用 inherit（整条声明会失效），继承字体族改写为 font-family: inherit", () => {
    const css = [readWorkspaceCss(), readThemeCss()].join("\n")
    expect(css).not.toMatch(/font:[^;]*\S\s+inherit;/)
  })

  it("筛选字段标签只在 shared.css 共享组定义一次，不按页复制", () => {
    const shards = listFiles("src/styles/workspace", ".css").map((path) => ({ path, css: read(path) }))
    const labelRules = shards.flatMap(({ path, css }) =>
      [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]*-fld > span[^{}]*)\{([^{}]*)\}/g)]
        .filter((match) => /white-space:\s*nowrap/.test(match[2]))
        .map(() => path),
    )
    expect(labelRules).toEqual(["src/styles/workspace/shared.css"])
  })

  it("按深色调优的朱红 / 蓝文字色只以令牌定义，随主题取值，不再逐条打明亮补丁", () => {
    const theme = readThemeCss()
    for (const token of ["--verm-text", "--slate-text", "--shadow-drawer"]) {
      expect(theme.match(new RegExp(`${token}:`, "g"))?.length, token).toBe(2)
    }
    const styles = [
      ...listFiles("src/styles/workspace", ".css").map(read),
      ...[...listFiles("src/components", ".vue"), ...listFiles("src/views", ".vue")].map(read),
    ].join("\n")
    expect(styles).not.toMatch(/#(?:ef9b89|f0a08c|d66b6b|93b6e0|6f9bcf)\b/i)
    expect(styles).not.toContain("rgba(255, 255, 255, 0.05)")
    expect(read("src/styles/workspace/overrides-light.css")).not.toMatch(/\.nav-link:hover|\.batch-note|\.el-drawer\b/)
  })

  it("计数千分位只经 lib/format.ts 的 formatNumber，不随浏览器语言变化", () => {
    const offenders = [...listFiles("src", ".vue"), ...listFiles("src", ".ts")].filter(
      (path) => !path.endsWith("lib/format.ts") && /\.toLocaleString\(/.test(read(path)),
    )
    expect(offenders).toEqual([])
  })
})
