[English](antigravity-overlay.example.md) | 简体中文

# Antigravity（`agy`）覆盖层

叠加在 `BASE_AGENTS.md` 之上的客户端约定：

- 无头调用：通过 `bridge/agent_cli_bridge.py --cli agy` 调用，提示词走 `--input-format stream-json --output-format stream-json` 的 NDJSON 标准输入，而不是命令行参数（避开 Windows `CreateProcess` 32,767 字符上限）。
- 审查模式边界：无头 `agy` 会传入 `--dangerously-skip-permissions`，避免非交互执行卡在权限提示上。因此它的审查模式（`--review`）仅靠提示词约束，没有引擎级写沙箱。需要引擎强制的只读限制时，请改用 Claude Code 或 Codex。
- 钩子标准输出编码：Windows 上由 Antigravity 调用的 PreToolUse 脚本必须输出纯 ASCII JSON（`ensure_ascii=True`），避免非 UTF-8 代码页导致 Go protojson 解码失败。
