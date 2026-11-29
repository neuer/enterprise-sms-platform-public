<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, nextTick, onMounted, onScopeDispose, reactive, ref } from "vue"

import { listConfigs, updateConfigs, type ConfigItem, type ConfigUpdate } from "../api/admin"
import { SESSION_CLEARING_EVENT } from "../api/sessionEvents"
import AdminStepUpDialog from "../components/AdminStepUpDialog.vue"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import { useAdminStepUp } from "../composables/useAdminStepUp"
import { useLatestRead } from "../composables/useLatestRead"
import { useMobileLayout } from "../composables/useMobileLayout"
import { useConfirmActions } from "../lib/confirm"
import { errorText } from "../lib/error"
import { formatDateTime } from "../lib/time"
import ConfigAuthProviderPanel from "./config/ConfigAuthProviderPanel.vue"

type ConfigTab = "runtime" | "providers"

const adminStepUp = useAdminStepUp()
const { confirmAuditedAction, captureCurrent } = useConfirmActions()

const activeTab = ref<ConfigTab>("runtime")
const configTabs = computed(() => [
  { name: "runtime" as const, label: "运行参数" },
  { name: "providers" as const, label: "认证源" },
])

const configs = ref<ConfigItem[]>([])
const values = reactive<Record<string, string>>({})
const original = reactive<Record<string, string>>({})
const touched = reactive(new Set<string>())
const loading = ref(false)
const saving = ref(false)
const errorMessage = ref("")
const searchQuery = ref("")
const activeGroup = ref("")
// 手机上 66 项参数全展开约 15 屏：分组默认收起、点标题展开；有关键词或选定单个分组时直接展开命中结果。
const isMobile = useMobileLayout()
const expandedGroups = ref(new Set<string>())

function groupOpen(group: string): boolean {
  return (
    !isMobile.value || searchQuery.value.trim() !== "" || activeGroup.value !== "" || expandedGroups.value.has(group)
  )
}

function toggleGroup(group: string): void {
  const next = new Set(expandedGroups.value)
  if (!next.delete(group)) next.add(group)
  expandedGroups.value = next
}

const GROUP_ORDER = ["运行调度", "发送策略", "安全控制", "告警通知", "生命周期"]

const FORMAT_HINTS: Record<string, string> = {
  market_send_window: "格式：递增的 HH:MM-HH:MM（如 08:00-21:00）",
  callback_retry_schedule: "格式：五个递增正整数秒数，逗号分隔",
  callback_allow_cidrs: "格式：批准私网 CIDR，逗号分隔",
  alert_mail_to: "格式：邮箱地址，逗号分隔；留空则仅落日志",
}

const groupOptions = computed(() => {
  const present = new Set(configs.value.map((item) => item.group))
  const ordered = GROUP_ORDER.filter((name) => present.has(name))
  const rest = [...present].filter((name) => !GROUP_ORDER.includes(name)).sort()
  return [...ordered, ...rest]
})

const groups = computed(() => {
  const query = searchQuery.value.trim().toLowerCase()
  const result = new Map<string, ConfigItem[]>()
  for (const item of configs.value) {
    if (activeGroup.value && item.group !== activeGroup.value) {
      continue
    }
    if (query && ![item.key, item.description ?? "", item.group].some((text) => text.toLowerCase().includes(query))) {
      continue
    }
    const rows = result.get(item.group) || []
    rows.push(item)
    result.set(item.group, rows)
  }
  const order = (group: string): number => {
    const index = GROUP_ORDER.indexOf(group)
    return index === -1 ? GROUP_ORDER.length : index
  }
  return [...result.entries()].sort(([a], [b]) => order(a) - order(b))
})

function selectTab(tab: ConfigTab): void {
  activeTab.value = tab
}

async function moveTab(direction: -1 | 1): Promise<void> {
  const current = configTabs.value.findIndex((item) => item.name === activeTab.value)
  const next = (current + direction + configTabs.value.length) % configTabs.value.length
  activeTab.value = configTabs.value[next].name
  await nextTick()
  document.getElementById(`config-tab-${activeTab.value}`)?.focus()
}

