<script setup lang="ts">
import { usePagedList } from "../../composables/usePagedList"

import { useMobileResults } from "../../composables/useMobileResults"
import ListPagination from "../../components/ListPagination.vue"

import FilterSeg from "../../components/FilterSeg.vue"

import { ElMessage } from "element-plus"

import { computed, ref, watch } from "vue"

import {
  listRawLogs,
  replayRaw,
  reevaluateRaw,
  type RawCaptureState,
  type RawLogItem,
  type RawParseState,
  type RawReplayEligibility,
} from "../../api/ops"

import { useConfirmActions } from "../../lib/confirm"
import { isSessionAbortError, useSessionOriginGuard } from "../../composables/useSessionGenerationGuard"
import { errorText } from "../../lib/error"
import { formatNumber } from "../../lib/format"
import { DEFAULT_PAGE_SIZE, RAW_SOURCE_LABELS } from "../../lib/labels"
import { formatDateTime } from "../../lib/time"
import EmptyState from "../../components/EmptyState.vue"
import LoadErrorAlert from "../../components/LoadErrorAlert.vue"

const { confirmAuditedAction } = useConfirmActions()
const captureOrigin = useSessionOriginGuard()
const props = defineProps<{ active: boolean }>()

const rawSource = ref<"" | RawLogItem["source"]>("")

const rawProcessed = ref<"" | "true" | "false">("")

const RAW_SOURCE_OPTIONS: { key: string; label: string; value: "" | RawLogItem["source"] }[] = [
  { key: "all", label: "全部", value: "" },
  { key: "report", label: "状态报告", value: "report" },
  { key: "reply", label: "回复", value: "reply" },
]

const RAW_PROCESSED_OPTIONS: { key: string; label: string; value: "" | "true" | "false" }[] = [
  { key: "all", label: "全部", value: "" },
  { key: "false", label: "未处理", value: "false" },
  { key: "true", label: "已处理", value: "true" },
]

const rawEmpty = computed(() =>
  rawSource.value || rawProcessed.value
    ? { title: "没有符合筛选条件的报文", description: "调整来源或处理状态后重新查询，也可重置筛选。" }
    : { title: "暂无原始报文", description: "厂商报文拉取后先以密文落入保险箱，再受控解密解析。" },
)

const rawList = usePagedList({
  fetcher: (page, signal) =>
    listRawLogs(
      {
        page,
        source: rawSource.value || undefined,
        processed: rawProcessed.value === "" ? undefined : rawProcessed.value === "true",
      },
      signal,
    ),
  errorMessage: "运维数据加载失败",
})

const { items: rawLogs, total: rawTotal, page: rawPage } = rawList
const loading = rawList.loading
const errorMessage = rawList.errorMessage
async function load(_tab?: string): Promise<void> {
  if (props.active) await rawList.load()
}
function reloadFromFirstPage(_tab?: string): void {
  rawList.search()
}

function setRawSource(value: "" | RawLogItem["source"]): void {
  if (rawSource.value === value) return
  rawSource.value = value
  reloadFromFirstPage("raw")
}

function setRawProcessed(value: "" | "true" | "false"): void {
  if (rawProcessed.value === value) return
  rawProcessed.value = value
  reloadFromFirstPage("raw")
}

const RAW_CAPTURE_META: Record<RawCaptureState, { label: string; tag: "success" | "warning" | "danger" }> = {
  complete: { label: "完整", tag: "success" },
  complete_too_large: { label: "超限完整", tag: "warning" },
  truncated: { label: "截断", tag: "danger" },
  protocol_invalid: { label: "协议异常", tag: "danger" },
  unknown_legacy: { label: "未分类历史", tag: "warning" },
}

const RAW_PARSE_STATE_LABELS: Record<RawParseState, string> = {
  unattempted: "未尝试",
  transient_failure: "暂态失败",
  protocol_invalid: "协议无效",
  processed: "已处理",
}

const RAW_ELIGIBILITY_LABELS: Record<RawReplayEligibility, string> = {
  automatic: "自动",
  manual: "人工",
  never: "禁止",
}

function canReplay(item: RawLogItem): boolean {
  return (
    !item.processed &&
    ["complete", "complete_too_large"].includes(item.capture_state) &&
    ["unattempted", "transient_failure"].includes(item.parse_state) &&
    ["automatic", "manual"].includes(item.replay_eligibility)
  )
}

