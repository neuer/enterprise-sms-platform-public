<script setup lang="ts">
import type { NotifyGroup } from "../api/notifyOrders"
import CategoryTag from "../components/CategoryTag.vue"
import FilterSeg from "../components/FilterSeg.vue"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import StatusTag from "../components/StatusTag.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { formatNumber } from "../lib/format"
import { NOTIFY_CHANNEL, NOTIFY_REASON, NOTIFY_STRATEGY, STATUS_LABELS } from "../lib/labels"
import { formatDateTime, formatHms } from "../lib/time"
import { useNotifyOrders } from "./approval/useNotifyOrders"

const {
  group,
  number,
  changed,
  rows,
  selected,
  total,
  page,
  updated,
  error,
  inputError,
  pending,
  saving,
  drawer,
  expired,
  outdated,
  close,
  open,
  load,
  search,
  decide,
} = useNotifyOrders()
const mobile = useMobileLayout()
const tabs: { label: string; value: NotifyGroup }[] = [
  { label: "待审批", value: "pending" },
  { label: "其他订单", value: "closed" },
  { label: "全部", value: "all" },
]
</script>

<template>
  <section class="page-heading">
    <div><h1>通知追踪</h1><p>查看本部门权限范围内的通知，核对投递计划和审批结果。</p></div>
    <el-button :loading="pending" :disabled="!!saving" @click="void load()">刷新</el-button>
  </section>
  <div class="notify-filters">
    <FilterSeg
      label="审批范围"
      :model-value="group"
      :options="tabs"
      :disabled="!!saving"
      @update:model-value="search"
    />
    <form class="notify-search" @submit.prevent="search()">
      <el-input
        v-model="number"
        aria-label="完整通知单号"
        placeholder="完整通知单号"
        clearable
        maxlength="32"
        @clear="search()"
      />
      <el-button type="primary" native-type="submit" :loading="pending" :disabled="!!saving">查询</el-button>
    </form>
  </div>
  <p v-if="inputError" role="alert" class="notify-input-error">{{ inputError }}</p>
  <p v-else-if="changed" class="notify-help">单号已更改，查询后更新列表。</p>
  <LoadErrorAlert v-if="error" :message="error" @retry="void load()" />
  <section v-else v-loading="pending" class="notify-panel" aria-label="通知列表">
    <div v-if="!rows.length" class="notify-empty">
      <strong>{{ pending ? "加载通知中…" : group === "pending" ? "当前没有待审批通知" : "没有符合条件的通知" }}</strong>
      <span v-if="!pending">切换审批范围或清空单号后重新查询。</span>
    </div>
    <div v-else-if="mobile" class="notify-cards">
      <button v-for="row in rows" :key="row.order_no" type="button" class="notify-card" @click="open(row)">
        <span
          ><strong>{{ row.application }}</strong
          ><StatusTag :status="row.status"
        /></span>
        <code>{{ row.order_no }}</code>
        <span
          >{{ row.principal }} · {{ NOTIFY_STRATEGY[row.strategy] }} · {{ formatNumber(row.sms_segments) }} 条短信</span
        >
        <small>有效期至 {{ formatDateTime(row.expires_at) }}</small>
      </button>
    </div>
    <el-table v-if="rows.length && !mobile" :data="rows" row-key="order_no" @row-click="open">
      <el-table-column label="通知单号 / 提交时间" min-width="280">
        <template #default="{ row }"
          ><button class="notify-order-link" type="button" @click.stop="open(row)">{{ row.order_no }}</button
          ><small class="notify-sub">{{ formatDateTime(row.created_at) }}</small></template
        >
      </el-table-column>
      <el-table-column label="应用 / 调用主体" min-width="154">
        <template #default="{ row }"
          ><strong>{{ row.application }}</strong
          ><small class="notify-sub">{{ row.principal }}</small></template
        >
      </el-table-column>
      <el-table-column label="类别" width="88"
        ><template #default="{ row }"><CategoryTag :category="row.category" /></template
      ></el-table-column>
      <el-table-column label="投递策略" width="92"
        ><template #default="{ row }">{{ NOTIFY_STRATEGY[row.strategy] }}</template></el-table-column
      >
      <el-table-column label="预计短信条数" align="right" width="116"
        ><template #default="{ row }">{{ formatNumber(row.sms_segments) }}</template></el-table-column
      >
      <el-table-column label="有效期至" width="169"
        ><template #default="{ row }">{{ formatDateTime(row.expires_at) }}</template></el-table-column
      >
      <el-table-column label="状态" width="136" fixed="right"
        ><template #default="{ row }"><StatusTag :status="row.status" /></template
      ></el-table-column>
      <el-table-column label="操作" width="74" fixed="right"
        ><template #default="{ row }"
          ><el-button link type="primary" @click.stop="open(row)">{{
            row.can_decide ? "审核" : "查看"
          }}</el-button></template
        ></el-table-column
      >
    </el-table>
    <ListPagination v-model:page="page" :total="total" unit="张" @change="void load()">
      <small v-if="updated && !mobile">每 30 秒刷新 · {{ formatHms(updated) }}</small>
    </ListPagination>
  </section>
  <el-drawer v-model="drawer" title="通知详情" size="min(560px, 94vw)" :teleported="false" @close="close">
    <template v-if="selected">
      <div class="notify-summary">
        <StatusTag :status="selected.status" /><code>{{ selected.order_no }}</code>
      </div>
      <p v-if="selected.reason_code" class="notify-help">{{
        NOTIFY_REASON[selected.reason_code] || selected.reason_code
      }}</p>
      <dl class="notify-facts">
        <dt>应用</dt><dd>{{ selected.application }}</dd> <dt>调用主体</dt><dd>{{ selected.principal }}</dd>
        <dt>投递计划</dt
        ><dd>{{ NOTIFY_STRATEGY[selected.strategy] }} · {{ formatNumber(selected.recipient_cost) }} 个收件人</dd>
        <dt>预计短信费用</dt
        ><dd>{{ selected.sms_segments ? `按 ${formatNumber(selected.sms_segments)} 条计费` : "不含短信" }}</dd>
        <dt>审批状态</dt
        ><dd>{{
          selected.approval_status === "pending"
            ? "待审批"
            : selected.approval_status
              ? STATUS_LABELS[selected.approval_status]
              : "免审批"
        }}</dd>
        <template v-if="selected.decision_at"
          ><dt>结案时间</dt><dd>{{ formatDateTime(selected.decision_at) }}</dd></template
        >
        <dt>提交时间</dt><dd>{{ formatDateTime(selected.created_at) }}</dd> <dt>授权有效期至</dt
        ><dd>{{ formatDateTime(selected.auth_expires_at) }}</dd> <dt>通知有效期至</dt
        ><dd>{{ formatDateTime(selected.expires_at) }}</dd>
      </dl>
      <h3>通道明细</h3>
      <ol class="notify-legs">
        <li v-for="leg in selected.legs" :key="leg.ordinal">
          <span
            >{{ leg.ordinal }} · {{ NOTIFY_CHANNEL[leg.channel]
            }}<small class="notify-sub">{{
              leg.template_id ? `模板 ${leg.template_id} · 版本 ${leg.template_version}` : "受限文本"
            }}</small></span
          >
          <StatusTag :status="leg.status" />
        </li>
      </ol>
      <p class="notify-help">审批仅确认当前投递计划。有效授权、额度和期限会在投递前重新核验。</p>
      <template v-if="selected.approval_status === 'pending'">
        <p v-if="expired" role="status">通知已过期，请刷新查看结案结果。</p>
        <p v-else-if="selected.excluded_self" role="status">您是负责人或发起人，须回避审批。</p>
        <p v-else-if="outdated" role="status">授权已到期，续签后才能通过。</p>
        <p v-else-if="!selected.can_decide" role="status">当前身份仅可查看。</p>
      </template>
    </template>
    <template #footer>
      <div v-if="selected && !expired" class="notify-actions">
        <el-button
          v-if="selected.can_cancel"
          type="danger"
          plain
          :disabled="!!saving"
          :loading="saving === 'cancel'"
          @click="void decide('cancel')"
          >取消通知</el-button
        >
        <template v-if="selected.can_decide">
          <el-button
            type="danger"
            plain
            :disabled="!!saving"
            :loading="saving === 'reject'"
            @click="void decide('reject')"
            >驳回</el-button
          >
          <el-button
            type="primary"
            :disabled="!!saving || outdated"
            :loading="saving === 'approve'"
            @click="void decide('approve')"
            >通过并投递</el-button
          >
        </template>
      </div>
    </template>
  </el-drawer>
</template>
