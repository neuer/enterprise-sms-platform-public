<script setup lang="ts">
import {
  dateForShanghaiClock,
  dateForShanghaiDayStart,
  rangeToIsoParams,
  SHANGHAI_CIVIL_VALUE_FORMAT,
  trailingShanghaiRange,
  type ShanghaiCivilRange,
} from "../lib/time"
import { DATE_PICKER_POPPER_OPTIONS } from "../lib/datePicker"
import { vRowActivate } from "../lib/directives"
import { computed, nextTick, onMounted, reactive, ref } from "vue"

import { ElMessage } from "element-plus"

import { listAuditActions, listAudits, type AuditItem } from "../api/admin"
import EmptyState from "../components/EmptyState.vue"
import { useMobileResults } from "../composables/useMobileResults"
import ListPagination from "../components/ListPagination.vue"

import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import MobileFilterToggle from "../components/MobileFilterToggle.vue"
import MoreFilterPopover from "../components/MoreFilterPopover.vue"
import { usePagedList } from "../composables/usePagedList"
import { useLatestRead } from "../composables/useLatestRead"
import { isSessionAbortError, onSessionClearing } from "../composables/useSessionGenerationGuard"
import { copyText } from "../lib/clipboard"
import { DEFAULT_PAGE_SIZE } from "../lib/labels"
import { formatDateTime } from "../lib/time"

type DiffState = "added" | "removed" | "changed" | "same"

interface DiffRow {
  key: string
  before: string
  after: string
  state: DiffState
}

const DIFF_LABEL: Record<DiffState, string> = { added: "新增", removed: "删除", changed: "变更", same: "不变" }
const DIFF_RANK: Record<DiffState, number> = { changed: 0, added: 1, removed: 2, same: 3 }

const filters = reactive({
  actor: "",
  actorAccountId: "",
  action: "",
  objectType: "",
  objectId: "",
  correlationId: "",
  start: "",
  end: "",
  pageSize: DEFAULT_PAGE_SIZE,
})
const selected = ref<AuditItem | null>(null)
const drawer = ref(false)
const timeRange = ref<ShanghaiCivilRange | null>(null)
const actionOptions = ref<string[]>([])
// 更多筛选（低频精确字段：稳定账号 ID / 关联 ID，收进气泡）
const moreOpen = ref(false)
const moreFilters = ref<InstanceType<typeof MoreFilterPopover> | null>(null)
/** 高频 session_refresh 默认折叠（服务端 exclude_action），勾选后恢复完整账本。 */
const showSessionRefresh = ref(false)

const {
  items,
  total,
  page,
  loading,
  errorMessage,
  load,
  search: listSearch,
  reset,
  cancel: cancelList,
} = usePagedList({
  fetcher: (page, signal) =>
    listAudits(
      {
        ...filters,
        // 显式选择动作（含 session_refresh 本身）时不折叠，避免与动作过滤矛盾
        excludeAction: showSessionRefresh.value || filters.action.trim() ? "" : "session_refresh",
        page,
      },
      signal,
    ),
  errorMessage: "审计日志加载失败",
  resetFilters: () => {
    filters.actor = ""
    filters.actorAccountId = ""
    filters.action = ""
    filters.objectType = ""
    filters.objectId = ""
    filters.correlationId = ""
    timeRange.value = null
    filters.start = ""
    filters.end = ""
    showSessionRefresh.value = false
  },
})

const timeShortcuts = [
  { text: "最近 1 小时", value: () => trailingShanghaiRange(3_600_000) },
  { text: "今天", value: () => [dateForShanghaiDayStart(), dateForShanghaiClock(new Date())] as [Date, Date] },
  { text: "最近 7 天", value: () => trailingShanghaiRange(7 * 86_400_000) },
  { text: "最近 30 天", value: () => trailingShanghaiRange(30 * 86_400_000) },
]

