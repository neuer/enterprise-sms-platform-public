<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, onMounted, ref, watch } from "vue"

import { listConfigs, updateConfigs } from "../api/admin"
import {
  addSensitiveWords,
  deleteSensitiveWord,
  listSensitiveWords,
  type SensitiveWordItem,
} from "../api/sensitiveWords"
import AdminStepUpDialog from "../components/AdminStepUpDialog.vue"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import { useMobileResults } from "../composables/useMobileResults"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import { useAdminStepUp } from "../composables/useAdminStepUp"
import { useDebouncedEntries } from "../composables/useDebouncedEntries"
import { useLatestRead } from "../composables/useLatestRead"
import { usePagedList } from "../composables/usePagedList"
import { isSessionAbortError, onSessionClearing, useSessionActionGuard } from "../composables/useSessionGenerationGuard"
import { exceedsCodePoints } from "../lib/codePoints"
import { useConfirmActions } from "../lib/confirm"
import { errorText } from "../lib/error"
import { formatNumber } from "../lib/format"
import { formatDateTime } from "../lib/time"

const { confirmAuditedAction, captureCurrent } = useConfirmActions()
const MAX_WORD_LENGTH = 64

const keyword = ref("")
const adminStepUp = useAdminStepUp()
const policy = ref("")
const policyRevision = ref("")
const policyLoading = ref(false)
const policyError = ref("")
const policyRead = useLatestRead()
const editorGuard = useSessionActionGuard()
const saving = editorGuard.pending
const policySaving = ref(false)
const drawerOpen = ref(false)
const wordsText = ref("")

const policyOptions = [
  { label: "命中阻断", value: "block" },
  { label: "仅审计", value: "audit" },
]

const {
  items,
  total,
  page,
  loading,
  errorMessage,
  load,
  search,
  reset,
  cancel: cancelList,
} = usePagedList({
  fetcher: (page, signal) => listSensitiveWords({ keyword: keyword.value.trim(), page }, signal),
  errorMessage: "敏感词加载失败",
  resetFilters: () => {
    keyword.value = ""
  },
})

/** 与现提交口径一致拆分：换行/中英文逗号分号分隔，行号即拆分序号。 */
function parseWordEntries(text: string): string[] {
  return text
    .split(/[\n,，;；]+/)
    .map((value) => value.trim())
    .filter(Boolean)
}

// 上限 1 万词的大文本粘贴走 useDebouncedEntries 防抖解析（#596 模式单点），词面只在内存处理。
const { entries, flush: flushEntries } = useDebouncedEntries(wordsText, { parse: parseWordEntries })

/** 超长词的 1 基序号；服务端 400 报错同样只带行号。 */
const oversizedLines = computed(() =>
  entries.value.flatMap((value, index) => (exceedsCodePoints(value, MAX_WORD_LENGTH) ? [index + 1] : [])),
)

/** 批内按词面去重（与服务端 dict.fromkeys 归并同效），得到实际提交清单。 */
const uniqueWords = computed(() => [
  ...new Set(entries.value.filter((value) => !exceedsCodePoints(value, MAX_WORD_LENGTH))),
])

const dupeCount = computed(() => entries.value.length - oversizedLines.value.length - uniqueWords.value.length)

const oversizedHint = computed(() => {
  if (!oversizedLines.value.length) return ""
  const shown = oversizedLines.value.slice(0, 5).join("、")
  const suffix = oversizedLines.value.length > 5 ? ` 等共 ${oversizedLines.value.length}` : ""
  return `第 ${shown}${suffix} 行敏感词超过 ${MAX_WORD_LENGTH} 字；修正后才可提交。服务端报错同样只带行号。`
})

const canSubmit = computed(() => entries.value.length > 0 && oversizedLines.value.length === 0 && !saving.value)

