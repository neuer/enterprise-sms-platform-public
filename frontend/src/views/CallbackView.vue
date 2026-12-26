<script setup lang="ts">
import { onMounted } from "vue"

import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import { useMobileResults } from "../composables/useMobileResults"
import ListPagination from "../components/ListPagination.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import MobileFilterToggle from "../components/MobileFilterToggle.vue"
import { callbackRetryReason } from "../lib/callbackRetry"
import { useConfirmActions } from "../lib/confirm"
import { vRowActivate } from "../lib/directives"
import { formatNumber } from "../lib/format"
import { formatDateTime } from "../lib/time"
import {
  CALLBACK_EVENT_SEG_OPTIONS as eventSegOptions,
  CALLBACK_STATUS_SEG_OPTIONS as statusSegOptions,
  callbackEventLabel as eventLabel,
  callbackStatusLabel as statusLabel,
  callbackStatusType as statusType,
  useCallbackWorkspace,
} from "./callback/useCallbackWorkspace"

withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })

const { confirmAuditedAction, captureCurrent } = useConfirmActions()
const {
  deadTotal,
  apps,
  retryingId,
  selected,
  detailOpen,
  filters,
  filtersCollapsed,
  filtering,
  items,
  total,
  page,
  loading,
  errorMessage,
  load,
  search,
  resetFilters,
  loadApps,
  setStatus,
  setEvent,
  openDetail,
  retry,
  recover,
} = useCallbackWorkspace({
  confirmAuditedAction,
  captureCurrent,
  retrySuccessMessage: "回调任务已重新入队 · 本次操作已记入审计",
})

onMounted(() => {
  void loadApps()
  void load()
})

const { mobileResults, mobileAttrs } = useMobileResults("回调任务列表", loading)
</script>

