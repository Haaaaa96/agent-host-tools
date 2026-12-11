English | [简体中文](README_ZH.md)

# Examples

Reference rule layers, extra hook policies, an experimental Antigravity context hook, a Windows CI workflow and two client-neutral skills. Copy what fits your setup and edit paths before use.

## Index

| Path | Purpose | Explore |
| --- | --- | --- |
| `rules/` | Shared base rules file and per-client overlays in the format expected by `sync/platform_sync.py` | [Base rules](rules/BASE_AGENTS.example.md) · [Antigravity](rules/overlays/antigravity-overlay.example.md) · [Claude Code](rules/overlays/claude-overlay.example.md) · [Codex](rules/overlays/codex-overlay.example.md) |
| `policies/` | Extra policy and PreToolUse guard examples beyond the root `config/guard-policy.example.json` | [Outbound block policy](policies/workspace_outbound_block.example.json) · [Running-process write guard](policies/running_process_write_guard.py) |
| `antigravity/` | Experimental PreTurn hook that reminds the agent to checkpoint once token usage crosses `AGENT_CONTEXT_DIET_TOKENS` | [context_diet_guard.py](antigravity/context_diet_guard.py) |
| `ci/` | Reference GitHub Actions workflow running offline tests and privacy lint on `windows-latest` with `PYTHONDONTWRITEBYTECODE=1` | [github-actions-windows.yml](ci/github-actions-windows.yml) |
| `skills/cross-review/` | Cross-vendor Builder / Verifier / Arbiter review workflow driven by `bridge/agent_cli_bridge.py --review` | [SKILL.md](skills/cross-review/SKILL.md) |
| `skills/state-handover/` | Plain-Markdown project state layout (`State.md`, `Notes.md`, `Decisions/`, `Archive/`) readable by any CLI | [SKILL.md](skills/state-handover/SKILL.md) |

## Notes

- `antigravity/context_diet_guard.py` is experimental and reads Antigravity 1.5.x transcript JSONL events (`CHECKPOINT`, `PLANNER_RESPONSE`). If the schema changes or cannot be read, it fails open (`{}`).
- `policies/running_process_write_guard.py` accepts `--watch-root <dir>` (repeatable) or `AGENT_RUNNING_GUARD_ROOTS` and blocks file writes into a watched folder while an executable from that folder is running.
- `policies/workspace_outbound_block.example.json` uses synthetic workspace paths (`/workspaces/confidential-client`, `X:/Workspaces/ConfidentialClient`); replace them with your own directories before use.

Back to [README.md](../README.md) · [Archive terms](../TERMS.md) · [Privacy boundaries](../docs/PRIVACY.md)
