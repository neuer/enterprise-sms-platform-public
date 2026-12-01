<script setup lang="ts">
import { onMounted } from "vue"

import type { SecurityDailyReport } from "../api/securityDaily"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import MobileFilterToggle from "../components/MobileFilterToggle.vue"
import SecurityDailyConfigDialog from "../components/SecurityDailyConfigDialog.vue"
import SecurityDailyOverviewPanel from "../components/SecurityDailyOverviewPanel.vue"
import SecurityDailyReportDetail from "../components/SecurityDailyReportDetail.vue"
import { useConfirmActions } from "../lib/confirm"
import { vRowActivate } from "../lib/directives"
import {
  deliverySegOptions,
  describeSecurityDailyReport,
  displayMoment,
  generationSegOptions,
  statusLabel,
  statusSegOptions,
  tagType,
} from "../lib/securityDailyDisplay"
import { useSecurityDailyWorkspace } from "./security-daily/useSecurityDailyWorkspace"

const { confirmAuditedAction } = useConfirmActions()
const {
  overview,
  detailLoading,
  delivering,
  previewLoading,
  overviewErrorMessage,
  selected,
  drawerOpen,
  previewText,
  previewOpen,
  configOpen,
  configLoading,
  generationLoading,
  filters,
  filtersCollapsed,
  filtering,
  reportsEmptyTitle,
  reportsEmptyDescription,
  reports,
  total,
  loading,
  reportsErrorMessage,
  loadReports,
  loadOverview,
  search,
  resetFilters,
  setStatus,
  setGenerationStatus,
  setDeliveryStatus,
  openConfiguration,
  refresh,
  generateReport,
  openReport,
  openPreview,
  requestDelivery,
  canSend,
  canRetry,
  openRow,
} = useSecurityDailyWorkspace({
  confirmAuditedAction,
  deliveryAcceptedMessage: "投递请求已受理，状态将在投递器回写后更新 · 本次操作已记入审计",
})

function reportCopy(report: SecurityDailyReport) {
  return describeSecurityDailyReport(report)
}

onMounted(() => void refresh())
</script>

