<script setup lang="ts">
import { onMounted } from "vue"

import type { SignState, SmsSign } from "../api/signs"
import EmptyState from "../components/EmptyState.vue"
import FilterSeg from "../components/FilterSeg.vue"
import LoadErrorAlert from "../components/LoadErrorAlert.vue"
import SignDetailDrawer from "../components/SignDetailDrawer.vue"
import StatusTag from "../components/StatusTag.vue"
import { useMobileLayout } from "../composables/useMobileLayout"
import { useConfirmActions } from "../lib/confirm"
import { vRowActivate } from "../lib/directives"
import { roleNames, VENDOR_REVIEW_LABELS, vendorReviewSub, type VendorReviewSub } from "../lib/labels"
import { useSignWorkspace } from "./sign/useSignWorkspace"

const EDITOR_FOOTNOTE =
  "提交后由厂商审核。审核期间不可修改，未被应用或批次引用时可删除。系统会定期同步审核结果，绑定后也可手动同步。"

const isMobile = useMobileLayout()
const { confirmAuditedAction, captureCurrent } = useConfirmActions()
const {
  canWrite,
  isAdmin,
  loading,
  errorMessage,
  load,
  stateFilter,
  keyword,
  stateOptions,
  filtered,
  emptyTitle,
  emptyDescription,
  canSync,
  canAdopt,
  canEdit,
  canDelete,
  saving,
  syncingId,
  removingId,
  detail,
  detailOpen,
  editorOpen,
  adoptOpen,
  adopting,
  adoptingSign,
  vendorSignId,
  editingSource,
  name,
  bareName,
  nameIssue,
  billingChars,
  signApps,
  signAppsLoading,
  signAppsError,
  openDetail,
  resetEditor,
  submit,
  sync,
  openAdopt,
  adopt,
  remove,
  editFromDetail,
} = useSignWorkspace({
  confirmAuditedAction,
  captureCurrent,
  deletedMessage: "签名已删除 · 本次操作已记入审计",
})

function stateLabel(state: SignState): string {
  return VENDOR_REVIEW_LABELS[state]
}

/** 状态副行：待审核按 vendor_sign_id 区分提交中/审核中；已拒绝直接显示驳回原因。 */
function stateSub(item: SmsSign): VendorReviewSub {
  return vendorReviewSub(item.vendor_state, item.vendor_sign_id, item.vendor_reject_reason)
}

onMounted(load)
</script>

