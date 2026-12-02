<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { RouterLink } from "vue-router"

import { getDashboard, type DashboardChannelMonitor, type DashboardSnapshot } from "../api/dashboard"
import BalanceChart from "../components/BalanceChart.vue"
import ChannelMonitor from "../components/ChannelMonitor.vue"
import EmptyState from "../components/EmptyState.vue"
import TrendChart from "../components/TrendChart.vue"

import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import { usePolling } from "../composables/usePolling"
import { useLatestRead } from "../composables/useLatestRead"
import { isSessionAbortError, useSessionOriginGuard } from "../composables/useSessionGenerationGuard"
import { jobDescription } from "../lib/jobDescriptions"
import { formatNumber, formatPercent } from "../lib/format"
import { CATEGORY_LABELS } from "../lib/labels"
import { formatDateTime, formatHm, formatHms } from "../lib/time"
import { errorText } from "../lib/error"
import { useSessionStore } from "../stores/session"

const session = useSessionStore()
const snapshot = ref<DashboardSnapshot | null>(null)
const loading = ref(false)
const errorMessage = ref("")
const lastChannelSuccessAt = ref<string | null>(null)
const lastRefreshedAt = ref<string | null>(null)

const totalMessages = computed(() => snapshot.value?.categories.reduce((sum, item) => sum + item.total, 0) ?? 0)
const populatedCategories = computed(() => snapshot.value?.categories.filter((item) => item.total > 0) ?? [])
const totalSegments = computed(
  () => snapshot.value?.categories.reduce((sum, item) => sum + item.total_segments, 0) ?? 0,
)
const operations = computed(() => snapshot.value?.operations)
const balanceThreshold = computed(() => operations.value?.balance_alert_threshold ?? null)
const balanceThresholdLabel = computed(() =>
  balanceThreshold.value === null ? "告警阈值暂不可用" : `告警阈值 ${formatNumber(balanceThreshold.value)}`,
)
const stalledJobs = computed(() => operations.value?.jobs.filter((item) => item.stalled) ?? [])
const healthyJobCount = computed(() => (operations.value?.jobs.length ?? 0) - stalledJobs.value.length)
const balancePollJob = computed(() => operations.value?.jobs.find((item) => item.job_name === "poll_balance") ?? null)
const balancePollLabel = computed(() => {
  const job = balancePollJob.value
  if (!job) return "尚未登记"
  const clock = job.last_run_at ? formatHm(job.last_run_at) : ""
  if (job.stalled) return clock ? `异常 · ${clock}` : "异常"
  if (!job.last_run_at) return "尚未运行"
  return `正常 · ${clock}`
})

/** 由 14 日余额快照推导日均消耗与预计可用天数；余额回升或样本不足时不估算。 */
const balanceStats = computed(() => {
  const ops = operations.value
  if (!ops || ops.balances.length < 2) return null
  const first = ops.balances[0]
  const last = ops.balances[ops.balances.length - 1]
  const days = (Date.parse(last.stat_date) - Date.parse(first.stat_date)) / 86_400_000
  const consumed = first.balance - last.balance
  if (days < 1 || consumed <= 0) return null
  const daily = consumed / days
  const runway = ops.current_balance === null ? null : Math.floor(ops.current_balance / daily)
  return { daily, runway }
})

const balanceRunwayLabel = computed(() => {
  if (!operations.value) return ""
  const stats = balanceStats.value
  if (stats === null) return "近 14 日消耗速率暂不可估算"
  const runway = stats.runway === null ? "" : ` · 预计可用约 ${stats.runway} 天`
  return `日均消耗 ≈ ${formatNumber(Math.round(stats.daily))}${runway}`
})

function channelMonitorError(reason: DashboardChannelMonitor["degraded_reason"]): string {
  if (reason === "snapshot_incomplete") return "Redis 运行快照字段不完整，通道指标暂不可用"
  return "Redis 控制快照暂不可用，通道指标已降级"
}

/** 内容指纹不含 refreshed_at（每次响应的请求时刻，不代表数据变化），仅刻画实际展示数据。 */
function contentFingerprint(value: DashboardSnapshot): string {
  return JSON.stringify({ ...value, refreshed_at: null })
}

let lastFingerprint = ""

