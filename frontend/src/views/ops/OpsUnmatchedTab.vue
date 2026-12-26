<script setup lang="ts">
import { rangeToIsoParams, SHANGHAI_CIVIL_VALUE_FORMAT, type ShanghaiCivilRange } from "../../lib/time"
import { DATE_PICKER_POPPER_OPTIONS } from "../../lib/datePicker"

import { usePagedList } from "../../composables/usePagedList"

import { useMobileResults } from "../../composables/useMobileResults"
import ListPagination from "../../components/ListPagination.vue"

import { ElMessage } from "element-plus"

import { computed, ref, watch } from "vue"

import { createUnmatchedExport, listUnmatched } from "../../api/ops"

import { formatNumber } from "../../lib/format"

import { DEFAULT_PAGE_SIZE, EXPORT_STATUS_LABELS } from "../../lib/labels"

import { phoneProblem } from "../../lib/phone"

import { formatDateTime } from "../../lib/time"

import EmptyState from "../../components/EmptyState.vue"

import LoadErrorAlert from "../../components/LoadErrorAlert.vue"

import PhoneMask from "../../components/PhoneMask.vue"

import ExportPasswordDialog from "../../components/ExportPasswordDialog.vue"
import { useExportTask } from "../../composables/useExportTask"
import { onSessionClearing } from "../../composables/useSessionGenerationGuard"

const props = defineProps<{ active: boolean }>()

const unmatchedPhone = ref("")

const unmatchedRange = ref<ShanghaiCivilRange | null>(null)

const exportDecrypted = ref(false)

const {
  exportTask,
  exportBusy,
  exportError,
  exportTracking,
  start: startExportTask,
  retryTracking: retryExportTracking,
  download: downloadExportFile,
  passwordPrompt: exportPasswordPrompt,
  updateExportPassword,
  confirmExportPassword,
  cancelExportPassword,
} = useExportTask({
  timeoutMessage: "导出状态查询超时（已超过 5 分钟）。同一任务仍在后台，可重新查询，不必再次创建。",
})

const unmatchedEmpty = computed(() =>
  unmatchedPhone.value.trim() || unmatchedRange.value
    ? { title: "没有符合筛选条件的无主报告", description: "调整手机号或时间范围后重新查询，也可重置筛选。" }
    : { title: "暂无迁移期无主报告", description: "无法匹配平台批次的状态报告在此留存，仅供对账核查。" },
)

const unmatchedList = usePagedList({
  fetcher: (page, signal) =>
    listUnmatched({ page, phone: unmatchedPhone.value, ...rangeToIsoParams(unmatchedRange.value) }, signal),
  errorMessage: "运维数据加载失败",
})

const { items: unmatched, total: unmatchedTotal, page: unmatchedPage } = unmatchedList
const loading = unmatchedList.loading
const errorMessage = unmatchedList.errorMessage
const phoneError = computed(() => phoneProblem(unmatchedPhone.value.trim()))

function validPhone(): boolean {
  if (!phoneError.value) return true
  ElMessage.warning(phoneError.value)
  return false
}

/** 重试和翻页也要校验当前输入，避免改了页码却仍显示原页数据。 */
function load(page = unmatchedPage.value): void {
  if (!props.active || !validPhone()) return
  unmatchedPage.value = page
  void unmatchedList.load()
}

function searchUnmatched(): void {
  if (validPhone()) unmatchedList.search()
}

function resetUnmatched(): void {
  unmatchedPhone.value = ""
  unmatchedRange.value = null
  unmatchedList.search()
}

async function exportUnmatched(): Promise<void> {
  if (!validPhone()) return
  const created = await startExportTask(() =>
    createUnmatchedExport(
      {
        phone: unmatchedPhone.value,
        ...rangeToIsoParams(unmatchedRange.value),
      },
      exportDecrypted.value,
    ),
  )
  if (created) ElMessage.success("对账导出任务已创建 · 本次操作已记入审计")
  else if (exportError.value) ElMessage.error(exportError.value)
}

async function downloadUnmatchedExport(): Promise<void> {
  await downloadExportFile("unmatched-reports")
}

function clearUnmatchedState(): void {
  unmatchedList.cancel()
  unmatchedPhone.value = ""
  unmatchedRange.value = null
  exportDecrypted.value = false
  unmatched.value = []
  unmatchedTotal.value = 0
  unmatchedPage.value = 1
  errorMessage.value = ""
}

onSessionClearing(clearUnmatchedState, { runOnDispose: true })
watch(
  () => props.active,
  (active) => {
    if (active) {
      // 保留未输入完的号码和内联提示，切回页签不主动提交无效条件。
      if (!phoneError.value) load()
    } else {
      unmatchedList.cancel()
      // 密码框挂载在 body，切到其他页签时需主动撤销本次输入。
      cancelExportPassword()
    }
  },
  { immediate: true },
)

