<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { useRouter } from "vue-router"

import CodePointInput from "../components/CodePointInput.vue"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import SendPrecheckCards from "../components/SendPrecheckCards.vue"
import SendResultCard from "../components/SendResultCard.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { onSessionClearing } from "../composables/useSessionGenerationGuard"
import { copyText } from "../lib/clipboard"
import { codePointLength } from "../lib/codePoints"
import { formatNumber } from "../lib/format"
import ScheduleDateTimePicker from "../components/ScheduleDateTimePicker.vue"
import { useSessionStore } from "../stores/session"
import { useSendDraft } from "./send/useSendDraft"

const router = useRouter()
const session = useSessionStore()

const {
  form,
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
  hasDraftEdits,
  templates,
  templatesLoading,
  templatesUnavailable,
  templateLoadError,
  approvedTemplates,
  loadTemplates,
  templateParams,
  approvedSigns,
  signsLoading,
  signsUnavailable,
  loadSigns,
  selectedTemplate,
  renderedTemplateParts,
  pastedMobiles,
  invalidMobiles,
  dedupedCount,
  duplicateCount,
  recipientCount,
  previewCount,
  recipientLimitExceeded,
  scheduleInvalid,
  scheduleInPast,
  sendDisabled,
  finalParts,
  riskLines,
  selectTemplate,
  removeDuplicates,
  submit: submitDraft,
  resetForAnother,
  clearSessionDraft,
  isDisposed,
  markDisposed,
  abortPreview,
  clearPreviewTimer,
} = useSendDraft()
const bodyInput = ref<InstanceType<typeof CodePointInput> | null>(null)
const paramInputs = ref<InstanceType<typeof CodePointInput>[]>([])
const inputRejected = computed(() => bodyInput.value?.exceeded || paramInputs.value.some((input) => input.exceeded))
const hasBlankParams = computed(
  () => form.contentMode === "template" && templateParams.value.some((value) => !value.trim()),
)

/** 超限输入未写入模型，不能误将保留的旧内容当作新草稿提交。 */
async function submit(): Promise<void> {
  if (!inputRejected.value) await submitDraft()
}

const copied = ref(false)
let copiedTimer: number | undefined

// 手机单列时确认栏排在三步表单之后；确认栏进入视口前以吸底条提示号码与计费条，并一键滚到确认栏。
const isMobile = useMobileLayout()
const rail = ref<HTMLElement | null>(null)
const railInView = ref(false)
let railObserver: IntersectionObserver | undefined

onMounted(() => {
  if (typeof IntersectionObserver === "undefined" || !rail.value) return
  railObserver = new IntersectionObserver(([entry]) => {
    railInView.value = entry.isIntersecting
  })
  railObserver.observe(rail.value)
})
onBeforeUnmount(() => railObserver?.disconnect())

function scrollToRail(): void {
  rail.value?.scrollIntoView({ behavior: "smooth", block: "start" })
}

// 确认栏吸顶且可内部滚动；提交后预检替换为受理结果，窄屏时可能落在可视区外，出现后滚入可视区。
watch(sendResult, async (result) => {
  if (!result) return
  await nextTick()
  const card = rail.value?.querySelector<HTMLElement>('[data-testid="send-result"]')
  if (typeof card?.scrollIntoView === "function") card.scrollIntoView({ block: "nearest" })
})

const submitLabel = computed(() => {
  if (submissionPhase.value === "submitting") return "正在确认受理结果"
  if (submissionPhase.value === "response-unknown") return "重试确认原请求"
  const current = previewStale.value ? null : preview.value
  // 预检未完成或不可用时，审批去向仍由服务端受理决定。
  if (!current) return form.scheduleEnabled ? "提交定时通知" : "提交通知"
  const cost = ` · ${formatNumber(current.quota_cost)} 计费条`
  if (current.approval_required) return `提交审批${cost}`
  if (form.scheduleEnabled) return `安排发送${cost}`
  return `立即发送${cost}`
})

