import { computed, getCurrentScope, onScopeDispose, readonly, ref, type ComputedRef, type Ref } from "vue"

import { SESSION_CLEARING_EVENT } from "../api/sessionEvents"
import {
  captureSessionOperationOrigin,
  isSessionOperationOriginCurrent,
  SessionGenerationStaleError,
} from "../api/sessionGeneration"

export interface SessionClearingOptions {
  /** 作用域销毁时是否同步执行一次清理回调。 */
  runOnDispose?: boolean
}

export interface SessionActionGuard {
  generation: Readonly<Ref<number>>
  activeGeneration: Readonly<Ref<number | null>>
  pending: ComputedRef<boolean>
  begin: () => number
  isCurrent: (token: number) => boolean
  finish: (token: number) => void
  invalidate: () => void
}

/** 判断异常是否源于会话退役/代际切换主动中止（登出或 401 退役时禁止将其作为业务错误弹窗）。 */
export function isSessionAbortError(error: unknown): boolean {
  return error instanceof SessionGenerationStaleError || (error instanceof DOMException && error.name === "AbortError")
}

/** 绑定当前响应式作用域与会话代际来源：登出在途、401 退役、清理事件与作用域销毁后均返回 false。 */
export function useSessionOriginGuard(): () => () => boolean {
  let epoch = 0
  onSessionClearing(
    () => {
      epoch += 1
    },
    { runOnDispose: true },
  )
  return () => {
    const capturedEpoch = epoch
    const origin = captureSessionOperationOrigin()
    return () => capturedEpoch === epoch && isSessionOperationOriginCurrent(origin)
  }
}

/** 订阅会话清理事件，并在当前响应式作用域销毁时自动解绑（可选同步执行清理回调）。 */
export function onSessionClearing(handler: () => void, options: SessionClearingOptions = {}): () => void {
  window.addEventListener(SESSION_CLEARING_EVENT, handler)
  const stop = (): void => {
    window.removeEventListener(SESSION_CLEARING_EVENT, handler)
  }
  if (getCurrentScope()) {
    onScopeDispose(() => {
      stop()
      if (options.runOnDispose) handler()
    })
  }
  return stop
}

/** 管理编辑器/抽屉写操作的代际令牌，在会话清理或作用域销毁时自动失效在途状态。 */
export function useSessionActionGuard(): SessionActionGuard {
  const generation = ref(0)
  const activeGeneration = ref<number | null>(null)
  const pending = computed(() => activeGeneration.value === generation.value)

  function invalidate(): void {
    generation.value += 1
    activeGeneration.value = null
  }

  function begin(): number {
    generation.value += 1
    const token = generation.value
    activeGeneration.value = token
    return token
  }

  function isCurrent(token: number): boolean {
    return token === generation.value
  }

  function finish(token: number): void {
    if (activeGeneration.value === token) activeGeneration.value = null
  }

  onSessionClearing(invalidate, { runOnDispose: true })

  return {
    generation: readonly(generation),
    activeGeneration: readonly(activeGeneration),
    pending,
    begin,
    isCurrent,
    finish,
    invalidate,
  }
}
