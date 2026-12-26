import { computed, useTemplateRef, type Ref } from "vue"

/** 绑定当前列表的手机结果区。翻页后供分页器聚焦，筛选和后台轮询不抢焦点。 */
export function useMobileResults(label: string, loading: Readonly<Ref<boolean>>) {
  const mobileResults = useTemplateRef<HTMLElement>("mobileResults")
  const mobileAttrs = computed(() => ({
    class: "mobile-results",
    role: "group",
    "aria-label": label,
    "aria-busy": loading.value,
    tabindex: -1,
  }))
  return { mobileResults, mobileAttrs }
}