/** 模板管理「用于发送」入口：/send?template_id=N 预选已审核模板；未通过审核或不存在则不预选。 */
async function loadTemplateChoices(): Promise<void> {
  await loadTemplates()
  // 迟到的预选会轮换业务编号并清掉受理回执，只允许填充初始空草稿。
  if (isDisposed() || hasDraftEdits() || inputRejected.value || submissionPhase.value !== "editing") return
  const raw = router.currentRoute.value.query.template_id
  const id = Array.isArray(raw) ? raw[0] : raw
  if (!id) return
  const template = templates.value.find((item) => String(item.id) === id && item.vendor_state === "approved")
  if (!template) return
  form.contentMode = "template"
  selectTemplate(template.id)
}

async function copyBatchNo(): Promise<void> {
  if (!sendResult.value) return
  if (await copyText(sendResult.value.batch_no)) {
    copied.value = true
    window.clearTimeout(copiedTimer)
    copiedTimer = window.setTimeout(() => {
      copiedTimer = undefined
      copied.value = false
    }, 1600)
  } else {
    ElMessage.warning("复制失败，请手动选择批次号复制")
  }
}

function goBatches(): void {
  if (sendResult.value) void router.push({ path: "/batches", query: { batch_no: sendResult.value.batch_no } })
}

onSessionClearing(clearSessionDraft, { runOnDispose: true })

onMounted(() => {
  void loadTemplateChoices()
  void loadSigns()
})

onBeforeUnmount(() => {
  clearSessionDraft()
  markDisposed()
  abortPreview()
  clearPreviewTimer()
  window.clearTimeout(copiedTimer)
})
</script>