<template>
  <section class="page-heading sign-heading">
    <div>
      <p class="eyebrow">IDENTITY / 发送身份</p>
      <h1>签名管理</h1>
      <p>平台保存裸名称，计费与厂商下发统一使用中文方括号规范签名；仅厂商审核通过的签名可在发送中使用。</p>
    </div>
    <el-button v-if="canWrite" data-testid="new-sign" type="primary" @click="resetEditor()">申请签名</el-button>
  </section>

  <div class="sign-filter-bar">
    <div class="sign-fld">
      <span>厂商状态</span>
      <FilterSeg
        v-model="stateFilter"
        :options="stateOptions"
        button-testid-prefix="sign-state"
        label="厂商状态筛选"
        data-testid="sign-state-seg"
        ><template #option="{ option }"
          >{{ option.label }} <i>{{ option.count }}</i></template
        ></FilterSeg
      >
    </div>
    <label class="sign-fld">
      <span>关键词</span>
      <el-input v-model="keyword" class="sign-keyword" data-testid="sign-keyword" placeholder="签名名称" clearable />
    </label>
    <el-button :loading="loading" data-testid="sign-refresh" @click="load()">刷新列表</el-button>
    <span class="sign-filter-note">接口全量返回 · 前端过滤</span>
  </div>

  <LoadErrorAlert class="sign-alert" :message="errorMessage" @retry="load" />

  <section class="sign-results">
    <el-table
      v-if="!isMobile"
      v-loading="loading"
      class="sign-table"
      :data="filtered"
      row-key="id"
      @row-click="openDetail"
    >
      <el-table-column label="规范签名" min-width="220">
        <template #default="{ row }">
          <button
            v-row-activate="() => openDetail(row)"
            :data-testid="`sign-detail-${row.id}`"
            class="table-row-detail sign-name"
            type="button"
            :aria-label="`查看签名 ${row.name} 的详情`"
            @click.stop="openDetail(row)"
          >
            【{{ row.name }}】
          </button>
          <span class="cell-sub cell-sub-mono">平台 #{{ row.id }}</span>
        </template>
      </el-table-column>
      <el-table-column label="厂商状态" min-width="280">
        <template #default="{ row }">
          <StatusTag :status="row.vendor_state" :label="stateLabel(row.vendor_state)" />
          <span class="cell-sub" :class="{ 'cell-sub-verm': stateSub(row).tone === 'verm' }">{{
            stateSub(row).text
          }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="canWrite" label="操作" width="230" fixed="right">
        <template #default="{ row }">
          <div @click.stop>
            <el-button
              v-if="canSync(row)"
              :data-testid="`sign-sync-${row.id}`"
              link
              type="primary"
              :loading="syncingId === row.id"
              @click="sync(row)"
              >同步</el-button
            >
            <el-button
              v-if="canAdopt(row)"
              :data-testid="`sign-adopt-${row.id}`"
              link
              type="primary"
              @click="openAdopt(row)"
              >关联已有签名</el-button
            >
            <el-button v-if="canEdit(row)" :data-testid="`sign-edit-${row.id}`" link @click="resetEditor(row)"
              >修改</el-button
            >
            <el-button
              v-if="canDelete(row)"
              :data-testid="`sign-delete-${row.id}`"
              link
              type="danger"
              :loading="removingId === row.id"
              :disabled="removingId !== null"
              @click="remove(row)"
              >删除</el-button
            >
            <span v-if="row.vendor_state === 'approved'" class="muted" title="已通过审核的签名不可编辑或删除"
              >不可编辑/删除</span
            >
          </div>
        </template>
      </el-table-column>
      <template #empty><EmptyState :title="emptyTitle" :description="emptyDescription" /></template>
    </el-table>
    <div v-else v-loading="loading" class="sign-mobile-list">
      <article v-for="row in filtered" :key="row.id">
        <header>
          <button
            v-row-activate="() => openDetail(row)"
            :data-testid="`mobile-sign-detail-${row.id}`"
            class="table-row-detail sign-name"
            type="button"
            :aria-label="`查看签名 ${row.name} 的详情`"
            @click="openDetail(row)"
          >
            【{{ row.name }}】
          </button>
          <StatusTag :status="row.vendor_state" :label="stateLabel(row.vendor_state)" />
        </header>
        <p class="cell-sub" :class="{ 'cell-sub-verm': stateSub(row).tone === 'verm' }">{{ stateSub(row).text }}</p>
        <footer v-if="canWrite">
          <el-button
            v-if="canSync(row)"
            :data-testid="`mobile-sign-sync-${row.id}`"
            link
            type="primary"
            :loading="syncingId === row.id"
            @click="sync(row)"
            >同步</el-button
          >
          <el-button
            v-if="canAdopt(row)"
            :data-testid="`mobile-sign-adopt-${row.id}`"
            link
            type="primary"
            @click="openAdopt(row)"
            >关联已有签名</el-button
          >
          <el-button v-if="canEdit(row)" :data-testid="`mobile-sign-edit-${row.id}`" link @click="resetEditor(row)"
            >修改</el-button
          >
          <el-button
            v-if="canDelete(row)"
            :data-testid="`mobile-sign-delete-${row.id}`"
            link
            type="danger"
            :loading="removingId === row.id"
            :disabled="removingId !== null"
            @click="remove(row)"
            >删除</el-button
          >
          <span v-if="row.vendor_state === 'approved'" class="muted" title="已通过审核的签名不可编辑或删除"
            >不可编辑/删除</span
          >
        </footer>
      </article>
      <EmptyState v-if="!loading && !filtered.length" :title="emptyTitle" :description="emptyDescription" />
    </div>
    <footer class="sign-foot">
      <span>共 {{ filtered.length }} 个签名</span>
      <span class="sign-foot-role"
        >读：{{ roleNames(["operator", "approver", "admin"]) }} · 写：{{ roleNames(["admin"]) }}</span
      >
    </footer>
  </section>

  <SignDetailDrawer
    v-model="detailOpen"
    :sign="detail"
    :can-write="canWrite"
    :is-admin="isAdmin"
    :sign-apps="signApps"
    :sign-apps-loading="signAppsLoading"
    :sign-apps-error="signAppsError"
    :syncing-id="syncingId"
    :removing-id="removingId"
    @edit="editFromDetail"
    @sync="sync"
    @adopt="openAdopt"
    @remove="remove"
  />

  <el-drawer
    v-model="adoptOpen"
    class="sign-drawer"
    size="min(440px, 92vw)"
    :teleported="false"
    :close-on-click-modal="false"
  >
    <template #header>
      <div class="sign-drawer-head">
        <div class="sign-drawer-title">关联已有厂商签名</div>
        <code v-if="adoptingSign">平台 #{{ adoptingSign.id }} · 关联已有厂商签名并发起状态核验</code>
      </div>
    </template>
    <template v-if="adoptingSign">
      <el-alert
        :title="`请先在厂商后台核对：厂商签名 ID 必须对应规范签名【${adoptingSign.name}】`"
        description="此操作只关联已有签名并发起审核状态查询，不会新建厂商签名，也不代表审核已经通过。"
        type="warning"
        :closable="false"
      />
      <el-form label-position="top" class="sign-form">
        <el-form-item label="本地规范签名（固定）">
          <el-input :model-value="`【${adoptingSign.name}】`" disabled data-testid="sign-adopt-confirmed-name" />
        </el-form-item>
        <el-form-item label="厂商签名 ID">
          <el-input
            v-model="vendorSignId"
            data-testid="sign-adopt-vendor-id"
            inputmode="numeric"
            placeholder="请输入正整数 ID"
          />
        </el-form-item>
      </el-form>
    </template>
    <template #footer>
      <div class="sign-editor-foot">
        <small>关联操作与操作人写入审计日志；服务端同步完成后可在列表中查看审核结果。</small>
        <div>
          <el-button @click="adoptOpen = false">取消</el-button>
          <el-button data-testid="sign-adopt-submit" type="primary" :loading="adopting" @click="adopt"
            >确认关联并查询状态</el-button
          >
        </div>
      </div>
    </template>
  </el-drawer>

  <el-drawer v-model="editorOpen" class="sign-drawer" size="min(440px, 92vw)" :teleported="false">
    <template #header>
      <div class="sign-drawer-head">
        <div class="sign-drawer-title">{{ editingSource === null ? "申请签名" : "重新提交签名" }}</div>
        <code v-if="editingSource">平台 #{{ editingSource.id }} · 重新提交将生成新的厂商编号</code>
      </div>
    </template>
    <el-form label-position="top" class="sign-form" :disabled="saving">
      <el-alert
        v-if="editingSource?.vendor_state === 'rejected' && editingSource.vendor_reject_reason"
        :title="`上次厂商驳回：${editingSource.vendor_reject_reason}`"
        description="驳回原因来自厂商 checkRemark，服务端入库前已做手机号打码。"
        type="error"
        :closable="false"
        class="sign-reject-banner"
      />
      <el-form-item class="sign-name-item" :error="nameIssue || undefined">
        <template #label>
          签名名称
          <i>1–20 字 · 粘贴时可带外层【】</i>
        </template>
        <el-input v-model="name" data-testid="sign-name-input" placeholder="请输入签名名称" />
      </el-form-item>
      <div class="sign-content-block sign-editor-preview">
        <span>签名预览</span>
        <template v-if="billingChars !== null">
          <p>平台保存：{{ bareName }} <small>（裸名称，全局唯一）</small></p>
          <p class="sign-preview-text">下发与计费：【{{ bareName }}】</p>
          <small class="sign-proof-hint"
            >计入每条计费长度 +{{ billingChars }} 字（含方括号）· 最终内容含签名 ≤70 字计 1 条</small
          >
        </template>
        <p v-else class="sign-preview-text">输入名称后实时预览规范化结果</p>
      </div>
    </el-form>
    <template #footer>
      <div class="sign-editor-foot">
        <small>{{ EDITOR_FOOTNOTE }}</small>
        <div>
          <el-button @click="editorOpen = false">取消</el-button>
          <el-button data-testid="sign-submit" type="primary" :loading="saving" @click="submit">{{
            editingSource === null ? "提交厂商审核" : "重新提交审核"
          }}</el-button>
        </div>
      </div>
    </template>
  </el-drawer>
</template>
