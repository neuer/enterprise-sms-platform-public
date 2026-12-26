import { ElMessage } from "element-plus"
import { ref, shallowRef, watch, type Ref, type VNode } from "vue"

import type { AdminOperation } from "../../api/adminStepUp"
import {
  createApp,
  disableApp,
  getApp,
  listApps,
  revokeOldAppKey,
  rotateAppKey,
  rotateCallbackSecret,
  updateApp,
  type AppPayload,
  type AppWriteAuthorization,
  type ManagedApp,
} from "../../api/apps"
import { useAdminStepUp } from "../../composables/useAdminStepUp"
import { useLatestRead } from "../../composables/useLatestRead"
import {
  isSessionAbortError,
  onSessionClearing,
  useSessionOriginGuard,
} from "../../composables/useSessionGenerationGuard"
import { oldKeyGrace, showRotationHint } from "../../lib/appDisplay"
import { copyText } from "../../lib/clipboard"
import { useConfirmActions } from "../../lib/confirm"
import { errorText } from "../../lib/error"
import { formatDateTime } from "../../lib/time"
import { useAppDailyUsage } from "./useAppDailyUsage"

export type SecretOperation = "create-app" | "rotate-api-key" | "rotate-callback-secret"

export interface AppManagementOptions {
  drawerOpen: Ref<boolean>
  keyGraceHours: Ref<number | null>
  buildDisableConsequenceBody: () => VNode
}

