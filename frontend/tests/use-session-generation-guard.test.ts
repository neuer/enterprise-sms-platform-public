import { effectScope } from "vue"
import { describe, expect, it, vi } from "vitest"

import { SESSION_CLEARING_EVENT } from "../src/api/sessionEvents"
import { onSessionClearing, useSessionActionGuard } from "../src/composables/useSessionGenerationGuard"

describe("useSessionGenerationGuard", () => {
  it("onSessionClearing 在作用域内自动绑定并在销毁时解绑，默认销毁不执行回调", () => {
    const handler = vi.fn()
    const scope = effectScope()
    scope.run(() => {
      onSessionClearing(handler)
    })

    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(handler).toHaveBeenCalledTimes(1)

    scope.stop()
    expect(handler).toHaveBeenCalledTimes(1)

    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(handler).toHaveBeenCalledTimes(1)
  })

  it("onSessionClearing 支持 runOnDispose 并在无作用域时返回显式解绑函数", () => {
    const scopedHandler = vi.fn()
    const scope = effectScope()
    scope.run(() => {
      onSessionClearing(scopedHandler, { runOnDispose: true })
    })
    scope.stop()
    expect(scopedHandler).toHaveBeenCalledTimes(1)
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(scopedHandler).toHaveBeenCalledTimes(1)

    const detachedHandler = vi.fn()
    const stop = onSessionClearing(detachedHandler)
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(detachedHandler).toHaveBeenCalledTimes(1)
    stop()
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(detachedHandler).toHaveBeenCalledTimes(1)
  })

  it("useSessionActionGuard 管理正常请求、代际失效与并发重叠请求", () => {
    const scope = effectScope()
    const guard = scope.run(() => useSessionActionGuard())!

    expect(guard.generation.value).toBe(0)
    expect(guard.activeGeneration.value).toBeNull()
    expect(guard.pending.value).toBe(false)

    const firstToken = guard.begin()
    expect(firstToken).toBe(1)
    expect(guard.activeGeneration.value).toBe(1)
    expect(guard.pending.value).toBe(true)
    expect(guard.isCurrent(firstToken)).toBe(true)

    guard.finish(firstToken)
    expect(guard.activeGeneration.value).toBeNull()
    expect(guard.pending.value).toBe(false)
    expect(guard.isCurrent(firstToken)).toBe(true)

    const staleToken = guard.begin()
    expect(guard.pending.value).toBe(true)
    guard.invalidate()
    expect(guard.pending.value).toBe(false)
    expect(guard.activeGeneration.value).toBeNull()
    expect(guard.isCurrent(staleToken)).toBe(false)

    const newerToken = guard.begin()
    expect(guard.pending.value).toBe(true)
    expect(guard.isCurrent(newerToken)).toBe(true)

    // 旧请求的 finally 不得提前清除新请求的在途状态
    guard.finish(staleToken)
    expect(guard.pending.value).toBe(true)
    expect(guard.activeGeneration.value).toBe(newerToken)

    guard.finish(newerToken)
    expect(guard.pending.value).toBe(false)
    expect(guard.activeGeneration.value).toBeNull()

    scope.stop()
  })

  it("useSessionActionGuard 在会话清理事件与作用域销毁时自动失效在途代际", () => {
    const scope = effectScope()
    const guard = scope.run(() => useSessionActionGuard())!

    const sessionToken = guard.begin()
    expect(guard.pending.value).toBe(true)
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(guard.isCurrent(sessionToken)).toBe(false)
    expect(guard.pending.value).toBe(false)

    const disposeToken = guard.begin()
    expect(guard.pending.value).toBe(true)
    scope.stop()
    expect(guard.isCurrent(disposeToken)).toBe(false)
    expect(guard.pending.value).toBe(false)

    const generationAfterStop = guard.generation.value
    window.dispatchEvent(new Event(SESSION_CLEARING_EVENT))
    expect(guard.generation.value).toBe(generationAfterStop)
  })
})