const filtering = computed(() => Boolean(keyword.value.trim()))
const emptyState = computed(() =>
  filtering.value
    ? { title: "没有符合筛选条件的记录", description: "调整关键词后重新查询，也可重置筛选查看全部词条。" }
    : { title: "敏感词库为空", description: "点击右上「添加敏感词」批量录入后，命中词将按当前策略阻断或仅审计。" },
)

/** 策略首次加载及主动刷新独立于词库分页；外部变更通过「刷新策略」重新读取。 */
async function loadPolicy(): Promise<void> {
  const signal = policyRead.start()
  policyLoading.value = true
  policyError.value = ""
  try {
    const configs = await listConfigs(signal)
    if (signal.aborted) return
    const config = configs.find((item) => item.key === "sensitive_hit_action")
    const next = config?.value
    if (!config?.updated_at) throw new Error("命中策略版本缺失，请刷新重试")
    policyRevision.value = config.updated_at
    if (next !== "block" && next !== "audit") throw new Error("命中策略暂不可用")
    policy.value = next
  } catch (error) {
    if (signal.aborted || isSessionAbortError(error)) return
    policyError.value = errorText(error, "命中策略加载失败")
  } finally {
    if (!signal.aborted) policyLoading.value = false
  }
}

/** 命中策略 seg 点选即写配置；失败回退原值。 */
async function setPolicy(next: string): Promise<void> {
  if (next === policy.value || policySaving.value || policyLoading.value || !policy.value) return
  policyRead.cancel()
  const previous = policy.value
  const expected_updated_at = policyRevision.value
  const isCurrent = captureCurrent()
  policy.value = next
  policySaving.value = true
  try {
    const items = [{ key: "sensitive_hit_action", value: next, expected_updated_at }]
    const result = await adminStepUp.run(
      {
        operation: "config_update",
        target_id: "default",
        parameters: { items },
      },
      "修改敏感词命中策略",
      (token) => updateConfigs(items, token),
    )
    if (!result || !isCurrent()) {
      policy.value = previous
      return
    }
    const saved = result.find((item) => item.key === "sensitive_hit_action")
    if (!saved?.updated_at) {
      policyError.value = "策略版本缺失，请刷新后再操作"
    } else {
      policyRevision.value = saved.updated_at
    }
    ElMessage.success(
      next === "block" ? "敏感词命中将阻断发送 · 本次操作已记入审计" : "敏感词命中仅审计记录 · 本次操作已记入审计",
    )
  } catch (error) {
    policy.value = previous
    if (!isCurrent() || isSessionAbortError(error)) return
    ElMessage.error(errorText(error, "策略更新失败"))
  } finally {
    policySaving.value = false
  }
}

function clearDraft(): void {
  editorGuard.invalidate()
  wordsText.value = ""
  flushEntries()
}

function openDrawer(): void {
  clearDraft()
  drawerOpen.value = true
}

watch(drawerOpen, (open) => {
  if (!open) clearDraft()
})

onSessionClearing(
  () => {
    policyRead.cancel()
    cancelList()
    policyLoading.value = false
    policySaving.value = false
    removingId.value = null
    drawerOpen.value = false
    clearDraft()
    items.value = []
    total.value = 0
    errorMessage.value = ""
    policyError.value = ""
  },
  { runOnDispose: true },
)

