<script setup lang="ts">
import { computed, ref } from "vue"
import { ElDatePickerPanel } from "element-plus"

import { dateForShanghaiDayStart, formatDateTime, shanghaiCivilToApi, shanghaiDateKey } from "../lib/time"
import { DATE_PICKER_POPPER_OPTIONS } from "../lib/datePicker"

const props = defineProps<{ disabled: boolean; placeholder: string; label: string }>()
const model = defineModel<string>({ required: true })
const popover = ref<{ hide(): void }>()
const today = ref(0)
const day = ref("")
const time = ref("")
const chosen = computed(() => shanghaiCivilToApi(`${day.value} ${time.value}`))

// 保留键盘原文，避免控件把不存在的日期自动进位。日历和时分秒独立取值，
// 不把上海钟面拼成本地 Date，避免浏览器本地时钟跳变导致排期偏移。
function openCalendar() {
  const current = shanghaiCivilToApi(model.value)
  const now = new Date()
  today.value = dateForShanghaiDayStart(now).getTime()
  day.value = current?.slice(0, 10) ?? shanghaiDateKey(now)
  time.value = current?.slice(11, 19) ?? "00:00:00"
}

function applyCalendar() {
  if (props.disabled || !chosen.value) return
  model.value = formatDateTime(chosen.value)
  popover.value?.hide()
}
</script>

<template>
  <el-input
    v-model="model"
    class="el-date-editor"
    :disabled="disabled"
    :placeholder="placeholder"
    :aria-label="label"
    :aria-invalid="!!model && !shanghaiCivilToApi(model)"
    clearable
    autocomplete="off"
    @keydown.enter.prevent
  >
    <template #prefix>
      <el-popover
        ref="popover"
        trigger="click"
        placement="bottom-start"
        :disabled="disabled"
        :persistent="false"
        :show-arrow="false"
        width="320"
        popper-class="el-picker__popper qingluan-date-popper schedule-popper"
        :popper-options="DATE_PICKER_POPPER_OPTIONS"
        @before-enter="openCalendar"
      >
        <template #reference>
          <el-button link :disabled="disabled" aria-label="选择日期和上海时间">日历</el-button>
        </template>
        <ElDatePickerPanel
          v-model="day"
          class="schedule-panel"
          type="date"
          value-format="YYYY-MM-DD"
          :disabled-date="(date: Date) => date.getTime() < today"
          :cell-class-name="(date: Date) => (date.getTime() === today ? 'shanghai-today' : '')"
          :disabled="disabled"
        />
        <div class="schedule-clock">
          <label
            >上海时间
            <input v-model="time" type="time" step="1" :disabled="disabled" @keydown.enter.prevent="applyCalendar"
          /></label>
          <el-button type="primary" size="small" :disabled="disabled || !chosen" @click="applyCalendar">
            确定
          </el-button>
        </div>
      </el-popover>
    </template>
  </el-input>
</template>

<style scoped>
@layer components {
  .schedule-panel {
    width: 100%;
    min-width: 0;
  }

  .schedule-clock {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    justify-content: space-between;
    padding: 8px 12px;
    color: var(--tx);
    border-top: 1px solid var(--hair);
  }

  .schedule-clock input {
    padding: 4px;
    color: var(--tx);
    background: var(--card);
    border: 1px solid var(--line-2);
    border-radius: var(--el-border-radius-base);
  }
}
</style>
