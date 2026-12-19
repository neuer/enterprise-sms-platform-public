import { createMemoryHistory, createRouter } from "vue-router"

/** 每个独立挂载的页面使用自己的内存路由，避免跨用例残留查询参数。 */
export function createViewRouter() {
  const placeholder = { render: () => null }
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", component: placeholder },
      { path: "/batches", name: "batches", component: placeholder },
      { path: "/send", component: placeholder },
      { path: "/ops", component: placeholder },
    ],
  })
}