const filtering = computed(
  () =>
    Boolean(filters.actor.trim()) ||
    Boolean(filters.actorAccountId.trim()) ||
    Boolean(filters.action.trim()) ||
    Boolean(filters.objectType.trim()) ||
    Boolean(filters.objectId.trim()) ||
    Boolean(filters.correlationId.trim()) ||
    Boolean(filters.start) ||
    Boolean(filters.end),
)

const moreActiveCount = computed(() => (filters.actorAccountId.trim() ? 1 : 0) + (filters.correlationId.trim() ? 1 : 0))
const moreActive = computed(() => moreActiveCount.value > 0)
const filtersCollapsed = ref(true)
const collapsedActiveCount = computed(
  () =>
    [filters.action, filters.objectType, filters.objectId].filter((value) => value.trim()).length +
    (timeRange.value ? 1 : 0) +
    moreActiveCount.value,
)

const selectedDiff = computed<DiffRow[]>(() =>
  selected.value ? diffRows(selected.value.before_val, selected.value.after_val) : [],
)

function payloadValue(value: unknown): string {
  if (value === null || value === undefined) return "—"
  if (typeof value === "string") return value === "" ? '""' : value
  return JSON.stringify(value)
}

function diffRows(before: Record<string, unknown> | null, after: Record<string, unknown> | null): DiffRow[] {
  const keys = [...new Set([...Object.keys(before ?? {}), ...Object.keys(after ?? {})])]
  return keys
    .map((key): DiffRow => {
      const hasBefore = before !== null && key in before
      const hasAfter = after !== null && key in after
      const beforeValue = hasBefore ? before[key] : undefined
      const afterValue = hasAfter ? after[key] : undefined
      const state: DiffState = !hasBefore
        ? "added"
        : !hasAfter
          ? "removed"
          : JSON.stringify(beforeValue) === JSON.stringify(afterValue)
            ? "same"
            : "changed"
      return {
        key,
        before: hasBefore ? payloadValue(beforeValue) : "—",
        after: hasAfter ? payloadValue(afterValue) : "—",
        state,
      }
    })
    .sort((a, b) => DIFF_RANK[a.state] - DIFF_RANK[b.state] || a.key.localeCompare(b.key))
}

const actionsRead = useLatestRead()
async function loadActions(): Promise<void> {
  const signal = actionsRead.start()
  try {
    const actions = await listAuditActions(signal)
    if (signal.aborted) return
    actionOptions.value = actions
  } catch (error) {
    if (signal.aborted || isSessionAbortError(error)) return
    actionOptions.value = []
    ElMessage.warning("动作选项加载失败，筛选可稍后重试")
  }
}

/** 「查询」先把时间范围同步进 filters 再回第一页重查；筛选清空由 composable 的 reset 承载。 */
function search(): void {
  const { start, end } = rangeToIsoParams(timeRange.value)
  filters.start = start || ""
  filters.end = end || ""
  listSearch()
}

function detail(item: AuditItem): void {
  selected.value = item
  drawer.value = true
}

async function copyCorrelation(): Promise<void> {
  if (!selected.value) return
  if (await copyText(selected.value.correlation_id)) {
    ElMessage.success("关联 ID 已复制到剪贴板")
  } else {
    ElMessage.error("复制失败，请手动选择文本复制")
  }
}

/** 同链路追踪复用 correlation_id 精确匹配；展开气泡如实展示激活的过滤条件。 */
function traceCorrelation(): void {
  const correlationId = selected.value?.correlation_id
  if (!correlationId) return
  filters.actor = ""
  filters.actorAccountId = ""
  filters.action = ""
  filters.objectType = ""
  filters.objectId = ""
  timeRange.value = null
  filters.start = ""
  filters.end = ""
  filters.correlationId = correlationId
  page.value = 1
  drawer.value = false
  filtersCollapsed.value = false
  moreOpen.value = true
  void load()
}

/** 等抽屉释放焦点后，再定位到同链路追踪展开的筛选条件。 */
async function focusTraceFilters(): Promise<void> {
  await nextTick()
  if (moreOpen.value) moreFilters.value?.focus()
}

