<script setup lang="ts">
import { computed, onMounted, ref } from "vue"
import { useRouter } from "vue-router"

import type { SmsTemplate } from "../api/templates"
import CodePointInput from "../components/CodePointInput.vue"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import StatusTag from "../components/StatusTag.vue"
import TemplateDetailDrawer from "../components/TemplateDetailDrawer.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { codePointLength, CONTENT_CODE_POINT_MAX } from "../lib/codePoints"
import { useConfirmActions } from "../lib/confirm"
import { vRowActivate } from "../lib/directives"
import { roleNames, vendorReviewSub, type VendorReviewSub } from "../lib/labels"
import { canDelete, canEdit, canSync, canUse, stateLabel } from "../lib/templateDisplay"
import { contentParts, type ContentPart } from "../lib/templatePreview"
import { MAX_TEMPLATE_PARAMS, useTemplateWorkspace } from "./template/useTemplateWorkspace"

const EDITOR_FOOTNOTE = "提交后进入厂商人工审核，期间不可编辑；审核结果由轮询同步，也可在列表手动同步。"

const nameInput = ref<InstanceType<typeof CodePointInput> | null>(null)
const contentInput = ref<InstanceType<typeof CodePointInput> | null>(null)
const inputRejected = computed(() => nameInput.value?.exceeded || contentInput.value?.exceeded)

/** 任何字段的超限替换尚未确认时，阻止将旧模板送审。 */
async function submit(): Promise<void> {
  if (!inputRejected.value) await submitTemplate()
}

const isMobile = useMobileLayout()
const router = useRouter()
const { confirmAuditedAction, captureCurrent } = useConfirmActions()
const {
  canWrite,
  items,
  loading,
  errorMessage,
  load,
  stateFilter,
  keyword,
  stateOptions,
  filtered,
  emptyTitle,
  emptyDescription,
  saving,
  syncingId,
  removingId,
  detail,
  detailOpen,
  editorOpen,
  editingSource,
  form,
  editorVendorPreview,
  contentIssue,
  openDetail,
  resetEditor,
  submit: submitTemplate,
  sync,
  remove,
  editFromDetail,
} = useTemplateWorkspace({
  confirmAuditedAction,
  captureCurrent,
  deletedMessage: "模板已删除 · 本次操作已记入审计",
})

/** 状态副行：待审核按 vendor_template_id 区分提交中/审核中；已拒绝直接显示驳回原因。 */
function stateSub(item: SmsTemplate): VendorReviewSub {
  if (item.vendor_state === "draft") return { text: "未送审（历史数据）" }
  return vendorReviewSub(item.vendor_state, item.vendor_template_id, item.vendor_reject_reason)
}

// 渲染期查表：内容分段与状态副行随 items 一次性预计算；关键词过滤只换行集，
// 不再每个按键触发的整表重渲中对每行新建 Map + matchAll。
const rowRenderInfo = computed(() => {
  const info = new Map<number, { parts: ContentPart[]; sub: VendorReviewSub }>()
  for (const item of items.value) {
    info.set(item.id, { parts: contentParts(item.content, item.var_specs), sub: stateSub(item) })
  }
  return info
})

function rowParts(row: SmsTemplate): ContentPart[] {
  return rowRenderInfo.value.get(row.id)?.parts ?? []
}

function rowSub(row: SmsTemplate): VendorReviewSub {
  return rowRenderInfo.value.get(row.id)?.sub ?? { text: "" }
}

/** 已通过模板的唯一出路：跳人工发送并预选该模板（纯前端路由，/send 读取 query）。 */
function useForSend(item: SmsTemplate): void {
  void router.push({ path: "/send", query: { template_id: String(item.id) } })
}

onMounted(load)
</script>

