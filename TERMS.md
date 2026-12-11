English | [简体中文](TERMS_ZH.md)

# Archive terms and usage boundaries

This repository is a published snapshot of scripts, example configurations and notes for running multiple coding-agent CLIs on Windows. Everything here is provided as-is under the MIT license.

## Scope and tested environment

The versions, flags, hook payloads and Windows behaviours recorded in [README.md](README.md) and [docs/WINDOWS_PITFALLS.md](docs/WINDOWS_PITFALLS.md) describe only the environment observed when the scripts were checked. Coding-agent CLIs change command-line flags, hook schemas and transcript formats across releases. Nothing here is a guarantee of compatibility with other operating systems, machine layouts, client versions or future updates.

## Operational risks and non-sandbox notice

- These scripts are not a security sandbox. PreToolUse hooks inspect only the tool call fields reported by the client and match them against configured patterns. Headless `agy` invokes `--dangerously-skip-permissions`, and its `--review` mode relies on a prompt prefix (`"confinement": "prompt-only"`). Use OS-level isolation (a separate account, VM or container) when you need a security boundary.
- Several tools take actions with real local side effects. `reaper/agent_orphan_reaper.ps1` terminates Windows process trees it classifies as idle orphans; `reaper/register_scheduled_task.ps1` registers a Windows Task Scheduler job; `sync/platform_sync.py --apply-rules --yes` overwrites client rule files; `lint/privacy_lint.py --install-hook` writes `.git/hooks/pre-push`.
- Read the source code before running any script against live files or running processes. Start with `-DryRun`, `--dry-run`, `--check` or `--apply-rules` (without `--yes`) and verify the output on your machine. You are responsible for assessing the risk, keeping backups and deciding what to run. Passing unit tests do not replace that check.

## Support and maintenance

There is no issue intake, feature request channel, troubleshooting service or commitment to ongoing maintenance, updates or replies. Future changes depend on personal need and time.

## Licensing and third-party names

- Original scripts, tests and documentation in this repository are licensed under the MIT License; see [LICENSE](LICENSE).
- Antigravity, Claude Code, OpenAI Codex, Windows, PowerShell and other product names or trademarks belong to their respective owners. This repository is independent and has no affiliation with or endorsement from those vendors.

See [Privacy boundaries](docs/PRIVACY.md) for what was omitted or rewritten before publication.
