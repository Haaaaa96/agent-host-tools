English | [简体中文](codex-overlay.example_ZH.md)

# OpenAI Codex (`codex`) Overlay

Client-specific conventions layered on top of `BASE_AGENTS.md`:

- **Combined instructions**: Because Codex reads a single `~/.codex/AGENTS.md` file,
  `sync/platform_sync.py` compiles `BASE_AGENTS.md` (with YAML frontmatter stripped) plus
  this overlay into `~/.codex/AGENTS.md` automatically.
- **Read-only reviews**: `bridge/agent_cli_bridge.py --cli codex --review` passes
  `-c sandbox_mode="read-only" -c approval_policy="never"` for engine-level confinement.
- **PreToolUse hooks**: Register `guards/pre_tool_adapter.py --platform codex`. Because
  Codex PreToolUse rejects interactive `ask` decisions, `ask` is mapped fail-closed to `deny`.
