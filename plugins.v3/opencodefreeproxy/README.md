# 免费模型中转

MoviePilot v3 插件：在插件容器本机启动两个**互相独立**的模型接口，每个接口同时兼容 OpenAI 和 Anthropic 两套协议，API Key 固定为 `public`。

| 模型接口 | 端口 | OpenAI 兼容 Base URL | Anthropic 兼容 Base URL | 模型 |
| --- | --- | --- | --- | --- |
| 接口一：OpenCode | 8787 | `http://127.0.0.1:8787/v1` | `http://127.0.0.1:8787` | `deepseek-v4.1-flash-free` |
| 接口二：豆包 | 8788 | `http://127.0.0.1:8788/v1` | `http://127.0.0.1:8788` | 插件设置里选中的豆包模型 |

- OpenAI 兼容端点：`POST /v1/chat/completions`、`GET /v1/models`
- Anthropic 兼容端点：`POST /v1/messages`（支持流式 SSE）
- 认证：OpenAI 用 `Authorization: Bearer public`；Anthropic 用 `x-api-key: public`（也接受 Bearer public）

## 豆包登录与退出

打开插件页会显示真实豆包登录二维码（使用 MoviePilot 自带 Chromium 打开豆包网页登录窗口，自动处理推广弹窗和用户协议）。用抖音 App 扫码并同意授权后，登录态保存在插件数据中。二维码过期点插件页上的「刷新二维码」即可，只刷新二维码图片，不会刷新整个页面。

插件页有「退出豆包登录」按钮；退出后登录态被清除，页面会重新显示二维码，需要重新扫码保存登录态。

## 模型列表与费率

登录后插件会读取豆包账号的模型列表；插件设置页的「豆包模型」下拉框会列出模型、费率和是否免费（例如 `DeepSeek V4.1 Flash · 0.01x · 非免费`、`自动 · 免费调用`）。接口二使用你选中的模型。

## 一键复制与测试

- 每个接口都有「复制 OpenAI 接口」「复制 Anthropic 接口」按钮，一键复制 Base URL、API Key、模型和费率。
- 「测试 OpenCode（看 200/429）」按钮在当前插件页内直接显示 HTTP 状态：200 表示可用，429 表示免费额度被限流，不会跳转新页面。
- 管理接口：`POST /api/v1/plugin/OpenCodeFreeProxy/proxy/test`（OpenCode）与 `POST /api/v1/plugin/OpenCodeFreeProxy/doubao/test`（豆包）。

服务只监听 `127.0.0.1`，不要映射到公网。豆包网页版登录态会过期，过期后重新扫码；费率/免费额度以豆包页面实际为准。
