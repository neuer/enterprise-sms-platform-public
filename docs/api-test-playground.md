# API 测试台（单 HTML 文件）

`frontend/public/api-test.html` 是一个自包含单文件测试页，用于从浏览器直接调用
平台的应用侧接口（`X-Api-Key`）。它随 Web 构建以 `/api-test.html` 同源托管，
因此浏览器不需要 CORS 就能调用 `/api/v1/messages/*`。部署页的 CSP 也将 `connect-src` 限为同源。

## 为什么不能把文件复制到手机本地打开

平台 API 默认不开启 CORS（安全设计，凭据只走请求头）。从 `file://` 或其他域名
打开本页面时，浏览器会拦截跨域响应。手机联调也应访问与 API 同源托管的页面。

## 在手机上使用（同时验证 IP 白名单）

1. 从手机打开已获准访问的 Mock 测试站点，在 Web 根地址后加 `/api-test.html`，页面的「API 地址」留空。共享重建默认 Web 端口为 `18080`，本机 `local_test.sh` 默认是 `18180`；Compose 默认只绑定回环地址，手机须使用环境已提供的可达入口；
2. 在页面填入应用的 API Key（仅保存在页面内存，关闭即消失）；
3. 发送测试短信。服务端 nginx 将其确认的客户端地址传入受信代理链，应用按该地址判断白名单：
   - 白名单匹配后继续验证类别、参数、配额等，均通过时返回 `200` 受理；
   - 白名单未匹配 → `403 IP_NOT_ALLOWED`，且不消耗应用限流与配额；
4. 想验证“拒绝”方向，把应用的 `allowed_ips` 临时改成不包含手机 IP 的网段再发送。

通过隧道、NAT 或反向代理访问时，服务端看到的可能是代理或出口地址。验证手机来源前，先核实这条链路转交给平台的地址。

## 功能

- 发送：verify / notice，直接内容或全局平台模板（平台 ID + 参数，不能填写厂商编号），可选签名与定时时间；
  `biz_id` **必填**（1–32 位稳定业务幂等键）。按 Unicode 码点校验。测试台遇到超长值或首尾空白会保留输入并阻止发送，请核对原业务键再提交。
- 模板参数用英文逗号分隔。留空表示不传参数，`甲,,乙` 按顺序传入三项，第二项为空字符串。模板变量数量和长度由服务端校验。
- 直接内容最多 500 个码点。模板 ID 超过 JavaScript 安全整数范围时，测试台使用 `JSON.rawJSON` 精确提交数字，不支持的浏览器会提示升级并阻止提交；
- 批次：按 `batch_no` 查询、明细、取消、改期、重发失败；
- 最近 8 个批次保存在页面内存，点击即可回查；
- 手机号逐行输入并本地校验 `^1\d{10}$`，不发明文到任何持久层。

非生产环境只连 Mock 厂商（规则 38），可放心测试普通发送全流程。

## 常见问题

- **点“发送”没有任何反应**：先点页面上的“自检连接”。自检期望返回
  `401 UNAUTHORIZED`（不带 Key 属预期），说明同源通路正常；若自检失败，
  请确认是用浏览器访问服务器托管的 `/api-test.html`（如
  本机默认 `http://localhost:18180/api-test.html`），而不是把文件复制到手机本地打开——
  平台 API 未开启 CORS，本地文件会被浏览器拦截；
- 页面顶部会显示脚本错误横幅；发送按钮下方有即时状态反馈，失败时自动滚动到结果区；
- 发送与批次操作的等待上限为 15 秒，自检为 10 秒。发送超时后请复用原请求及 `biz_id` 核实受理结果。

## 维护注意（CSP 哈希）

该页面是自包含单文件，平台全局 CSP 默认禁止内联脚本/样式。nginx 为
`/api-test.html` 单独配置了哈希白名单（`deploy/nginx.conf` 中
`location = /api-test.html` 的两个 `sha256-` 值）。修改
`frontend/public/api-test.html` 时必须同步更新这两个哈希，
`backend/tests/test_api_test_playground.py` 会强制二者一致；不要改用
`script-src 'unsafe-inline'` 放宽全局 CSP。

## 安全说明

- API Key 只保存在当前页面内存，清空时恢复隐藏输入，不写 `localStorage`、`sessionStorage`、
  IndexedDB 或 Cookie，关闭页面即丢失；
- 页面无任何外部脚本、字体或 CDN 引用；
- 不要在非生产环境粘贴生产应用的 API Key。

## 本地开发

```bash
cd frontend
npm run dev        # 访问 http://localhost:5173/api-test.html
npm run build      # 产物 dist/api-test.html 随 Web 镜像发布
```

Vite 开发服务器默认不代理 `/api`，本地联调可在 `vite.config.ts` 配置 server.proxy，
或直接把构建产物放到与 API 同源的静态服务器上。
