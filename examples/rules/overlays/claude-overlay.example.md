English | [简体中文](claude-overlay.example_ZH.md)

# Claude Code (`claude`) Overlay

Client-specific conventions layered on top of `BASE_AGENTS.md`:

- **Read-only reviews**: When invoked through `bridge/agent_cli_bridge.py --cli claude --review`,
  Claude Code receives engine-level tool confinement (`--tools Read,Grep,Glob --strict-mcp-config --no-chrome`).
- **PreToolUse hooks**: Register `guards/pre_tool_adapter.py --platform claude` so file
  writes, secret reads, and shell commands share the same external `guard-policy.json`.
- **Interactive approvals**: Policy rules returning `ask` surface as interactive confirmation
  prompts in Claude Code.
