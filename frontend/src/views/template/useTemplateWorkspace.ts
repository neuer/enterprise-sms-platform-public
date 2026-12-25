import { ElMessage } from "element-plus"
import { computed, reactive, ref, watch } from "vue"

import {
  createTemplate,
  deleteTemplate,
  listTemplates,
  syncTemplate,
  updateTemplate,
  type SmsTemplate,
  type TemplatePayload,
} from "../../api/templates"
import { isSessionAbortError, useSessionActionGuard } from "../../composables/useSessionGenerationGuard"
import { useVendorResourceList } from "../../composables/useVendorResourceList"
import type { ConfirmAuditedActionOptions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { contentPlaceholders, vendorPreviewOf } from "../../lib/templatePreview"
import { useSessionStore } from "../../stores/session"

const DEFAULT_MAX_LEN = 10
export const MAX_TEMPLATE_PARAMS = 20

export interface TemplateWorkspaceOptions {
  confirmAuditedAction: (options: ConfirmAuditedActionOptions) => Promise<boolean>
  captureCurrent: () => () => boolean
  deletedMessage: string
}

/** 模板管理工作台状态与操作：承载列表过滤、占位变量同步与校验、新建/重交与同步/删除。 */
export function useTemplateWorkspace(options: TemplateWorkspaceOptions) {
  const { confirmAuditedAction, captureCurrent, deletedMessage } = options
  const session = useSessionStore()

  const editorGuard = useSessionActionGuard()
  const saving = editorGuard.pending
  const syncingId = ref<number | null>(null)
  const detail = ref<SmsTemplate | null>(null)
  const detailOpen = ref(false)
  const editorOpen = ref(false)
  /** 编辑入口的源模板：驳回重交时用于回显上次厂商驳回原因。 */
  const editingSource = ref<SmsTemplate | null>(null)
  const form = reactive<TemplatePayload>({ name: "", content: "", var_specs: [] })
  const canWrite = computed(() => session.canWrite)

  const { items, loading, errorMessage, load, stateFilter, keyword, stateOptions, filtered } = useVendorResourceList({
    fetcher: listTemplates,
    states: ["pending", "approved", "rejected", "draft"],
    searchText: (item) => `${item.name} ${item.content}`,
    errorMessage: "模板列表加载失败",
  })

  const emptyTitle = computed(() => (items.value.length === 0 ? "当前没有模板" : "没有符合筛选条件的模板"))
  const emptyDescription = computed(() =>
    items.value.length === 0
      ? "新建模板并提交厂商审核后，可在这里跟踪审核状态与厂商编号。"
      : "重置状态筛选或清空关键词后查看全部模板。",
  )

  const editorVendorPreview = computed(() =>
    form.content ? vendorPreviewOf(form.content, form.var_specs) : "填写内容后实时预览",
  )

  const placeholders = computed(() => {
    const { positions, invalidTokens } = contentPlaceholders(form.content)
    return { used: [...new Set(positions)].sort((a, b) => a - b), invalidTokens }
  })

  /** 提交前的即时反馈，与服务端校验（占位与 var_specs 一一对应、从 1 连续）保持一致。 */
  const contentIssue = computed(() => {
    if (!form.content) return ""
    const { used, invalidTokens } = placeholders.value
    if (invalidTokens > 0) return "模板仅允许使用 {1}..{n} 格式占位"
    if (used.length > MAX_TEMPLATE_PARAMS) return `模板最多支持 ${MAX_TEMPLATE_PARAMS} 个变量`
    if (used.some((pos, index) => pos !== index + 1)) return "内容占位必须从 {1} 开始连续编号"
    if (form.var_specs.some(({ max_len }) => !Number.isInteger(max_len) || max_len < 1 || max_len > 100))
      return "变量最大长度必须为 1 到 100 之间的整数"
    const declared = form.var_specs.map((spec) => spec.pos)
    const missing = used.filter((pos) => !declared.includes(pos))
    const unused = declared.filter((pos) => !used.includes(pos))
    const issues: string[] = []
    if (missing.length) issues.push(`占位 ${missing.map((pos) => `{${pos}}`).join(" ")} 未声明变量最大长度`)
    if (unused.length) issues.push(`变量 ${unused.map((pos) => `{${pos}}`).join(" ")} 未在内容中使用`)
    return issues.join("；")
  })

  /** 变量声明随内容自动识别：占位集合变化时增删行，已设最大长度按 pos 保留。 */
  function syncVariablesFromContent(): void {
    const keep = new Map(form.var_specs.map((spec) => [spec.pos, spec.max_len]))
    form.var_specs = placeholders.value.used
      .slice(0, MAX_TEMPLATE_PARAMS)
      .map((pos) => ({ pos, max_len: keep.get(pos) ?? DEFAULT_MAX_LEN }))
  }

  watch(() => form.content, syncVariablesFromContent)

  function openDetail(item: SmsTemplate): void {
    detail.value = item
    detailOpen.value = true
  }

  function resetEditor(item?: SmsTemplate): void {
    editorGuard.invalidate()
    editingSource.value = item ?? null
    form.name = item?.name ?? ""
    form.content = item?.content ?? ""
    form.var_specs = item?.var_specs.map((spec) => ({ ...spec })) ?? []
    editorOpen.value = true
  }

  watch(editorOpen, (open) => {
    if (!open) editorGuard.invalidate()
  })

  async function submit(): Promise<void> {
    if (saving.value) return
    if (!form.name.trim()) {
      ElMessage.warning("请填写模板名称")
      return
    }
    if (!form.content.trim()) {
      ElMessage.warning("请填写平台格式内容")
      return
    }
    if (contentIssue.value) {
      ElMessage.warning(contentIssue.value)
      return
    }
    const isCurrent = captureCurrent()
    const token = editorGuard.begin()
    const submittedName = form.name.trim()
    const editingId = editingSource.value?.id ?? null
    try {
      const payload: TemplatePayload = {
        name: submittedName,
        content: form.content,
        var_specs: form.var_specs.map((spec) => ({ ...spec })),
      }
      if (editingId === null) await createTemplate(payload)
      else await updateTemplate(editingId, payload)
      if (!isCurrent()) return
      if (!editorGuard.isCurrent(token)) {
        ElMessage.success(`模板「${submittedName}」已提交，当前编辑未改动 · 本次操作已记入审计`)
        await load()
        return
      }
      ElMessage.success(
        editingId === null
          ? "模板已加入厂商审核队列 · 本次操作已记入审计"
          : "模板已重新提交厂商审核 · 本次操作已记入审计",
      )
      editorOpen.value = false
      await load()
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      const message = errorText(error, "模板提交失败")
      if (!editorGuard.isCurrent(token)) {
        ElMessage.error(`模板「${submittedName}」提交失败：${message}`)
        return
      }
      ElMessage.error(message)
    } finally {
      editorGuard.finish(token)
    }
  }

  async function sync(item: SmsTemplate): Promise<void> {
    if (syncingId.value !== null) return
    const isCurrent = captureCurrent()
    syncingId.value = item.id
    try {
      await syncTemplate(item.id)
      if (!isCurrent()) return
      ElMessage.success("审核状态同步请求已入队，稍后可刷新列表查看结果 · 本次操作已记入审计")
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "审核状态同步失败"))
    } finally {
      syncingId.value = null
    }
  }

  // 删除在途守卫：进入即置位（confirm 之前），拦截确认框期间的重复点击。
  const removingId = ref<number | null>(null)
  async function remove(item: SmsTemplate): Promise<void> {
    item = { ...item }
    if (removingId.value !== null) return
    const isCurrent = captureCurrent()
    removingId.value = item.id
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认删除模板",
          body: `确认删除模板「${item.name}」？删除后不可恢复；已绑定厂商编号或已被批次引用的模板不可删除。`,
          auditNote: "删除行为与操作人将写入审计日志。",
          confirmText: "确认删除",
        }))
      )
        return
      await deleteTemplate(item.id)
      if (!isCurrent()) return
      ElMessage.success(deletedMessage)
      if (detail.value?.id === item.id) {
        detailOpen.value = false
        detail.value = null
      }
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "模板删除失败"))
    } finally {
      removingId.value = null
    }
  }

  function editFromDetail(): void {
    if (!detail.value) return
    resetEditor(detail.value)
    detailOpen.value = false
  }

  return {
    canWrite,
    items,
    loading,
    errorMessage,
    load,
    stateFilter,
    keyword,
    stateOptions,
    filtered,
    emptyTitle,
    emptyDescription,
    saving,
    syncingId,
    removingId,
    detail,
    detailOpen,
    editorOpen,
    editingSource,
    form,
    editorVendorPreview,
    contentIssue,
    openDetail,
    resetEditor,
    submit,
    sync,
    remove,
    editFromDetail,
  }
}
