# OpenCode / 豆包免费模型中转

MoviePilot v3 插件：在插件容器本机启动 OpenAI 兼容中转服务，支持：

- **OpenCode 免费模型**：`deepseek-v4.1-flash-free`（默认端口 8787）
- **豆包网页版免费模型**：`ds-4.1-1214`（默认端口 8788，需扫码登录豆包网页版）
- **火山方舟备用**：配置 API Key 后，豆包网页版失败或额度不足时自动切到官方 `deepseek-v4-1-flash-261214`

## 豆包登录

打开插件页，页面会直接显示豆包登录二维码（插件后端用 MoviePilot 自带 Chromium 打开真实豆包网页登录窗口，并自动处理推广弹窗和用户协议）。用抖音 App 扫码并同意授权后，登录态保存在插件数据中；二维码过期点页面上的「刷新二维码」。也可通过 `POST .../doubao/logout` 清除登录态。

## 客户端配置

- OpenCode：Base URL `http://127.0.0.1:8787/v1`，API Key `public`，模型 `deepseek-v4.1-flash-free`
- 豆包：Base URL `http://127.0.0.1:8788/v1`，API Key `public`，模型 `ds-4.1-1214`

服务只监听本机回环地址，不要映射到公网。豆包网页版为登录态转发，Cookie 过期后需重新扫码；免费额度与风控以豆包实际为准。
