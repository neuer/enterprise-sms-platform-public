<script setup lang="ts">
import { ElMessage } from "element-plus"
import { computed, h, onMounted, ref, type VNode } from "vue"

import { listConfigs } from "../api/admin"
import AdminStepUpDialog from "../components/AdminStepUpDialog.vue"
import ApiDemoDialog from "../components/ApiDemoDialog.vue"
import AppDetailDrawer from "../components/AppDetailDrawer.vue"
import AppEditorDrawer from "../components/AppEditorDrawer.vue"
import FilterSeg from "../components/FilterSeg.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import { useLatestRead } from "../composables/useLatestRead"
import { isSessionAbortError, onSessionClearing } from "../composables/useSessionGenerationGuard"
import { CATEGORY_LABELS } from "../lib/labels"
import type { ManagedApp } from "../api/apps"
import AppListTable from "./apps/AppListTable.vue"
import { useAppManagement } from "./apps/useAppManagement"

type MessageCategory = ManagedApp["allowed_categories"][number]

const CATEGORY_FILTERS: { label: string; value: MessageCategory | "all" }[] = [
  { label: "全部", value: "all" },
  { label: CATEGORY_LABELS.verify, value: "verify" },
  { label: CATEGORY_LABELS.notice, value: "notice" },
]

const STATUS_FILTERS: { label: string; value: "all" | "1" | "0" }[] = [
  { label: "全部", value: "all" },
  { label: "启用", value: "1" },
  { label: "停用", value: "0" },
]

const keyword = ref("")
const categoryFilter = ref<MessageCategory | "all">("all")
const statusFilter = ref<"all" | "1" | "0">("all")
const detailId = ref<number | null>(null)
const detailOpen = ref(false)
const drawerOpen = ref(false)
const editorDrawer = ref<InstanceType<typeof AppEditorDrawer> | null>(null)
const keyGraceHours = ref<number | null>(null)
const demoOpen = ref(false)
const demoApp = ref<ManagedApp | null>(null)

function buildDisableConsequenceBody(): VNode {
  return h("ul", { class: "apps-conseq" }, [
    h("li", "当前与宽限期旧 API Key 立即吊销，发送/查询返回 401"),
    h("li", "在途批次继续到终态，历史数据保留可查"),
    h("li", "未终结的旧回调在同一事务隔离为不可重试"),
    h("li", "恢复需管理员在详情抽屉重新启用"),
  ])
}

const {
  adminStepUp,
  items,
  graceHours,
  loading,
  saving,
  errorMessage,
  secretOpen,
  secretTitle,
  secretValue,
  secretHint,
  secretOperation,
  rotatingKeyId,
  rotatingCallbackId,
  revokingKeyId,
  statusBusyId,
  usageUnavailable,
  consumedOf,
  rateOf,
  load,
  loadDailyUsage,
  clearSecret,
  closeSecret,
  beforeSecretClose,
  copySecret,
  save,
  rotateKey,
  revokeKey,
  rotateCallback,
  disable,
  enable,
} = useAppManagement({
  drawerOpen,
  keyGraceHours,
  buildDisableConsequenceBody,
})

/** 接口全量返回，关键词（名称/部门）、类别与状态过滤均为前端推导，不新增查询参数。 */
const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return items.value.filter((item) => {
    if (categoryFilter.value !== "all" && !item.allowed_categories.includes(categoryFilter.value)) {
      return false
    }
    if (statusFilter.value !== "all" && String(item.status) !== statusFilter.value) return false
    if (kw && !item.name.toLowerCase().includes(kw) && !item.dept.toLowerCase().includes(kw)) {
      return false
    }
    return true
  })
})

/** 详情抽屉数据源跟随列表引用，写操作重查列表后自动刷新。 */
const detail = computed(() => items.value.find((item) => item.id === detailId.value) ?? null)

const keyGraceRead = useLatestRead()
async function loadKeyGraceHours(): Promise<void> {
  const signal = keyGraceRead.start()
  try {
    const configs = await listConfigs(signal)
    if (signal.aborted) return
    const raw = configs.find((item) => item.key === "key_grace_hours")?.value
    const value = Number(raw)
    keyGraceHours.value = Number.isInteger(value) && value > 0 ? value : null
  } catch (error) {
    if (signal.aborted || isSessionAbortError(error)) return
    keyGraceHours.value = null
    ElMessage.warning("密钥轮换宽限期读取失败，页面显示可能不完整")
  }
}

function openCreate(): void {
  if (saving.value) return
  editorDrawer.value?.prepare(null)
  drawerOpen.value = true
}

