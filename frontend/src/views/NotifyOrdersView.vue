<script setup lang="ts">
import { computed } from "vue"

import type { NotifyGroup } from "../api/notifyOrders"
import CategoryTag from "../components/CategoryTag.vue"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import { useMobileResults } from "../composables/useMobileResults"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import StatusTag from "../components/StatusTag.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { vRowActivate } from "../lib/directives"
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
  resetFilters,
  copyOrderNo,
  search,
  decide,
} = useNotifyOrders()
const mobile = useMobileLayout()
const tabs: { label: string; value: NotifyGroup }[] = [
  { label: "待审批", value: "pending" },
  { label: "其他订单", value: "closed" },
  { label: "全部", value: "all" },
]

const emptyState = computed(() => {
  if (group.value === "pending") {
    return {
      title: "当前没有待审批通知",
      description: "新的待审批通知会出现在这里，也可切换到“全部”查看历史通知。",
    }
  }
  if (group.value === "closed") {
    return {
      title: "当前没有其他状态通知",
      description: "审批处理后或免审投递的通知单会出现在这里。",
    }
  }
  return {
    title: "当前范围内没有通知",
    description: "本部门权限范围内的通知单创建后会出现在这里。",
  }
})

const { mobileResults, mobileAttrs } = useMobileResults("通知单列表", pending)
</script>

