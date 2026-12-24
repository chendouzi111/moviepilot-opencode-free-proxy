# 免费模型中转（OpenCodeFreeProxy）

<p align="center">MoviePilot v3 插件（ID：<code>OpenCodeFreeProxy</code>）：在 MoviePilot 容器内运行本机中转服务，把 DeepSeek 免费模型（OpenCode 通道）暴露为 <b>OpenAI 兼容</b> 与 <b>Anthropic 兼容</b> 两套协议接口，供 MoviePilot 的 AI/智能体或其它本机应用直接调用。</p>

## 定位

- 只监听本机 `127.0.0.1:8787`，不对外网开放；独立于微信插件系列，可单独安装/卸载。
- 通过 Bun 指纹助手改进上游请求指纹，缓解 OpenCode 免费通道 429 限制问题。
- 当前版本：**2.0.1**。

## 功能特性

- 两套兼容接口：
  - OpenAI 风格：`POST /v1/chat/completions`、`GET /v1/models`；
  - Anthropic 风格：`POST /v1/messages`、`GET /v1/models`（按请求头/路由区分）；
- 鉴权：固定 API Key **`public`**（`Authorization: Bearer public` 或 `x-api-key: public`）。
- 模型：`deepseek-v4.1-flash-free`（无工具调用的纯文本/对话）；文档见 `docs/api.md`。
- 依赖内置 Bun 助手（`/config/opencode-bun/bun`），不可用时自动降级；首次准备可能需要下载（需要外网/镜像）。
- 插件页展示运行状态与请求日志摘要。

## 安装教程

1. MoviePilot 插件市场索引 `https://github.com/chendouzi111/MoviePilot-Plugins` → 搜索「免费模型中转」→ 安装 `OpenCodeFreeProxy` 2.0.1。
2. 或把本仓库 `https://github.com/chendouzi111/moviepilot-opencode-free-proxy` 加为市场源安装。
3. 启用插件；确认 MoviePilot 容器内 `127.0.0.1:8787` 已监听（`curl http://127.0.0.1:8787/v1/models -H 'Authorization: Bearer public'`）。
4. 在 MoviePilot AI 设置/智能体中把模型服务地址填为 `http://127.0.0.1:8787/v1`，API Key 填 `public`，模型名 `deepseek-v4.1-flash-free`。

## 使用教程

- OpenAI 协议：
  ```bash
  curl http://127.0.0.1:8787/v1/chat/completions -H 'Authorization: Bearer public' \
    -H 'Content-Type: application/json' \
    -d '{"model":"deepseek-v4.1-flash-free","messages":[{"role":"user","content":"你好"}]}'
  ```
- Anthropic 协议：
  ```bash
  curl http://127.0.0.1:8787/v1/messages -H 'x-api-key: public' \
    -H 'anthropic-version: 2023-06-01' -H 'Content-Type: application/json' \
    -d '{"model":"deepseek-v4.1-flash-free","max_tokens":512,"messages":[{"role":"user","content":"你好"}]}'
  ```
- 修改/查看 API Key 等配置在插件页；如端口冲突可换端口（修改后同步更新调用地址）。

## 接口文档

- [docs/api.md](docs/api.md)：OpenAI/Anthropic 两套接口、鉴权、错误码、流式说明。
- `utils/bun_upstream.js`：Bun 指纹助手源码；`plugins.v3/opencodefreeproxy/README.md` 为插件内说明。

## 项目架构

```text
MoviePilot 容器
├─ OpenCodeFreeProxy 插件进程（FastAPI/httpx）
│   ├─ 监听 127.0.0.1:8787（仅本机）
│   ├─ OpenAI 兼容 /v1/chat/completions
│   └─ Anthropic 兼容 /v1/messages
└─ Bun 指纹助手子进程（上游请求代理，改善指纹/429）
        │
        ▼
   OpenCode 免费模型上游（deepseek-v4.1-flash-free）
```

详细架构：[docs/architecture.md](docs/architecture.md)。

## 版本历史

- **v2.0.1（当前）**：Bun 指纹助手改进（解决 429 指纹限制）；纯 OpenCode 通道；删除旧代理实现与残留进程。
- v2.0.0：重构为纯 OpenCode + Bun 指纹助手；OpenAI/Anthropic 双协议；固定 API Key `public`。
- 旧版本：早期代理/兼容层，已移除。

## 隐私与安全

- 服务只绑定 `127.0.0.1`，不暴露公网；API Key 固定 `public` 仅用于本机鉴权，不代表可公网访问。
- 不保存用户对话内容到磁盘（仅内存/日志摘要）；日志不记录敏感 header。
- 仓库不含任何真实上游 token/密钥。