function setGroup(name: string): void {
  activeGroup.value = name
}

function hydrate(items: ConfigItem[]): void {
  configs.value = items
  touched.clear()
  for (const item of items) {
    const value = item.value ?? ""
    values[item.key] = value
    original[item.key] = value
  }
}

const configRead = useLatestRead()

async function load(): Promise<void> {
  const signal = configRead.start()
  loading.value = true
  errorMessage.value = ""
  try {
    const items = await listConfigs(signal)
    if (signal.aborted) return
    hydrate(items)
  } catch (error) {
    if (signal.aborted) return
    errorMessage.value = errorText(error, "系统参数加载失败")
  } finally {
    if (!signal.aborted) loading.value = false
  }
}

function mark(key: string): void {
  touched.add(key)
}

function setNumber(key: string, value: number | undefined): void {
  values[key] = value === undefined || Number.isNaN(value) ? "" : String(value)
  mark(key)
}

function resetToDefault(item: ConfigItem): void {
  values[item.key] = item.default
  mark(item.key)
}

/** 敏感项「清除配置」后的待清除态：已配置 + 已触碰 + 值为空 ⇒ 保存时将置空，与“留空保持原值”语义相反，必须显式可见。 */
function isPendingClear(item: ConfigItem): boolean {
  return item.sensitive && item.configured && touched.has(item.key) && (values[item.key] ?? "") === ""
}

function undoClear(key: string): void {
  touched.delete(key)
}

function isModified(item: ConfigItem): boolean {
  return !item.sensitive && values[item.key] !== item.default
}

const changes = computed<ConfigUpdate[]>(() => {
  return configs.value
    .filter((item) => (item.sensitive ? touched.has(item.key) : values[item.key] !== original[item.key]))
    .map((item) => ({ key: item.key, value: values[item.key], expected_updated_at: item.updated_at ?? "" }))
})

function clearConfigSecrets(): void {
  for (const item of configs.value) {
    if (item.sensitive) {
      values[item.key] = ""
      touched.delete(item.key)
    }
  }
}
window.addEventListener(SESSION_CLEARING_EVENT, clearConfigSecrets)
onScopeDispose(() => {
  window.removeEventListener(SESSION_CLEARING_EVENT, clearConfigSecrets)
  clearConfigSecrets()
})

