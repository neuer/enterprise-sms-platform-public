import type { UploadRequestOptions } from "element-plus"
import { ElMessage } from "element-plus"
import { computed, reactive, ref, shallowRef, toRef, watch } from "vue"

import { ApiRequestError } from "../../api/client"
import { listSigns } from "../../api/signs"
import { listTemplates } from "../../api/templates"
import {
  downloadImportInvalidFile,
  sendWebMessage,
  uploadPhones,
  type BillingPreview,
  type Category,
  type ImportResult,
  type SendResult,
  type WebMessagePayload,
} from "../../api/webMessages"
import { useApprovedResources } from "../../composables/useApprovedResources"
import { useDebouncedEntries } from "../../composables/useDebouncedEntries"
import { usePolling } from "../../composables/usePolling"
import { isSessionAbortError, useSessionOriginGuard } from "../../composables/useSessionGenerationGuard"
import { useSendPreview } from "./useSendPreview"
import { admissionReasonOf, admissionReasonText } from "../../lib/admissionReason"
import { saveBlob } from "../../lib/download"
import { CONTENT_CODE_POINT_MAX, exceedsCodePoints } from "../../lib/codePoints"
import { errorText } from "../../lib/error"
import { newIdempotencyKey } from "../../lib/idempotency"
import { PHONE_RE } from "../../lib/phone"
import { renderPreview, splitPreviewParts } from "../../lib/templatePreview"
import { formatDateTime, toApiDateTime } from "../../lib/time"

// 与服务端 web_messages.py 的 50_000 上限同口径；客户端只提前提示，服务端仍为权威裁决（规则 40 上界）。
const MAX_RECIPIENTS_PER_BATCH = 50_000

// ── 号码解析：共享 useDebouncedEntries 单点（#596 模式）——≤2000 字的小文本同步解析，
// 校验提示与计数即时反馈不变；更大粘贴（可能数万行）300ms 防抖，避免逐键全量 split/Set 阻塞输入。 ──
function parseMobiles(text: string): string[] {
  return text
    .split(/[\s,，;；]+/)
    .map((value) => value.trim())
    .filter(Boolean)
}

/**
 * 人工发送草稿：表单、号码解析与导入、校验、幂等键轮换、提交与会话清空。
 * 工厂函数每次调用新建状态；号码明文只存在于本次调用返回的组件级 ref 中，不进入任何持久层。
 */
