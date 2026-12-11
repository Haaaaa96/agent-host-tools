[English](README.md) | 简体中文

# 参考样例

本目录包含共享规则层、扩展钩子策略、实验性 Antigravity 上下文钩子、Windows CI 工作流，以及两份与客户端无关的技能文档。按需复制到本机环境，并在使用前修改其中的路径。

## 导览

| 路径 | 用途 | 入口 |
| --- | --- | --- |
| `rules/` | 符合 `sync/platform_sync.py` 格式的基础规则文件与各客户端覆盖层 | [基础规则](rules/BASE_AGENTS.example_ZH.md) · [Antigravity](rules/overlays/antigravity-overlay.example_ZH.md) · [Claude Code](rules/overlays/claude-overlay.example_ZH.md) · [Codex](rules/overlays/codex-overlay.example_ZH.md) |
| `policies/` | 在根目录 `config/guard-policy.example.json` 之外的扩展策略与 PreToolUse 守卫脚本 | [外发拦截策略](policies/workspace_outbound_block.example.json) · [运行中程序目录写保护](policies/running_process_write_guard.py) |
| `antigravity/` | 实验性 PreTurn 钩子：自上次检查点起的 token 数超过 `AGENT_CONTEXT_DIET_TOKENS` 时注入一次检查点提醒 | [context_diet_guard.py](antigravity/context_diet_guard.py) |
| `ci/` | 在 `windows-latest` 上配合 `PYTHONDONTWRITEBYTECODE=1` 运行离线单测与隐私扫描的 GitHub Actions 样例 | [github-actions-windows.yml](ci/github-actions-windows.yml) |
| `skills/cross-review/` | 依托 `bridge/agent_cli_bridge.py --review` 的跨厂商 Builder / Verifier / Arbiter 交叉审查流程 | [SKILL_ZH.md](skills/cross-review/SKILL_ZH.md) |
| `skills/state-handover/` | 任何 CLI 都能直接读取的纯 Markdown 项目状态布局（`State.md`、`Notes.md`、`Decisions/`、`Archive/`） | [SKILL_ZH.md](skills/state-handover/SKILL_ZH.md) |

## 说明

- `antigravity/context_diet_guard.py` 属于实验性脚本，读取 Antigravity 1.5.x 的会话 JSONL 事件（`CHECKPOINT`、`PLANNER_RESPONSE`）。格式不匹配或读取失败时返回 `{}` 放行。
- `policies/running_process_write_guard.py` 支持重复传入 `--watch-root <目录>` 或设置 `AGENT_RUNNING_GUARD_ROOTS`，当受保护目录下有正在运行的程序时拦截对该目录的写入。
- `policies/workspace_outbound_block.example.json` 里使用的是虚构工作区路径（`/workspaces/confidential-client`、`X:/Workspaces/ConfidentialClient`），启用前请替换为你自己的目录。

返回 [README_ZH.md](../README_ZH.md) · [归档与使用边界](../TERMS_ZH.md) · [隐私与来源边界](../docs/PRIVACY_ZH.md)
