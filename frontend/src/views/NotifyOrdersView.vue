<script setup lang="ts">
import type { NotifyGroup } from "../api/notifyOrders"
import CategoryTag from "../components/CategoryTag.vue"
import FilterSeg from "../components/FilterSeg.vue"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import StatusTag from "../components/StatusTag.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { formatNumber } from "../lib/format"
import { CATEGORY_LABELS, NOTIFY_CHANNEL, NOTIFY_REASON, NOTIFY_STRATEGY, STATUS_LABELS } from "../lib/labels"
import { formatDateTime, formatHms } from "../lib/time"
import { fallbackNote, notifyAttention, smsEstimate, useNotifyOrders } from "./approval/useNotifyOrders"

const {
  group,
  number,
  applied,
  changed,
  rows,
  selected,
  attention,
  total,
  page,
  updated,
  error,
  inputError,
  pending,
  saving,
  decisionNotice,
  actionBusy,
  drawer,
  expired,
  outdated,
  close,
  open,
  load,
  clearNumber,
  copyOrderNo,
  search,
  decide,
} = useNotifyOrders()
const mobile = useMobileLayout()
const compact = useMobileLayout(1279)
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
    <form class="notify-search" role="search" aria-label="按通知单号查询" @submit.prevent="search()">
      <el-input
        v-model="number"
        aria-label="完整通知单号"
        :aria-invalid="!!inputError"
        :aria-describedby="inputError ? 'notify-number-error' : undefined"
        autocomplete="off"
        autocapitalize="none"
        :spellcheck="false"
        :disabled="!!saving"
        placeholder="32 位通知单号"
        clearable
        @clear="clearNumber"
      />
      <el-button type="primary" native-type="submit" :loading="pending" :disabled="!!saving">查询</el-button>
    </form>
  </div>
  <p v-if="inputError" id="notify-number-error" role="alert" class="notify-input-error">{{ inputError }}</p>
  <p v-else-if="changed" role="status" class="notify-help">单号已更改，查询后更新列表。</p>
  <el-alert
    v-if="decisionNotice"
    class="notify-help"
    :type="decisionNotice.type"
    :title="decisionNotice.text"
    :closable="false"
    show-icon
  />
  <LoadErrorAlert v-if="error" :message="error" @retry="void load()" />
  <section v-else v-loading="pending" class="notify-panel" aria-label="通知列表" :aria-busy="pending">
    <el-table v-if="rows.length && !compact" :data="rows" row-key="order_no" @row-click="open">
      <el-table-column label="通知单号 / 提交时间" min-width="276">
        <template #default="{ row }"
          ><button class="notify-order-link" type="button" :disabled="actionBusy" @click.stop="open(row)">{{
            row.order_no
          }}</button
          ><small class="notify-sub">{{ formatDateTime(row.created_at) }}</small></template
        >
      </el-table-column>
      <el-table-column label="应用 / 调用主体" min-width="122">
        <template #default="{ row }"
          ><strong>{{ row.application }}</strong
          ><small class="notify-sub">{{ row.principal }}</small></template
        >
      </el-table-column>
      <el-table-column label="类别" width="80"
        ><template #default="{ row }"><CategoryTag :category="row.category" /></template
      ></el-table-column>
      <el-table-column label="投递策略" width="80"
        ><template #default="{ row }">{{ NOTIFY_STRATEGY[row.strategy] }}</template></el-table-column
      >
      <el-table-column label="预计短信条数" align="right" width="104"
        ><template #default="{ row }"
          >{{ row.strategy === "fallback" ? "最多 " : "" }}{{ formatNumber(row.sms_segments) }}</template
        ></el-table-column
      >
      <el-table-column label="有效期至" width="152"
        ><template #default="{ row }">{{ formatDateTime(row.expires_at) }}</template></el-table-column
      >
      <el-table-column label="状态" width="128" fixed="right"
        ><template #default="{ row }"><StatusTag :status="notifyAttention(row) ?? row.status" /></template
      ></el-table-column>
      <el-table-column label="操作" width="66" fixed="right"
        ><template #default="{ row }"
          ><el-button link type="primary" :disabled="actionBusy" @click.stop="open(row)">{{
            row.can_decide ? "审核" : "查看"
          }}</el-button></template
        ></el-table-column
      >
    </el-table>
    <div v-else-if="rows.length" class="notify-cards">
      <button
        v-for="row in rows"
        :key="row.order_no"
        type="button"
        class="notify-card"
        :disabled="actionBusy"
        @click="open(row)"
      >
        <span
          ><strong>{{ row.application }}</strong> · {{ row.principal }}</span
        >
        <StatusTag :status="notifyAttention(row) ?? row.status" />
        <code>{{ row.order_no }}</code>
        <span class="notify-card-plan"
          >{{ CATEGORY_LABELS[row.category] }} · {{ NOTIFY_STRATEGY[row.strategy] }} ·
          {{ formatNumber(row.recipient_cost) }} 人 · {{ smsEstimate(row) }}</span
        >
        <small>有效期至 {{ formatDateTime(row.expires_at) }}</small>
        <span class="notify-card-action">{{ row.can_decide ? "审核" : "查看详情" }}</span>
      </button>
    </div>
    <div v-else class="notify-empty" role="status">
      <strong v-if="pending">加载通知中…</strong>
      <template v-else-if="applied">
        <strong>当前范围内未找到该通知单</strong>
        <span>请核对单号和审批范围。</span>
        <el-button link type="primary" @click="clearNumber">清空单号，查看列表</el-button>
      </template>
      <template v-else>
        <strong>{{ group === "pending" ? "当前没有待审批通知" : "当前范围内没有通知" }}</strong>
        <span v-if="group !== 'all'">切换到“全部”查看其他通知。</span>
      </template>
    </div>
    <ListPagination v-model:page="page" :total="total" unit="张" @change="void load()">
      <small v-if="updated && !mobile">每 30 秒刷新 · {{ formatHms(updated) }}</small>
    </ListPagination>
  </section>
  <el-drawer v-model="drawer" title="通知详情" size="min(560px, 94vw)" :teleported="false" @close="close">
    <template v-if="selected">
      <div class="notify-summary">
        <StatusTag :status="attention ?? selected.status" /><code>{{ selected.order_no }}</code>
        <el-button link type="primary" @click="void copyOrderNo()">复制单号</el-button>
      </div>
      <el-alert
        v-if="attention"
        class="notify-help"
        type="warning"
        :closable="false"
        :title="
          attention === 'balance_blocked'
            ? '短信因余额不足暂停，请联系管理员处理原批次。'
            : '投递结果待核实，请按原通知单号跟踪，请勿重发。'
        "
      />
      <p v-if="selected.reason_code" class="notify-help">{{
        NOTIFY_REASON[selected.reason_code] || selected.reason_code
      }}</p>
      <dl class="notify-facts">
        <template v-if="attention"
          ><dt>订单状态</dt><dd>{{ STATUS_LABELS[selected.status] }}</dd></template
        >
        <dt>应用</dt><dd>{{ selected.application }}</dd> <dt>调用主体</dt><dd>{{ selected.principal }}</dd>
        <dt>投递计划</dt
        ><dd
          >{{ CATEGORY_LABELS[selected.category] }} · {{ NOTIFY_STRATEGY[selected.strategy] }} ·
          {{ formatNumber(selected.recipient_cost) }} 位收件人</dd
        >
        <dt>短信计费预估</dt>
        <dd
          >{{ smsEstimate(selected) }}
          <small v-if="selected.strategy === 'fallback'" class="notify-sub">{{ fallbackNote }}</small>
        </dd>
        <dt>审批状态</dt
        ><dd>{{
          selected.approval_status === "pending"
            ? "待审批"
            : selected.approval_status
              ? STATUS_LABELS[selected.approval_status]
              : "免审批"
        }}</dd>
        <template v-if="selected.decision_at"
          ><dt>审批处理时间</dt><dd>{{ formatDateTime(selected.decision_at) }}</dd></template
        >
        <dt>提交时间</dt><dd>{{ formatDateTime(selected.created_at) }}</dd> <dt>授权有效期至</dt
        ><dd>{{ formatDateTime(selected.auth_expires_at) }}</dd> <dt>通知有效期至</dt
        ><dd>{{ formatDateTime(selected.expires_at) }}</dd>
      </dl>
      <h3>通道明细</h3>
      <ol class="notify-legs">
        <li v-for="leg in selected.legs" :key="leg.ordinal">
          <span
            >{{ formatNumber(leg.ordinal) }} ·
            {{ selected.strategy === "fallback" ? (leg.channel === "sms" ? "备用 · " : "主通道 · ") : ""
            }}{{ NOTIFY_CHANNEL[leg.channel]
            }}<small class="notify-sub">{{
              leg.template_id ? `模板 ${leg.template_id} · 版本 ${leg.template_version}` : "受限文本"
            }}</small></span
          >
          <StatusTag :status="leg.status" />
        </li>
      </ol>
      <template v-if="selected.approval_status === 'pending'">
        <p class="notify-help">审批仅确认当前投递计划。有效授权、额度和期限会在投递前重新核验。</p>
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
          :disabled="actionBusy"
          :loading="saving === 'cancel'"
          @click="void decide('cancel')"
          >取消通知</el-button
        >
        <template v-if="selected.can_decide">
          <el-button
            type="danger"
            plain
            :disabled="actionBusy"
            :loading="saving === 'reject'"
            @click="void decide('reject')"
            >驳回</el-button
          >
          <el-button
            type="primary"
            :disabled="actionBusy || outdated"
            :loading="saving === 'approve'"
            @click="void decide('approve')"
            >通过并投递</el-button
          >
        </template>
      </div>
    </template>
  </el-drawer>
</template>
