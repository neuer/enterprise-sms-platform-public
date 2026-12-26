<script setup lang="ts">
import { computed, onMounted, ref } from "vue"

import { getApproval, type ApprovalSort, type ApprovalStatus } from "../api/approvals"
import ApprovalList from "../components/ApprovalList.vue"
import FilterSeg from "../components/FilterSeg.vue"
import ListPagination from "../components/ListPagination.vue"
import { useMobileResults } from "../composables/useMobileResults"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import MobileFilterToggle from "../components/MobileFilterToggle.vue"
import {
  APPROVAL_REASON_MAX,
  REVIEW_STALE_TEXT,
  deciderLabel,
  drawerStatusLine as drawerStatusText,
  formatSchedule,
  laneLabel,
  previewDecision,
} from "../lib/approvalReview"
import { categoryLabel, formatSegments, triggerRule } from "../lib/approvalText"
import { codePointLength } from "../lib/codePoints"
import { formatNumber } from "../lib/format"
import { statusOptionsOf } from "../lib/labels"
import { formatDateTime, formatHms } from "../lib/time"
import { useApprovalWorkspace } from "./approval/useApprovalWorkspace"

const {
  session,
  status,
  category,
  dept,
  q,
  sort,
  counts,
  decidingId,
  now,
  drawerOpen,
  selected,
  detail,
  detailLoading,
  decisionReason,
  decisionReasonTrimmed,
  canDecideSelected,
  selectedCountdown,
  lastUpdatedAt,
  review,
  reviewStale,
  items,
  total,
  page,
  loading,
  errorMessage,
  load,
  search,
  resetFilters,
  onStatusChange,
  showDetail,
  closeDrawer,
  onQuick,
  onStaleReview,
  submitDrawerDecision,
  startWorkspace,
} = useApprovalWorkspace(getApproval)

const { mobileResults, mobileAttrs } = useMobileResults("审批记录", loading)
const filtersCollapsed = ref(true)
const collapsedActiveCount = computed(
  () =>
    (category.value ? 1 : 0) +
    (dept.value.trim() ? 1 : 0) +
    (q.value.trim() ? 1 : 0) +
    (sort.value === (status.value === "pending" ? "expires_asc" : "decided_desc") ? 0 : 1),
)

const statusTabs = statusOptionsOf(["pending", "approved", "rejected", "expired"] as const).map((option) =>
  option.value === "pending" ? { ...option, label: "待审批" } : option,
)

const sortOptions: Array<{ value: ApprovalSort; label: string }> = [
  { value: "expires_asc", label: "临期优先" },
  { value: "created_desc", label: "最新提交" },
  { value: "decided_desc", label: "最近决策" },
]

function statusLabel(value: ApprovalStatus): string {
  return statusTabs.find((tab) => tab.value === value)?.label ?? value
}

function countOf(value: unknown): number {
  return counts.value[String(value) as ApprovalStatus] ?? 0
}

function urgentOf(value: unknown): number {
  return value === "pending" ? counts.value.pending_urgent : 0
}

const drawerStatusLine = computed(() =>
  selected.value
    ? drawerStatusText(selected.value.status, selectedCountdown.value, statusLabel(selected.value.status))
    : "",
)

const contentMeta = computed(() => {
  const content = detail.value?.content
  const segments = selected.value?.segments
  if (!content) return null
  const parts = [`${codePointLength(content)} 字`]
  if (segments !== null && segments !== undefined) parts.push(`计费 ${segments} 计费条/号码`)
  return parts.join(" · ")
})

onMounted(() => {
  startWorkspace()
})
</script>

