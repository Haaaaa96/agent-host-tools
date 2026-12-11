[English](codex-overlay.example.md) | 简体中文

# OpenAI Codex（`codex`）覆盖层

叠加在 `BASE_AGENTS.md` 之上的客户端约定：

- 合并指令：Codex 只读取单个 `~/.codex/AGENTS.md` 文件，因此 `sync/platform_sync.py` 会自动把 `BASE_AGENTS.md`（剥离 YAML frontmatter 后）与本覆盖层拼接写入 `~/.codex/AGENTS.md`。
- 只读审查：`bridge/agent_cli_bridge.py --cli codex --review` 会传入 `-c sandbox_mode="read-only" -c approval_policy="never"`，提供引擎级只读限制。
- PreToolUse 钩子：注册 `guards/pre_tool_adapter.py --platform codex`。由于 Codex 的 PreToolUse 不接受交互式 `ask` 决定，`ask` 会按失败即拒绝（fail-closed）映射为 `deny`。
