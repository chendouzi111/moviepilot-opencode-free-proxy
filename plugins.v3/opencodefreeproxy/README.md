# 免费模型中转

MoviePilot v3 插件：在插件容器本机启动 OpenCode 免费模型本地中转（`127.0.0.1:8787`），同时兼容 OpenAI 与 Anthropic 两套协议，API Key 固定为 `public`。

| 协议 | Base URL | 端点 |
| --- | --- | --- |
| OpenAI 兼容 | `http://127.0.0.1:8787/v1` | `POST /v1/chat/completions`、`GET /v1/models` |
| Anthropic 兼容 | `http://127.0.0.1:8787` | `POST /v1/messages`（支持流式 SSE） |

- 模型：`deepseek-v4.1-flash-free`
- 认证：OpenAI 用 `Authorization: Bearer public`；Anthropic 用 `x-api-key: public`（也接受 Bearer public）

## 实现方式（参考 Magpie `@magpie-community/opencode-zen-free-auth`）

- 上游：`https://opencode.ai/inference/openai/v1/chat/completions`
- 补齐 OpenCode 客户端请求头：`User-Agent: opencode/latest/<version>/cli`、`b3`、`traceparent`、`x-opencode-client`、`x-opencode-project`、`x-opencode-session`、`x-opencode-session-id`、`x-session-affinity`、`x-session-id`
- 自动获取 OpenCode CLI 最新版本号（6 小时缓存）
- 在 system 消息写入 OpenCode 的 `<env>` 环境块（工作目录、平台、`/tmp/opencode` 提示）
- 保留 OpenCode 核心工具（`edit`、`glob`、`grep`、`read`、`shell`）；非 OpenCode 工具名改写为 `fn_<sha256>`，返回值再映射回原工具名，保证 MoviePilot 智能助手能正常调用工具
- OpenCode Zen 免费通道会校验 Bun 请求指纹（同样的请求头/请求体用 Python/curl 直连会返回 `429 FreeUsageLimitError`）。因此插件启动一个本机 Bun 小助手（`bun_upstream.js`，监听 `127.0.0.1:8789`），由它向上游发请求并流式回传。

## Bun 运行时

插件按以下顺序查找 Bun：

1. 插件设置里的 `bun_path`（可选）
2. 环境变量 `OPENCODE_BUN_PATH`
3. `/config/opencode-bun/bun`
4. `/config/bin/bun`
5. 系统 `PATH` 里的 `bun`

找不到 Bun 时插件仍可启动，但走 Python 直连，OpenCode 可能返回 429。插件页会显示 Bun 上游助手是否在运行。

## 插件页

- 「复制接口地址」一键只复制 `http://127.0.0.1:8787`，不带 `/v1`；OpenAI 与 Anthropic 两种协议通用（OpenAI 客户端请把 Base URL 设为 `http://127.0.0.1:8787` 或 `http://127.0.0.1:8787/v1`，两种都支持；Anthropic 填 `http://127.0.0.1:8787`）。
- API Key 填 `public`，模型填 `deepseek-v4.1-flash-free`；这两项需要单独填写，不会随地址一起复制。
- 「测试 OpenCode 接口」在当前插件页内直接显示 HTTP 状态、耗时和回复：200 表示正常，429 表示免费额度被限流。

服务只监听 `127.0.0.1`，不要映射到公网。免费额度/限流以 OpenCode 实际返回为准。