<template>
  <section class="page-heading security-daily-heading">
    <div>
      <p class="eyebrow">SECURITY DAILY / 安全日报</p>
      <h1>安全日报</h1>
      <p
        >固定 08:00（北京时间）汇总前一自然日；页面只展示脱敏结构化证据，手机号与密钥永不进入界面，Resend Key
        保存后不回显。写操作全部写入审计。</p
      >
    </div>
    <div class="security-daily-heading-actions">
      <el-button :loading="configLoading" @click="openConfiguration">配置邮件</el-button>
      <el-button :disabled="!overview?.enabled" :loading="generationLoading" @click="generateReport"
        >立即生成</el-button
      >
      <el-button :loading="loading" @click="refresh">刷新</el-button>
    </div>
  </section>

  <LoadErrorAlert class="security-daily-alert" :message="overviewErrorMessage" @retry="loadOverview" />

  <SecurityDailyOverviewPanel v-if="overview" :overview="overview" />

  <div>
    <form
      class="security-daily-filter-bar filter-collapsible"
      :class="{ 'is-collapsed': filtersCollapsed }"
      @submit.prevent="search"
    >
      <div class="security-daily-fld">
        <span>报告日期</span>
        <div class="security-daily-dates">
          <el-date-picker
            v-model="filters.dateFrom"
            class="security-daily-date"
            type="date"
            value-format="YYYY-MM-DD"
            popper-class="qingluan-date-popper"
            clearable
            placeholder="起始日期"
            data-testid="security-daily-date-from"
          />
          <el-date-picker
            v-model="filters.dateTo"
            class="security-daily-date"
            type="date"
            value-format="YYYY-MM-DD"
            popper-class="qingluan-date-popper"
            clearable
            placeholder="结束日期"
            data-testid="security-daily-date-to"
          />
        </div>
      </div>
      <div class="security-daily-fld filter-keep">
        <span>安全状态</span>
        <FilterSeg
          :model-value="filters.status"
          :options="statusSegOptions"
          button-testid-prefix="security-daily-status"
          class="filter-seg--compact"
          label="安全状态筛选"
          data-testid="security-daily-status-seg"
          @update:model-value="setStatus"
        />
      </div>
      <div class="security-daily-fld">
        <span>生成状态</span>
        <FilterSeg
          :model-value="filters.generationStatus"
          :options="generationSegOptions"
          button-testid-prefix="security-daily-generation"
          class="filter-seg--compact"
          label="生成状态筛选"
          data-testid="security-daily-generation-seg"
          @update:model-value="setGenerationStatus"
        />
      </div>
      <div class="security-daily-fld">
        <span>投递状态</span>
        <FilterSeg
          :model-value="filters.deliveryStatus"
          :options="deliverySegOptions"
          button-testid-prefix="security-daily-delivery"
          class="filter-seg--compact"
          label="投递状态筛选"
          data-testid="security-daily-delivery-seg"
          @update:model-value="setDeliveryStatus"
        />
      </div>
      <MobileFilterToggle
        v-model:collapsed="filtersCollapsed"
        :active-count="
          (filters.dateFrom || filters.dateTo ? 1 : 0) +
          (filters.generationStatus ? 1 : 0) +
          (filters.deliveryStatus ? 1 : 0)
        "
      />
      <div class="security-daily-filter-go filter-keep">
        <el-button data-testid="security-daily-search" type="primary" native-type="submit" :loading="loading"
          >查询</el-button
        >
        <el-button data-testid="security-daily-reset" @click="resetFilters">重置</el-button>
      </div>
    </form>
    <p class="security-daily-privacy"
      >安全 / 生成 /
      投递状态点选即重查，报告日期经「查询」生效并先校验起止先后；筛选与分页均在服务端执行，不走「接口全量返回 ·
      前端过滤」。页面只展示脱敏结构化证据，手机号与密钥不进入本页。</p
    >
  </div>

  <aside class="security-daily-rules" aria-label="脱敏边界、配置例外与投递语义">
    <div
      ><span>脱敏边界</span><p>页面只展示脱敏结构化证据，手机号与密钥永不进入界面；详情与预览同样只是只读投影。</p></div
    >
    <div
      ><span>配置例外</span
      ><p>Resend Key 明文仅存专用配置并同步独立投递器，审计只记 configured 状态与收件人数量；Key 保存后不回显。</p></div
    >
    <div
      ><span>投递语义</span
      ><p>投递由独立投递器执行并回写状态，页面查询时惰性同步；投递失败可重试，同日重复投递有幂等保护。</p></div
    >
  </aside>

  <LoadErrorAlert class="security-daily-alert" :message="reportsErrorMessage" @retry="loadReports" />

  <section class="security-daily-results">
    <template v-if="reports.length || loading">
      <el-table v-loading="loading" :data="reports" row-key="id" class="security-daily-table" @row-click="openRow">
        <el-table-column prop="id" label="记录" width="75" />
        <el-table-column prop="report_date" label="报告日期" width="120" />
        <el-table-column label="安全状态" width="105"
          ><template #default="scope"
            ><el-tag :type="tagType(scope.row.status)" size="small">{{
              statusLabel(scope.row.status)
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column label="生成方式" width="90"
          ><template #default="scope"
            ><el-tag :type="scope.row.generation_source === 'manual' ? 'warning' : 'info'" size="small">{{
              scope.row.generation_source === "manual" ? "手动" : "自动"
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column label="生成" width="110"
          ><template #default="scope"
            ><el-tag :type="tagType(scope.row.generation_status)" size="small">{{
              reportCopy(scope.row).generationLabel
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column label="投递" width="125"
          ><template #default="scope"
            ><el-tag :type="reportCopy(scope.row).deliveryTagType" size="small">{{
              reportCopy(scope.row).deliveryLabel
            }}</el-tag></template
          ></el-table-column
        >
        <el-table-column prop="recipient_count" label="收件人数" width="90" />
        <el-table-column label="生成时间" width="170"
          ><template #default="scope"
            ><time>{{ displayMoment(scope.row.generated_at) }}</time></template
          ></el-table-column
        >
        <el-table-column label="投递时间" width="170"
          ><template #default="scope"
            ><time>{{ displayMoment(scope.row.delivered_at) }}</time></template
          ></el-table-column
        >
        <el-table-column prop="retry_count" label="重试" width="65" />
        <el-table-column label="最新错误" min-width="180"
          ><template #default="scope">{{ scope.row.last_error ?? "—" }}</template></el-table-column
        >
        <el-table-column label="操作" width="170" fixed="right"
          ><template #default="scope"
            ><el-button
              v-row-activate="() => openReport(scope.row.id)"
              link
              type="primary"
              :aria-label="`查看 ${scope.row.report_date} 安全日报详情`"
              @click.stop="openReport(scope.row.id)"
              >查看详情</el-button
            ><el-button
              v-if="canRetry(scope.row)"
              link
              type="warning"
              :aria-label="`处理 ${scope.row.report_date} 安全日报的投递失败`"
              @click.stop="openReport(scope.row.id)"
              >处理失败</el-button
            ></template
          ></el-table-column
        >
      </el-table>
    </template>
    <div v-else-if="!reportsErrorMessage && filtering" class="security-daily-empty-action">
      <EmptyState title="没有符合筛选条件的安全日报" description="调整报告日期或状态筛选后重新查询。" />
      <el-button data-testid="security-daily-clear-filters" @click="resetFilters">清除筛选</el-button>
    </div>
    <div v-else-if="!reportsErrorMessage" class="security-daily-empty-action">
      <EmptyState :title="reportsEmptyTitle" :description="reportsEmptyDescription" />
    </div>

    <ListPagination
      v-model:page="filters.page"
      :total="total"
      :page-size="filters.pageSize"
      unit="条"
      @change="loadReports"
    ></ListPagination>
  </section>

  <el-drawer v-model="drawerOpen" title="安全日报详情" size="min(760px, 92vw)" :teleported="false">
    <el-skeleton v-if="detailLoading" :rows="8" animated />
    <SecurityDailyReportDetail
      v-else-if="selected"
      :selected="selected"
      :preview-loading="previewLoading"
      :delivering="delivering"
      :can-send="canSend(selected)"
      :can-retry="canRetry(selected)"
      @preview="openPreview"
      @deliver="requestDelivery"
    />
  </el-drawer>

  <el-dialog v-model="previewOpen" title="安全日报纯文本预览" width="min(720px, 92vw)">
    <pre class="security-preview-text">{{ previewText }}</pre>
  </el-dialog>

  <SecurityDailyConfigDialog v-model="configOpen" @saved="refresh" @loading="configLoading = $event" />
</template>
