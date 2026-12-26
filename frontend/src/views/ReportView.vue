<script setup lang="ts">
import { computed, onMounted } from "vue"
import { useRouter, type Router } from "vue-router"

import EmptyState from "../components/EmptyState.vue"
import ExportPasswordDialog from "../components/ExportPasswordDialog.vue"
import FilterSeg from "../components/FilterSeg.vue"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import ReportMobileSort from "../components/ReportMobileSort.vue"
import ReportTrendChart from "../components/ReportTrendChart.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { formatNumber } from "../lib/format"
import { CATEGORY_OPTIONS } from "../lib/labels"
import { shanghaiDateKey } from "../lib/time"
import { DATE_PICKER_POPPER_OPTIONS } from "../lib/datePicker"
import {
  audienceOptions,
  composeWidth,
  dimColor,
  formatRate,
  granularityLabel,
  granularityOptions,
  groupByOptions,
  metricOptions,
  rankWidth,
  rateClass,
  reportRowKey,
  shareOf,
  statusLabel,
} from "./report/reportModel"
import { useReportWorkspace } from "./report/useReportWorkspace"

const isMobile = useMobileLayout(640)
const {
  dateRange,
  granularity,
  groupBy,
  category,
  audience,
  result,
  decrypted,
  metric,
  pageSize,
  canDecrypt,
  filters,
  filtersDirty,
  scopeLabel,
  reportHints,
  dimLabel,
  periodAverage,
  periodPeak,
  segmentsPerMessage,
  rangeDays,
  trendLegend,
  averageLabel,
  sortState,
  reportTable,
  pagedItems,
  page,
  loading,
  errorMessage,
  exportTask,
  exportLoading,
  exportError,
  exportTracking,
  retryExportTracking,
  exportPasswordPrompt,
  updateExportPassword,
  confirmExportPassword,
  cancelExportPassword,
  load,
  onSortChange,
  onMobileSortField,
  toggleSortOrder,
  changePage,
  changeMetric,
  changeAudience,
  resetFilters,
  createExport,
  download,
} = useReportWorkspace()

// 聚合消息总数还包含 pending / sent，可能有已取消等未下发记录。只展示同一快照的构成差额。
const withoutResult = computed(() => {
  const summary = result.value?.summary
  if (!summary) return 0
  return Math.max(0, summary.total - summary.delivered - summary.failed - summary.unknown)
})

const router = useRouter() as Router | undefined

function goBatches(event: MouseEvent): void {
  if (!router || event.defaultPrevented || event.button !== 0) return
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  event.preventDefault()
  void router.push("/batches")
}

onMounted(() => void load())
</script>