<template>
  <section class="page-heading template-heading">
    <div>
      <p class="eyebrow">ASSETS / 内容治理</p>
      <h1>模板管理</h1>
      <p>模板为全局资源，所有应用均可引用；以 {1}..{n} 占位并登记变量最大长度，仅审核通过可用于发送。</p>
    </div>
    <el-button v-if="canWrite" data-testid="new-template" type="primary" @click="resetEditor()">新建模板</el-button>
  </section>

  <div class="template-filter-bar">
    <div class="template-fld">
      <span>厂商状态</span>
      <FilterSeg
        v-model="stateFilter"
        :options="stateOptions"
        button-testid-prefix="template-state"
        label="厂商状态筛选"
        data-testid="template-state-seg"
        ><template #option="{ option }"
          >{{ option.label }} <i>{{ option.count }}</i></template
        ></FilterSeg
      >
    </div>
    <label class="template-fld">
      <span>关键词</span>
      <el-input
        v-model="keyword"
        class="template-keyword"
        data-testid="template-keyword"
        placeholder="名称 / 内容"
        clearable
      />
    </label>
    <el-button :loading="loading" data-testid="template-refresh" @click="load()">刷新列表</el-button>
    <span class="template-filter-note">接口全量返回 · 前端过滤</span>
  </div>

  <LoadErrorAlert class="template-alert" :message="errorMessage" @retry="load" />

  <section class="template-results">
    <el-table
      v-if="!isMobile"
      v-loading="loading"
      class="template-table"
      :data="filtered"
      row-key="id"
      @row-click="openDetail"
    >
      <el-table-column label="模板名称" min-width="180">
        <template #default="{ row }">
          <button
            v-row-activate="() => openDetail(row)"
            :data-testid="`template-detail-${row.id}`"
            class="table-row-detail template-name"
            type="button"
            :aria-label="`查看模板 ${row.name} 的详情`"
            @click.stop="openDetail(row)"
          >
            {{ row.name }}
          </button>
          <span class="cell-sub cell-sub-mono">平台 #{{ row.id }}</span>
        </template>
      </el-table-column>
      <el-table-column label="内容" min-width="320">
        <template #default="{ row }">
          <span class="template-inline-content">
            <template v-for="(part, index) in rowParts(row)" :key="index">
              <span
                v-if="part.pos !== undefined"
                class="var-chip"
                :title="`变量 {${part.pos}} · 最大 ${part.maxLen ?? '—'} 字`"
                >{{ "{" + part.pos + "}" }}<i>≤{{ part.maxLen ?? "—" }}</i></span
              >
              <template v-else>{{ part.text }}</template>
            </template>
          </span>
        </template>
      </el-table-column>
      <el-table-column label="厂商状态" width="170">
        <template #default="{ row }">
          <StatusTag :status="row.vendor_state" :label="stateLabel(row.vendor_state)" />
          <span class="cell-sub" :class="{ 'cell-sub-verm': rowSub(row).tone === 'verm' }">{{ rowSub(row).text }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="canWrite" label="操作" width="150" fixed="right">
        <template #default="{ row }">
          <div @click.stop>
            <el-button
              v-if="canUse(row)"
              :data-testid="`template-use-${row.id}`"
              link
              type="primary"
              @click="useForSend(row)"
              >用于发送</el-button
            >
            <el-button
              v-if="canSync(row)"
              :data-testid="`template-sync-${row.id}`"
              link
              type="primary"
              :loading="syncingId === row.id"
              @click="sync(row)"
              >同步</el-button
            >
            <el-button v-if="canEdit(row)" :data-testid="`template-edit-${row.id}`" link @click="resetEditor(row)"
              >编辑</el-button
            >
            <el-button
              v-if="canDelete(row)"
              :data-testid="`template-delete-${row.id}`"
              link
              type="danger"
              :loading="removingId === row.id"
              :disabled="removingId !== null"
              @click="remove(row)"
              >删除</el-button
            >
          </div>
        </template>
      </el-table-column>
      <template #empty><EmptyState :title="emptyTitle" :description="emptyDescription" /></template>
    </el-table>
    <div v-else v-loading="loading" class="template-mobile-list">
      <article v-for="row in filtered" :key="row.id">
        <header>
          <button
            v-row-activate="() => openDetail(row)"
            :data-testid="`template-mobile-detail-${row.id}`"
            class="table-row-detail template-name"
            type="button"
            :aria-label="`查看模板 ${row.name} 的详情`"
            @click="openDetail(row)"
          >
            {{ row.name }}
          </button>
          <StatusTag :status="row.vendor_state" :label="stateLabel(row.vendor_state)" />
        </header>
        <p class="template-inline-content">
          <template v-for="(part, index) in rowParts(row)" :key="index">
            <span
              v-if="part.pos !== undefined"
              class="var-chip"
              :title="`变量 {${part.pos}} · 最大 ${part.maxLen ?? '—'} 字`"
              >{{ "{" + part.pos + "}" }}<i>≤{{ part.maxLen ?? "—" }}</i></span
            >
            <template v-else>{{ part.text }}</template>
          </template>
        </p>
        <p class="cell-sub" :class="{ 'cell-sub-verm': rowSub(row).tone === 'verm' }">{{ rowSub(row).text }}</p>
        <footer v-if="canWrite" @click.stop>
          <el-button
            v-if="canUse(row)"
            :data-testid="`template-mobile-use-${row.id}`"
            link
            type="primary"
            @click="useForSend(row)"
            >用于发送</el-button
          >
          <el-button v-if="canSync(row)" link type="primary" :loading="syncingId === row.id" @click="sync(row)"
            >同步</el-button
          >
          <el-button v-if="canEdit(row)" link @click="resetEditor(row)">编辑</el-button>
          <el-button
            v-if="canDelete(row)"
            link
            type="danger"
            :loading="removingId === row.id"
            :disabled="removingId !== null"
            @click="remove(row)"
            >删除</el-button
          >
        </footer>
      </article>
      <EmptyState v-if="!loading && !filtered.length" :title="emptyTitle" :description="emptyDescription" />
    </div>
    <footer class="template-foot">
      <span>共 {{ filtered.length }} 个模板</span>
      <span class="template-foot-role"
        >读：{{ roleNames(["operator", "approver", "admin"]) }} · 写：{{ roleNames(["operator", "admin"]) }}</span
      >
    </footer>
  </section>

  <TemplateDetailDrawer
    v-model="detailOpen"
    :template="detail"
    :can-write="canWrite"
    :syncing-id="syncingId"
    :removing-id="removingId"
    @edit="editFromDetail"
    @use="useForSend"
    @sync="sync"
    @remove="remove"
  />

  <el-drawer v-model="editorOpen" class="template-drawer" size="min(560px, 92vw)" :teleported="false" destroy-on-close>
    <template #header>
      <div class="template-drawer-head">
        <div class="template-drawer-title">{{ editingSource === null ? "新建模板" : "重新提交模板" }}</div>
        <code v-if="editingSource">平台 #{{ editingSource.id }} · 重新提交将生成新的厂商编号</code>
      </div>
    </template>
    <el-form label-position="top" class="template-form" :disabled="saving">
      <el-alert
        v-if="editingSource?.vendor_state === 'rejected' && editingSource.vendor_reject_reason"
        :title="`上次厂商驳回：${editingSource.vendor_reject_reason}`"
        description="驳回原因来自厂商 checkRemark，服务端入库前已做手机号打码。"
        type="error"
        :closable="false"
        class="template-reject-banner"
      />
      <el-form-item label="模板名称">
        <CodePointInput ref="nameInput" v-model="form.name" :max-code-points="64" aria-label="模板名称" />
      </el-form-item>
      <el-form-item class="template-content-item" :error="contentIssue || undefined">
        <template #label>
          平台格式内容
          <i
            >{{ codePointLength(form.content) }}/{{ CONTENT_CODE_POINT_MAX }} 字 · 渲染后仍限
            {{ CONTENT_CODE_POINT_MAX }} 字</i
          >
        </template>
        <CodePointInput
          ref="contentInput"
          v-model="form.content"
          multiline
          :rows="7"
          :max-code-points="CONTENT_CODE_POINT_MAX"
          aria-label="平台格式内容"
          placeholder="例如：尊敬的{1}，验证码{2}"
        />
      </el-form-item>
      <div class="template-spec-card">
        <div class="template-spec-head">
          <b>变量声明</b>
          <span>最多 {{ MAX_TEMPLATE_PARAMS }} 个变量，可重复使用</span>
        </div>
        <span v-if="form.var_specs.length" class="variable-note"
          >每个变量的长度上限可设为 1–100 字，超限无法发送。</span
        >
        <div v-for="spec in form.var_specs" :key="spec.pos" class="variable-row">
          <code>{{ "{" + spec.pos + "}" }}</code>
          <el-input-number v-model="spec.max_len" :min="1" :max="100" :aria-label="`变量 ${spec.pos} 的长度上限`" />
          <span>字</span>
        </div>
        <p v-if="!form.var_specs.length" class="variable-empty">内容中还没有占位变量，输入 {1} 起连续编号。</p>
      </div>
      <div class="template-content-block template-editor-preview">
        <span>厂商格式预览（提交时由服务端转换）</span>
        <p class="template-vendor-preview">{{ editorVendorPreview }}</p>
      </div>
    </el-form>
    <template #footer>
      <div class="template-editor-foot">
        <small>{{ EDITOR_FOOTNOTE }}</small>
        <div>
          <el-button @click="editorOpen = false">取消</el-button>
          <el-button
            data-testid="template-submit"
            type="primary"
            :disabled="inputRejected"
            :loading="saving"
            @click="submit"
            >{{ editingSource === null ? "提交厂商审核" : "重新提交审核" }}</el-button
          >
        </div>
      </div>
    </template>
  </el-drawer>
</template>