const { mobileResults, mobileAttrs } = useMobileResults("无主报告列表", loading)
</script>
<template>
  <div>
    <ExportPasswordDialog
      v-if="exportPasswordPrompt"
      :open="exportPasswordPrompt.open"
      :password="exportPasswordPrompt.password"
      @update:password="updateExportPassword"
      @confirm="confirmExportPassword"
      @cancel="cancelExportPassword"
    />
    <LoadErrorAlert class="ops-alert" :message="errorMessage" @retry="load()" />
    <section
      id="ops-panel-unmatched"
      v-loading="loading"
      class="ops-panel"
      role="tabpanel"
      aria-labelledby="ops-tab-unmatched"
    >
      <header class="ops-panel-title"
        ><div
          ><strong>迁移期无主报告</strong><small>无法匹配平台批次的状态报告在此留存，仅供对账核查</small></div
        ></header
      >
      <form class="ops-filter-bar" @submit.prevent="searchUnmatched">
        <label class="ops-fld"
          ><span>手机号</span>
          <el-input
            v-model="unmatchedPhone"
            class="ops-phone"
            inputmode="numeric"
            :aria-invalid="!!phoneError"
            :aria-describedby="phoneError ? 'unmatched-phone-error' : undefined"
            clearable
            placeholder="手机号精确查询"
            data-testid="ops-unmatched-phone"
            aria-label="无主报告手机号"
          />
          <small v-if="phoneError" id="unmatched-phone-error" class="ops-phone-error">{{ phoneError }}</small>
        </label>
        <div class="ops-fld"
          ><span>报告时间</span>
          <label class="sr-only" for="unmatched-start">无主报告开始时间</label>
          <label class="sr-only" for="unmatched-end">无主报告结束时间</label>
          <el-date-picker
            :id="['unmatched-start', 'unmatched-end']"
            v-model="unmatchedRange"
            class="ops-dates"
            type="datetimerange"
            format="YYYY-MM-DD HH:mm"
            :value-format="SHANGHAI_CIVIL_VALUE_FORMAT"
            popper-class="qingluan-date-popper"
            :popper-options="DATE_PICKER_POPPER_OPTIONS"
            range-separator="至"
            start-placeholder="开始时间"
            end-placeholder="结束时间"
          />
        </div>
        <div class="ops-filter-go">
          <el-button type="primary" :loading="loading" data-testid="ops-unmatched-search" @click="searchUnmatched"
            >查询</el-button
          >
          <el-button @click="resetUnmatched">重置</el-button>
          <el-checkbox v-model="exportDecrypted">授权明文</el-checkbox>
          <el-button :loading="exportBusy" @click="exportUnmatched">导出对账</el-button>
        </div>
        <p class="ops-privacy"
          >手机号明文仅随请求体提交，服务端立即转换为 HMAC
          精确查询，不写入日志与存储；勾选「授权明文」导出的文件仍以密文落盘，下载时需重新输入当前认证源密码。</p
        >
      </form>
      <el-alert v-if="exportError" class="ops-alert" :title="exportError" type="error" :closable="false" />
      <el-alert
        v-if="exportTask"
        class="ops-alert"
        :title="`导出任务 #${exportTask.id} · ${EXPORT_STATUS_LABELS[exportTask.status] ?? exportTask.status}`"
        :type="exportTask.status === 'failed' ? 'error' : 'success'"
        :closable="false"
        ><template #default
          ><div class="export-task-detail"
            ><span v-if="exportTask.row_count !== null" class="mono-num"
              >{{ formatNumber(exportTask.row_count) }} 行</span
            ><span v-if="exportTask.expires_at" class="mono-num"
              >有效期至 {{ formatDateTime(exportTask.expires_at) }}</span
            ><el-button
              v-if="exportTask.status === 'done' && exportTask.download_url"
              data-testid="download-unmatched-export"
              type="primary"
              link
              @click="downloadUnmatchedExport"
              >下载 CSV</el-button
            ><el-button
              v-if="exportTracking === 'paused'"
              data-testid="unmatched-export-retry"
              type="primary"
              link
              @click="retryExportTracking"
              >重新查询</el-button
            ></div
          ></template
        ></el-alert
      >
      <section v-if="!errorMessage" class="ops-results">
        <el-table :data="unmatched" row-key="id" class="ops-table"
          ><el-table-column label="号码" width="140"
            ><template #default="{ row }"><PhoneMask :value="row.phone_mask" /></template></el-table-column
          ><el-table-column label="customId" min-width="170"
            ><template #default="{ row }"
              ><code class="ops-hash" :title="row.custom_id || ''">{{ row.custom_id || "—" }}</code></template
            ></el-table-column
          ><el-table-column label="厂商任务" min-width="150"
            ><template #default="{ row }"
              ><code class="ops-hash" :title="row.vendor_task_id || ''">{{ row.vendor_task_id || "—" }}</code></template
            ></el-table-column
          ><el-table-column prop="report_desc" label="结果" width="120" /><el-table-column label="报告时间" width="180"
            ><template #default="{ row }"
              ><time class="mono-time">{{ formatDateTime(row.report_time) }}</time></template
            ></el-table-column
          ><template #empty
            ><EmptyState :title="unmatchedEmpty.title" :description="unmatchedEmpty.description" /></template
        ></el-table>
        <div ref="mobileResults" v-bind="mobileAttrs" class="ops-mobile-list"
          ><article v-for="item in unmatched" :key="item.id" :inert="loading ? true : undefined"
            ><header><PhoneMask :value="item.phone_mask" /><el-tag type="warning">无主报告</el-tag></header
            ><code>{{ item.custom_id || "—" }}</code
            ><p>{{ item.report_desc || "未知结果" }} · {{ formatDateTime(item.report_time) }}</p></article
          ><EmptyState
            v-if="!loading && !unmatched.length"
            :title="unmatchedEmpty.title"
            :description="unmatchedEmpty.description"
        /></div>
        <ListPagination
          :mobile-results="mobileResults"
          :page="unmatchedPage"
          :total="unmatchedTotal"
          :page-size="DEFAULT_PAGE_SIZE"
          testid="ops-unmatched-pagination"
          unit="条"
          @update:page="load"
        ></ListPagination>
      </section>
    </section>
  </div>
</template>