function openEdit(item: ManagedApp): void {
  if (saving.value) return
  editorDrawer.value?.prepare(item)
  drawerOpen.value = true
}

function openDetail(item: ManagedApp): void {
  detailId.value = item.id
  detailOpen.value = true
}

/** 详情抽屉「编辑配置」：沿用分组表单编辑，关闭详情避免双层抽屉叠放。 */
function editFromDetail(): void {
  const current = detail.value
  if (!current) return
  openEdit(current)
  detailOpen.value = false
}

function openDemo(item: ManagedApp): void {
  demoApp.value = item
  demoOpen.value = true
}

onSessionClearing(
  () => {
    keyGraceRead.cancel()
    drawerOpen.value = false
    editorDrawer.value?.prepare(null)
    detailOpen.value = false
    detailId.value = null
    demoOpen.value = false
    demoApp.value = null
  },
  { runOnDispose: true },
)

onMounted(() => {
  void load()
  void loadDailyUsage()
  void loadKeyGraceHours()
})
</script>

<template>
  <AdminStepUpDialog :controller="adminStepUp" />
  <section class="page-heading apps-heading">
    <div>
      <p class="eyebrow">APPLICATION CONTROL / 应用控制</p>
      <h1>应用管理</h1>
      <p>接入方、配额、频控与密钥生命周期。全部写操作记审计；密钥明文仅创建/轮换当次展示。</p>
    </div>
    <el-button data-testid="new-app" type="primary" :disabled="secretOperation !== null" @click="openCreate"
      >新建应用</el-button
    >
  </section>

  <div class="apps-filter-bar">
    <label class="apps-fld">
      <span>关键词</span>
      <el-input v-model="keyword" class="apps-keyword" data-testid="apps-keyword" placeholder="名称 / 部门" clearable />
    </label>
    <div class="apps-fld">
      <span>类别</span>
      <FilterSeg
        v-model="categoryFilter"
        :options="CATEGORY_FILTERS"
        button-testid-prefix="apps-category"
        label="类别筛选"
        data-testid="apps-category-seg"
      />
    </div>
    <div class="apps-fld">
      <span>状态</span>
      <FilterSeg
        v-model="statusFilter"
        :options="STATUS_FILTERS"
        button-testid-prefix="apps-status"
        label="状态筛选"
        data-testid="apps-status-seg"
      />
    </div>
    <span class="apps-filter-note">接口全量返回 · 前端过滤</span>
  </div>

  <LoadErrorAlert class="apps-alert" :message="errorMessage" @retry="load" />

  <AppListTable
    :items="items"
    :grace-hours="graceHours"
    :filtered="filtered"
    :loading="loading"
    :secret-busy="secretOperation !== null"
    :consumed-of="consumedOf"
    @create="openCreate"
    @detail="openDetail"
  />

  <AppDetailDrawer
    v-model="detailOpen"
    :app="detail"
    :grace-hours="detail ? (graceHours.get(detail.id) ?? null) : null"
    :consumed="detail ? consumedOf(detail) : null"
    :rate="detail ? rateOf(detail) : null"
    :usage-unavailable="usageUnavailable"
    :rotating-key-id="rotatingKeyId"
    :revoking-key-id="revokingKeyId"
    :rotating-callback-id="rotatingCallbackId"
    :status-busy-id="statusBusyId"
    :secret-busy="secretOperation !== null"
    @edit="editFromDetail"
    @demo="openDemo"
    @rotate-key="rotateKey"
    @revoke-key="revokeKey"
    @rotate-callback="rotateCallback"
    @disable="disable"
    @enable="enable"
  />

  <AppEditorDrawer ref="editorDrawer" v-model="drawerOpen" :saving="saving" @save="save" />

  <el-dialog
    v-model="secretOpen"
    :title="secretTitle"
    width="min(560px, 92vw)"
    :close-on-click-modal="false"
    :before-close="beforeSecretClose"
    destroy-on-close
    @closed="clearSecret"
  >
    <el-alert type="warning" :closable="false" :title="secretHint" />
    <pre class="one-time-secret">{{ secretValue }}</pre>
    <template #footer>
      <el-button data-testid="secret-copy" :disabled="!secretValue" @click="copySecret">复制</el-button>
      <el-button data-testid="secret-close" type="primary" @click="closeSecret">我已安全保存</el-button>
    </template>
  </el-dialog>

  <ApiDemoDialog v-model="demoOpen" :app="demoApp" />
</template>
