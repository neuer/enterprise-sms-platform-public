import { ElMessage } from "element-plus"

import { computed, h, ref } from "vue"

import { getQueueStatus, resumeQueue, type QueueStatus } from "../api/ops"

import { useConfirmActions } from "../lib/confirm"

import { errorText } from "../lib/error"

import { useLatestRead } from "../composables/useLatestRead"
import { isSessionAbortError, useSessionOriginGuard } from "./useSessionGenerationGuard"

export function useOpsQueue() {
  const { confirmAuditedAction } = useConfirmActions()
  const captureOrigin = useSessionOriginGuard()
  const queue = ref<QueueStatus | null>(null)

  const forceResume = ref(false)

  const queueRecovered = ref(false)

  const queueBlocked = computed(() => Boolean(queue.value?.realtime_code || queue.value?.bulk_code))

  const snapshotRead = useLatestRead()
  const loading = ref(false)
  const errorMessage = ref("")
  async function load(_tab?: string): Promise<void> {
    const signal = snapshotRead.start()
    loading.value = true
    errorMessage.value = ""
    try {
      const result = await getQueueStatus(signal)
      if (!signal.aborted) queue.value = result
    } catch (error) {
      if (!signal.aborted && !isSessionAbortError(error)) errorMessage.value = errorText(error, "运维数据加载失败")
    } finally {
      if (!signal.aborted) loading.value = false
    }
  }

  // 恢复在途守卫：进入即置位（confirm 之前），拦截确认框期间的重复点击。
  const recovering = ref(false)
  async function recover(): Promise<void> {
    // 双队列均在运行时服务端只会恢复 0 个批次，直接拦截避免误导性成功提示。
    if (!queueBlocked.value || recovering.value) return
    const isCurrent = captureOrigin()
    recovering.value = true
    try {
      if (
        !(await confirmAuditedAction({
          title: "确认恢复双队列",
          body: forceResume.value
            ? h("p", ["FORCE 已开启：将", h("strong", "绕过余额与暂停原因守卫"), "，实时与批量队列立即恢复投递。"])
            : h("p", "仅在余额达标且暂停码为 999 时恢复，不满足条件时服务端拒绝。"),
          auditNote:
            "审计记录数据库已恢复的批次，包含 force、原暂停原因、余额检查是否可用、是否达到阈值和恢复数量，不包含原始暂停声明。",
          confirmText: "恢复队列",
        }))
      )
        return
      const result = await resumeQueue(forceResume.value)
      if (!isCurrent()) return
      queueRecovered.value = true
      ElMessage.success(`已恢复 ${result.resumed_batches} 个批次 · 本次操作已记入审计`)
      await load("queue")
    } catch (error) {
      if (isCurrent() && !isSessionAbortError(error)) ElMessage.error(errorText(error, "队列恢复失败"))
    } finally {
      recovering.value = false
    }
  }
  return { queue, queueBlocked, queueRecovered, forceResume, loading, errorMessage, load, recover, recovering }
}
