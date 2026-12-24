# OpenCode 免费模型中转

MoviePilot v3 插件：在插件容器本机启动 OpenAI 兼容中转服务，把普通 Chat Completions 请求补成 OpenCode 客户端请求格式，用于调用 `deepseek-v4.1-flash-free`。

## 配置

- `enabled`：启用本地中转
- `port`：本地端口，默认 8787（只监听 127.0.0.1）

客户端填写：

- Base URL：`http://127.0.0.1:8787/v1`
- API Key：`public`
- 模型：`deepseek-v4.1-flash-free`

服务只监听本机回环地址，不要映射到公网。免费额度按 IP 限流，请求频繁可能返回 429。