async function save(): Promise<void> {
  if (saving.value) return
  const items = changes.value.map((item) => ({ ...item }))
  if (!items.length) {
    ElMessage.info("没有待保存的变更")
    return
  }
  if (items.some((item) => !item.expected_updated_at)) {
    ElMessage.error("配置版本缺失，请刷新后重新编辑")
    return
  }
  const sensitiveKeys = new Set(configs.value.filter((item) => item.sensitive).map((item) => item.key))
  const restartKeys = new Set(configs.value.filter((item) => item.beat_restart_required).map((item) => item.key))
  const isCurrent = captureCurrent()
  saving.value = true
  try {
    if (items.some((item) => restartKeys.has(item.key))) {
      const confirmed = await confirmAuditedAction({
        title: "确认调度参数变更",
        isCurrent: () => JSON.stringify(changes.value) === JSON.stringify(items),
        body: "待保存项包含 beat 调度参数；保存后必须重启 beat 与 API 容器才会生效，运行中不会动态热更。",
        auditNote: "每个变更键的旧值与新值将写入审计日志。",
        confirmText: "保存变更",
      })
      if (!confirmed) return
    }
    const binding = items.map((item) => ({
      key: item.key,
      expected_updated_at: item.expected_updated_at,
      ...(sensitiveKeys.has(item.key)
        ? { secret_action: item.value == null ? "keep" : item.value ? "replace" : "clear" }
        : { value: item.value }),
    }))
    const result = await adminStepUp.run(
      {
        operation: "config_update",
        target_id: "default",
        parameters: { items: binding },
      },
      `保存 ${items.length} 项系统参数`,
      (token) =>
        updateConfigs(
          items.map((item) => ({ ...item })),
          token,
        ),
    )
    if (!result || !isCurrent()) return
    hydrate(result)
    ElMessage.success("系统参数已更新 · 本次操作已记入审计")
  } catch (error) {
    if (isCurrent()) ElMessage.error(errorText(error, "参数保存失败"))
  } finally {
    for (const item of items) if (sensitiveKeys.has(item.key)) item.value = null
    clearConfigSecrets()
    saving.value = false
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <AdminStepUpDialog :controller="adminStepUp" />
  <section class="page-heading config-heading">
    <div>
      <p class="eyebrow">POLICY REGISTRY / 策略注册表</p>
      <h1>系统参数</h1>
      <p
        >运行参数与认证源统一在此受控；参数改动逐键写入审计，标有 BEAT RESTART
        的项需重启容器生效，敏感值不回显。安全日报邮件配置请进入独立的“安全日报”页面。</p
      >
    </div>
  </section>

  <nav class="config-tabs" role="tablist" aria-label="系统配置模块">
    <button
      v-for="tab in configTabs"
      :id="`config-tab-${tab.name}`"
      :key="tab.name"
      type="button"
      role="tab"
      :aria-selected="activeTab === tab.name"
      :aria-controls="`config-panel-${tab.name}`"
      :tabindex="activeTab === tab.name ? 0 : -1"
      :class="{ active: activeTab === tab.name }"
      @click="selectTab(tab.name)"
      @keydown.left.prevent="moveTab(-1)"
      @keydown.right.prevent="moveTab(1)"
      >{{ tab.label }}</button
    >
  </nav>

  <ConfigAuthProviderPanel :admin-step-up="adminStepUp" :visible="activeTab === 'providers'" />

  <section
    v-show="activeTab === 'runtime'"
    id="config-panel-runtime"
    role="tabpanel"
    aria-labelledby="config-tab-runtime"
    class="config-runtime-panel"
  >
    <LoadErrorAlert :message="errorMessage" @retry="load" />

    <div class="config-filter-bar">
      <label class="config-fld"
        ><span>关键词</span>
        <el-input
          v-model="searchQuery"
          data-testid="config-search"
          class="config-keyword"
          clearable
          placeholder="参数名、说明或分组"
          aria-label="搜索系统参数"
        />
      </label>
      <div class="config-fld"
        ><span>分组</span>
        <FilterSeg
          :model-value="activeGroup"
          :options="[
            { label: '全部', value: '', key: 'all' },
            ...groupOptions.map((value) => ({ value, label: value })),
          ]"
          button-testid-prefix="config-group"
          label="参数分组筛选"
          data-testid="config-group-seg"
          @update:model-value="setGroup"
        />
      </div>
      <p class="config-privacy">接口全量返回，关键词与分组均为前端过滤；改动逐键写入审计日志，敏感值不回显。</p>
    </div>

    <aside class="config-rules" aria-label="调度生效与敏感值规则">
      <div
        ><span>调度生效规则</span
        ><p>标有 BEAT RESTART 的参数由 beat 与 API 在启动时读取，修改后需重启两个容器；不会动态热更。</p></div
      >
      <div><span>敏感值规则</span><p>SENSITIVE 项已配置值不回显；留空保持原值，「清除配置」即将其置空。</p></div>
    </aside>

    <section v-loading="loading" class="config-groups">
      <EmptyState
        v-if="!groups.length && !loading"
        title="没有匹配的系统参数"
        description="换个关键字或分组试试，也可清空搜索查看全部参数。"
      />
      <section v-for="[group, items] in groups" :key="group" class="config-group">
        <header class="config-group-title">
          <button
            v-if="isMobile"
            type="button"
            class="config-group-toggle"
            :aria-expanded="groupOpen(group)"
            :data-testid="`config-group-toggle-${group}`"
            @click="toggleGroup(group)"
          >
            <strong>{{ group }}</strong
            ><span>{{ items.length }} PARAMETERS {{ groupOpen(group) ? "▴" : "▾" }}</span>
          </button>
          <template v-else
            ><strong>{{ group }}</strong
            ><span>{{ items.length }} PARAMETERS</span></template
          >
        </header>
        <div v-show="groupOpen(group)" class="config-grid">
          <article v-for="item in items" :key="item.key" class="config-item">
            <header
              ><code>{{ item.key }}</code
              ><span v-if="item.beat_restart_required" class="restart-badge">BEAT RESTART</span
              ><span v-if="item.sensitive" class="secret-badge">SENSITIVE</span></header
            >
            <p>{{ item.description || "未提供参数说明" }}</p>
            <el-select
              v-if="item.value_type === 'bool'"
              v-model="values[item.key]"
              :disabled="saving"
              :data-testid="`config-${item.key}`"
              :aria-label="item.key"
              @change="mark(item.key)"
              ><el-option label="开启 · true" value="true" /><el-option label="关闭 · false" value="false"
            /></el-select>
            <el-input-number
              v-else-if="item.value_type === 'int'"
              :disabled="saving"
              :model-value="values[item.key] === '' ? undefined : Number(values[item.key])"
              :data-testid="`config-${item.key}`"
              :aria-label="item.key"
              :min="item.min_value ?? 1"
              :max="item.max_value ?? undefined"
              :step="1"
              step-strictly
              controls-position="right"
              @update:model-value="(value: number | undefined) => setNumber(item.key, value)"
            />
            <el-input
              v-else
              v-model="values[item.key]"
              :disabled="saving"
              :data-testid="`config-${item.key}`"
              :aria-label="item.key"
              :type="item.sensitive ? 'password' : 'text'"
              :show-password="item.sensitive"
              :placeholder="
                item.sensitive && item.configured
                  ? isPendingClear(item)
                    ? '已标记清除，保存后置空；可点下方撤销'
                    : '留空保持原值'
                  : '输入参数值'
              "
              @input="mark(item.key)"
            />
            <small
              v-if="
                !item.sensitive && item.value_type === 'int' && (item.min_value !== null || item.max_value !== null)
              "
              class="config-range-hint"
              >范围 {{ item.min_value ?? 1 }} – {{ item.max_value ?? "∞" }} · 默认 {{ item.default }}</small
            >
            <small v-else-if="!item.sensitive && FORMAT_HINTS[item.key]" class="config-range-hint">{{
              FORMAT_HINTS[item.key]
            }}</small>
            <div v-if="item.sensitive && item.configured" class="secret-control">
              <template v-if="isPendingClear(item)">
                <small class="pending-clear-badge">待清除 · 保存后该值置空</small>
                <el-button
                  :disabled="saving"
                  link
                  type="primary"
                  :data-testid="`config-undo-clear-${item.key}`"
                  @click="undoClear(item.key)"
                  >撤销</el-button
                >
              </template>
              <template v-else>
                <small>已配置，值不回显</small>
                <!-- 多语句内联处理器依赖分号分隔：prettier 的 semi:false 折行会产生非法 Vue 表达式，故豁免格式化 -->
                <!-- prettier-ignore -->
                <el-button :disabled="saving" link type="danger" @click="values[item.key] = ''; mark(item.key)">清除配置</el-button>
              </template>
            </div>
            <small v-else-if="item.sensitive">未配置 · 当前 log-sink</small>
            <div class="config-item-meta">
              <small v-if="item.updated_by"
                >最近由 {{ item.updated_by }} 更新 · {{ formatDateTime(item.updated_at) }}</small
              >
              <small v-else></small>
              <el-button
                v-if="isModified(item)"
                :disabled="saving"
                link
                type="primary"
                :data-testid="`config-reset-${item.key}`"
                @click="resetToDefault(item)"
                >重置默认值</el-button
              >
            </div>
          </article>
        </div>
      </section>
    </section>
    <footer class="config-savebar"
      ><span
        >共 {{ configs.length }} 项受控参数 ·
        <b :class="{ 'is-pending': changes.length > 0 }">{{ changes.length }} 项待保存</b></span
      ><el-button type="primary" :loading="saving" @click="save">保存变更</el-button></footer
    >
  </section>
</template>
