# 使用教程（免费模型中转）

- 任何本机程序都可作为 OpenAI/Anthropic 兼容服务调用；只支持纯对话，不保证 tools/function_call。
- 鉴权固定 `public`：OpenAI 用 `Authorization: Bearer public`；Anthropic 用 `x-api-key: public`。
- 流式：`stream:true` 返回 SSE（OpenAI `data:` / Anthropic event stream）。
- 常见问题：
  - 429：免费上游限流；确认 Bun 指纹助手进程已启动，稍后重试；
  - 连接拒绝：插件未启动或端口被改；检查插件页状态与 MoviePilot 日志；
  - 模型名：必须为 `deepseek-v4.1-flash-free`（以 `/v1/models` 为准）。
- 安全：不要将 8787 端口映射到公网；API Key `public` 只用于本机识别。