<template>
  <section class="page-heading send-heading">
    <div>
      <p class="eyebrow">DELIVERY / 人工下发</p>
      <h1>人工发送</h1>
      <p>粘贴收信号码，编辑通知短信。提交前可预览计费条数和审批要求。</p>
    </div>
    <span class="security-note"><i></i> 敏感数据保护已启用 · 预检自动更新</span>
  </section>

  <p v-if="busy" role="status">正在处理本次请求，草稿暂时锁定。</p>
  <div class="send-workbench" :aria-busy="busy">
    <div class="send-editor" aria-label="短信编辑区">
      <section class="form-panel">
        <header>
          <span class="form-index">01</span>
          <h2>收信号码</h2>
          <small>单次最多 50,000 个</small>
        </header>
        <el-input
          v-model="form.mobilesText"
          type="textarea"
          :rows="5"
          resize="vertical"
          placeholder="每行一个手机号，也支持逗号或空格分隔"
          aria-label="收信号码，每行一个手机号，也支持逗号或空格分隔"
          :disabled="busy"
        />
        <div v-if="pastedMobiles.length" class="phone-stats" data-testid="phone-stats">
          <span
            >共 <b>{{ formatNumber(pastedMobiles.length) }}</b></span
          >
          <span
            >去重后 <b>{{ formatNumber(dedupedCount) }}</b></span
          >
          <span class="bad"
            >格式无效 <b>{{ formatNumber(invalidMobiles.length) }}</b></span
          >
          <span
            >重复 <b>{{ formatNumber(duplicateCount) }}</b></span
          >
          <span class="act">
            <button v-if="duplicateCount > 0" :disabled="busy" type="button" @click="removeDuplicates">移除重复</button>
          </span>
        </div>
        <p v-if="invalidMobiles.length" class="mobiles-invalid-hint" data-testid="invalid-mobiles-hint">
          {{ invalidMobiles.length }} 个号码格式无效（需为 1 开头的 11 位数字），例如「{{
            invalidMobiles[0]
          }}」；请修正后再提交。
        </p>
        <p v-if="recipientLimitExceeded" class="mobiles-invalid-hint" data-testid="recipient-limit-hint">
          超出单次 50,000 个号码上限（当前 {{ formatNumber(recipientCount) }} 个）；请删减或分批提交。
        </p>
      </section>

      <section class="form-panel">
        <header>
          <span class="form-index">02</span>
          <h2>发送内容</h2>
          <small>最终内容（含签名）不超过 500 字</small>
          <FilterSeg
            v-model="form.contentMode"
            :options="[
              ...[{ label: '直接编辑', value: 'content' as const }],
              ...[{ label: '审核模板', value: 'template' as const }],
            ]"
            class="filter-seg--pill"
            label="内容来源"
            :disabled="busy"
          />
        </header>
        <p v-if="templatesLoading" class="preview-state" role="status">正在加载已审核模板…</p>
        <p v-else-if="templatesUnavailable" class="preview-error" role="alert">
          {{ templateLoadError }}
          <el-button link type="primary" data-testid="templates-retry" :disabled="busy" @click="loadTemplateChoices">
            重试加载模板
          </el-button>
        </p>
        <CodePointInput
          v-if="form.contentMode === 'content'"
          ref="bodyInput"
          v-model="form.content"
          multiline
          :rows="4"
          :max-code-points="500"
          aria-label="短信内容，最终内容含签名不超过 500 字"
          test-id="send-content"
          :disabled="busy"
        />
        <div v-else class="template-fields">
          <el-select
            v-model="form.templateId"
            data-testid="template-select"
            aria-label="已审核模板"
            filterable
            placeholder="选择已审核模板"
            :loading="templatesLoading"
            :disabled="busy || templatesLoading || templatesUnavailable"
            @change="selectTemplate"
          >
            <el-option v-for="item in approvedTemplates" :key="item.id" :label="item.name" :value="String(item.id)" />
          </el-select>
          <template v-if="selectedTemplate">
            <div class="tpl-params">
              <CodePointInput
                v-for="spec in selectedTemplate.var_specs"
                :key="`${selectedTemplate.id}-${spec.pos}`"
                ref="paramInputs"
                v-model="templateParams[spec.pos - 1]"
                :aria-label="`模板参数 ${spec.pos}，最多 ${spec.max_len} 字`"
                :max-code-points="spec.max_len"
                :placeholder="`参数 {${spec.pos}}，最多 ${spec.max_len} 字`"
                test-id="template-param"
                :disabled="busy"
              />
            </div>
            <div class="template-render-preview">
              <span>模板渲染预览</span>
              <p v-if="hasBlankParams" role="status">未填写的参数会替换为空文本，发送时不会保留占位符。</p>
              <p>
                <template v-for="(part, index) in renderedTemplateParts" :key="index">
                  <em v-if="part.highlight">{{ part.text }}</em
                  ><template v-else>{{ part.text }}</template>
                </template>
              </p>
            </div>
          </template>
          <EmptyState
            v-else-if="!templatesLoading && !templatesUnavailable && !approvedTemplates.length"
            title="当前没有已审核模板"
            description="请先在模板管理中提交并通过厂商审核。"
          />
        </div>
        <p v-if="signsLoading" class="preview-state" role="status">正在加载签名…</p>
        <p v-else-if="signsUnavailable" class="preview-error" role="alert">
          签名列表加载失败，留空不会添加签名。
          <el-button link type="primary" data-testid="signs-retry" :disabled="busy" @click="loadSigns">
            重试加载签名
          </el-button>
        </p>
        <div class="inline-fields">
          <el-select
            v-model="form.signName"
            data-testid="sign-select"
            aria-label="签名"
            clearable
            placeholder="可选，留空不添加签名"
            :loading="signsLoading"
            :disabled="busy || signsLoading || signsUnavailable"
          >
            <el-option
              v-for="item in approvedSigns"
              :key="item.id"
              :label="`签名：${item.name}（已过审）`"
              :value="item.name"
            />
          </el-select>
          <el-input
            v-model="form.remark"
            maxlength="200"
            :count-graphemes="codePointLength"
            placeholder="发送备注（可选，请勿填写手机号）"
            aria-label="发送备注（可选，请勿填写手机号）"
            :disabled="busy"
          />
        </div>
      </section>

      <section class="form-panel">
        <header><span class="form-index">03</span><h2>发送选项</h2></header>
        <div class="opt-row">
          <label class="opt">
            <input v-model="form.scheduleEnabled" type="checkbox" :disabled="busy" />
            <span>定时发送<small>按上海时间预约，未勾选时立即提交</small></span>
          </label>
          <ScheduleDateTimePicker
            v-model="form.scheduledAt"
            placeholder="选择预约时间"
            label="定时发送时间（上海时间）"
            :disabled="busy || !form.scheduleEnabled"
          />
        </div>
        <p v-if="scheduleInvalid" class="schedule-hint" data-testid="schedule-invalid-hint">
          请选择日历，或按 YYYY-MM-DD HH:mm:ss 填写有效的上海时间。
        </p>
        <p v-else-if="scheduleInPast" class="schedule-hint" data-testid="schedule-past-hint">
          定时时间早于当前时刻；请选择未来的发送时间，或取消定时立即发送。
        </p>
      </section>
    </div>

    <aside ref="rail" class="send-preview precheck send-rail" aria-label="发送确认">
      <template v-if="!sendResult">
        <span v-if="previewLoading" class="preview-state">更新中…</span>
        <span v-else-if="previewStale" class="preview-state stale">已过期</span>

        <SendPrecheckCards
          :preview="preview"
          :final-parts="finalParts"
          :audience-count="previewCount"
          :removed-duplicate="duplicateCount"
          :risk-lines="riskLines"
        />

        <EmptyState
          v-if="!preview && !previewLoading && !previewError && !previewStale"
          title="等待服务端预检"
          description="填写号码与内容后，自动获取计费、配额和审批判断。"
        />
        <p v-if="previewError" class="preview-error" role="status">
          {{ previewError }}
          <button class="text-action" type="button" :disabled="busy" @click="retryPreview">重新预检</button>
        </p>
      </template>

      <SendResultCard
        v-else
        :result="sendResult"
        :busy="busy"
        :copied="copied"
        :summary="submittedSummary"
        @copy="copyBatchNo"
        @view-batches="goBatches"
        @reset="resetForAnother"
      />

      <el-alert
        v-if="errorMessage"
        :title="errorMessage"
        :type="submissionPhase === 'response-unknown' ? 'warning' : 'error'"
        :closable="false"
      >
        <template v-if="errorAdmission" #default
          ><router-link
            v-if="session.isAdmin"
            to="/ops?tab=queue"
            target="_blank"
            rel="noopener"
            data-testid="send-admission-ops-link"
            >在新标签页查看队列</router-link
          >
          <span v-else>请联系管理员核对发送队列。</span></template
        >
      </el-alert>

      <div v-if="!sendResult" class="submit-wrap">
        <p v-if="inputRejected" class="preview-error" role="status">有超限输入未写入，请修改或确认保留原值。</p>
        <el-button
          type="primary"
          size="large"
          class="send-submit"
          :class="{ approval: preview?.approval_required }"
          data-testid="send-button"
          :disabled="sendDisabled || inputRejected"
          :loading="busy"
          @click="submit"
        >
          {{ submitLabel }}
        </el-button>
        <p class="submit-foot">受理后预扣配额。结果未知时，请核对原批次，避免重复发送。</p>
      </div>
    </aside>
    <div v-if="isMobile && !sendResult && !railInView" class="send-jumpbar" data-testid="send-jumpbar">
      <span
        ><b>{{ formatNumber(previewCount) }}</b> 个号码<template v-if="preview">
          · <b>{{ formatNumber(preview.quota_cost) }}</b> 计费条</template
        ></span
      >
      <el-button type="primary" @click="scrollToRail">查看发送确认</el-button>
    </div>
  </div>
</template>
