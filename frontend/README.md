# Frontend

Vue 3 管理端代码目录。业务 API 统一通过 `src/api`，计费与成功率等口径不得在前端重复计算。

## 青鸾单一前端

Web 镜像只交付一套青鸾 SPA：

- 唯一入口：`/`；
- 源码：`src/`；
- 静态产物：`dist/`。

业务 API 继续使用同源 `/api/`。access JWT 只存当前页面易失内存并以 `Authorization: Bearer` 注入；支持 Web Locks 时，refresh JWT 由受限路径 HttpOnly Cookie 承载，并核对标签页绑定；没有 Web Locks 时进入 access_only 模式，页面刷新或 access 到期后需重新登录。高风险短期令牌只存在组件局部易失内存，不得写入 `sessionStorage`/`localStorage` 等持久化存储。

`npm test`、`npm run typecheck`、`npm run build` 分别执行唯一前端的测试、类型检查与生产构建；使用 Node 24 在本目录执行 `npm ci` 后，可用 `npm run dev` 启动开发服务器。`/next` 是开发阶段退役入口，由 Nginx 返回 `410 Gone`，不得重新承载第二套 SPA。