<template>
  <section class="page-heading approval-heading">
    <div>
      <p class="eyebrow">GOVERNANCE / 审批流转</p>
      <h1>审批中心</h1>
      <p>Web 发送达阈值进入审批；超时未决自动过期并释放配额。</p>
    </div>
    <div class="approval-head-side">
      <span class="approval-counts-pill" data-testid="approval-counts-pill"
        ><b>{{ counts.pending }}</b> 待审 ·
        <span :class="{ 'is-hot': counts.pending_urgent > 0 }">{{ counts.pending_urgent }} 临期</span></span
      >
      <span class="approval-role"><i></i>当前身份 · {{ session.roleLabel }}</span>
    </div>
  </section>

  <div class="approval-filter-bar filter-collapsible" :class="{ 'is-collapsed': filtersCollapsed }">
    <div class="approval-fld filter-keep">
      <span>状态</span>
      <FilterSeg
        :model-value="status"
        :options="statusTabs"
        data-testid="approval-status-seg"
        button-testid-prefix="approval-status"
        label="审批状态"
        @update:model-value="onStatusChange"
      >
        <template #option="{ option }">
          {{ option.label }}
          <span class="approval-seg-count" :class="{ 'is-hot': urgentOf(option.value) > 0 }">{{
            countOf(option.value)
          }}</span>
        </template>
      </FilterSeg>
    </div>
    <div class="approval-fld">
      <label for="approval-category">类别</label>
      <el-select
        id="approval-category"
        v-model="category"
        class="approval-pill-select"
        data-testid="approval-category-filter"
        :empty-values="[null, undefined]"
        @change="search"
      >
        <el-option label="全部类别" value="" />
        <el-option label="通知" value="notice" />
        <el-option label="营销" value="market" />
      </el-select>
    </div>
    <div class="approval-fld">
      <label for="approval-dept">部门</label>
      <el-input
        id="approval-dept"
        v-model="dept"
        placeholder="模糊匹配部门"
        clearable
        maxlength="32"
        data-testid="approval-dept-filter"
        @change="search"
        @clear="search"
      />
    </div>
    <div class="approval-fld">
      <label for="approval-q">申请人</label>
      <el-input
        id="approval-q"
        v-model="q"
        class="approval-q-input"
        placeholder="登录名"
        clearable
        maxlength="32"
        data-testid="approval-q-filter"
        @change="search"
        @clear="search"
      />
    </div>
    <div class="approval-fld">
      <label for="approval-sort">排序</label>
      <el-select
        id="approval-sort"
        v-model="sort"
        class="approval-pill-select"
        data-testid="approval-sort-filter"
        @change="search"
      >
        <el-option v-for="option in sortOptions" :key="option.value" :label="option.label" :value="option.value" />
      </el-select>
    </div>
    <MobileFilterToggle v-model:collapsed="filtersCollapsed" :active-count="collapsedActiveCount" />
    <div class="approval-filter-go filter-keep">
      <el-button data-testid="approval-refresh" :loading="loading" @click="void load()">刷新</el-button>
      <el-button data-testid="approval-reset" @click="resetFilters">重置</el-button>
      <span class="approval-poll-hint">30s 自动</span>
    </div>
  </div>

  <LoadErrorAlert :message="errorMessage" class="approval-error" @retry="load()" />

  <div v-if="!errorMessage" ref="mobileResults" v-bind="mobileAttrs" v-loading="loading">
    <ApprovalList
      :inert="loading ? true : undefined"
      :status="status"
      :items="items"
      :now="now"
      :loading="loading"
      :deciding-id="decidingId"
      :current-account-id="session.accountId"
      :can-approve="session.canApprove"
      @detail="showDetail"
      @quick="onQuick"
      @stale="onStaleReview"
    />
  </div>

  <ListPagination
    v-if="!errorMessage"
    v-model:page="page"
    :mobile-results="mobileResults"
    :total="total"
    class="approval-list-foot"
    @change="load"
  >
    <template #after>
      <span class="approval-poll-status">
        <i></i>30s 轮询中<template v-if="lastUpdatedAt"> · 上次更新 {{ formatHms(lastUpdatedAt) }}</template>
      </span>
    </template>
  </ListPagination>

  <el-drawer v-model="drawerOpen" size="min(560px, 92vw)" :teleported="false" @close="closeDrawer">
    <template #header>
      <div class="approval-drawer-head">
        <strong>审批详情</strong>
        <code v-if="selected">{{ selected.batch_no }}</code>
        <span v-if="selected" class="approval-drawer-sub">{{ drawerStatusLine }}</span>
      </div>
    </template>
    <template v-if="selected">
      <dl class="approval-facts">
        <div>
          <dt>类别 / 通道</dt>
          <dd>{{ categoryLabel(selected.category) }} / {{ laneLabel(selected.category) }}</dd>
        </div>
        <div>
          <dt>发送计划</dt>
          <dd>{{ formatSchedule(selected.scheduled_at) }}</dd>
        </div>
        <div>
          <dt>受理号码</dt>
          <dd class="mono-num">{{ formatNumber(selected.total) }}</dd>
        </div>
        <div>
          <dt>预计计费</dt>
          <dd class="mono-num">
            {{ formatSegments(selected.estimated_segments) }}
            <template v-if="selected.segments !== null"> · {{ selected.segments }} 计费条/号码</template>
          </dd>
        </div>
        <div class="is-wide">
          <dt>触发规则</dt>
          <dd>{{ triggerRule(selected) }}</dd>
        </div>
        <div>
          <dt>申请人 / 部门</dt>
          <dd>{{ selected.applicant }} · {{ selected.dept }}</dd>
        </div>
        <div>
          <dt>申请时间</dt>
          <dd class="mono-num">{{ formatDateTime(selected.created_at) }}</dd>
        </div>
        <div v-if="selected.expires_at" class="is-wide" data-testid="drawer-approval-expiry">
          <dt>审批有效期</dt>
          <dd class="mono-num">
            至 {{ formatDateTime(selected.expires_at) }}
            <template v-if="selectedCountdown === '已截止'">（已截止）</template>
            <template v-else-if="selectedCountdown">（剩 {{ selectedCountdown }}）</template>
            。过期自动作废并释放配额
          </dd>
        </div>
        <div v-if="deciderLabel(selected)">
          <dt>审批人</dt>
          <dd>{{ deciderLabel(selected) }}</dd>
        </div>
        <div v-if="selected.decided_at">
          <dt>决策时间</dt>
          <dd class="mono-num">{{ formatDateTime(selected.decided_at) }}</dd>
        </div>
      </dl>
      <div class="approval-proof">
        <div class="approval-content-head">
          <span>待审内容（OTP 已等长打码）</span>
          <em>按需解密 · 本次查看已写敏感读审计</em>
        </div>
        <p v-loading="detailLoading" class="approval-content-body" data-testid="approval-detail-content">{{
          detail?.content ?? ""
        }}</p>
        <p v-if="contentMeta" class="approval-proof-meta">{{ contentMeta }}</p>
      </div>
      <div v-if="selected.reason" class="reason-proof"
        ><span>审批意见</span><p>{{ selected.reason }}</p></div
      >
      <div v-if="canDecideSelected" class="approval-decide-box" data-testid="drawer-decide-box">
        <p class="approval-outcome">{{
          previewDecision(selected, formatSchedule(review?.scheduledAt ?? selected.scheduled_at))
        }}</p>
        <p v-if="review" class="approval-proof-meta" data-testid="approval-generation"
          >审阅版本 {{ review.generation }}</p
        >
        <el-alert
          v-if="reviewStale"
          :title="REVIEW_STALE_TEXT"
          type="warning"
          :closable="false"
          data-testid="approval-review-stale"
        />
        <el-input
          v-model="decisionReason"
          type="textarea"
          :rows="3"
          :maxlength="APPROVAL_REASON_MAX"
          :count-graphemes="codePointLength"
          show-word-limit
          aria-label="审批意见，通过选填，驳回必填"
          placeholder="审批意见（通过选填 · 驳回必填，≤256 字）"
          data-testid="drawer-decision-reason"
        />
        <div class="approval-decide-hint">
          <span>决策写审计 · 冲突时自动刷新列表</span>
          <span>驳回时意见必填</span>
        </div>
        <div class="approval-decide-actions">
          <el-button
            type="danger"
            plain
            :disabled="decidingId !== null || reviewStale || !decisionReasonTrimmed"
            data-testid="drawer-reject"
            @click="submitDrawerDecision('reject')"
            >驳回</el-button
          >
          <el-button
            type="primary"
            :disabled="decidingId !== null || reviewStale"
            data-testid="drawer-approve"
            @click="submitDrawerDecision('approve')"
            >通过</el-button
          >
        </div>
      </div>
      <el-alert
        v-else-if="selected.status === 'pending' && selected.applicant_account_id == null"
        title="历史申请人身份不完整，无法执行审批"
        type="warning"
        :closable="false"
      />
      <el-alert
        v-else-if="selected.status === 'pending' && selected.applicant_account_id === session.accountId"
        title="本人提交 · 按规则回避，平台已隐藏决策操作"
        type="warning"
        :closable="false"
      />
      <el-alert
        v-else-if="detail && selected.status === 'pending'"
        :title="selectedCountdown === '已截止' ? '已过审批截止时间，等待系统关闭' : '当前无法审批，请刷新列表核对状态'"
        type="warning"
        :closable="false"
      />
    </template>
  </el-drawer>
</template>
