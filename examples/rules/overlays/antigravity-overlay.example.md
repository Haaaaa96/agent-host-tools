English | [简体中文](antigravity-overlay.example_ZH.md)

# Antigravity (`agy`) Overlay

Client-specific conventions layered on top of `BASE_AGENTS.md`:

- **Headless invocation**: Use `bridge/agent_cli_bridge.py --cli agy` so prompts pass over
  `--input-format stream-json --output-format stream-json` NDJSON stdin rather than CLI
  arguments (avoiding the Windows 32,767-character CreateProcess limit).
- **Review mode caveat**: Headless `agy` runs with `--dangerously-skip-permissions` so
  non-interactive execution does not hang on permission prompts. Its review mode (`--review`)
  is therefore prompt-only and does not attach an engine-level write sandbox. Use Claude Code
  or Codex when engine-enforced read-only confinement is required.
- **Hook stdout encoding**: Any PreToolUse script invoked by Antigravity on Windows must
  emit pure ASCII JSON (`ensure_ascii=True`) to avoid non-UTF-8 code page corruption in Go protojson.
