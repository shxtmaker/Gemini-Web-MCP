# 更新日志 (Changelog)

## V0.1.0 (2026-12-08)

首个完整可安装版本，面向 **Windows + Google Chrome + Antigravity 2.0 桌面端**，提供零改盘、合规复用同账号网页版 `gemini.google.com` 额度的双向 Chat 中枢。

### 新增特性
- **Antigravity 官方 MCP App 左侧栏全屏中枢（`global` 入口）**：
  - 实时响应宿主深浅双主题（76 项宿主 CSS 变量 + 中性蓝青语义 Token）。
  - 顶部 Codex 风格控制条：Gemini 窗 / Chrome 扩展 / Loopback Bridge / 对接模式状态灯、Chrome 多账号 Profile 快速选择器、「按此账号新开」「打开 / 聚焦 Gemini」「左右分屏（58/42 与 50/50 切换）」「还原布局」。
  - 快速发往 Gemini 卡片：Prompt 模板胶囊 + `Ctrl + Enter` 快捷键 + 默认仅预填不误发策略。
  - 网页 → Agent 转交记录流：展示标题、粒度、项目、模型、状态、原对话链接、Markdown 预览、复制 Prompt 与再次派发。
  - 一键配对与设置抽屉：配对码复制与 Token 重置、Chrome Profile 与自定义 Gemini URL（支持 `/u/1/app`）、项目别名映射、模板库增删。
- **Windows Win32 窗口编排引擎**：
  - 自动探测本机 Chrome 与多 Profile 配置列表（仅读目录名与显示标签，不碰 Cookie/凭据）。
  - 启用 `SetProcessDpiAwarenessContext(-4)`（Per-Monitor DPI Aware v2）配合 `DwmGetWindowAttribute` 精确补偿高分屏 DWM 隐形边框，分屏前布局持久化支持无损还原。
- **Loopback 安全桥接与合规会话对接**：
  - 仅监听 `127.0.0.1:17632..17642`，强制 256-bit Bearer Token（时间安全比对）与 `chrome-extension://*` Origin 白名单。
  - 兼容 `ConversationService` 直调主路径，并在 MCP 子进程未继承 LS 凭据时自动启用合规兜底路径（队列持久化 + 剪贴板同步 + `get_pending_gemini_handoffs` / `mark_gemini_handoff_done` + `/gemini-handoff` 技能）。
- **Chrome Manifest V3 伴生扩展**：
  - Shadow DOM 隔离的顶栏「整段转 Agent」胶囊、每条回复「此条转 Agent」按钮、划词右键「发送到 Antigravity Agent」与确认派发抽屉。
  - 多级回退 DOM 选择器与代码块语言保留清洗；支持接收 Antigravity 左侧栏草稿并安全预填至 Gemini 输入框（绝不自动发送）。
- **工程化与质量保障**：
  - 提供 `install.bat` / `uninstall.bat`、纯 Node 构建与真实 PNG 图标生成、`scripts/pack-release.mjs` 完整离线发布包打包脚本，以及 14 项 `node:test` 自动化单元测试全绿通过。