/** 未知捕获态（未来枚举）兜底：原值回显 + danger，不崩溃。 */
function captureMeta(state: string): { label: string; tag: "success" | "warning" | "danger" } {
  return RAW_CAPTURE_META[state as RawCaptureState] ?? { label: state, tag: "danger" }
}

/** 重评估只重算解析面与重放资格；后端拒绝截断/协议异常/未分类历史捕获态，前端不展示入口。 */
function canReevaluate(item: RawLogItem): boolean {
  return !item.processed && (item.capture_state === "complete" || item.capture_state === "complete_too_large")
}

/** 未处理且具备自动重放资格的报文由系统接续处理，不按危险态呈现，避免误导人工介入。 */
function replayStatus(item: RawLogItem): { label: string; tag: "success" | "warning" | "danger" } {
  if (item.processed) return { label: "已处理", tag: "success" }
  if (canReplay(item)) {
    return item.replay_eligibility === "automatic"
      ? { label: "待自动重放", tag: "warning" }
      : { label: "可重放", tag: "warning" }
  }
  return { label: "不可重放", tag: "danger" }
}

// 行级动作在途守卫：进入即置位（confirm 之前），拦截确认框期间的重复点击。
const actionBusyId = ref<number | null>(null)

async function replay(item: RawLogItem): Promise<void> {
  item = { ...item }
  if (!canReplay(item) || actionBusyId.value !== null) return
  const isCurrent = captureOrigin()
  actionBusyId.value = item.id
  try {
    if (
      !(await confirmAuditedAction({
        title: "确认报文重放",
        body: `重放 raw #${item.id}：仅允许未处理且载荷完整的报文；重放重新走受控解密解析，不会产生重复下发。`,
        auditNote: "重放行为与操作人将写入审计日志。",
        confirmText: "确认重放",
      }))
    )
      return
    const result = await replayRaw(item.id)
    if (!isCurrent()) return
    if (result.processed) {
      ElMessage.success(`重放完成，处理 ${result.processed_items} 项 · 本次操作已记入审计`)
    } else {
      ElMessage.warning(`已检查 ${result.processed_items} 项，报文仍未全部处理，请查看错误摘要 · 本次操作已记入审计`)
    }
    await load("raw")
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "重放失败"))
  } finally {
    actionBusyId.value = null
  }
}

async function reevaluate(item: RawLogItem): Promise<void> {
  item = { ...item }
  if (!canReevaluate(item) || actionBusyId.value !== null) return
  const isCurrent = captureOrigin()
  actionBusyId.value = item.id
  try {
    if (
      !(await confirmAuditedAction({
        title: "确认重评估报文",
        body: `重评估 raw #${item.id}：按当前 parser 版本重新计算解析面与重放资格，只更新分类事实，不投影业务、不产生重复下发。`,
        auditNote: "重评估行为与操作人将写入审计日志。",
        confirmText: "确认重评估",
      }))
    )
      return
    const result = await reevaluateRaw(item.id)
    if (!isCurrent()) return
    ElMessage.success(
      `重评估完成：解析面 ${RAW_PARSE_STATE_LABELS[result.parse_state]}，重放资格 ${RAW_ELIGIBILITY_LABELS[result.replay_eligibility]} · 本次操作已记入审计`,
    )
    await load("raw")
  } catch (error) {
    if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "重评估失败"))
  } finally {
    actionBusyId.value = null
  }
}
watch(
  () => props.active,
  (active) => {
    if (active) void load()
    else {
      rawList.cancel()
    }
  },
  { immediate: true },
)