export function useSendDraft() {
  const captureOrigin = useSessionOriginGuard()
  const form = reactive({
    category: "notice" as Category,
    source: "paste" as "paste" | "import",
    contentMode: "content" as "content" | "template",
    mobilesText: "",
    content: "",
    templateId: "",
    templateParamsText: "",
    signName: "",
    scheduleEnabled: false,
    scheduledAt: "",
    isTest: false,
    consentConfirmed: false,
    remark: "",
  })

  const imported = ref<ImportResult | null>(null)
  const consumedImportId = ref<string | null>(null)
  const consumedImportNotice = ref("")
  let invalidDownloadGeneration = 0
  let invalidDownloadAbort: AbortController | null = null
  const nowMs = ref(Date.now())
  const importState = ref<"idle" | "parsing" | "ready" | "failed">("idle")
  const importFilename = ref("")
  const importError = ref("")
  const preview = ref<BillingPreview | null>(null)
  const busy = ref(false)
  let requestGeneration = 0
  let draftRevision = 0
  let disposed = false
  let uploadAbort: AbortController | null = null
  const submittedSummary = ref("")
  const errorMessage = ref("")
  // 准入 503（DEPENDENCY_UNAVAILABLE）时展示通往运维中心队列页签的出口。
  const errorAdmission = ref(false)
  const sendResult = ref<SendResult | null>(null)
  // 只在本组件内保留原提交快照；传输结果未知时人工重试不能重新组包。
  const submissionAttempt = shallowRef<{ payload: WebMessagePayload; generation: number } | null>(null)
  const submissionPhase = computed(() => {
    if (sendResult.value) return "accepted"
    if (!submissionAttempt.value) return "editing"
    return busy.value && submissionAttempt.value.generation === requestGeneration ? "submitting" : "response-unknown"
  })
  const idempotencyKey = ref(newIdempotencyKey())
  const {
    items: templates,
    approved: approvedTemplates,
    load: loadTemplates,
  } = useApprovedResources(listTemplates, (error) => {
    errorMessage.value = errorText(error, "模板列表加载失败")
  })
  const templateParams = ref<string[]>([])
  // 签名是辅助加载：失败不阻断发送，但必须可见，否则用户只看到空下拉而不知原因。
  const { approved: approvedSigns, load: loadSigns } = useApprovedResources(listSigns, () => {
    ElMessage.warning("签名列表加载失败，可刷新页面重试；不指定签名时使用应用默认签名")
  })
  const testSendMax = ref<number | null>(null)
  const selectedTemplate = computed(() => templates.value.find((item) => item.id === Number(form.templateId)) || null)
  const renderedTemplate = computed(() => renderPreview(selectedTemplate.value?.content ?? "", templateParams.value))
  const renderedTemplateParts = computed(() =>
    splitPreviewParts(selectedTemplate.value?.content ?? "", templateParams.value),
  )

  const {
    entries: pastedMobiles,
    pending: parsingMobiles,
    flush: flushMobilesParse,
  } = useDebouncedEntries(toRef(form, "mobilesText"), {
    parse: parseMobiles,
  })

  // 与服务端一致的 ^1\d{10}$（lib/phone 单点）；提交前即时暴露格式错误，避免整单被 400 拒绝却只看到笼统提示。
  const invalidMobiles = computed(() => pastedMobiles.value.filter((value) => !PHONE_RE.test(value)))
  const dedupedCount = computed(() => new Set(pastedMobiles.value).size)
  const duplicateCount = computed(() => pastedMobiles.value.length - dedupedCount.value)

  const recipientCount = computed(() =>
    form.source === "import" ? (imported.value?.valid ?? 0) : pastedMobiles.value.length,
  )

  // 预检受众口径：导入取预检后有效数，粘贴取客户端去重后数量，与服务端批内去重对齐；
  // 黑名单与频控剔除只有服务端受理时可判定，预检不做虚假精确。
  const previewCount = computed(() => (form.source === "import" ? recipientCount.value : dedupedCount.value))

  const contentTooLong = computed(
    () => form.contentMode === "content" && exceedsCodePoints(form.content, CONTENT_CODE_POINT_MAX),
  )
  const templateParamsTooLong = computed(() => {
    const specs = selectedTemplate.value?.var_specs ?? []
    return templateParams.value.some((value, index) => {
      const spec = specs.find((item) => item.pos === index + 1)
      return spec !== undefined && exceedsCodePoints(value ?? "", spec.max_len)
    })
  })
  const contentReady = computed(() =>
    form.contentMode === "content"
      ? form.content.trim().length > 0 && !contentTooLong.value
      : Number(form.templateId) > 0 && !templateParamsTooLong.value,
  )

  const testLimitExceeded = computed(
    () => form.isTest && testSendMax.value !== null && recipientCount.value > testSendMax.value,
  )

  const recipientLimitExceeded = computed(() => recipientCount.value > MAX_RECIPIENTS_PER_BATCH)

  const importExpiry = computed(() =>
    form.source === "import" && importState.value === "ready" && imported.value
      ? Date.parse(imported.value.expires_at)
      : null,
  )
  const importExpired = computed(() => importExpiry.value !== null && importExpiry.value <= nowMs.value)
  const recipientsReady = computed(
    () =>
      recipientCount.value > 0 &&
      !recipientLimitExceeded.value &&
      !testLimitExceeded.value &&
      (form.source === "paste"
        ? invalidMobiles.value.length === 0
        : importState.value === "ready" && !importExpired.value),
  )

  // 定时必须落在未来时刻；过期时间提交只会被服务端拒绝，提前禁用并提示。
  const scheduleInPast = computed(
    () =>
      form.scheduleEnabled &&
      !!form.scheduledAt &&
      Number.isFinite(Date.parse(form.scheduledAt)) &&
      Date.parse(form.scheduledAt) <= nowMs.value,
  )

  const sendDisabled = computed(
    () =>
      busy.value ||
      (!submissionAttempt.value &&
        (!recipientsReady.value ||
          !contentReady.value ||
          previewRejected.value ||
          (form.category === "market" && !form.consentConfirmed) ||
          scheduleInPast.value ||
          contentTooLong.value ||
          templateParamsTooLong.value ||
          (form.source === "import" &&
            consumedImportId.value !== null &&
            imported.value?.import_id === consumedImportId.value) ||
          (form.scheduleEnabled && (!form.scheduledAt || !Number.isFinite(Date.parse(form.scheduledAt)))))),
  )
  const scheduledAtValue = computed(() => (form.scheduleEnabled && form.scheduledAt ? form.scheduledAt : ""))

  const removedDuplicate = computed(() =>
    form.source === "import" ? (imported.value?.duplicate ?? 0) : duplicateCount.value,
  )
  const removedBlacklist = computed(() => (form.source === "import" ? (imported.value?.blacklisted ?? 0) : null))

  function contentPayload() {
    if (form.contentMode === "content") return { content: form.content }
    return {
      template_id: Number(form.templateId),
      template_params: templateParams.value.map((value) => value.trim()),
    }
  }

  const {
    previewLoading,
    previewError,
    previewRejected,
    previewStale,
    finalParts,
    riskLines,
    abortPreview,
    clearPreviewTimer,
    retryPreview,
  } = useSendPreview({
    form,
    preview,
    contentPayload,
    previewCount,
    recipientsReady: computed(() => recipientsReady.value && (form.source !== "paste" || !parsingMobiles.value)),
    contentReady,
    renderedTemplate,
    scheduledAtValue,
    isDisposed: () => disposed,
  })

  // 表单任何实质变更（含号码文本、模板参数按下标原地编辑、导入包切换）都作废上一受理结果并轮换幂等键；
  // 多源逐项浅比较，不再对 mobilesText 等大字段做全量 JSON 序列化。
  let applyingConsumedReset = false
  watch(
    [
      () => form.category,
      () => form.source,
      () => form.contentMode,
      () => form.mobilesText,
      () => form.content,
      () => form.templateId,
      () => form.signName,
      () => form.scheduleEnabled,
      () => form.scheduledAt,
      () => form.isTest,
      () => form.consentConfirmed,
      () => form.remark,
      () => imported.value?.import_id ?? null,
      // 模板参数经 v-model 按下标原地修改，需按值比较；数组极小（占位符个数），序列化开销可忽略。
      () => JSON.stringify(templateParams.value),
    ],
    () => {
      if (applyingConsumedReset) return
      if (submissionPhase.value === "response-unknown") {
        errorMessage.value = "草稿已修改，将作为新请求提交；原请求的受理结果仍未确认，修改不会撤销它。"
      }
      submissionAttempt.value = null
      const currentImportId = imported.value?.import_id ?? null
      if (consumedImportId.value && currentImportId === consumedImportId.value) {
        applyingConsumedReset = true
        imported.value = null
        importState.value = "idle"
        importFilename.value = ""
        importError.value = ""
        consumedImportNotice.value = "此导入包已用于已有批次，请重新上传后发送新批次"
        consumedImportId.value = null
        applyingConsumedReset = false
      }
      draftRevision += 1
      idempotencyKey.value = newIdempotencyKey()
      sendResult.value = null
      submittedSummary.value = ""
    },
    { flush: "sync" },
  )

  watch(
    () => form.isTest,
    (enabled) => {
      // 测试发送与定时互斥（服务端同样拒绝组合），勾选时清除已选时间。
      if (enabled) {
        form.scheduleEnabled = false
        form.scheduledAt = ""
      }
    },
  )

  watch(
    () => form.scheduleEnabled,
    (enabled) => {
      if (!enabled) form.scheduledAt = ""
    },
  )

  /** 选择模板并按占位符个数清空参数。 */
  function selectTemplate(value: string | number): void {
    if (busy.value || disposed) return
    form.templateId = String(value)
    const template = templates.value.find((item) => item.id === Number(value))
    templateParams.value = template?.var_specs.map(() => "") || []
  }

  function cancelInvalidDownload(): void {
    invalidDownloadGeneration += 1
    invalidDownloadAbort?.abort()
    invalidDownloadAbort = null
  }

  /** 下载导入剔除清单（只含掩码与原因）；迟到响应必须仍属于快照中的导入包。 */
  async function downloadInvalidFile(): Promise<void> {
    const current = imported.value
    nowMs.value = Date.now()
    if (!current?.invalid_download_url || !current.import_id || importExpired.value) return
    const isCurrent = captureOrigin()
    const snapshotId = current.import_id
    const snapshotUrl = current.invalid_download_url
    const generation = ++invalidDownloadGeneration
    invalidDownloadAbort?.abort()
    const controller = new AbortController()
    invalidDownloadAbort = controller
    const stillCurrent = () =>
      !disposed &&
      isCurrent() &&
      generation === invalidDownloadGeneration &&
      !controller.signal.aborted &&
      imported.value?.import_id === snapshotId
    try {
      const blob = await downloadImportInvalidFile(snapshotUrl, controller.signal)
      if (!stillCurrent()) return
      saveBlob(blob, `sms-import-${snapshotId}-invalid.csv`)
    } catch (error) {
      if (!stillCurrent() || isSessionAbortError(error)) return
      errorMessage.value = errorText(error, "剔除清单下载失败")
    }
  }

  function resetFeedback(): void {
    errorMessage.value = ""
    errorAdmission.value = false
  }

  /** 切换消息类别；切回通知时撤销营销同意勾选。 */
  function chooseCategory(category: Category): void {
    if (busy.value || disposed) return
    form.category = category
    if (category === "notice") form.consentConfirmed = false
    resetFeedback()
  }

  /** 粘贴号码去重并回写文本。 */
  function removeDuplicates(): void {
    if (busy.value || disposed) return
    flushMobilesParse()
    const deduped = [...new Set(pastedMobiles.value)]
    form.mobilesText = deduped.join("\n")
    // 与新文本保持同步（元素已去分隔符，与重解析结果一致），统计即时更新，不等防抖窗口
    pastedMobiles.value = deduped
  }

  /** 丢弃导入结果，回到待上传状态。 */
  function resetImport(): void {
    if (busy.value || disposed) return
    cancelInvalidDownload()
    imported.value = null
    importState.value = "idle"
    importFilename.value = ""
    importError.value = ""
    consumedImportId.value = null
    consumedImportNotice.value = ""
  }

  /** 上传号码文件并由服务端解析；代际守卫丢弃被取代的迟到结果。 */
  async function handleUpload(options: UploadRequestOptions): Promise<void> {
    if (busy.value || disposed) return
    const isCurrent = captureOrigin()
    const generation = ++requestGeneration
    cancelInvalidDownload()
    consumedImportId.value = null
    consumedImportNotice.value = ""
    uploadAbort?.abort()
    const controller = new AbortController()
    uploadAbort = controller
    resetFeedback()
    importState.value = "parsing"
    importFilename.value = options.file.name
    importError.value = ""
    busy.value = true
    try {
      const result = await uploadPhones(options.file, controller.signal)
      if (disposed || generation !== requestGeneration || controller.signal.aborted || !isCurrent()) return
      imported.value = result
      importState.value = "ready"
      form.source = "import"
      options.onSuccess(imported.value)
    } catch (error) {
      if (
        disposed ||
        generation !== requestGeneration ||
        controller.signal.aborted ||
        !isCurrent() ||
        isSessionAbortError(error)
      ) {
        if (!disposed && generation === requestGeneration) {
          importState.value = "idle"
          importFilename.value = ""
        }
        return
      }
      imported.value = null
      importState.value = "failed"
      importError.value = errorText(error, "号码文件解析失败")
    } finally {
      if (!disposed && generation === requestGeneration) busy.value = false
    }
  }

  /** 提交发送：组包携带当前幂等键，代际与草稿修订号守卫丢弃过期响应。 */
  async function submit(): Promise<void> {
    if (busy.value || disposed) return
    const retry = submissionAttempt.value
    // 大文本粘贴后 300ms 防抖窗口内也可能点击提交：先落盘最新解析，再做禁用校验与组包。
    flushMobilesParse()
    // 即使定时器在后台被暂停，首次提交也须按当前时间检查。原请求确认沿用冻结快照。
    nowMs.value = Date.now()
    if (!retry && scheduleInPast.value) {
      errorMessage.value = "定时时间早于当前时刻；请选择未来的发送时间，或取消定时立即发送。"
      return
    }
    if (
      !retry &&
      ((form.contentMode === "content" && exceedsCodePoints(form.content, CONTENT_CODE_POINT_MAX)) ||
        templateParamsTooLong.value)
    ) {
      errorMessage.value = "内容超过字符上限，未发送"
      return
    }
    if (form.source === "import" && consumedImportId.value && imported.value?.import_id === consumedImportId.value) {
      consumedImportNotice.value = "此导入包已用于已有批次，请重新上传后发送新批次"
      return
    }
    if (sendDisabled.value || disposed) return
    const isCurrent = captureOrigin()
    const generation = ++requestGeneration
    const revision = draftRevision
    resetFeedback()
    busy.value = true
    const payload: WebMessagePayload = retry?.payload ?? {
      category: form.category,
      biz_id: idempotencyKey.value,
      ...contentPayload(),
      sign_name: form.signName || undefined,
      scheduled_at: scheduledAtValue.value ? toApiDateTime(new Date(scheduledAtValue.value)) : undefined,
      is_test: form.isTest,
      consent_confirmed: form.consentConfirmed,
      remark: form.remark || undefined,
    }
    if (!retry) {
      if (form.source === "import" && imported.value) payload.import_id = imported.value.import_id
      else payload.mobiles = [...pastedMobiles.value]
    }
    submissionAttempt.value = { payload, generation }
    try {
      const result = await sendWebMessage(payload)
      if (disposed || generation !== requestGeneration || revision !== draftRevision || !isCurrent()) return
      sendResult.value = result
      submissionAttempt.value = null
      if (payload.import_id && imported.value?.import_id === payload.import_id) {
        consumedImportId.value = payload.import_id
      }
      const scheduleText = result.scheduled_at ? formatDateTime(result.scheduled_at) : "立即受理"
      submittedSummary.value = result.idempotent
        ? `历史批次 · ${scheduleText}`
        : `${payload.category === "market" ? "营销短信" : "通知短信"} · ${payload.import_id ? "文件导入" : "手工粘贴"} · ${scheduleText}`
    } catch (error) {
      if (
        disposed ||
        generation !== requestGeneration ||
        revision !== draftRevision ||
        !isCurrent() ||
        isSessionAbortError(error)
      )
        return
      // 只有首次请求的明确业务拒绝能证明未受理；未知请求的后续错误不能撤销原事实。
      const rejected =
        !retry && error instanceof ApiRequestError && error.status >= 400 && error.status < 500 && error.status !== 408
      if (rejected) submissionAttempt.value = null
      // 准入 503 附 reason 时给出中文解释与运维中心出口；未知 reason 回退通用文案不吞诊断。
      if (error instanceof ApiRequestError && error.status === 503) {
        const reason = error.code === "DEPENDENCY_UNAVAILABLE" ? admissionReasonOf(error) : null
        const text = reason ? admissionReasonText(reason) : null
        errorAdmission.value = true
        errorMessage.value = text ? `发送通道暂时不可用：${text}` : errorText(error, "发送受理失败")
      } else {
        errorMessage.value = errorText(error, "发送受理失败")
      }
      if (!rejected) {
        const diagnostic = errorAdmission.value ? ` ${errorMessage.value}` : ""
        errorMessage.value = `受理结果尚未确认。可重试确认原请求；修改草稿会建立新请求，不会撤销原请求。${diagnostic}`
      }
    } finally {
      if (!disposed && generation === requestGeneration) busy.value = false
    }
  }

  /** 清空草稿准备下一批，并轮换幂等键。 */
  function resetForAnother(): void {
    if (busy.value || disposed) return
    submissionAttempt.value = null
    form.mobilesText = ""
    form.content = ""
    form.templateId = ""
    templateParams.value = []
    form.signName = ""
    form.scheduleEnabled = false
    form.scheduledAt = ""
    form.isTest = false
    form.consentConfirmed = false
    form.remark = ""
    consumedImportId.value = null
    consumedImportNotice.value = ""
    resetImport()
    sendResult.value = null
    preview.value = null
    idempotencyKey.value = newIdempotencyKey()
  }

  /** 会话清空或卸载时作废在途请求并清空全部易失草稿。 */
  function clearSessionDraft(): void {
    requestGeneration += 1
    clearPreviewTimer()
    abortUpload()
    abortPreview()
    cancelInvalidDownload()
    consumedImportId.value = null
    consumedImportNotice.value = ""
    busy.value = false
    resetForAnother()
    errorMessage.value = ""
    submittedSummary.value = ""
  }

  function isDisposed(): boolean {
    return disposed
  }

  function markDisposed(): void {
    disposed = true
    submissionAttempt.value = null
    cancelInvalidDownload()
    consumedImportId.value = null
  }

  const draftClock = usePolling(
    () => {
      nowMs.value = Date.now()
      return false
    },
    {
      intervalMs: 1000,
      immediate: true,
      enabled: () =>
        (form.scheduleEnabled && !!form.scheduledAt && Number.isFinite(Date.parse(form.scheduledAt))) ||
        (importExpiry.value !== null && importExpiry.value > nowMs.value),
    },
  )
  draftClock.start()

  function abortUpload(): void {
    uploadAbort?.abort()
    uploadAbort = null
  }

  return {
    form,
    imported,
    consumedImportNotice,
    contentTooLong,
    templateParamsTooLong,
    importState,
    importExpired,
    importFilename,
    importError,
    preview,
    previewLoading,
    previewError,
    previewStale,
    retryPreview,
    busy,
    submissionPhase,
    submittedSummary,
    errorMessage,
    errorAdmission,
    sendResult,
    idempotencyKey,
    templates,
    approvedTemplates,
    loadTemplates,
    templateParams,
    approvedSigns,
    loadSigns,
    testSendMax,
    selectedTemplate,
    renderedTemplateParts,
    pastedMobiles,
    invalidMobiles,
    dedupedCount,
    duplicateCount,
    recipientCount,
    previewCount,
    testLimitExceeded,
    recipientLimitExceeded,
    scheduleInPast,
    sendDisabled,
    removedDuplicate,
    removedBlacklist,
    finalParts,
    riskLines,
    selectTemplate,
    downloadInvalidFile,
    chooseCategory,
    removeDuplicates,
    resetImport,
    handleUpload,
    submit,
    resetForAnother,
    clearSessionDraft,
    isDisposed,
    markDisposed,
    abortUpload,
    abortPreview,
    clearPreviewTimer,
  }
}
