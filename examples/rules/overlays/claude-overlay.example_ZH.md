[English](claude-overlay.example.md) | 简体中文

# Claude Code（`claude`）覆盖层

叠加在 `BASE_AGENTS.md` 之上的客户端约定：

- 只读审查：通过 `bridge/agent_cli_bridge.py --cli claude --review` 调用时，Claude Code 会启用引擎级工具限制（`--tools Read,Grep,Glob --strict-mcp-config --no-chrome`）。
- PreToolUse 钩子：注册 `guards/pre_tool_adapter.py --platform claude`，让文件写入、密钥读取和 shell 命令共用同一份外部 `guard-policy.json`。
- 交互确认：策略规则返回 `ask` 时，Claude Code 会弹出交互式确认提示。