const { mobileResults, mobileAttrs } = useMobileResults("原始报文列表", loading)
</script>
<template>
  <div>
    <LoadErrorAlert class="ops-alert" :message="errorMessage" @retry="load()" />
    <section id="ops-panel-raw" v-loading="loading" class="ops-panel" role="tabpanel" aria-labelledby="ops-tab-raw">
      <header class="ops-panel-title"
        ><div><strong>原始报文保险箱</strong><small>密文载荷与完整性摘要不对外返回</small></div></header
      >
      <form class="ops-filter-bar" @submit.prevent>
        <div class="ops-fld"
          ><span>来源</span>
          <FilterSeg
            :model-value="rawSource"
            :options="RAW_SOURCE_OPTIONS"
            button-testid-prefix="ops-raw-source"
            label="报文来源筛选"
            data-testid="ops-raw-source-seg"
            @update:model-value="setRawSource"
          />
        </div>
        <div class="ops-fld"
          ><span>处理状态</span>
          <FilterSeg
            :model-value="rawProcessed"
            :options="RAW_PROCESSED_OPTIONS"
            button-testid-prefix="ops-raw-processed"
            label="处理状态筛选"
            data-testid="ops-raw-processed-seg"
            @update:model-value="setRawProcessed"
          />
        </div>
        <p class="ops-privacy">点选即重查；拉走即消费，完整响应先以 AES-GCM 密文落库，页面只展示无 PII 元数据。</p>
      </form>
      <section v-if="!errorMessage" class="ops-results">
        <el-table :data="rawLogs" row-key="id" class="ops-table"
          ><el-table-column label="RAW" width="80"
            ><template #default="{ row }"
              ><span class="mono-num">{{ row.id }}</span></template
            ></el-table-column
          ><el-table-column label="来源" width="100"
            ><template #default="{ row }">{{ RAW_SOURCE_LABELS[row.source] ?? row.source }}</template></el-table-column
          ><el-table-column label="记录 / customId" min-width="150" align="right"
            ><template #default="{ row }"
              ><span class="mono-num"
                >{{ formatNumber(row.item_count) }} / {{ formatNumber(row.custom_id_count) }}</span
              ></template
            ></el-table-column
          ><el-table-column label="状态" width="110"
            ><template #default="{ row }"
              ><el-tag :type="replayStatus(row).tag">{{ replayStatus(row).label }}</el-tag></template
            ></el-table-column
          ><el-table-column label="完整性" width="120"
            ><template #default="{ row }"
              ><el-tag :type="captureMeta(row.capture_state).tag">{{
                captureMeta(row.capture_state).label
              }}</el-tag></template
            ></el-table-column
          ><el-table-column prop="error" label="错误摘要" min-width="180" /><el-table-column label="时间" width="180"
            ><template #default="{ row }"
              ><time class="mono-time">{{ formatDateTime(row.fetched_at) }}</time></template
            ></el-table-column
          ><el-table-column label="操作" width="130" fixed="right"
            ><template #default="{ row }"
              ><el-button
                v-if="canReplay(row)"
                link
                type="danger"
                :loading="actionBusyId === row.id"
                :disabled="actionBusyId !== null"
                @click="replay(row)"
                >重放</el-button
              ><el-button
                v-if="canReevaluate(row)"
                link
                type="primary"
                :loading="actionBusyId === row.id"
                :disabled="actionBusyId !== null"
                @click="reevaluate(row)"
                >重评估</el-button
              ></template
            ></el-table-column
          ><template #empty><EmptyState :title="rawEmpty.title" :description="rawEmpty.description" /></template
        ></el-table>
        <div ref="mobileResults" v-bind="mobileAttrs" class="ops-mobile-list"
          ><article v-for="item in rawLogs" :key="item.id" :inert="loading ? true : undefined"
            ><header
              ><strong class="mono-num">RAW-{{ item.id }} · {{ RAW_SOURCE_LABELS[item.source] ?? item.source }}</strong
              ><el-tag :type="replayStatus(item).tag">{{ replayStatus(item).label }}</el-tag></header
            ><p
              >{{ formatNumber(item.item_count) }} 项 · {{ formatNumber(item.custom_id_count) }} customId ·
              {{ captureMeta(item.capture_state).label }}</p
            ><small>{{ item.error || formatDateTime(item.fetched_at) }}</small
            ><el-button
              v-if="canReplay(item)"
              link
              type="danger"
              :loading="actionBusyId === item.id"
              :disabled="actionBusyId !== null"
              @click="replay(item)"
              >重放</el-button
            ><el-button
              v-if="canReevaluate(item)"
              link
              type="primary"
              :loading="actionBusyId === item.id"
              :disabled="actionBusyId !== null"
              @click="reevaluate(item)"
              >重评估</el-button
            ></article
          ><EmptyState v-if="!loading && !rawLogs.length" :title="rawEmpty.title" :description="rawEmpty.description"
        /></div>
        <ListPagination
          v-model:page="rawPage"
          :mobile-results="mobileResults"
          :total="rawTotal"
          :page-size="DEFAULT_PAGE_SIZE"
          testid="ops-raw-pagination"
          unit="条"
          @change="load('raw')"
        ></ListPagination>
      </section>
    </section>
  </div>
</template>