onSessionClearing(
  () => {
    actionsRead.cancel()
    cancelList()
    drawer.value = false
    moreOpen.value = false
    selected.value = null
  },
  { runOnDispose: true },
)

onMounted(() => {
  void load()
  void loadActions()
})

const { mobileResults, mobileAttrs } = useMobileResults("审计事件列表", loading)
</script>

<template>
  <section class="page-heading audit-heading">
    <div
      ><p class="eyebrow">IMMUTABLE LEDGER / 不可变账本</p><h1>审计日志</h1
      ><p
        >覆盖全部写操作与敏感读取；append-only，运行角色只有新增与查询权限。载荷受数据库 PII
        约束保护，手机号与逐号密文无法写入。</p
      ></div
    >
    <span class="audit-lock">APPEND ONLY · 36 MONTHS</span>
  </section>

  <form
    class="audit-filter-bar filter-collapsible"
    :class="{ 'is-collapsed': filtersCollapsed }"
    @submit.prevent="search"
  >
    <div class="audit-fld filter-keep">
      <span>操作人</span>
      <el-input
        v-model="filters.actor"
        class="audit-keyword"
        data-testid="audit-actor"
        aria-label="操作人"
        clearable
        placeholder="用户名"
      />
    </div>
    <div class="audit-fld">
      <span>动作</span>
      <el-select
        v-model="filters.action"
        class="audit-action"
        data-testid="audit-action"
        aria-label="动作"
        filterable
        clearable
        allow-create
        placeholder="全部动作"
      >
        <el-option v-for="option in actionOptions" :key="option" :label="option" :value="option" />
      </el-select>
    </div>
    <div class="audit-fld">
      <span>对象类型</span>
      <el-input
        v-model="filters.objectType"
        class="audit-object-type"
        data-testid="audit-object-type"
        aria-label="对象类型"
        clearable
        placeholder="如 sys_config"
      />
    </div>
    <div class="audit-fld">
      <span>对象 ID</span>
      <el-input
        v-model="filters.objectId"
        class="audit-object-id"
        data-testid="audit-object-id"
        aria-label="对象 ID"
        clearable
        placeholder="批次号 / 配置 key"
      />
    </div>
    <div class="audit-fld">
      <span>时间范围</span>
      <label class="sr-only" for="audit-start">审计记录开始时间</label>
      <label class="sr-only" for="audit-end">审计记录结束时间</label>
      <el-date-picker
        :id="['audit-start', 'audit-end']"
        v-model="timeRange"
        class="audit-dates"
        data-testid="audit-time-range"
        type="datetimerange"
        :shortcuts="timeShortcuts"
        :value-format="SHANGHAI_CIVIL_VALUE_FORMAT"
        format="YYYY-MM-DD HH:mm"
        popper-class="qingluan-date-popper"
        :popper-options="DATE_PICKER_POPPER_OPTIONS"
        start-placeholder="开始时间"
        end-placeholder="结束时间"
        range-separator="至"
      />
    </div>
    <div class="audit-fld">
      <span>精确匹配</span>
      <MoreFilterPopover
        ref="moreFilters"
        v-model="moreOpen"
        class="audit-more-trigger"
        :class="{ 'is-more-active': moreActive }"
        data-testid="audit-more-filters"
      >
        <template #count
          ><b v-if="moreActiveCount" class="audit-more-count">{{ moreActiveCount }}</b></template
        >
        <div class="audit-more">
          <label for="audit-account-id">稳定账号 ID</label>
          <el-input
            id="audit-account-id"
            v-model="filters.actorAccountId"
            data-testid="audit-account-id"
            aria-label="稳定账号 ID"
            clearable
            placeholder="account_id 精确匹配"
          />
          <label for="audit-correlation-id">关联 ID</label>
          <el-input
            id="audit-correlation-id"
            v-model="filters.correlationId"
            data-testid="audit-correlation-id"
            aria-label="关联 ID"
            clearable
            placeholder="request ID 精确匹配"
          />
        </div>
      </MoreFilterPopover>
    </div>
    <MobileFilterToggle v-model:collapsed="filtersCollapsed" :active-count="collapsedActiveCount" />
    <div class="audit-filter-go filter-keep">
      <el-button type="primary" native-type="submit" :loading="loading">查询</el-button>
      <el-button data-testid="audit-reset" @click="reset">重置</el-button>
      <el-checkbox
        v-model="showSessionRefresh"
        class="audit-session-toggle"
        data-testid="audit-show-session-refresh"
        @change="search"
        >显示会话刷新</el-checkbox
      >
    </div>
    <p class="audit-privacy"
      >操作人 / 动作 / 对象类型 / 对象 ID 与时间为服务端等值筛选；稳定账号 ID 与关联 ID（request
      ID）为精确匹配，收进「更多筛选」并带激活计数。高频 session_refresh 会话刷新事件默认折叠（服务端
      exclude_action），勾选「显示会话刷新」恢复完整账本；显式选择动作时不折叠。筛选与分页均在服务端执行，不走「接口全量返回
      · 前端过滤」。</p
    >
  </form>

  <aside class="audit-rules" aria-label="不可变账本与 PII 边界">
    <div
      ><span>不可变账本</span
      ><p
        >审计事件 append-only：所有运行角色均无 UPDATE/DELETE/TRUNCATE 权限；保留 36 个月，到期清理由 DBA
        变更单驱动。</p
      ></div
    >
    <div
      ><span>PII 边界</span
      ><p
        >载荷受数据库约束保护，手机号、逐号密文与 HMAC 列表无法写入
        audit_log；载荷只记数量与引用，本页与详情均为只读。</p
      ></div
    >
  </aside>

  <LoadErrorAlert class="audit-alert" :message="errorMessage" @retry="load" />

  <section v-if="!errorMessage" class="audit-results">
    <template v-if="items.length || loading">
      <el-table v-loading="loading" :data="items" row-key="id" class="audit-table" @row-click="detail"
        ><el-table-column label="稳定主体" min-width="150"
          ><template #default="{ row }"
            ><span class="mono-num">{{
              row.actor_account_id
                ? `账号 #${row.actor_account_id}`
                : row.actor_app_id
                  ? `应用 #${row.actor_app_id}`
                  : "历史未知"
            }}</span></template
          ></el-table-column
        ><el-table-column prop="actor" label="操作人快照" min-width="120" /><el-table-column
          prop="action"
          label="动作"
          min-width="170"
          ><template #default="{ row }"
            ><code>{{ row.action }}</code></template
          ></el-table-column
        ><el-table-column label="对象" min-width="190"
          ><template #default="{ row }"
            >{{ row.object_type || "—" }} · {{ row.object_id || "—" }}</template
          ></el-table-column
        ><el-table-column label="IP" width="135"
          ><template #default="{ row }"
            ><span class="mono-num">{{ row.ip || "—" }}</span></template
          ></el-table-column
        ><el-table-column label="时间" width="180"
          ><template #default="{ row }"
            ><time class="mono-time">{{ formatDateTime(row.created_at) }}</time></template
          ></el-table-column
        ><el-table-column label="操作" width="80" fixed="right"
          ><template #default="{ row }"
            ><el-button
              v-row-activate="() => detail(row)"
              link
              type="primary"
              :aria-label="`查看审计事件 #${row.id} 的详情`"
              @click.stop="detail(row)"
              >详情</el-button
            ></template
          ></el-table-column
        ></el-table
      >
      <div ref="mobileResults" v-bind="mobileAttrs" v-loading="loading" class="audit-mobile-list"
        ><article v-for="item in items" :key="item.id" :inert="loading ? true : undefined"
          ><header
            ><code>{{ item.action }}</code
            ><time>{{ formatDateTime(item.created_at) }}</time></header
          ><strong>{{ item.actor }} · {{ item.role || "—" }}</strong
          ><p>{{ item.object_type || "—" }} / {{ item.object_id || "—" }}</p
          ><el-button link type="primary" @click="detail(item)">详情</el-button></article
        ></div
      >
    </template>
    <div v-else-if="filtering" class="audit-empty-action">
      <EmptyState title="没有符合筛选条件的审计事件" description="调整筛选条件或扩大时间范围后重新查询。" />
      <el-button data-testid="audit-clear-filters" @click="reset">清除筛选</el-button>
    </div>
    <div v-else class="audit-empty-action">
      <EmptyState title="暂无审计事件" description="全部写操作与敏感读取都会在此留下不可变记录。" />
    </div>
    <ListPagination
      v-model:page="page"
      :mobile-results="mobileResults"
      :total="total"
      testid="audit-pagination"
      @change="load"
    />
  </section>

  <el-drawer
    v-model="drawer"
    size="min(560px, 92vw)"
    :teleported="false"
    class="audit-drawer"
    @close-auto-focus="focusTraceFilters"
  >
    <template #header>
      <div class="audit-drawer-head">
        <div class="audit-drawer-title">审计事件详情</div>
        <code v-if="selected">#{{ selected.id }} · {{ selected.action }}</code>
      </div>
    </template>
    <template v-if="selected"
      ><el-descriptions :column="1" border
        ><el-descriptions-item label="事件"
          ><span class="mono-num">#{{ selected.id }} · {{ selected.action }}</span></el-descriptions-item
        ><el-descriptions-item label="关联 ID"
          ><div class="audit-correlation"
            ><code>{{ selected.correlation_id }}</code
            ><el-button link type="primary" data-testid="audit-copy-correlation" @click="copyCorrelation"
              >复制</el-button
            ><el-button link type="primary" data-testid="audit-trace-correlation" @click="traceCorrelation"
              >同链路事件</el-button
            ></div
          ></el-descriptions-item
        ><el-descriptions-item label="稳定主体"
          ><span class="mono-num"
            >{{ selected.actor_subject_kind }} / account={{ selected.actor_account_id || "—" }} / identity={{
              selected.actor_identity_id || "—"
            }}
            / app={{ selected.actor_app_id || "—" }}</span
          ></el-descriptions-item
        ><el-descriptions-item label="操作人快照"
          >{{ selected.actor }} / {{ selected.role || "—" }}</el-descriptions-item
        ><el-descriptions-item label="来源 IP"
          ><span class="mono-num">{{ selected.ip || "—" }}</span></el-descriptions-item
        ><el-descriptions-item label="对象"
          >{{ selected.object_type || "—" }} / {{ selected.object_id || "—" }}</el-descriptions-item
        ><el-descriptions-item label="时间"
          ><span class="mono-num">{{ formatDateTime(selected.created_at) }}</span></el-descriptions-item
        ></el-descriptions
      ><section class="audit-diff" aria-label="载荷前后差异"
        ><header class="audit-diff-head"><span>字段</span><span>BEFORE</span><span>AFTER</span></header
        ><template v-if="selectedDiff.length"
          ><div v-for="row in selectedDiff" :key="row.key" class="audit-diff-row" :class="`is-${row.state}`"
            ><div class="audit-diff-key"
              ><code>{{ row.key }}</code
              ><em v-if="row.state !== 'same'">{{ DIFF_LABEL[row.state] }}</em></div
            ><span class="audit-diff-value audit-diff-value--before">{{ row.before }}</span
            ><span class="audit-diff-value audit-diff-value--after">{{ row.after }}</span></div
          ></template
        ><p v-else class="audit-diff-empty">该事件无 before/after 载荷记录</p></section
      ><el-alert
        title="载荷受数据库 PII 约束保护"
        type="success"
        :closable="false"
        description="手机号、逐号密文与 HMAC 列表无法写入 audit_log。"
    /></template>
  </el-drawer>
</template>