/** 应用管理状态与写操作：承载应用列表、一次性密钥弹窗、管理员二次认证与全部受控写操作。 */
export function useAppManagement(options: AppManagementOptions) {
  const { drawerOpen, keyGraceHours, buildDisableConsequenceBody } = options
  const { confirmAuditedAction } = useConfirmActions()
  const captureOrigin = useSessionOriginGuard()
  const adminStepUp = useAdminStepUp()
  const { usageUnavailable, consumedOf, rateOf, loadDailyUsage } = useAppDailyUsage()
  const listRead = useLatestRead()

  const items = ref<ManagedApp[]>([])
  // 列表和详情共用一个到期计时器。只在剩余小时数变化时重算，不轮询接口。
  const graceHours = shallowRef(new Map<number, number>())
  watch(items, (apps, _, onCleanup) => {
    let timer: number | undefined
    function refreshGrace() {
      const now = Date.now()
      const hours = new Map<number, number>()
      let nextMs = Infinity
      for (const app of apps) {
        const grace = oldKeyGrace(app, now)
        if (!grace) continue
        hours.set(app.id, grace.hours)
        nextMs = Math.min(nextMs, grace.nextMs)
      }
      graceHours.value = hours
      if (hours.size) timer = window.setTimeout(refreshGrace, nextMs)
    }
    refreshGrace()
    onCleanup(() => window.clearTimeout(timer))
  })
  const loading = ref(false)
  const saving = ref(false)
  const errorMessage = ref("")
  const secretOpen = ref(false)
  const secretTitle = ref("")
  const secretValue = ref("")
  const secretHint = ref("")
  const secretOperation = ref<SecretOperation | null>(null)
  const rotatingKeyId = ref<number | null>(null)
  const rotatingCallbackId = ref<number | null>(null)
  // 行级动作在途守卫：进入即置位（confirm 之前），拦截确认框期间的重复点击。
  const revokingKeyId = ref<number | null>(null)
  const statusBusyId = ref<number | null>(null)

  async function load(): Promise<void> {
    const signal = listRead.start()
    loading.value = true
    errorMessage.value = ""
    try {
      const result = await listApps(signal)
      if (!signal.aborted) items.value = result
    } catch (error) {
      if (!signal.aborted && !isSessionAbortError(error)) errorMessage.value = errorText(error, "应用列表加载失败")
    } finally {
      if (!signal.aborted) loading.value = false
    }
  }

  function reveal(title: string, value: string, hint = "请立即保存；关闭后平台不会再次展示。"): void {
    secretTitle.value = title
    secretValue.value = value
    secretHint.value = hint
    secretOpen.value = true
  }

  function clearSecret(): void {
    secretTitle.value = ""
    secretValue.value = ""
    secretHint.value = ""
    secretOperation.value = null
    rotatingKeyId.value = null
    rotatingCallbackId.value = null
  }

  function closeSecret(): void {
    clearSecret()
    secretOpen.value = false
  }

  function beforeSecretClose(done: () => void): void {
    clearSecret()
    done()
  }

  async function copySecret(): Promise<void> {
    if (!secretValue.value) return
    if (await copyText(secretValue.value)) {
      ElMessage.success("已复制到剪贴板")
    } else {
      ElMessage.error("复制失败，请手动选择文本复制")
    }
  }

  /** 捕获目标与版本，取消或会话切换后不显示迟到凭据。 */
  async function authorizedAppWrite<T>(
    item: Pick<ManagedApp, "id" | "updated_at">,
    operation: AdminOperation,
    label: string,
    action: (authorization: AppWriteAuthorization) => Promise<T>,
    config?: AppPayload,
  ): Promise<T | undefined> {
    const expectedUpdatedAt = item.updated_at
    const isCurrent = captureOrigin()
    const result = await adminStepUp.run(
      {
        operation,
        target_id: String(item.id),
        parameters: { expected_updated_at: expectedUpdatedAt, ...(config ? { config } : {}) },
      },
      label,
      (token) => action({ token, expectedUpdatedAt }),
    )
    return isCurrent() ? result : undefined
  }

  watch(drawerOpen, (open) => {
    if (!open && saving.value && adminStepUp.state.open) adminStepUp.cancel()
  })

  async function save(body: AppPayload, name: string, targetId: number | null, revision: string | null): Promise<void> {
    const creating = targetId === null
    if (saving.value || (creating && secretOperation.value !== null)) return
    const snapshot = JSON.parse(JSON.stringify(body)) as AppPayload
    delete snapshot.name
    if (creating) delete snapshot.status
    if (creating) secretOperation.value = "create-app"
    const isCurrent = captureOrigin()
    let secretRevealed = false
    saving.value = true
    try {
      if (creating) {
        const config = { ...snapshot, name }
        const result = await adminStepUp.run(
          {
            operation: "app_create",
            target_id: "new",
            parameters: { config },
          },
          `创建应用「${name}」`,
          (token) => createApp(config, token),
        )
        if (!result || !isCurrent()) return
        const credentials = result.callback_secret
          ? `API Key: ${result.api_key}\nCallback Secret: ${result.callback_secret}`
          : result.api_key
        secretRevealed = true
        reveal(
          "应用凭据（仅展示一次）",
          credentials,
          `应用「${name}」的凭据仅展示一次，请立即复制并安全保存；关闭后平台不会再次展示。`,
        )
      } else {
        if (!revision) throw new Error("应用版本缺失，请刷新后重新编辑")
        const result = await authorizedAppWrite(
          { id: targetId, updated_at: revision },
          "app_update",
          `更新应用「${name}」配置`,
          (authorization) => updateApp(targetId, snapshot, authorization),
          snapshot,
        )
        if (!result || !isCurrent()) return
        ElMessage.success("应用配置已更新 · 本次操作已记入审计")
      }
      drawerOpen.value = false
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "应用保存失败"))
    } finally {
      saving.value = false
      if (creating && !secretRevealed) clearSecret()
    }
  }

  async function rotateKey(item: ManagedApp): Promise<void> {
    item = { ...item }
    if (secretOperation.value !== null) return
    const isCurrent = captureOrigin()
    secretOperation.value = "rotate-api-key"
    rotatingKeyId.value = item.id
    let secretRevealed = false
    try {
      const graceHint = showRotationHint(item)
        ? "停用时已吊销的 Key 无法恢复。"
        : keyGraceHours.value === null
          ? "旧 Key 将进入当前配置的宽限期。"
          : `旧 Key 将进入 ${keyGraceHours.value} 小时宽限期。`
      if (
        !(await confirmAuditedAction({
          title: "确认轮换 API Key",
          body: `将为 ${item.name} 生成新的 API Key。新 Key 仅展示一次，${graceHint}请确认已准备好立即复制并安全保存。`,
          auditNote: "轮换行为与操作人将写入审计日志。",
          confirmText: "确认轮换",
        }))
      )
        return
      const result = await authorizedAppWrite(
        item,
        "app_rotate_key",
        `为「${item.name}」轮换 API Key`,
        (authorization) => rotateAppKey(item.id, authorization),
      )
      if (!result || !isCurrent()) return
      secretRevealed = true
      reveal(
        "这是当前最终 API Key（仅展示一次）",
        result.api_key,
        showRotationHint(item)
          ? "请立即复制并安全保存新 Key。停用时已吊销的 Key 无法恢复。"
          : `请立即复制并安全保存，确认保存后再关闭。旧 Key 宽限期至 ${formatDateTime(result.old_key_expires_at)}`,
      )
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "API Key 轮换失败"))
    } finally {
      if (!secretRevealed) clearSecret()
    }
  }

  async function revokeKey(item: ManagedApp): Promise<void> {
    item = { ...item }
    if (!item.old_key_prefix || !item.old_key_expires_at || revokingKeyId.value !== null) return
    const isCurrent = captureOrigin()
    const canRevoke = () => {
      if (!isCurrent()) return false
      if (oldKeyGrace(item)) return true
      ElMessage.info("旧 Key 已到原定失效时间，未提交作废请求")
      return false
    }
    if (!canRevoke()) return
    revokingKeyId.value = item.id
    try {
      if (
        !(await confirmAuditedAction({
          title: "立即作废旧 Key？",
          body: `旧 Key ${item.old_key_prefix}•••• 原定 ${formatDateTime(item.old_key_expires_at)} 到期，作废后立即失效；仍使用旧 Key 的调用方将收到 401。`,
          auditNote: "作废行为与操作人将写入审计日志。",
          confirmText: "确认作废",
        }))
      )
        return
      if (!canRevoke()) return
      const completed = await authorizedAppWrite(
        item,
        "app_revoke_old_key",
        `为「${item.name}」作废旧 Key`,
        async (authorization) => {
          if (!canRevoke()) return false
          await revokeOldAppKey(item.id, authorization)
          return true
        },
      )
      if (!completed || !isCurrent()) return
      ElMessage.success("旧 API Key 已作废 · 本次操作已记入审计")
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "作废失败"))
    } finally {
      revokingKeyId.value = null
    }
  }

  async function rotateCallback(item: ManagedApp): Promise<void> {
    item = { ...item }
    if (secretOperation.value !== null) return
    const isCurrent = captureOrigin()
    secretOperation.value = "rotate-callback-secret"
    rotatingCallbackId.value = item.id
    let secretRevealed = false
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认轮换回调密钥",
          body: `将为 ${item.name} 生成新的回调密钥，已部署的旧密钥立即失效。新密钥仅展示一次，请确认已准备好立即复制并安全保存。`,
          auditNote: "轮换行为与操作人将写入审计日志。",
          confirmText: "确认轮换",
        }))
      )
        return
      const result = await authorizedAppWrite(
        item,
        "app_rotate_callback_secret",
        `为「${item.name}」轮换回调密钥`,
        (authorization) => rotateCallbackSecret(item.id, authorization),
      )
      if (!result || !isCurrent()) return
      secretRevealed = true
      reveal("新回调密钥（仅展示一次）", result.callback_secret)
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "回调密钥轮换失败"))
    } finally {
      if (!secretRevealed) clearSecret()
    }
  }

  async function disable(item: ManagedApp): Promise<void> {
    item = { ...item }
    if (statusBusyId.value !== null) return
    const isCurrent = captureOrigin()
    statusBusyId.value = item.id
    try {
      if (
        !(await confirmAuditedAction({
          title: `停用应用 ${item.name}？`,
          body: buildDisableConsequenceBody(),
          auditNote: "操作记审计（app_disable）· 操作人写入审计主体",
          confirmText: "确认停用",
        }))
      )
        return
      const completed = await authorizedAppWrite(
        item,
        "app_disable",
        `为「${item.name}」停用应用`,
        async (authorization) => {
          await disableApp(item.id, authorization)
          return true
        },
      )
      if (!completed || !isCurrent()) return
      ElMessage.success(`应用 ${item.name} 已停用 · 本次操作已记入审计`)
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "停用失败"))
    } finally {
      statusBusyId.value = null
    }
  }

  /** 启用不再从列表行拼全字段 PUT：先取权威配置再仅改 status，消除字段漂移写坏配置的风险。 */
  async function enable(item: ManagedApp): Promise<void> {
    item = { ...item }
    if (statusBusyId.value !== null) return
    statusBusyId.value = item.id
    const isCurrent = captureOrigin()
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认启用",
          body: `启用应用 ${item.name}？停用时已吊销的 Key 无法恢复，启用后请轮换 Key。`,
          auditNote: "启用行为与操作人将写入审计日志。",
          confirmText: "确认启用",
          danger: false,
        }))
      )
        return
      const current = await getApp(item.id)
      if (!isCurrent()) return
      const config: AppPayload = {
        dept: current.dept,
        allowed_categories: current.allowed_categories,
        default_sign: current.default_sign,
        daily_quota: current.daily_quota,
        rate_limit_per_min: current.rate_limit_per_min,
        recipient_limit_per_min: current.recipient_limit_per_min,
        segment_limit_per_min: current.segment_limit_per_min,
        max_in_flight_chunks: current.max_in_flight_chunks,
        blacklist_check: current.blacklist_check,
        freq_override: current.freq_override,
        allowed_ips: current.allowed_ips,
        ip_allowlist_exempt_until: current.ip_allowlist_exempt_until,
        unlimited_quota_exempt_until: current.unlimited_quota_exempt_until,
        admission_exempt_note: current.admission_exempt_note,
        callback_url: current.callback_url,
        callback_report_enabled: current.callback_report_enabled,
        status: 1,
      }
      const result = await authorizedAppWrite(
        current,
        "app_update",
        `启用应用「${item.name}」`,
        (authorization) => updateApp(item.id, config, authorization),
        config,
      )
      if (!result || !isCurrent()) return
      ElMessage.success(`应用 ${item.name} 已启用，请轮换 Key 后再接入 · 本次操作已记入审计`)
      await load()
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "启用失败"))
    } finally {
      statusBusyId.value = null
    }
  }

  onSessionClearing(
    () => {
      listRead.cancel()
      loading.value = false
      saving.value = false
      revokingKeyId.value = null
      statusBusyId.value = null
      drawerOpen.value = false
      closeSecret()
      items.value = []
      errorMessage.value = ""
    },
    { runOnDispose: true },
  )

  return {
    adminStepUp,
    items,
    graceHours,
    loading,
    saving,
    errorMessage,
    secretOpen,
    secretTitle,
    secretValue,
    secretHint,
    secretOperation,
    rotatingKeyId,
    rotatingCallbackId,
    revokingKeyId,
    statusBusyId,
    usageUnavailable,
    consumedOf,
    rateOf,
    load,
    loadDailyUsage,
    clearSecret,
    closeSecret,
    beforeSecretClose,
    copySecret,
    save,
    rotateKey,
    revokeKey,
    rotateCallback,
    disable,
    enable,
  }
}