<template>
  <section class="page-heading notify-heading">
    <div>
      <p class="eyebrow">GOVERNANCE / 通知追踪</p>
      <h1>通知追踪</h1>
      <p>查看本部门权限范围内的通知，核对投递计划和审批结果。</p>
    </div>
  </section>

  <form class="notify-filter-bar" role="search" aria-label="通知单检索" @submit.prevent="search()">
    <div class="notify-fld">
      <span>审批范围</span>
      <FilterSeg
        label="审批范围"
        data-testid="notify-group-seg"
        button-testid-prefix="notify-group"
        :model-value="group"
        :options="tabs"
        :disabled="!!saving"
        @update:model-value="search"
      />
    </div>
    <label class="notify-fld">
      <span>通知单号</span>
      <el-input
        v-model="number"
        class="notify-order-input"
        data-testid="notify-order-input"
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
      <small v-if="inputError" id="notify-number-error" role="alert" class="notify-input-error">{{ inputError }}</small>
    </label>
    <div class="notify-filter-go">
      <span v-if="changed && !inputError" role="status" class="notify-dirty">● 单号已更改，查询后更新列表</span>
      <el-button type="primary" native-type="submit" data-testid="notify-search" :loading="pending" :disabled="!!saving"
        >查询</el-button
      >
      <el-button data-testid="notify-reset" :disabled="pending || !!saving" @click="resetFilters">重置</el-button>
      <el-button data-testid="notify-refresh" :loading="pending" :disabled="!!saving" @click="void load()"
        >刷新</el-button
      >
    </div>
    <p class="notify-privacy">
      服务端分页过滤；仅返回本部门及当前身份有权查看的通知单，支持完整 32 位小写字母与数字单号精确检索。
    </p>
  </form>

  <el-alert
    v-if="decisionNotice"
    class="notify-alert"
    :type="decisionNotice.type"
    :title="decisionNotice.text"
    :closable="false"
    show-icon
  />
  <LoadErrorAlert v-if="error" class="notify-alert" :message="error" @retry="void load()" />
  <section v-else v-loading="pending" class="notify-results" aria-label="通知列表" :aria-busy="pending">
    <el-table v-if="!mobile" :data="rows" row-key="order_no" class="notify-table" @row-click="open">
      <el-table-column label="通知单号 / 提交时间" min-width="284">
        <template #default="{ row }"
          ><button
            v-row-activate="() => open(row)"
            class="notify-order-link"
            type="button"
            :disabled="actionBusy"
            :aria-label="`查看通知单 ${row.order_no} 的详情`"
            @click.stop="open(row)"
            >{{ row.order_no }}</button
          ><time class="mono-time notify-sub">{{ formatDateTime(row.created_at) }}</time></template
        >
      </el-table-column>
      <el-table-column label="应用 / 调用主体" min-width="136">
        <template #default="{ row }"
          ><strong>{{ row.application }}</strong
          ><small class="notify-sub">{{ row.principal }}</small></template
        >
      </el-table-column>
      <el-table-column label="类别" width="88"
        ><template #default="{ row }"><CategoryTag :category="row.category" /></template
      ></el-table-column>
      <el-table-column label="投递策略" width="88"
        ><template #default="{ row }">{{ NOTIFY_STRATEGY[row.strategy] }}</template></el-table-column
      >
      <el-table-column label="预计短信条数" align="right" width="116"
        ><template #default="{ row }"
          ><span class="mono-num"
            >{{ row.strategy === "fallback" ? "最多 " : "" }}{{ formatNumber(row.sms_segments) }}</span
          ></template
        ></el-table-column
      >
      <el-table-column label="有效期至" width="178"
        ><template #default="{ row }"
          ><time class="mono-time">{{ formatDateTime(row.expires_at) }}</time></template
        ></el-table-column
      >
      <el-table-column label="状态" width="128" fixed="right"
        ><template #default="{ row }"><StatusTag :status="notifyAttention(row) ?? row.status" /></template
      ></el-table-column>
      <el-table-column label="操作" width="72" fixed="right"
        ><template #default="{ row }"
          ><el-button
            v-row-activate="() => open(row)"
            link
            type="primary"
            :disabled="actionBusy"
            :aria-label="`${row.can_decide ? '审核' : '查看'}通知单 ${row.order_no}`"
            @click.stop="open(row)"
            >{{ row.can_decide ? "审核" : "查看" }}</el-button
          ></template
        ></el-table-column
      >
      <template #empty>
        <div v-if="applied" class="notify-empty-action">
          <EmptyState title="当前范围内未找到该通知单" description="请核对单号和审批范围。" />
          <el-button link type="primary" data-testid="notify-clear-number" @click="clearNumber"
            >清空单号，查看列表</el-button
          >
        </div>
        <EmptyState v-else :title="emptyState.title" :description="emptyState.description" />
      </template>
    </el-table>

    <div v-else ref="mobileResults" v-bind="mobileAttrs" class="notify-mobile-list">
      <article v-for="row in rows" :key="row.order_no" :inert="pending ? true : undefined">
        <header>
          <span
            ><strong>{{ row.application }}</strong> · {{ row.principal }}</span
          >
          <StatusTag :status="notifyAttention(row) ?? row.status" />
        </header>
        <button
          v-row-activate="() => open(row)"
          type="button"
          class="notify-order-link"
          :disabled="actionBusy"
          :aria-label="`查看通知单 ${row.order_no} 的详情`"
          @click="open(row)"
          >{{ row.order_no }}</button
        >
        <p
          >{{ CATEGORY_LABELS[row.category] }} · {{ NOTIFY_STRATEGY[row.strategy] }} ·
          {{ formatNumber(row.recipient_cost) }} 人 · {{ smsEstimate(row) }}</p
        >
        <footer>
          <time class="mono-time">有效期至 {{ formatDateTime(row.expires_at) }}</time>
          <el-button link type="primary" :disabled="actionBusy" @click="open(row)">{{
            row.can_decide ? "审核" : "查看详情"
          }}</el-button>
        </footer>
      </article>
      <div v-if="!pending && !rows.length && applied" class="notify-empty-action">
        <EmptyState title="当前范围内未找到该通知单" description="请核对单号和审批范围。" />
        <el-button link type="primary" data-testid="notify-clear-number" @click="clearNumber"
          >清空单号，查看列表</el-button
        >
      </div>
      <EmptyState
        v-else-if="!pending && !rows.length"
        :title="emptyState.title"
        :description="emptyState.description"
      />
    </div>

    <ListPagination
      v-model:page="page"
      :mobile-results="mobileResults"
      :total="total"
      testid="notify-pagination"
      unit="张"
      @change="void load()"
    >
      <small v-if="updated && !mobile" class="mono-num">每 30 秒刷新 · {{ formatHms(updated) }}</small>
    </ListPagination>
  </section>

  <el-drawer v-model="drawer" size="min(560px, 92vw)" :teleported="false" @close="close">
    <template #header>
      <div class="notify-drawer-head">
        <div class="notify-drawer-title">
          <StatusTag v-if="selected" :status="attention ?? selected.status" />
          <span>通知详情</span>
        </div>
        <div v-if="selected" class="notify-drawer-order">
          <code>{{ selected.order_no }}</code>
          <el-button link type="primary" data-testid="notify-copy-order" @click="void copyOrderNo()"
            >复制单号</el-button
          >
        </div>
      </div>
    </template>
    <template v-if="selected">
      <el-alert
        v-if="attention"
        class="notify-drawer-alert"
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
      <dl class="notify-fact-grid">
        <div v-if="attention">
          <dt>订单状态</dt>
          <dd>{{ STATUS_LABELS[selected.status] }}</dd>
        </div>
        <div>
          <dt>应用</dt>
          <dd>{{ selected.application }}</dd>
        </div>
        <div>
          <dt>调用主体</dt>
          <dd>{{ selected.principal }}</dd>
        </div>
        <div class="full">
          <dt>投递计划</dt>
          <dd>
            {{ CATEGORY_LABELS[selected.category] }} · {{ NOTIFY_STRATEGY[selected.strategy] }} ·
            <span class="mono-num">{{ formatNumber(selected.recipient_cost) }}</span> 位收件人
          </dd>
        </div>
        <div class="full">
          <dt>短信计费预估</dt>
          <dd>
            <span class="mono-num">{{ smsEstimate(selected) }}</span>
            <small v-if="selected.strategy === 'fallback'" class="notify-sub">{{ fallbackNote }}</small>
          </dd>
        </div>
        <div>
          <dt>审批状态</dt>
          <dd>{{
            selected.approval_status === "pending"
              ? "待审批"
              : selected.approval_status
                ? STATUS_LABELS[selected.approval_status]
                : "免审批"
          }}</dd>
        </div>
        <div v-if="selected.decision_at">
          <dt>审批处理时间</dt>
          <dd class="mono-num">{{ formatDateTime(selected.decision_at) }}</dd>
        </div>
        <div>
          <dt>提交时间</dt>
          <dd class="mono-num">{{ formatDateTime(selected.created_at) }}</dd>
        </div>
        <div>
          <dt>授权有效期至</dt>
          <dd class="mono-num">{{ formatDateTime(selected.auth_expires_at) }}</dd>
        </div>
        <div>
          <dt>通知有效期至</dt>
          <dd class="mono-num">{{ formatDateTime(selected.expires_at) }}</dd>
        </div>
      </dl>
      <h3 class="notify-section-title">通道明细</h3>
      <ol class="notify-legs">
        <li v-for="leg in selected.legs" :key="leg.ordinal">
          <span
            ><span class="mono-num">{{ formatNumber(leg.ordinal) }}</span> ·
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
        <el-alert
          v-if="expired"
          class="notify-drawer-alert"
          type="warning"
          :closable="false"
          title="通知已过期，请刷新查看结案结果。"
        />
        <el-alert
          v-else-if="selected.excluded_self"
          class="notify-drawer-alert"
          type="warning"
          :closable="false"
          title="您是负责人或发起人，须回避审批。"
        />
        <el-alert
          v-else-if="outdated"
          class="notify-drawer-alert"
          type="warning"
          :closable="false"
          title="授权已到期，续签后才能通过。"
        />
        <el-alert
          v-else-if="!selected.can_decide"
          class="notify-drawer-alert"
          type="info"
          :closable="false"
          title="当前身份仅可查看。"
        />
      </template>
    </template>
    <template #footer>
      <div v-if="selected && !expired && (selected.can_cancel || selected.can_decide)" class="notify-editor-foot">
        <small>决策与操作人写入审计日志；结果不明时自动按原单号复核。</small>
        <div>
          <el-button
            v-if="selected.can_cancel"
            type="danger"
            plain
            data-testid="notify-cancel"
            :disabled="actionBusy"
            :loading="saving === 'cancel'"
            @click="void decide('cancel')"
            >取消通知</el-button
          >
          <template v-if="selected.can_decide">
            <el-button
              type="danger"
              plain
              data-testid="notify-reject"
              :disabled="actionBusy"
              :loading="saving === 'reject'"
              @click="void decide('reject')"
              >驳回</el-button
            >
            <el-button
              type="primary"
              data-testid="notify-approve"
              :disabled="actionBusy || outdated"
              :loading="saving === 'approve'"
              @click="void decide('approve')"
              >通过并投递</el-button
            >
          </template>
        </div>
      </div>
    </template>
  </el-drawer>
</template>