async function add(): Promise<void> {
  // 大文本粘贴后防抖窗口内也可能点击提交：先落盘最新解析，再做校验与组包。
  flushEntries()
  if (saving.value) return
  if (!entries.value.length) {
    ElMessage.warning("请先输入要添加的敏感词")
    return
  }
  if (oversizedLines.value.length) {
    ElMessage.warning(oversizedHint.value)
    return
  }
  const token = editorGuard.begin()
  const isCurrent = captureCurrent()
  const submitted = [...uniqueWords.value]
  try {
    const result = await addSensitiveWords(submitted)
    if (!isCurrent()) return
    const skippedTip = result.skipped ? ` · 已存在跳过 ${result.skipped} 个` : ""
    if (!editorGuard.isCurrent(token)) {
      ElMessage.success(`已添加 ${result.added} 个敏感词${skippedTip}，当前编辑未改动 · 本次操作已记入审计`)
      await load()
      return
    }
    ElMessage.success(`已添加 ${result.added} 个${skippedTip} · 本次操作已记入审计`)
    drawerOpen.value = false
    page.value = 1
    await load()
  } catch (error) {
    if (!isCurrent() || isSessionAbortError(error)) return
    const message = errorText(error, "添加失败")
    if (!editorGuard.isCurrent(token)) {
      ElMessage.error(`敏感词添加失败：${message}`)
      return
    }
    ElMessage.error(message)
  } finally {
    editorGuard.finish(token)
  }
}

// 删除在途守卫：进入即置位（confirm 之前），拦截确认框期间的重复点击。
const removingId = ref<number | null>(null)
async function remove(item: SensitiveWordItem): Promise<void> {
  item = { ...item }
  if (removingId.value !== null) return
  const isCurrent = captureCurrent()
  removingId.value = item.id
  try {
    if (
      !(await confirmAuditedAction({
        title: "确认删除敏感词",
        body: `删除“${item.word}”？删除后该词不再参与命中判定（当前策略为${policy.value === "block" ? "命中阻断" : "仅审计"}，验证码和通知均生效）。`,
        auditNote: "删除行为与操作人将写入审计日志；审计只记数量，不记词面。",
        confirmText: "确认删除",
      }))
    )
      return
    await deleteSensitiveWord(item.id)
    if (!isCurrent()) return
    ElMessage.success("已删除敏感词 · 本次操作已记入审计")
    if (items.value.length === 1 && page.value > 1) page.value -= 1
    await load()
  } catch (error) {
    if (!isCurrent() || isSessionAbortError(error)) return
    ElMessage.error(errorText(error, "删除失败"))
  } finally {
    removingId.value = null
  }
}

onMounted(() => {
  void load()
  void loadPolicy()
})

const { mobileResults, mobileAttrs } = useMobileResults("敏感词库", loading)
</script>

