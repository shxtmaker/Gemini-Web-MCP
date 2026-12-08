---
name: gemini-handoff
description: 拉取用户在网页版 gemini.google.com 中一键转交到 Antigravity 的待处理讨论上下文队列，并在当前会话直接执行，或按用户选定的项目与模型创建新 Agent 会话。
---

# 网页版 Gemini 上下文转交拉取（/gemini-handoff）

当用户输入 `/gemini-handoff` 或要求拉取/执行刚从网页版 `gemini.google.com` 转交过来的讨论时，按以下步骤处理：

1. **读取待处理转交队列**：
   调用 MCP 工具 `get_pending_gemini_handoffs`（默认 `limit: 5`）。
   - 若返回为空，提示用户当前没有待处理转交任务，可在 `gemini.google.com` 点击「整段转 Agent」「此条转 Agent」或划词右键「发送到 Antigravity Agent」。
   - 若仅有一条待处理任务，直接读取该条；若有多条，先列出标题、时间、目标项目与抓取粒度让用户确认要执行哪一条（除非用户明确说「最新一条」或「全部」）。

2. **选择执行方式**：
   - **默认方式（在当前会话立即执行）**：直接以该转交记录的 `title` 与 `content` 作为任务需求在当前工作区推进，随后调用 `mark_gemini_handoff_done` 将该任务标记为 `status: "consumed"`。
   - **指定了其他 `projectId` 或用户要求新建独立会话**：使用官方文档公开的 `ConversationService/CreateConversation`（利用当前 Shell 环境中的 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`）创建新会话，传入 `projectId`、`model`、`title` 与 `prompt`，成功后调用 `mark_gemini_handoff_done` 传入 `status: "dispatched"` 与新 `conversationId`（同时可顺带将 `ListConversations` 发现的 `projectId` 通过 `discoveredProjectIds` 回写，便于下次网页端下拉选择）。

3. **汇报结果**：
   用简体中文简洁回复已拉取的任务标题、执行状态或新建会话 ID。
