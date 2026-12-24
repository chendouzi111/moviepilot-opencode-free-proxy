# 接口文档（免费模型中转 / OpenCodeFreeProxy）

## 1. 基础

- 监听地址：`http://127.0.0.1:8787`（仅本机；容器内）
- 鉴权：`Authorization: Bearer public` 或 `x-api-key: public`
- 模型：`deepseek-v4.1-flash-free`（以 `/v1/models` 返回为准）

## 2. OpenAI 兼容

### GET /v1/models
返回模型列表（OpenAI `{object:"list",data:[...]}` 格式）。

### POST /v1/chat/completions
- 请求：`{model, messages:[{role,content}], stream?: bool, temperature?, max_tokens?}`
- 响应：标准 chat.completion（或 `stream:true` 时 `text/event-stream` 分片）。
- 工具调用（tools/function_call）不一定支持；按基础对话使用。

示例：
```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'Authorization: Bearer public' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4.1-flash-free","messages":[{"role":"user","content":"你好"}]}'
```

## 3. Anthropic 兼容

### POST /v1/messages
- 请求头：`x-api-key: public`、`anthropic-version: 2023-06-01`（可选）
- 请求：`{model, max_tokens, messages:[{role,content}], stream?: bool, system?}`
- 响应：Anthropic message 格式（`content:[{type:"text",text:...}]`）或 SSE 事件流。

示例：
```bash
curl http://127.0.0.1:8787/v1/messages \
  -H 'x-api-key: public' -H 'anthropic-version: 2023-06-01' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4.1-flash-free","max_tokens":512,"messages":[{"role":"user","content":"你好"}]}'
```

## 4. 错误

| 状态码 | 含义 |
| --- | --- |
| 401 | API Key 不是 `public` |
| 404 | 路径不存在 / 协议路由不支持 |
| 429 | 上游免费额度/指纹限制（Bun 助手可能已重试） |
| 502/503 | 上游不可用/模型服务未就绪 |
| 400 | 请求 JSON/字段错误（如缺 messages） |
