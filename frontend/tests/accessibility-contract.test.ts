import { readFileSync } from "node:fs"
import { resolve } from "node:path"

import { readThemeCss, readWorkspaceCss } from "./workspace-css"

const css = [readThemeCss(), readWorkspaceCss()].join("\n")
const datePickerViews = [
  "BatchView.vue",
  "ReportView.vue",
  "AuditView.vue",
  "SendView.vue",
  "ReplyView.vue",
  "MessageView.vue",
  "ops/OpsAlertsTab.vue",
  "ops/OpsUnmatchedTab.vue",
].map((name) => readFileSync(resolve(process.cwd(), "src/views", name), "utf8"))

function channel(value: number): number {
  const normalized = value / 255
  return normalized <= 0.04045 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4
}

function luminance(color: string): number {
  const [red, green, blue] = color
    .slice(1)
    .match(/.{2}/g)!
    .map((value) => channel(Number.parseInt(value, 16)))
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue
}

function contrast(foreground: string, background: string): number {
  const lighter = Math.max(luminance(foreground), luminance(background))
  const darker = Math.min(luminance(foreground), luminance(background))
  return (lighter + 0.05) / (darker + 0.05)
}

describe("无障碍样式契约", () => {
  it("所有全局 CSS 变量都有定义", () => {
    const definitions = new Set([...css.matchAll(/(--[a-z0-9-]+)\s*:/gi)].map((match) => match[1]))
    const usages = new Set([...css.matchAll(/var\((--[a-z0-9-]+)/gi)].map((match) => match[1]))

    expect([...usages].filter((name) => name !== "--load" && !definitions.has(name))).toEqual([])
  })

  it("类别三色遵循 verify、notice、market 的固定映射", () => {
    expect(css).toContain("--slate: #4574a3")
    expect(css).toContain("--verm: #e46a4f")
    expect(css).toMatch(/\.category-strip \.verify\s*\{\s*background:\s*var\(--verdi\)/)
    expect(css).toMatch(/\.category-strip \.notice\s*\{\s*background:\s*var\(--slate\)/)
    expect(css).toMatch(/\.category-strip \.market\s*\{\s*background:\s*var\(--amber\)/)
  })

  it("深色与明亮两套主题下的辅助说明及琥珀审批主按钮均满足普通文本 AA 对比度", () => {
    expect(css).toContain("--tx-2: #8b978f")
    for (const background of ["#101814", "#18231e", "#141d19", "#0c1512"]) {
      expect(contrast("#8b978f", background)).toBeGreaterThanOrEqual(4.5)
    }
    for (const background of ["#ffffff", "#eef2ee"]) {
      expect(contrast("#54625a", background)).toBeGreaterThanOrEqual(4.5)
      expect(contrast("#5d6b62", background)).toBeGreaterThanOrEqual(4.5)
    }
    expect(contrast("#101814", "#d8a35c")).toBeGreaterThanOrEqual(4.5)
    expect(contrast("#f2faf6", "#8a5f16")).toBeGreaterThanOrEqual(4.5)
  })

  it("深色控制台的小号正文与文字操作不直接使用低对比度填充色", () => {
    expect(css).toMatch(/\.nav-section h2[^}]*color:\s*var\(--tx-2\)/s)
    expect(css).toMatch(/\.workspace :is\(small, time, dt\)[^}]*color:\s*var\(--tx-2\)/s)
    expect(css).toMatch(/\.el-table th\.el-table__cell[^}]*color:\s*var\(--tx-2\)/s)
    expect(css).toMatch(/\.el-button\.is-link\.el-button--primary[^}]*--el-button-text-color:\s*var\(--verdi-l\)/s)
    expect(css).toMatch(/\.el-tabs__item\.is-active[^}]*color:\s*var\(--verdi-l\)/s)
    expect(css).toMatch(/\.metric-card span,[\s\S]*?\.metric-card small[^}]*color:\s*var\(--tx-2\)/s)
    expect(css).toMatch(/\.apps-cell-sub[^}]*color:\s*var\(--tx-2\)/s)
    expect(css).toMatch(/\.empty-state p[^}]*color:\s*var\(--tx-2\)/s)
    for (const background of ["#101814", "#18231e", "#141d19"]) {
      expect(contrast("#2fa184", background)).toBeGreaterThanOrEqual(4.5)
    }
  })

  it("告警条内重试链接与手机黑名单来源标签保留高对比文字色", () => {
    expect(css).toMatch(
      /\.el-alert \.el-button\.is-link\.el-button--primary[^}]*--el-button-text-color:\s*var\(--verdi-text\)/s,
    )
    expect(css).not.toMatch(/\.blacklist-mobile-list header span\b/)
    for (const background of ["#302c24", "#16332a"]) {
      expect(contrast("#71c4ad", background)).toBeGreaterThanOrEqual(4.5)
    }
  })

  it("审批与报表的着色徽章和查询、重置按钮的悬停文字达到 AA", () => {
    expect(css).toContain("--verm-on-tint: color-mix(in srgb, var(--verm-text) 70%, var(--tx-hi))")
    expect(css).toContain("--amber-on-tint: color-mix(in srgb, var(--amber) 80%, var(--tx-hi))")
    for (const selector of [
      ".rate-chip.r",
      ".export-tag.failed",
      ".approval-counts-pill .is-hot",
      ".approval-seg-count.is-hot",
    ]) {
      expect(css.split(selector + " {")[1]?.split("}")[0], selector).toContain("color: var(--verm-on-tint)")
    }
    expect(css).toMatch(/\.nav-badge\s*\{[^}]*color:\s*var\(--amber-on-tint\)/)
    expect(css).toMatch(/\.el-button:not\([^)]+\)\s*\{[^}]*--el-button-hover-text-color:\s*var\(--verdi-text\)/)
    expect(css).toMatch(
      /\[data-theme="light"\] \.el-button--primary:not\([^)]*\)[^{]*\{[^}]*--el-button-hover-bg-color:\s*var\(--el-color-primary-dark-2\)/,
    )

    // 在浏览器实测的叠色底上验证文字，包括选中导航和临期审批。
    for (const [text, surface] of [
      ["#eeb5a7", "#332c24"],
      ["#813725", "#e6dbd5"],
      ["#813725", "#c5dcd4"],
      ["#813725", "#d5beb4"],
      ["#725317", "#d8ded2"],
      ["#f2faf6", "#0c6b57"],
      ["#71c4ad", "#172d26"],
      ["#0b6a55", "#e2efec"],
    ]) {
      expect(contrast(text, surface)).toBeGreaterThanOrEqual(4.5)
    }
  })

  it("表格悬停时弱化辅文和应用密钥标签仍然可读", () => {
    expect(css).toContain("--row-hover: color-mix(in srgb, var(--panel) 97%, var(--tx-hi))")
    expect(css).toMatch(/\.apps-key-tag\s*\{[^}]*color:\s*var\(--tx\)/)
    expect(css).toMatch(/\.apps-key-tag--grace\s*\{[^}]*color:\s*var\(--amber-on-tint\)/)
    expect(css).toMatch(/\.apps-key-tag--revoked\s*\{[^}]*color:\s*var\(--verm-on-tint\)/)
    expect(contrast("#84918a", "#1e2924")).toBeGreaterThanOrEqual(4.5)
    expect(contrast("#c9d2cc", "#29342f")).toBeGreaterThanOrEqual(4.5)
    expect(contrast("#725317", "#eae4db")).toBeGreaterThanOrEqual(4.5)
    expect(contrast("#813725", "#eddcd9")).toBeGreaterThanOrEqual(4.5)
  })

  it("在粗指针或移动视口扩大主要交互控件到至少 44px", () => {
    expect(css).toContain("@media (pointer: coarse), (max-width: 760px)")
    expect(css).toContain("min-height: 44px")
    expect(css).toContain(".nav-link")
    expect(css).toContain(".el-pagination button")
  })

  it("触屏命中区单点 touch.css 进最高的 touch 层，页面规则无论特异性都压不回紧凑尺寸", () => {
    const entry = readFileSync(resolve(process.cwd(), "src/styles/workspace.css"), "utf8")
    expect(entry).toContain('@import "./workspace/touch.css" layer(touch);')
    const layers = readFileSync(resolve(process.cwd(), "src/styles/layers.css"), "utf8")
    expect(/@layer ([^;]+);/.exec(layers)![1].split(",").at(-1)!.trim()).toBe("touch")
    const touch = readFileSync(resolve(process.cwd(), "src/styles/workspace/touch.css"), "utf8")
    for (const selector of [".nav-link", ".filter-seg button", ".el-drawer__close-btn"]) {
      expect(touch).toContain(selector)
    }
  })

  it("尊重用户的 reduced-motion 偏好", () => {
    expect(css).toContain("@media (prefers-reduced-motion: reduce)")
  })

  it("移动筛选器和日期范围可收缩且运维页签条保留横向滚动", () => {
    expect(css).toMatch(
      /@media \(max-width: 840px\)[\s\S]*\.audit-keyword,[\s\S]*?\.audit-dates\s*\{[^}]*width:\s*100%/s,
    )
    expect(css).toMatch(
      /@media \(max-width: 840px\)[\s\S]*\.audit-dates\s*\{[^}]*--el-date-editor-datetimerange-width:\s*100%/s,
    )
    expect(css).not.toMatch(
      /\.(?:query-filter-card|message-search-card|audit-filter-card|reply-filter-card)[^{]*\{[^}]*overflow-x:\s*auto/s,
    )
    expect(css).toMatch(/\.config-tabs,\s*\.ops-tabs\s*\{[^}]*overflow-x:\s*auto/s)
  })

  it("运维熔断横幅的操作在窄屏占独立一行，两颗按钮放不下时换行", () => {
    const ops = readFileSync(resolve(process.cwd(), "src/styles/workspace/ops.css"), "utf8")
    const mobile = ops.slice(ops.lastIndexOf("@media (max-width: 760px)"))
    expect(mobile).toMatch(/\.circuit-banner\s*\{[^}]*display:\s*grid/)
    const actions = /\.circuit-actions\s*\{([^}]*)\}/.exec(mobile)?.[1]
    expect(actions).toContain("grid-column: 1 / -1")
    expect(actions).toContain("flex-wrap: wrap")
    expect(actions).toContain("margin-left: 0")
  })

  it("移动治理列表在加载期间保留可见高度", () => {
    expect(css).toMatch(
      /\.approval-rows,[\s\S]*\.sign-mobile-list,[\s\S]*\.blacklist-mobile-list,[\s\S]*\.user-mobile-list\s*\{[^}]*min-height:\s*120px/s,
    )
  })

  it("审批列表为单一标记，断点只折叠布局不切换 DOM", () => {
    const view = readFileSync(resolve(process.cwd(), "src/views/ApprovalView.vue"), "utf8")
    const list = readFileSync(resolve(process.cwd(), "src/components/ApprovalList.vue"), "utf8")
    const approvalCss = readFileSync(resolve(process.cwd(), "src/styles/workspace/approval.css"), "utf8")
    expect(view).not.toContain("approval-mobile-list")
    expect(list).not.toContain("approval-mobile-list")
    expect(approvalCss).toMatch(/@media \(max-width: 959px\)[\s\S]*?\.approval-table thead\s*\{[^}]*display:\s*none/s)
  })

  it("窄屏长文本、浮层和分页不会撑破视口", () => {
    expect(css).toMatch(/\.el-table \.cell,[^{]*\{[^}]*overflow-wrap:\s*anywhere/s)
    expect(css).toMatch(/@media \(max-width: 640px\)[\s\S]*\.el-drawer[^}]*width:\s*100%\s*!important/)
    expect(css).toMatch(/@media \(max-width: 640px\)[\s\S]*\.el-pagination[^}]*flex-wrap:\s*wrap/)
  })

  it("移动端复选框长文案允许收缩换行", () => {
    expect(css).toMatch(
      /@media \(max-width: 640px\)[\s\S]*\.el-checkbox\s*\{[^}]*height:\s*auto[^}]*align-items:\s*flex-start/s,
    )
    expect(css).toMatch(
      /@media \(max-width: 640px\)[\s\S]*\.el-checkbox__label\s*\{[^}]*min-width:\s*0[^}]*white-space:\s*normal/s,
    )
  })

  it("移动导航关闭时退出无障碍树和键盘焦点序列", () => {
    expect(css).toMatch(/@media \(max-width: 959px\)[\s\S]*\.sidebar\s*\{[^}]*visibility:\s*hidden/s)
    expect(css).toMatch(/\.navigation-open \.sidebar\s*\{[^}]*visibility:\s*visible/s)
    expect(css).toMatch(/\.navigation-backdrop\s*\{[^}]*visibility:\s*hidden/s)
    expect(css).toMatch(/\.navigation-open \.navigation-backdrop\s*\{[^}]*visibility:\s*visible/s)
  })

  it("所有日期选择器都挂载统一弹层主题", () => {
    const shared = readFileSync(resolve(process.cwd(), "src/components/ScheduleDateTimePicker.vue"), "utf8")
    expect(shared).toContain("<ElDatePickerPanel")
    expect(shared).toMatch(/<el-popover\b[^>]*popper-class="[^"]*\bqingluan-date-popper\b[^"]*"/)
    expect(shared).toContain(':popper-options="DATE_PICKER_POPPER_OPTIONS"')
    expect(shared).toContain(':aria-label="label"')
    const views = datePickerViews.join("\n")
    const regular = views.match(/<el-date-picker\b[\s\S]*?\/>/g) ?? []
    const scheduling = views.match(/<ScheduleDateTimePicker\b[\s\S]*?\/>/g) ?? []
    expect(regular.length + scheduling.length).toBe(9)
    expect(scheduling).toHaveLength(2)
    for (const picker of regular) {
      expect(picker).toContain('popper-class="qingluan-date-popper"')
      expect(picker).toContain(':popper-options="DATE_PICKER_POPPER_OPTIONS"')
    }
    for (const picker of scheduling) expect(picker).toMatch(/\blabel="[^"]+上海时间[^"]*"/)
  })

  it("日期选择器使用统一的输入、范围和选中态", () => {
    expect(css).toContain(".el-picker__popper.qingluan-date-popper")
    expect(css).toMatch(/\.el-date-editor[^}]*box-shadow:\s*0 0 0 1px var\(--line-2\) inset/s)
    expect(css).toMatch(
      /\.el-date-table td\.in-range[^}]*background-color:\s*color-mix\(in srgb, var\(--verdi\) 10%, var\(--card\)\)/s,
    )
    expect(css).toMatch(
      /\.el-date-table td\.current:not\(\.disabled\) \.el-date-table-cell__text[^}]*background:\s*var\(--verdi\)/s,
    )
  })

  it("双月日历放不下或可用高度不足时，弹层在视口内独立滚动并保留确认操作", () => {
    const fixed = css.split("@media (max-width: 773px), (max-height: 520px) {")[1]?.split("\n}")[0] ?? ""
    expect(css).toMatch(
      /@media \(max-width: 663px\) \{[\s\S]*\.qingluan-date-popper \.el-date-range-picker__content[^}]*display:\s*block[^}]*width:\s*100%/s,
    )
    expect(fixed).toMatch(
      /\.qingluan-date-popper\.el-picker__popper[^}]*position:\s*fixed\s*!important[^}]*inset:\s*8px 8px auto\s*!important/s,
    )
    expect(fixed).toMatch(/max-height:\s*calc\(100dvh - 16px\)[^}]*overflow-y:\s*auto/)
    expect(fixed).toMatch(/\.el-picker-panel__body[^}]*width:\s*100%[^}]*min-width:\s*0/s)
    expect(fixed).toMatch(/\.el-picker-panel__sidebar\s*\{[^}]*position:\s*static[^}]*display:\s*grid/s)
    expect(fixed).toMatch(/\.el-picker-panel__sidebar\s*\+\s*\.el-picker-panel__body[^}]*margin-left:\s*0/s)
    expect(fixed).toMatch(/\.el-picker-panel__footer[^}]*position:\s*sticky[^}]*bottom:\s*0/s)
    const narrow = css.split("@media (max-width: 663px) {")[1]?.split("\n}")[0] ?? ""
    expect(narrow).toMatch(/\.qingluan-date-popper \.el-date-range-picker__time-header[^}]*display:\s*grid/s)
    expect(narrow).toMatch(/\.qingluan-date-popper \.el-date-range-picker__editors-wrap[^}]*display:\s*grid/s)
    expect(css).toMatch(
      /@media \(min-width: 480px\) and \(max-width: 663px\) \{\s*\.qingluan-date-popper \.el-date-range-picker__editors-wrap[^}]*grid-template-columns:\s*minmax\([^)]+\) minmax\([^)]+\)/s,
    )
    expect(css).toMatch(/@media \(max-height: 420px\) \{[^}]*\.el-picker-panel__footer[^}]*padding-block:\s*4px/s)
  })
})