const dashRead = useLatestRead()
const captureOrigin = useSessionOriginGuard()

async function load(): Promise<void> {
  if (loading.value) return
  const signal = dashRead.start()
  const isCurrent = captureOrigin()
  loading.value = true
  errorMessage.value = ""
  try {
    const result = await getDashboard(signal)
    if (signal.aborted || !isCurrent()) return
    lastRefreshedAt.value = result.refreshed_at
    const channelMonitor = result.operations?.channel_monitor
    if (channelMonitor && !channelMonitor.stale) {
      lastChannelSuccessAt.value = result.refreshed_at
    } else if (channelMonitor?.stale) {
      errorMessage.value = channelMonitorError(channelMonitor.degraded_reason)
    }
    // 内容未变时跳过快照替换与余额广播：避免 10s 轮询空转整树重渲、图表 setOption 与顶栏事件。
    const fingerprint = contentFingerprint(result)
    if (fingerprint !== lastFingerprint) {
      lastFingerprint = fingerprint
      snapshot.value = result
      if (result.operations) {
        window.dispatchEvent(
          new CustomEvent("sms:dashboard-balance", {
            detail: { currentBalance: result.operations.current_balance },
          }),
        )
      }
    }
  } catch (error) {
    if (signal.aborted || !isCurrent() || isSessionAbortError(error)) return
    if (snapshot.value?.operations) {
      snapshot.value = {
        ...snapshot.value,
        operations: {
          ...snapshot.value.operations,
          channel_monitor: {
            ...snapshot.value.operations.channel_monitor,
            stale: true,
            degraded_reason: "redis_unavailable",
          },
        },
      }
      // 快照已被就地标记陈旧，指纹随之失效：下次成功响应即使内容相同也必须整体替换。
      lastFingerprint = ""
    }
    errorMessage.value = errorText(error, "仪表盘加载失败")
  } finally {
    if (!signal.aborted) loading.value = false
  }
}

const refreshPolling = usePolling(load, { intervalMs: 10_000, immediate: true })

onMounted(refreshPolling.start)
</script>