<template>
  <AdminStepUpDialog :controller="adminStepUp" />
  <section class="page-heading sensitive-heading">
    <div>
      <p class="eyebrow">CONTENT POLICY / 内容策略</p>
      <h1>敏感词</h1>
      <p
        >命中按当前策略阻断（422 SENSITIVE_WORD）或仅审计，验证码和通知均执行此策略；变更写库即重建 Aho-Corasick
        快照，其余进程按修订号自动加载。</p
      >
    </div>
    <div class="sensitive-head-ops">
      <div class="sensitive-policy" data-testid="sensitive-policy">
        <span>命中策略</span>
        <FilterSeg
          :model-value="policy"
          :options="policyOptions"
          button-testid-prefix="sensitive-policy"
          label="命中策略"
          :disabled="policySaving || policyLoading || !policy || Boolean(policyError)"
          @update:model-value="setPolicy"
        />
      </div>
      <el-button
        data-testid="sensitive-policy-refresh"
        :loading="policyLoading"
        :disabled="policySaving"
        @click="loadPolicy"
        >刷新策略</el-button
      >
      <el-button data-testid="sensitive-add-open" type="primary" @click="openDrawer">添加敏感词</el-button>
    </div>
  </section>

  <LoadErrorAlert class="sensitive-alert" :message="policyError" retry-text="重新加载策略" @retry="loadPolicy" />

  <form class="sensitive-filter-bar" @submit.prevent="search">
    <label class="sensitive-fld">
      <span>关键词</span>
      <el-input
        v-model="keyword"
        class="sensitive-keyword"
        data-testid="sensitive-filter-keyword"
        placeholder="搜索敏感词"
        maxlength="64"
        clearable
        @clear="search"
      />
    </label>
    <div class="sensitive-filter-go">
      <el-button data-testid="sensitive-search" type="primary" native-type="submit" :loading="loading">查询</el-button>
      <el-button data-testid="sensitive-reset" @click="reset">重置</el-button>
    </div>
    <p class="sensitive-filter-note"
      >关键词服务端 ILIKE 仅匹配词面（通配符已转义）；词库服务端分页过滤。词库变更经 sensitive_word_revision
      修订号广播，各进程下次匹配前自动重建快照。</p
    >
  </form>

  <LoadErrorAlert class="sensitive-alert" :message="errorMessage" retry-text="重新加载词库" @retry="load" />

  <section v-if="!errorMessage" ref="mobileResults" v-loading="loading" v-bind="mobileAttrs" class="sensitive-results">
    <div v-if="items.length" class="sensitive-wall" data-testid="sensitive-wall" :inert="loading ? true : undefined">
      <el-tooltip
        v-for="item in items"
        :key="item.id"
        :content="`添加于 ${formatDateTime(item.created_at)}`"
        :disabled="!item.created_at"
        placement="top"
      >
        <span class="sensitive-tile">
          <span>{{ item.word }}</span>
          <button
            type="button"
            class="sensitive-tile-del"
            :data-testid="`sensitive-delete-${item.id}`"
            :aria-label="`删除 ${item.word}`"
            :disabled="removingId !== null"
            @click="remove(item)"
            >✕</button
          >
        </span>
      </el-tooltip>
    </div>
    <EmptyState v-else-if="!loading" :title="emptyState.title" :description="emptyState.description" />

    <!-- 每页 60 为词条墙密度的刻意决策，见 api/sensitiveWords.ts -->
    <ListPagination
      v-model:page="page"
      :mobile-results="mobileResults"
      :page-size="60"
      :total="total"
      testid="sensitive-pagination"
      @change="load"
    />
  </section>

  <el-drawer v-model="drawerOpen" class="sensitive-drawer" size="min(440px, 92vw)" :teleported="false" destroy-on-close>
    <template #header>
      <div class="sensitive-drawer-head">
        <div class="sensitive-drawer-title">添加敏感词</div>
        <code>POST /api/v1/web/admin/sensitive-words · 跳过已存在</code>
      </div>
    </template>
    <el-form label-position="top" class="sensitive-form" @submit.prevent>
      <el-form-item>
        <template #label>
          敏感词
          <i class="sensitive-field-hint">每行一个，最多 10,000 个，单词不超过 64 字</i>
        </template>
        <el-input
          v-model="wordsText"
          class="sensitive-words"
          data-testid="sensitive-words"
          type="textarea"
          :rows="8"
          placeholder="每行一个敏感词"
        />
      </el-form-item>
      <div v-if="entries.length" class="sensitive-parse" data-testid="sensitive-parse">
        <span class="sensitive-chip sensitive-chip-ok">有效 {{ formatNumber(uniqueWords.length) }}</span>
        <span v-if="dupeCount" class="sensitive-chip">批内去重 {{ formatNumber(dupeCount) }}</span>
        <span v-if="oversizedLines.length" class="sensitive-chip sensitive-chip-bad"
          >超长 {{ formatNumber(oversizedLines.length) }}（第 {{ oversizedLines.slice(0, 5).join("、") }} 行）</span
        >
      </div>
      <p v-if="oversizedHint" class="sensitive-parse-error">{{ oversizedHint }}</p>
    </el-form>
    <template #footer>
      <div class="sensitive-editor-foot">
        <small>写库成功即重建全量快照，其余进程按修订号自动加载；已存在词跳过；添加行为与数量写入审计日志。</small>
        <div>
          <el-button @click="drawerOpen = false">取消</el-button>
          <el-button data-testid="sensitive-add" type="primary" :disabled="!canSubmit" :loading="saving" @click="add"
            >确认添加</el-button
          >
        </div>
      </div>
    </template>
  </el-drawer>
</template>
