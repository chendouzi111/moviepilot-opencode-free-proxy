# 项目架构（免费模型中转）

## 组件

```text
plugins.v3/opencodefreeproxy/
├─ __init__.py         插件本体：生命周期、配置/页面、启动/停止中转服务
├─ server.py           本机 FastAPI 中转（127.0.0.1:8787）：OpenAI/Anthropic 双协议
├─ utils/bun_upstream.js  Bun 指纹助手（上游 HTTP 请求代理）
└─ README.md           插件说明
```

## 请求链路

```text
本机调用方（MoviePilot 智能体/curl）
   │  Bearer public / x-api-key public
   ▼
127.0.0.1:8787  FastAPI（OpenCodeFreeProxy）
   │  协议转换 + 鉴权
   ▼
Bun 指纹助手（子进程，本机端口）
   │  改进请求指纹/重试
   ▼
OpenCode 免费模型上游（deepseek-v4.1-flash-free）
```

- 无状态：不持久化对话；仅日志摘要。
- Bun 助手不可用时自动降级为直接 HTTP 请求（可能更容易遇到 429）。
- 端口只绑定 loopback，外部网络无法直接访问。

## 安全模型

- 鉴权固定 `public`，仅用于区分本机调用方；安全性依赖 loopback 绑定与 MoviePilot 容器边界，不要将端口映射到公网。
- 日志不打印 Authorization/x-api-key 值；仓库不含上游真实凭据。
- 卸载/停用时停止子进程与监听端口，清理临时脚本。