<template>
  <ExportPasswordDialog
    v-if="exportPasswordPrompt"
    :open="exportPasswordPrompt.open"
    :password="exportPasswordPrompt.password"
    @update:password="updateExportPassword"
    @confirm="confirmExportPassword"
    @cancel="cancelExportPassword"
  />
  <section class="page-heading report-heading">
    <div>
      <p class="eyebrow">ANALYTICS / 统计报表</p>
      <h1>统计报表</h1>
      <p>日、周、月多维聚合，消息数与受理计费估算使用同一事实源。</p>
    </div>
    <span class="report-scope" data-testid="report-scope"><i></i>当前口径：{{ scopeLabel }}</span>
  </section>

  <form class="report-filter-bar" @submit.prevent="load(filters)">
    <div class="report-fld">
      <span>周期</span>
      <FilterSeg v-model="granularity" :options="granularityOptions" label="周期" />
    </div>
    <div class="report-fld">
      <span>维度</span>
      <FilterSeg v-model="groupBy" :options="groupByOptions" button-testid-prefix="report-group" label="维度" />
    </div>
    <div class="report-fld">
      <span>发送</span>
      <FilterSeg
        :model-value="audience"
        :options="audienceOptions"
        label="发送类型"
        button-testid-prefix="report-audience"
        @update:model-value="changeAudience"
      />
    </div>
    <div class="report-fld">
      <span>类别</span>
      <el-select v-model="category" class="report-pill-select" aria-label="类别">
        <el-option label="全部类别" value="all" />
        <el-option v-for="option in CATEGORY_OPTIONS" :key="option.value" :label="option.label" :value="option.value" />
      </el-select>
    </div>
    <div class="report-fld">
      <span>范围</span>
      <label class="sr-only" for="report-start">报表开始日期</label>
      <label class="sr-only" for="report-end">报表结束日期</label>
      <el-date-picker
        :id="['report-start', 'report-end']"
        v-model="dateRange"
        type="daterange"
        popper-class="qingluan-date-popper"
        :popper-options="DATE_PICKER_POPPER_OPTIONS"
        value-format="YYYY-MM-DD"
        range-separator="→"
        title="清空后恢复近 30 天"
        start-placeholder="开始日期"
        end-placeholder="结束日期"
      />
    </div>
    <el-button type="primary" native-type="submit" class="report-filter-go" :loading="loading">查询</el-button>
    <el-button data-testid="report-reset" @click="resetFilters">重置</el-button>
    <el-button :loading="exportLoading" @click="createExport">导出明细 CSV</el-button>
    <el-checkbox v-if="canDecrypt" v-model="decrypted" class="report-decrypted">含明文手机号</el-checkbox>
  </form>
  <p v-if="filtersDirty" class="report-dirty-hint">筛选条件已变更，点击「查询」刷新结果。</p>
  <p v-if="reportHints.length" class="report-freshness-hint" data-testid="report-freshness-hint">
    {{ reportHints.join(" ") }}
    <a
      v-if="dateRange[1] >= shanghaiDateKey()"
      class="report-batch-link"
      data-testid="report-batch-status-link"
      href="/batches"
      @click="goBatches"
      >查看批次状态</a
    >
  </p>

  <div v-if="exportTask || exportError" class="export-strip" data-testid="export-strip">
    <template v-if="exportTask">
      <span class="export-tag" :class="exportTask.status">{{ statusLabel[exportTask.status] }}</span>
      <span class="export-id"
        >导出明细 <code>#{{ exportTask.id.slice(0, 8) }}</code></span
      >
      <strong v-if="exportTask.row_count !== null">{{ formatNumber(exportTask.row_count) }} 行</strong>
      <span class="export-mode">{{ exportTask.decrypted ? "明文导出 · 已记审计" : "掩码导出 · 不含明文手机号" }}</span>
      <small v-if="exportTask.expires_at"
        >保留至
        {{
          Number.isNaN(Date.parse(exportTask.expires_at))
            ? exportTask.expires_at.slice(0, 10)
            : shanghaiDateKey(new Date(exportTask.expires_at))
        }}</small
      >
      <el-button v-if="exportTask.download_url" link type="primary" class="export-download" @click="download"
        >下载 CSV ↓</el-button
      >
      <el-button
        v-if="exportTracking === 'paused'"
        link
        type="primary"
        data-testid="export-retry-tracking"
        @click="retryExportTracking"
        >重新查询</el-button
      >
    </template>
    <el-alert v-if="exportError" :title="exportError" type="error" :closable="false" class="export-strip-error" />
  </div>

  <LoadErrorAlert class="report-error" :message="errorMessage" retry-text="重新查询" @retry="load()" />

  <template v-if="result">
    <section class="report-kpis" aria-label="区间关键指标">
      <el-card shadow="never" class="report-kpi">
        <span>消息数</span>
        <strong>{{ formatNumber(result.summary.total) }}</strong>
        <small>{{ result.start }} — {{ result.end }}{{ rangeDays === null ? "" : ` · ${rangeDays} 天` }}</small>
        <p class="kpi-foot">
          {{ averageLabel }} {{ periodAverage === null ? "—" : formatNumber(periodAverage) }} · 峰值
          {{ periodPeak === null ? "—" : `${periodPeak[0].slice(5)}（${formatNumber(periodPeak[1])}）` }}
        </p>
      </el-card>
      <el-card shadow="never" class="report-kpi">
        <span>受理计费估算</span>
        <strong>{{ formatNumber(result.summary.total_segments) }}</strong>
        <small>单位：计费条。包含已取消及下发前剔除等未下发记录，不代表厂商实际账单。</small>
        <p class="kpi-foot">条 / 消息 {{ segmentsPerMessage }}</p>
      </el-card>
      <el-card shadow="never" class="report-kpi">
        <span>成功率</span>
        <strong>{{ formatRate(result.summary.success_rate) }}</strong>
        <small>送达 /（送达 + 失败），未知与其他不入分母</small>
        <div class="kpi-kv"
          ><span>送达</span><b>{{ formatNumber(result.summary.delivered) }}</b></div
        >
        <div class="kpi-kv"
          ><span>失败</span><b class="neg">{{ formatNumber(result.summary.failed) }}</b></div
        >
      </el-card>
      <el-card shadow="never" class="report-kpi">
        <span>结果构成</span>
        <strong>{{ formatNumber(result.summary.unknown) }}<small class="strong-note">未知 / 其他</small></strong>
        <div class="compose-strip" aria-label="结果构成">
          <i
            class="d"
            :style="{ width: composeWidth(result.summary.delivered, result.summary.total) }"
            :title="`送达 ${formatNumber(result.summary.delivered)}`"
          ></i
          ><i
            class="f"
            :style="{ width: composeWidth(result.summary.failed, result.summary.total) }"
            :title="`失败 ${formatNumber(result.summary.failed)}`"
          ></i
          ><i
            class="u"
            :style="{ width: composeWidth(result.summary.unknown, result.summary.total) }"
            :title="`未知 / 其他 ${formatNumber(result.summary.unknown)}`"
          ></i>
          <i
            v-if="withoutResult"
            class="without-result"
            :style="{ width: composeWidth(withoutResult, result.summary.total) }"
            :title="`未计入上述结果 ${formatNumber(withoutResult)} 条`"
          ></i>
        </div>
        <div class="kpi-kv compose-shares"
          ><span>送达 {{ shareOf(result.summary.delivered, result.summary.total) }}</span
          ><span>失败 {{ shareOf(result.summary.failed, result.summary.total) }}</span
          ><span>未知 / 其他 {{ shareOf(result.summary.unknown, result.summary.total) }}</span></div
        >
        <p v-if="withoutResult" class="kpi-foot" data-testid="report-without-result">
          另有 {{ formatNumber(withoutResult) }} 条（{{
            shareOf(withoutResult, result.summary.total)
          }}）未计入上述结果，可能包含未下发记录。
        </p>
      </el-card>
    </section>

    <section class="report-main-grid">
      <el-card shadow="never" class="report-chart-card">
        <template #header>
          <div class="panel-title">
            <div
              ><strong>发送趋势 · 按{{ dimLabel }}堆叠</strong
              ><small>{{ granularityLabel[result.granularity] }}粒度 · Top 5 + 其他归并</small></div
            >
            <FilterSeg
              :model-value="metric"
              :options="metricOptions"
              class="filter-seg--pill"
              label="趋势指标"
              @update:model-value="changeMetric"
            />
          </div>
        </template>
        <ReportTrendChart
          v-if="result.trend.periods.length"
          :trend="result.trend"
          :metric="result.metric"
          :start="result.start"
          :end="result.end"
          :granularity="result.granularity"
        />
        <div v-if="result.trend.periods.length" class="trend-legend">
          <span v-for="(dim, index) in trendLegend" :key="`${dim.is_other}-${dim.dim_value}`">
            <i :style="{ background: dimColor(index) }"></i>{{ dim.dim_label }}
          </span>
          <em>Top 5 + 其他归并 · 加法聚合</em>
        </div>
        <EmptyState v-else title="当前条件没有统计数据" description="调整日期、类别或分组方式后重新查询。" />
      </el-card>

      <el-card shadow="never" class="report-rank-card">
        <template #header>
          <div class="panel-title">
            <div
              ><strong>维度排行 · {{ dimLabel }}</strong
              ><small
                >按{{ result.metric === "total" ? "消息数" : "受理计费估算" }} · Top 5 + 其他 · 完整筛选范围</small
              ></div
            >
            <span>共 {{ formatNumber(result.dimension_total) }} 个{{ dimLabel }}</span>
          </div>
        </template>
        <ul v-if="result.dim_summary.length" class="rank-list">
          <li v-for="(dim, index) in result.dim_summary" :key="`${dim.is_other}-${dim.dim_value}`">
            <span class="rank-name" :title="dim.dim_label">{{ dim.dim_label }}</span>
            <div class="rank-track"
              ><i
                :style="{
                  width: rankWidth(dim[result.metric], result.dim_summary, result.metric),
                  background: dimColor(index),
                }"
              ></i
            ></div>
            <span class="rank-num">
              <b>{{ formatNumber(dim[result.metric]) }}</b>
              <small>
                {{ shareOf(dim[result.metric], result.summary[result.metric]) }} ·
                {{ result.metric === "total" ? "受理计费估算" : "消息数" }}
                {{ formatNumber(result.metric === "total" ? dim.total_segments : dim.total) }}
              </small>
            </span>
            <span class="rate-chip" :class="rateClass(dim.success_rate)">{{ formatRate(dim.success_rate) }}</span>
          </li>
        </ul>
        <EmptyState v-else title="暂无维度数据" description="调整日期、类别或分组方式后重新查询。" />
        <p class="rank-note">成功率由服务端按统一口径返回；芯片着色（≥98 绿 / 95–98 黄 / &lt;95 红）仅为展示阈值。</p>
      </el-card>
    </section>

    <el-card shadow="never" class="report-table-card">
      <template #header>
        <div class="panel-title">
          <div
            ><strong>明细 · 周期 × {{ dimLabel }}</strong
            ><small>点击列头排序</small></div
          >
          <span>共 {{ formatNumber(result.total) }} 行</span>
        </div>
      </template>
      <div v-loading="loading" class="report-detail-body">
        <EmptyState
          v-if="!loading && result.total === 0"
          class="report-detail-empty"
          title="暂无明细数据"
          description="调整日期、类别或分组方式后重新查询。"
        />
        <template v-else>
          <ReportMobileSort
            :prop="sortState.prop"
            :order="sortState.order"
            @field="onMobileSortField"
            @toggle="toggleSortOrder"
          />
          <el-table
            v-if="!isMobile && (loading || pagedItems.length)"
            ref="reportTable"
            :data="pagedItems"
            class="report-table"
            :fit="false"
            :row-key="reportRowKey"
            :default-sort="{ prop: sortState.prop, order: sortState.order }"
            @sort-change="onSortChange"
          >
            <el-table-column prop="period_start" label="周期" width="120" sortable="custom"
              ><template #default="{ row }"
                ><span class="mono-num">{{ row.period_start }}</span></template
              ></el-table-column
            >
            <el-table-column prop="dim_label" :label="dimLabel" min-width="140" />
            <el-table-column prop="total" label="消息数" width="100" align="right" sortable="custom"
              ><template #default="{ row }"
                ><span class="mono-num">{{ formatNumber(row.total) }}</span></template
              ></el-table-column
            >
            <el-table-column prop="total_segments" label="受理计费估算" width="140" align="right" sortable="custom"
              ><template #default="{ row }"
                ><span class="mono-num">{{ formatNumber(row.total_segments) }}</span></template
              ></el-table-column
            >
            <el-table-column prop="delivered" label="送达" width="90" align="right"
              ><template #default="{ row }"
                ><span class="mono-num">{{ formatNumber(row.delivered) }}</span></template
              ></el-table-column
            >
            <el-table-column prop="failed" label="失败" width="80" align="right"
              ><template #default="{ row }"
                ><span class="mono-num">{{ formatNumber(row.failed) }}</span></template
              ></el-table-column
            >
            <el-table-column prop="unknown" label="未知 / 其他" width="110" align="right"
              ><template #default="{ row }"
                ><span class="mono-num">{{ formatNumber(row.unknown) }}</span></template
              ></el-table-column
            >
            <el-table-column prop="success_rate" label="成功率" width="110" align="right" sortable="custom"
              ><template #default="{ row }"
                ><span class="rate-chip" :class="rateClass(row.success_rate)">{{
                  formatRate(row.success_rate)
                }}</span></template
              ></el-table-column
            >
          </el-table>
          <ListPagination
            v-if="result.total > 0"
            v-model:page="page"
            :total="result.total"
            :page-size="pageSize"
            :show-count="false"
            class="report-pager"
            @change="changePage(page)"
          ></ListPagination>
          <div class="report-mobile-list"
            ><article v-for="item in pagedItems" :key="`${item.period_start}-${item.dim_value}`"
              ><header
                ><time>{{ item.period_start }}</time
                ><strong>{{ item.dim_label }}</strong></header
              ><dl
                ><div
                  ><dt>消息数</dt><dd>{{ formatNumber(item.total) }}</dd></div
                ><div
                  ><dt>受理计费估算</dt><dd>{{ formatNumber(item.total_segments) }}</dd></div
                ><div
                  ><dt>成功率</dt><dd>{{ formatRate(item.success_rate) }}</dd></div
                ></dl
              ><p class="mono-num"
                >送达 {{ formatNumber(item.delivered) }} · 失败 {{ formatNumber(item.failed) }} · 未知 / 其他
                {{ formatNumber(item.unknown) }}</p
              ></article
            ></div
          >
        </template>
      </div>
    </el-card>
  </template>
</template>
