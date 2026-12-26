import type { Directive } from "vue"

type ActivateHandler = (event: KeyboardEvent) => void

const HANDLER = Symbol("row-activate-handler")
const CALLBACK = Symbol("row-activate-callback")

/**
 * 行内详情触发器的键盘激活单点：Enter/Space 触发并阻断冒泡与默认行为，
 * 避免按键穿过控件命中 el-table 的 row-click 造成二次触发。
 * 等价替换手写的 `@keydown.enter/space.stop.prevent` 对。
 * 也可直接挂在可点击行容器（如原生 tr）上：事件源自内部控件（按钮/输入框）时不抢占，
 * 仅当事件目标就是绑定元素本身（焦点在行上）才触发。
 * 注意 VTU 的 trigger("keydown.enter") 派发小写 key="enter" 与 code="Enter"，
 * 故 Enter 判定同时看 key 与 code；Space 兼容 key=" " 与 code="Space"。
 */
export const vRowActivate: Directive<HTMLElement, ActivateHandler> = {
  mounted(el, binding) {
    const store = el as unknown as Record<symbol, unknown>
    store[CALLBACK] = binding.value
    const listener = (event: KeyboardEvent): void => {
      if (event.target !== el) return
      const isEnter = event.key === "Enter" || event.key === "enter" || event.code === "Enter"
      const isSpace = event.key === " " || event.key === "Spacebar" || event.code === "Space"
      if (!isEnter && !isSpace) return
      const fn = store[CALLBACK] as ActivateHandler | undefined
      if (!fn) return
      event.stopPropagation()
      event.preventDefault()
      fn(event)
    }
    store[HANDLER] = listener
    el.addEventListener("keydown", listener)
  },
  updated(el, binding) {
    ;(el as unknown as Record<symbol, unknown>)[CALLBACK] = binding.value
  },
  unmounted(el) {
    const store = el as unknown as Record<symbol, unknown>
    const listener = store[HANDLER]
    if (listener) el.removeEventListener("keydown", listener as EventListener)
    delete store[HANDLER]
    delete store[CALLBACK]
  },
}

const selectionObservers = new WeakMap<HTMLElement, ResizeObserver>()

/** 只横移控件本身，切换、重置和缩放都不改变页面滚动位置或键盘焦点。 */
function revealSelection(bar: HTMLElement): void {
  const selected = bar.querySelector<HTMLElement>('button[aria-selected="true"], button[aria-pressed="true"]')
  if (!selected) return
  const { left, right } = bar.getBoundingClientRect()
  const item = selected.getBoundingClientRect()
  if (item.left < left) bar.scrollLeft += Math.floor(item.left - left)
  else if (item.right > right) bar.scrollLeft += Math.ceil(item.right - right)
}

export const vRevealSelection: Directive<HTMLElement, string> = {
  mounted(bar) {
    revealSelection(bar)
    if (typeof ResizeObserver === "undefined") return
    const observer = new ResizeObserver(() => revealSelection(bar))
    observer.observe(bar)
    selectionObservers.set(bar, observer)
  },
  updated(bar, { value, oldValue }) {
    if (value !== oldValue) revealSelection(bar)
  },
  unmounted(bar) {
    selectionObservers.get(bar)?.disconnect()
    selectionObservers.delete(bar)
  },
}