<template>
  <section class="page-heading dashboard-heading">
    <div>
      <p class="eyebrow">OPERATIONS / 运行总览</p>
      <h1>仪表盘</h1>
      <p>业务统计遵循当前数据权限，运行信号为平台级摘要。</p>
    </div>
    <div class="dashboard-refresh">
      <time v-if="snapshot">最后刷新 {{ formatDateTime(lastRefreshedAt ?? snapshot.refreshed_at, "尚未运行") }}</time>
      <el-button :loading="loading" @click="load">刷新</el-button>
    </div>
  </section>

  <LoadErrorAlert class="dashboard-error" :message="errorMessage" @retry="load" />

  <div v-if="snapshot" class="dashboard-shell">
    <div class="zone-label"><span>业务成果 · 今日</span></div>
    <section class="dashboard-metrics" aria-label="今日关键指标">
      <router-link to="/reports" class="metric-link" data-testid="metric-messages">
        <el-card shadow="never" class="metric-card primary">
          <span>今日消息</span>
          <span class="kpi-go">→ 报表</span>
          <strong>{{ formatNumber(totalMessages) }}</strong>
          <small>{{ formatNumber(totalSegments) }} 计费条</small>
          <div class="category-strip" role="img" :aria-label="totalMessages ? '分类消息量' : '今日暂无消息'">
            <span
              v-for="item in populatedCategories"
              :key="item.category"
              :class="item.category"
              :style="{ flexGrow: item.total }"
              :title="`${CATEGORY_LABELS[item.category]} ${item.total}`"
            ></span>
          </div>
          <p>{{ snapshot.categories.map((item) => `${CATEGORY_LABELS[item.category]} ${item.total}`).join(" · ") }}</p>
        </el-card>
      </router-link>
      <router-link to="/reports" class="metric-link" data-testid="metric-success">
        <el-card shadow="never" class="metric-card">
          <span>成功率</span>
          <span class="kpi-go">→ 报表</span>
          <strong>{{ formatPercent(snapshot.overall_success_rate) }}</strong>
          <small>送达 /（送达 + 失败）</small>
          <div class="rate-rows" aria-label="分类目成功率">
            <div v-for="item in snapshot.categories" :key="item.category" class="rate-row">
              <span>{{ CATEGORY_LABELS[item.category] }}</span>
              <div class="rate-track"
                ><i :class="item.category" :style="{ width: `${Math.min(100, item.success_rate * 100)}%` }"></i
              ></div>
              <b>{{ formatPercent(item.success_rate) }}</b>
            </div>
          </div>
        </el-card>
      </router-link>
      <component
        :is="session.canApprove ? RouterLink : 'div'"
        :to="session.canApprove ? '/approvals' : undefined"
        class="metric-link"
        data-testid="metric-approvals"
      >
        <el-card shadow="never" class="metric-card warning">
          <span>待审批</span>
          <span v-if="session.canApprove" class="kpi-go">→ 审批</span>
          <strong>{{ formatNumber(snapshot.pending_approvals) }}</strong>
          <small>当前权限范围</small>
          <p>{{ session.canApprove ? "及时处理避免发送窗口顺延" : "审批操作由审批人或管理员处理" }}</p>
        </el-card>
      </component>
      <router-link v-if="operations" to="/ops?tab=queue" class="metric-link" data-testid="metric-balance">
        <el-card
          shadow="never"
          class="metric-card"
          :class="{
            danger:
              operations.current_balance !== null &&
              balanceThreshold !== null &&
              operations.current_balance < balanceThreshold,
          }"
        >
          <span>厂商余额</span>
          <span class="kpi-go">→ 余额</span>
          <strong>{{ formatNumber(operations.current_balance) }}</strong>
          <small>计费条 · {{ balanceThresholdLabel }}</small>
          <p class="balance-runway">{{ balanceRunwayLabel }}</p>
        </el-card>
      </router-link>
    </section>

    <section class="dashboard-main-grid" :class="{ 'single-column': !operations }">
      <el-card shadow="never" class="dashboard-panel trend-panel">
        <template #header
          ><div class="panel-title"
            ><div><strong>近 7 日发送趋势</strong><small>按类别 · 消息条数</small></div
            ><router-link to="/reports" class="panel-jump">报表 →</router-link></div
          ></template
        >
        <TrendChart v-if="snapshot.trend?.length" :points="snapshot.trend" />
        <div v-if="snapshot.trend?.length" class="trend-legend">
          <span v-for="category in ['verify', 'notice', 'market']" :key="category"
            ><i :class="category"></i>{{ CATEGORY_LABELS[category] }}</span
          >
        </div>
        <EmptyState v-else title="趋势暂不可用" description="统计聚合任务每日运行后生成趋势。" />
      </el-card>
      <el-card v-if="operations" shadow="never" class="dashboard-panel balance-panel">
        <template #header
          ><div class="panel-title"
            ><div><strong>厂商余额</strong><small>近 14 日 · 每日末值</small></div
            ><router-link to="/ops?tab=queue" class="panel-jump">详情 →</router-link></div
          ></template
        >
        <template v-if="operations.balances.length">
          <div class="balance-summary">
            <strong class="balance-now">{{ formatNumber(operations.current_balance) }}<small>计费条</small></strong>
            <BalanceChart :points="operations.balances" />
            <div class="balance-meta">
              <div
                ><span>告警阈值</span><b>{{ formatNumber(balanceThreshold) }}</b></div
              >
              <div
                ><span>日均消耗（14 日）</span
                ><b>{{ balanceStats ? `≈ ${formatNumber(Math.round(balanceStats.daily))}` : "—" }}</b></div
              >
              <div
                ><span>预计可用</span
                ><b :class="{ warn: balanceStats?.runway != null && balanceStats.runway <= 30 }">{{
                  balanceStats?.runway != null ? `≈ ${balanceStats.runway} 天` : "—"
                }}</b></div
              >
              <div
                ><span>余额轮询</span><b :class="{ warn: balancePollJob?.stalled }">{{ balancePollLabel }}</b></div
              >
            </div>
          </div>
        </template>
        <EmptyState v-else title="尚无余额快照" description="余额轮询任务成功后会生成每日趋势。" />
      </el-card>
    </section>

    <template v-if="operations">
      <div class="zone-label"><span>运行健康 · 实时</span></div>
      <router-link to="/ops?tab=queue" class="channel-monitor-link" data-testid="channel-monitor-link">
        <ChannelMonitor
          :realtime-queue="operations.channel_monitor.realtime_queue"
          :bulk-queue="operations.channel_monitor.bulk_queue"
          :qps-used="operations.channel_monitor.qps_used"
          :qps-rate="operations.channel_monitor.qps_rate"
          :reserved-realtime-qps="operations.channel_monitor.reserved_realtime_qps"
          :stale="operations.channel_monitor.stale"
          :degraded-reason="operations.channel_monitor.degraded_reason"
          :refreshed-at="lastRefreshedAt ?? snapshot.refreshed_at"
          :last-successful-at="lastChannelSuccessAt"
        />
      </router-link>

      <section class="ops-grid" aria-label="运行健康明细">
        <el-card shadow="never" class="dashboard-panel alert-panel">
          <template #header
            ><div class="panel-title"
              ><div><strong>当前告警</strong><small>实时状态摘要，仅展示标题</small></div
              ><router-link to="/ops?tab=alerts" class="panel-jump">查看全部</router-link></div
            ></template
          >
          <ul v-if="operations.alerts.length" class="alert-list">
            <li v-for="item in operations.alerts" :key="`${item.created_at}-${item.title}`"
              ><i :class="item.level"></i
              ><div
                ><strong>{{ item.title }}</strong
                ><time>{{ formatHms(item.created_at) }}</time></div
              ></li
            >
          </ul>
          <EmptyState v-else title="当前没有未恢复告警" description="已登记的权威运行状态均为正常。" />
        </el-card>

        <el-card shadow="never" class="dashboard-panel disposition-panel">
          <template #header
            ><div class="panel-title"
              ><div><strong>待处置</strong><small>需人工跟进的运行项</small></div
              ><router-link to="/ops" class="panel-jump">运维台</router-link></div
            ></template
          >
          <div class="disposition-rows">
            <router-link
              v-for="item in [
                {
                  key: 'uncertain',
                  tab: 'uncertain',
                  label: 'uncertain',
                  value: operations.dispositions.uncertain,
                  note: '结果未知分片，禁止自动重发',
                },
                {
                  key: 'unmatched',
                  tab: 'unmatched',
                  label: 'unmatched',
                  value: operations.dispositions.unmatched,
                  note: '无主回执，等待迁移对账',
                },
                {
                  key: 'callback_dead',
                  tab: 'callbacks',
                  label: 'callback dead',
                  value: operations.dispositions.callback_dead,
                  note: '回调五次失败，需人工重推',
                },
              ]"
              :key="item.key"
              class="disposition-link"
              :to="`/ops?tab=${item.tab}`"
              :data-testid="`disposition-${item.key}`"
            >
              <div class="disposition-row" :class="{ active: item.value > 0 }">
                <strong>{{ item.value }}</strong
                ><span>{{ item.label }}</span
                ><small>{{ item.note }}</small>
              </div>
            </router-link>
          </div>
        </el-card>

        <el-card shadow="never" class="dashboard-panel jobs-panel">
          <template #header
            ><div class="panel-title"
              ><div><strong>任务健康</strong><small>超过预期间隔 ×2 或最近失败为异常</small></div
              ><router-link to="/ops?tab=jobs" class="panel-jump">全部任务 →</router-link></div
            ></template
          >
          <div class="jobs-sum">
            <b
              >{{ healthyJobCount }}<span> / {{ operations.jobs.length }}</span></b
            >
            <span>正常</span>
          </div>
          <article v-for="job in stalledJobs" :key="job.job_name" class="job-alert">
            <code>{{ job.job_name }}</code>
            <p>{{ jobDescription(job.job_name) }}</p>
            <time>最后运行 {{ formatDateTime(job.last_run_at, "尚未运行") }}</time>
          </article>
          <p class="jobs-ok">{{
            stalledJobs.length
              ? "其余任务均在预期间隔内运行；默认只显示异常项，不再平铺全部。"
              : "全部任务均在预期间隔内运行。"
          }}</p>
        </el-card>
      </section>
    </template>
  </div>

  <el-card v-else-if="!errorMessage" v-loading="loading" shadow="never" class="empty-panel dashboard-loading"
    ><el-skeleton :rows="8" animated
  /></el-card>
</template>
