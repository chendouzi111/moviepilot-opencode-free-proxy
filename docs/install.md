# 安装教程（免费模型中转 / OpenCodeFreeProxy）

1. MoviePilot v3 插件市场源添加 `https://github.com/chendouzi111/MoviePilot-Plugins`。
2. 搜索「免费模型中转」或 `OpenCodeFreeProxy`，安装 2.0.1 并启用。
3. 插件启动后在本机 `127.0.0.1:8787` 监听（容器内）；验证：
   ```bash
   curl -H 'Authorization: Bearer public' http://127.0.0.1:8787/v1/models
   ```
4. 在 MoviePilot AI/智能体设置中使用：
   - Base URL：`http://127.0.0.1:8787/v1`
   - API Key：`public`
   - 模型：`deepseek-v4.1-flash-free`
5. 若 Bun 指纹助手不可用，插件会降级直连上游（可能更易 429）；首次需准备 Bun 助手（`/config/opencode-bun/bun`）。
6. 卸载/停用插件后服务与子进程停止，端口释放。

接口与示例：`docs/api.md`；架构：`docs/architecture.md`。
