<script setup lang="ts">
import type { AdminStepUpController } from "../composables/useAdminStepUp"
const props = defineProps<{ controller: AdminStepUpController }>()

/** 只有用户请求关闭才取消授权；程序关闭和过渡结束不改变在途业务操作。 */
function closePrompt(done: () => void): void {
  props.controller.cancel()
  done()
}
</script>
<template>
  <el-dialog
    :model-value="controller.phase.value !== 'closed'"
    title="验证当前账号"
    width="min(420px, 92vw)"
    destroy-on-close
    :close-on-click-modal="false"
    :before-close="closePrompt"
  >
    <p>{{ controller.state.label }}</p>
    <p>请输入当前登录认证源的密码。验证仅授权本次操作，五分钟内有效且只能使用一次。</p>
    <el-input
      :model-value="controller.state.password"
      type="password"
      show-password
      aria-label="当前账号密码"
      autocomplete="current-password"
      placeholder="当前账号密码"
      :maxlength="128"
      :disabled="controller.phase.value === 'authorizing'"
      data-testid="admin-step-up-password"
      @update:model-value="controller.updatePassword"
      @keyup.enter="controller.submit"
    />
    <el-alert
      v-if="controller.state.error"
      class="step-up-error"
      :title="controller.state.error"
      type="error"
      :closable="false"
    />
    <template #footer>
      <el-button @click="controller.cancel">取消</el-button>
      <el-button
        type="primary"
        :loading="controller.phase.value === 'authorizing'"
        :disabled="!controller.state.password"
        data-testid="admin-step-up-submit"
        @click="controller.submit"
        >验证并继续</el-button
      >
    </template>
  </el-dialog>
</template>

<style scoped>
@layer components {
  .step-up-error {
    margin-top: 10px;
  }
}
</style>
