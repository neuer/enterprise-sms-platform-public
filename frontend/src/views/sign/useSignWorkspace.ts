import { ElMessage } from "element-plus"
import { computed, ref, watch } from "vue"

import { listApps, type ManagedApp } from "../../api/apps"
import {
  adoptExistingSign,
  createSign,
  deleteSign,
  listSigns,
  syncSign,
  updateSign,
  type SmsSign,
} from "../../api/signs"
import { useLatestRead } from "../../composables/useLatestRead"
import {
  isSessionAbortError,
  onSessionClearing,
  useSessionActionGuard,
} from "../../composables/useSessionGenerationGuard"
import { useVendorResourceList } from "../../composables/useVendorResourceList"
import { exceedsCodePoints } from "../../lib/codePoints"
import type { ConfirmAuditedActionOptions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { canAdoptSign, canDeleteSign, canEditSign, canSyncSign, signDisplayLength } from "../../lib/signDisplay"
import { useSessionStore } from "../../stores/session"

export interface SignWorkspaceOptions {
  confirmAuditedAction: (options: ConfirmAuditedActionOptions) => Promise<boolean>
  captureCurrent: () => () => boolean
  deletedMessage: string
}

/** 签名管理工作台状态与操作：承载列表过滤、默认签名应用联查、申请/修改、关联已有签名与同步/删除。 */
export function useSignWorkspace(options: SignWorkspaceOptions) {
  const { confirmAuditedAction, captureCurrent, deletedMessage } = options
  const session = useSessionStore()

  const editorGuard = useSessionActionGuard()
  const saving = editorGuard.pending
  const syncingId = ref<number | null>(null)
  const detail = ref<SmsSign | null>(null)
  const detailOpen = ref(false)
  const editorOpen = ref(false)
  const adoptOpen = ref(false)
  const adopting = ref(false)
  const adoptingSign = ref<SmsSign | null>(null)
  const vendorSignId = ref("")
  /** 编辑入口的源签名：驳回重交时用于回显上次厂商驳回原因。 */
  const editingSource = ref<SmsSign | null>(null)
  const name = ref("")
  /** 默认签名引用：仅 admin 在详情抽屉发起联查，数据来自 GET /admin/apps 现有 default_sign 字段。 */
  const signApps = ref<ManagedApp[]>([])
  const signAppsLoading = ref(false)
  const signAppsError = ref(false)
  /** 签名读写入口仅 admin；operator/approver 只读。 */
  const canWrite = computed(() => session.isAdmin)
  const isAdmin = computed(() => session.isAdmin)

  const { items, loading, errorMessage, load, stateFilter, keyword, stateOptions, filtered } = useVendorResourceList({
    fetcher: listSigns,
    states: ["pending", "approved", "rejected"],
    searchText: (item) => item.name,
    errorMessage: "签名列表加载失败",
  })

  const emptyTitle = computed(() => (items.value.length === 0 ? "当前没有签名" : "没有符合筛选条件的签名"))
  const emptyDescription = computed(() =>
    items.value.length === 0
      ? "管理员提交签名并通过厂商审核后，发送内容将自动拼接规范签名。"
      : "重置状态筛选或清空关键词后查看全部签名。",
  )

  const canSync = canSyncSign
  const canAdopt = (item: SmsSign) => canAdoptSign(item, canWrite.value)
  const canEdit = canEditSign
  const canDelete = canDeleteSign

  /** 与服务端 format_sign_name 一致的规范化：去空白、容忍一对外层方括号。 */
  const bareName = computed(() => {
    let value = name.value.trim()
    if (value.startsWith("【") && value.endsWith("】")) value = value.slice(1, -1).trim()
    return value
  })

  const nameIssue = computed(() => {
    const value = bareName.value
    if (!value) return ""
    if (exceedsCodePoints(value, 20)) return "签名名称不能超过 20 字"
    if (value.includes("【") || value.includes("】")) return "签名名称不得包含方括号"
    return ""
  })

  /** 计入每条计费长度的签名占用（含方括号），与 services/billing.py 的口径同源的前端演示。 */
  const billingChars = computed(() => (bareName.value && !nameIssue.value ? signDisplayLength(bareName.value) : null))

  const signAppsRead = useLatestRead()
  async function loadSignApps(signName: string): Promise<void> {
    if (!isAdmin.value) return
    const signal = signAppsRead.start()
    signAppsLoading.value = true
    signAppsError.value = false
    try {
      const apps = await listApps(signal)
      if (signal.aborted) return
      // 停用应用同样计入删除约束（服务端 NOT EXISTS 不过滤 status），这里一并列出。
      signApps.value = apps.filter((app) => {
        const configured = app.default_sign?.trim()
        if (!configured) return false
        const normalized =
          configured.startsWith("【") && configured.endsWith("】") ? configured.slice(1, -1).trim() : configured
        return normalized === signName
      })
    } catch (error) {
      if (signal.aborted || isSessionAbortError(error)) return
      signAppsError.value = true
      signApps.value = []
    } finally {
      if (!signal.aborted) signAppsLoading.value = false
    }
  }

  function openDetail(item: SmsSign): void {
    detail.value = item
    detailOpen.value = true
    signApps.value = []
    void loadSignApps(item.name)
  }

  function resetEditor(item?: SmsSign): void {
    editorGuard.invalidate()
    editingSource.value = item ?? null
    name.value = item?.name ?? ""
    editorOpen.value = true
  }

  watch(editorOpen, (open) => {
    if (!open) editorGuard.invalidate()
  })

  async function submit(): Promise<void> {
    if (saving.value) return
    if (!bareName.value) {
      ElMessage.warning("请填写签名名称")
      return
    }
    if (nameIssue.value) {
      ElMessage.warning(nameIssue.value)
      return
    }
    const isCurrent = captureCurrent()
    const token = editorGuard.begin()
    const submittedName = bareName.value
    const editingId = editingSource.value?.id ?? null
    try {
      if (editingId === null) await createSign(submittedName)
      else await updateSign(editingId, submittedName)
      if (!isCurrent()) return
      if (!editorGuard.isCurrent(token)) {
        ElMessage.success(`签名「${submittedName}」已提交，当前编辑未改动 · 本次操作已记入审计`)
        await load()
        return
      }
      ElMessage.success(
        editingId === null
          ? "签名已加入厂商审核队列 · 本次操作已记入审计"
          : "签名已重新提交厂商审核 · 本次操作已记入审计",
      )
      editorOpen.value = false
      await load()
    } catch (error) {
      if (!isCurrent() || isSessionAbortError(error)) return
      const message = errorText(error, "签名提交失败")
      if (!editorGuard.isCurrent(token)) {
        ElMessage.error(`签名「${submittedName}」提交失败：${message}`)
        return
      }
      ElMessage.error(message)
    } finally {
      editorGuard.finish(token)
    }
  }

  async function sync(item: SmsSign): Promise<void> {
    if (syncingId.value !== null) return
    const isCurrent = captureCurrent()
    syncingId.value = item.id
    try {
      await syncSign(item.id)
      if (!isCurrent()) return
      ElMessage.success("审核状态同步请求已入队，稍后可刷新列表查看结果 · 本次操作已记入审计")
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "审核状态同步失败"))
    } finally {
      syncingId.value = null
    }
  }

  function openAdopt(item: SmsSign): void {
    if (!canAdopt(item)) return
    adoptingSign.value = { ...item }
    adopting.value = false
    vendorSignId.value = ""
    adoptOpen.value = true
  }

  onSessionClearing(
    () => {
      signAppsRead.cancel()
      signAppsLoading.value = false
      signAppsError.value = false
      signApps.value = []
      detailOpen.value = false
      detail.value = null
      editorOpen.value = false
      editingSource.value = null
      name.value = ""
      adoptOpen.value = false
      adoptingSign.value = null
      vendorSignId.value = ""
      adopting.value = false
    },
    { runOnDispose: true },
  )

  async function adopt(): Promise<void> {
    if (adopting.value) return
    const item = adoptingSign.value
    const value = vendorSignId.value.trim()
    if (!item || !/^\d+$/.test(value)) {
      ElMessage.warning("请输入正整数厂商签名 ID")
      return
    }
    const parsed = Number(value)
    if (!Number.isSafeInteger(parsed) || parsed <= 0 || parsed > 2147483647) {
      ElMessage.warning("请输入正整数厂商签名 ID")
      return
    }
    const isCurrent = captureCurrent()
    adopting.value = true
    try {
      await adoptExistingSign(item.id, parsed, item.name)
      if (!isCurrent()) return
      ElMessage.success("关联已有厂商签名与审核状态查询已入队 · 本次操作已记入审计")
      if (adoptingSign.value === item) adoptOpen.value = false
      await load()
      if (!isCurrent()) return
      if (detail.value?.id === item.id) {
        detail.value = items.value.find((candidate) => candidate.id === item.id) ?? detail.value
      }
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "关联已有厂商签名失败"))
    } finally {
      if (adoptingSign.value === item) adopting.value = false
    }
  }

  // 删除在途守卫：进入即置位（confirm 之前），拦截确认框期间的重复点击。
  const removingId = ref<number | null>(null)
  async function remove(item: SmsSign): Promise<void> {
    item = { ...item }
    if (removingId.value !== null) return
    const isCurrent = captureCurrent()
    removingId.value = item.id
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认删除签名",
          body: `确认删除签名「${item.name}」？删除后不可恢复；已通过、被应用设为默认签名或已被批次引用的签名不可删除。`,
          auditNote: "删除行为与操作人将写入审计日志。",
          confirmText: "确认删除",
        }))
      )
        return
      await deleteSign(item.id)
      if (!isCurrent()) return
      ElMessage.success(deletedMessage)
      if (detail.value?.id === item.id) {
        detailOpen.value = false
        detail.value = null
      }
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "签名删除失败"))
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
    isAdmin,
    loading,
    errorMessage,
    load,
    stateFilter,
    keyword,
    stateOptions,
    filtered,
    emptyTitle,
    emptyDescription,
    canSync,
    canAdopt,
    canEdit,
    canDelete,
    saving,
    syncingId,
    removingId,
    detail,
    detailOpen,
    editorOpen,
    adoptOpen,
    adopting,
    adoptingSign,
    vendorSignId,
    editingSource,
    name,
    bareName,
    nameIssue,
    billingChars,
    signApps,
    signAppsLoading,
    signAppsError,
    openDetail,
    resetEditor,
    submit,
    sync,
    openAdopt,
    adopt,
    remove,
    editFromDetail,
  }
}
