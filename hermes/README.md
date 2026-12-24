# Hermes Agent 插件

本目录保存配套的 Hermes Agent 插件源码：

- `plugins/opencode-free-proxy/`：通用插件，加载后在 `127.0.0.1:18789` 启动 OpenCode 免费模型本地中转（可用 `OPENCODE_FREE_PROXY_PORT` 改端口）
- `plugins/model-providers/opencode-free/`：模型提供商插件，注册 `opencode-free`（Base URL `http://127.0.0.1:18789/v1`，模型 `deepseek-v4.1-flash-free`）

安装到 `$HERMES_HOME` 对应目录并执行：

```bash
hermes plugins enable opencode-free-proxy
hermes config set model.aliases.opencode-free "opencode-free/deepseek-v4.1-flash-free"
```

在 `$HERMES_HOME/.env` 加入 `OPENCODE_FREE_API_KEY=public`。然后可使用：

```bash
hermes chat -q "你好" -m opencode-free
```
