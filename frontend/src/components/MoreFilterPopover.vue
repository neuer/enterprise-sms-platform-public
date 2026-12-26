<script setup lang="ts">
import { nextTick, ref } from "vue"

defineOptions({ inheritAttrs: false })
const open = defineModel<boolean>({ required: true })
const trigger = ref<HTMLButtonElement | null>(null)

function focus(): void {
  trigger.value?.focus()
}

function dismiss(event: KeyboardEvent): void {
  if (!open.value) return
  // el-select 收起后仍会拦截 Esc。仅在下拉选项展开时把按键留给内层。
  if (event.target instanceof Element && event.target.matches('[role="combobox"][aria-expanded="true"]')) return
  event.stopPropagation()
  open.value = false
  void nextTick(focus)
}

defineExpose({ focus })
</script>

<template>
  <!-- 保留在原表单内，让 Tab 从触发器进入低频条件，Enter 仍提交所在表单。 -->
  <el-popover
    v-model:visible="open"
    trigger="click"
    role="dialog"
    title="更多筛选"
    placement="bottom-start"
    :fallback-placements="['top-start', 'bottom-end', 'top-end', 'right', 'left']"
    width="min(320px, calc(100vw - 24px))"
    :teleported="false"
    :hide-after="0"
  >
    <template #reference>
      <button ref="trigger" type="button" v-bind="$attrs" :aria-expanded="open" @keydown.esc="dismiss">
        更多筛选 ▾<slot name="count" />
      </button>
    </template>
    <div @keydown.esc.capture="dismiss">
      <slot />
    </div>
  </el-popover>
</template>