<template>
  <section v-if="!embedded" class="page-heading callback-heading">
    <div>
      <p class="eyebrow">DELIVERY TRACE / 投递轨迹</p>
      <h1>回调任务</h1>
      <p>任务仅存事件引用与无 PII 元数据；目标 URL、签名密钥和消息 body 永不进入管理界面。写操作全部写入审计。</p>
    </div>
    <div class="callback-pulse" :class="{ danger: deadTotal > 0 }">
      <span>dead 总计</span><strong>{{ formatNumber(deadTotal) }}</strong
      ><small class="mono-num">/ 列表 {{ formatNumber(total) }} 项</small>
    </div>
  </section>

  <form
    class="callback-filter-bar filter-collapsible"
    :class="{ 'is-collapsed': filtersCollapsed }"
    @submit.prevent="search"
  >
    <div class="callback-fld filter-keep">
      <span>投递状态</span>
      <FilterSeg
        :model-value="filters.status"
        :options="statusSegOptions"
        data-testid="callback-status-seg"
        button-testid-prefix="callback-status"
        label="投递状态筛选"
        @update:model-value="setStatus"
      />
    </div>
    <div class="callback-fld">
      <span>事件</span>
      <FilterSeg
        :model-value="filters.event"
        :options="eventSegOptions"
        data-testid="callback-event-seg"
        button-testid-prefix="callback-event"
        label="事件筛选"
        @update:model-value="setEvent"
      />
    </div>
    <div class="callback-fld">
      <span>应用</span>
      <el-select
        v-model="filters.appId"
        class="callback-app-select"
        placeholder="全部应用"
        clearable
        filterable
        data-testid="callback-app-filter"
        aria-label="应用"
        @change="search"
      >
        <el-option v-for="app in apps" :key="app.id" :label="app.name" :value="app.id" />
      </el-select>
    </div>
    <label class="callback-fld">
      <span>批次号</span>
      <el-input
        v-model="filters.batchNo"
        class="callback-keyword"
        data-testid="callback-batch-filter"
        clearable
        maxlength="32"
        placeholder="模糊匹配批次号"
        @clear="search"
      />
    </label>
    <MobileFilterToggle
      v-model:collapsed="filtersCollapsed"
      :active-count="(filters.event ? 1 : 0) + (filters.appId === null ? 0 : 1) + (filters.batchNo.trim() ? 1 : 0)"
    />
    <div class="callback-filter-go filter-keep">
      <el-button data-testid="callback-search" type="primary" native-type="submit" :loading="loading">查询</el-button>
      <el-button data-testid="callback-reset" @click="resetFilters">重置</el-button>
    </div>
    <p class="callback-privacy"
      >状态 / 事件 / 应用点选即重查；批次号服务端 ILIKE 模糊匹配，通配符已转义。任务仅存事件引用与无 PII 元数据，目标
      URL、签名密钥与消息 body 不进入本页。</p
    >
  </form>

  <aside class="callback-rules" aria-label="重试、租约与重推规则">
    <div
      ><span>重试序列</span
      ><p
        >投递失败按默认 60s → 5m → 15m → 1h → 1h 重试，5 次后转 dead。每次投递尝试读取当前
        callback_retry_schedule；已生成的下次重试时间不会仅因修改参数而提前或延后。重试计数不含首次投递；等待重试时包含已安排的下一次重试。</p
      ></div
    >
    <div
      ><span>租约接管</span><p>worker 租约停滞后由其他实例接管并累计接管次数；「已停滞」即当前租约超时未续约。</p></div
    >
    <div
      ><span>手动重推</span
      ><p
        >仅 dead 任务可重推：重置为待投递并清零重试计数，需应用启用且回调 URL /
        密钥未变更。批次终态在创建时冻结。迟到回执另建新事件，不改写已经投出的同一事件。</p
      ></div
    >
  </aside>

  <LoadErrorAlert class="callback-alert" :message="errorMessage" @retry="load" />

  <section v-if="!errorMessage" class="callback-results">
    <template v-if="items.length || loading">
      <el-table v-loading="loading" :data="items" row-key="id" class="callback-table" @row-click="openDetail">
        <el-table-column label="任务 / 应用" min-width="168">
          <template #default="{ row }">
            <strong>{{ row.app_name }}</strong>
            <small class="callback-id">CB-{{ row.id }}</small>
          </template>
        </el-table-column>
        <el-table-column label="事件" width="96">
          <template #default="{ row }">{{ eventLabel(row.event) }}</template>
        </el-table-column>
        <el-table-column label="批次 / 引用" min-width="178">
          <template #default="{ row }">
            <code :title="row.batch_no || undefined">{{ row.batch_no || "—" }}</code>
            <small class="mono-num">{{ formatNumber(row.reference_count) }} 条明细引用</small>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="108">
          <template #default="{ row }">
            <div class="callback-state">
              <el-tag :type="statusType(row.status)" :effect="row.status === 'dead' ? 'dark' : 'plain'">
                {{ statusLabel(row.status) }}
              </el-tag>
              <el-tag v-if="row.stalled" size="small" type="danger" effect="dark">已停滞</el-tag>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="重试计数 / 下次重试" width="142">
          <template #default="{ row }">
            <span class="retry-count">{{ row.retry_count }}/5</span>
            <small v-if="row.status === 'retrying' && row.next_retry_at" class="mono-num">{{
              formatDateTime(row.next_retry_at)
            }}</small>
          </template>
        </el-table-column>
        <el-table-column label="最近结果" min-width="148">
          <template #default="{ row }">
            <span v-if="row.last_http_code" class="http-code">HTTP {{ row.last_http_code }}</span>
            <small>{{ row.last_error || "—" }}</small>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" width="178">
          <template #default="{ row }"
            ><time>{{ formatDateTime(row.created_at) }}</time></template
          >
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button
              v-row-activate="() => openDetail(row)"
              :data-testid="`callback-detail-${row.id}`"
              link
              type="primary"
              :aria-label="`查看回调任务 CB-${row.id} 的详情`"
              @click.stop="openDetail(row)"
              >详情</el-button
            >
            <el-button
              v-if="row.manual_retry_allowed"
              :data-testid="`callback-retry-${row.id}`"
              link
              type="danger"
              :loading="retryingId === row.id"
              @click.stop="retry(row)"
              >手动重推</el-button
            >
            <small
              v-else-if="row.status === 'dead' || row.finished_snapshot === 'legacy'"
              class="retry-blocked"
              :data-testid="`callback-retry-block-${row.id}`"
              >{{ callbackRetryReason(row) }}</small
            >
          </template>
        </el-table-column>
      </el-table>

      <div ref="mobileResults" v-bind="mobileAttrs" v-loading="loading" class="callback-mobile-list">
        <article v-for="item in items" :key="item.id" :inert="loading ? true : undefined">
          <header>
            <strong
              >{{ item.app_name }} <small>CB-{{ item.id }}</small></strong
            >
            <el-tag :type="statusType(item.status)" :effect="item.status === 'dead' ? 'dark' : 'plain'">
              {{ statusLabel(item.status) }}
            </el-tag>
          </header>
          <p
            >{{ eventLabel(item.event) }} · {{ item.batch_no || "未关联批次"
            }}<template v-if="item.stalled"> · 已停滞</template></p
          >
          <dl>
            <div
              ><dt>引用</dt><dd>{{ formatNumber(item.reference_count) }}</dd></div
            >
            <div
              ><dt>重试计数</dt><dd>{{ item.retry_count }}/5</dd></div
            >
            <div v-if="item.status === 'retrying' && item.next_retry_at"
              ><dt>下次重试</dt><dd>{{ formatDateTime(item.next_retry_at) }}</dd></div
            >
            <div
              ><dt>结果</dt
              ><dd>{{ item.last_http_code ? `HTTP ${item.last_http_code}` : item.last_error || "—" }}</dd></div
            >
          </dl>
          <footer>
            <time>{{ formatDateTime(item.created_at) }}</time>
            <span>
              <el-button
                :data-testid="`mobile-callback-detail-${item.id}`"
                link
                type="primary"
                @click="openDetail(item)"
                >详情</el-button
              >
              <el-button
                v-if="item.manual_retry_allowed"
                :data-testid="`mobile-callback-retry-${item.id}`"
                link
                type="danger"
                :loading="retryingId === item.id"
                @click="retry(item)"
                >手动重推</el-button
              >
              <small
                v-else-if="item.status === 'dead' || item.finished_snapshot === 'legacy'"
                class="retry-blocked"
                :data-testid="`mobile-callback-retry-block-${item.id}`"
                >{{ callbackRetryReason(item) }}</small
              >
            </span>
          </footer>
        </article>
      </div>
    </template>
    <div v-else-if="filtering" class="callback-empty-action">
      <EmptyState title="没有符合筛选条件的回调任务" description="调整状态、应用、事件或批次号后重新查询。" />
      <el-button data-testid="clear-callback-filters" @click="resetFilters">清除筛选</el-button>
    </div>
    <div v-else class="callback-empty-action">
      <EmptyState title="当前没有回调任务" description="启用应用回调后，投递任务会出现在这里。" />
    </div>

    <ListPagination
      v-model:page="page"
      :mobile-results="mobileResults"
      :total="total"
      unit="项"
      :count-tail="`· dead 总计 ${formatNumber(deadTotal)}`"
      @change="load"
    />
  </section>

  <el-drawer v-model="detailOpen" size="min(440px, 92vw)" :teleported="false" class="callback-drawer">
    <template #header>
      <div class="callback-drawer-head">
        <div class="callback-drawer-title">回调任务详情</div>
        <code>CB-{{ selected?.id ?? "—" }} · GET /api/v1/web/admin/callbacks 行投影</code>
      </div>
    </template>
    <template v-if="selected">
      <section class="callback-subject">
        <span>{{ selected.app_name }}</span>
        <code>CB-{{ selected.id }} · {{ eventLabel(selected.event) }}</code>
        <small class="mono-num"
          >{{ selected.batch_no || "未关联批次" }} · {{ formatNumber(selected.reference_count) }} 条明细引用</small
        >
      </section>
      <dl class="callback-fact-grid">
        <div>
          <dt>状态</dt>
          <dd>
            <el-tag
              :type="statusType(selected.status)"
              :effect="selected.status === 'dead' ? 'dark' : 'plain'"
              size="small"
              >{{ statusLabel(selected.status) }}</el-tag
            >
            <el-tag v-if="selected.stalled" size="small" type="danger" effect="dark">已停滞</el-tag>
          </dd>
        </div>
        <div
          ><dt>重试计数</dt><dd class="mono-id">{{ selected.retry_count }}/5</dd></div
        >
        <div
          ><dt>下次重试</dt
          ><dd class="mono-num">{{
            selected.status === "retrying" ? formatDateTime(selected.next_retry_at) : "—"
          }}</dd></div
        >
        <div
          ><dt>最近结果</dt
          ><dd
            ><span class="mono-num">{{ selected.last_http_code ? `HTTP ${selected.last_http_code}` : "—" }}</span
            ><template v-if="selected.last_error"> · {{ selected.last_error }}</template></dd
          ></div
        >
        <div
          ><dt>租约</dt
          ><dd class="mono-num">{{
            selected.lease_id ? `执行中 · 到期 ${formatDateTime(selected.lease_expires_at)}` : "—"
          }}</dd></div
        >
        <div
          ><dt>接管次数</dt><dd class="mono-id">{{ formatNumber(selected.takeover_count) }}</dd></div
        >
        <div
          ><dt>事件 ID</dt><dd class="mono-id">{{ selected.event_id }}</dd></div
        >
        <div
          ><dt>关联 RID</dt><dd class="mono-id">{{ selected.correlation_id }}</dd></div
        >
        <div
          ><dt>创建时间</dt><dd class="mono-num">{{ formatDateTime(selected.created_at) }}</dd></div
        >
        <div
          ><dt>完成时间</dt><dd class="mono-num">{{ formatDateTime(selected.finished_at) }}</dd></div
        >
      </dl>
    </template>
    <template #footer>
      <div class="callback-editor-foot">
        <small>目标 URL、签名密钥与消息 body 不进入本页；重推行为与操作人写入审计日志。</small>
        <div>
          <el-button
            v-if="selected?.manual_retry_allowed"
            :data-testid="`drawer-callback-retry-${selected.id}`"
            type="danger"
            :loading="retryingId === selected.id"
            @click="retry(selected)"
            >手动重推</el-button
          >
          <small
            v-else-if="selected?.status === 'dead' || selected?.finished_snapshot === 'legacy'"
            class="retry-blocked"
            :data-testid="`drawer-callback-retry-block-${selected.id}`"
            >{{ callbackRetryReason(selected) }}</small
          >
          <el-button
            v-if="selected?.finished_snapshot === 'legacy' && selected.retry_block_reason !== 'config_revoked'"
            :data-testid="`drawer-callback-recover-${selected.id}`"
            type="primary"
            :loading="retryingId === selected.id"
            @click="recover(selected)"
            >补发新事件</el-button
          >
        </div>
      </div>
    </template>
  </el-drawer>
</template>
