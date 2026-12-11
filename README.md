English | [简体中文](README_ZH.md)

# agent-host-tools

Windows-first tools and a reference layout for running several coding-agent CLIs on one machine: Antigravity (`agy`), Claude Code (`claude`) and OpenAI Codex CLI (`codex`). The goal is to be able to use any of them, or switch between them, while rules, hook policy and project state live in plain files outside every client.

Provided as-is under the MIT license. Results and hook protocols were checked only against the versions listed below. Read the code before running scripts that modify files or terminate processes, and see [Archive terms](TERMS.md) and [Privacy boundaries](docs/PRIVACY.md) for scope and limits.

## Modules and docs

| Area | What it covers | Explore |
| --- | --- | --- |
| Bridge | Headless runner for `agy`, `claude` and `codex` with UTF-8 stdin, process-tree timeout and `--review` mode | [Script](bridge/agent_cli_bridge.py) · [Manifest example](config/host-manifest.example.json) |
| Guards | Shared policy engine plus PreToolUse adapters for Antigravity, Claude Code and Codex | [Engine](guards/policy_engine.py) · [Antigravity](guards/antigravity_guard.py) · [Claude / Codex](guards/pre_tool_adapter.py) · [Policy example](config/guard-policy.example.json) |
| Rule sync | Render one base rules file plus per-client overlays and check MCP server drift | [Script](sync/platform_sync.py) · [Base rules](examples/rules/BASE_AGENTS.example.md) |
| Privacy lint | Scan a working tree, Git history or ZIP archives for private literals and build artifacts, plus `pre-push` hook | [Script](lint/privacy_lint.py) · [Rules example](config/privacy-rules.example.json) |
| Orphan reaper | Close idle orphaned agent CLI and stdio MCP process trees on Windows | [Reaper](reaper/agent_orphan_reaper.ps1) · [Task Scheduler](reaper/register_scheduled_task.ps1) · [Config example](config/reaper-config.example.json) |
| Docs | Windows behaviour behind the design, archive boundaries and privacy scope | [Windows pitfalls](docs/WINDOWS_PITFALLS.md) · [Privacy](docs/PRIVACY.md) · [Terms](TERMS.md) |
| Examples | Rule overlays, extra policies, experimental Antigravity context hook, CI workflow and portable skills | [Examples guide](examples/README.md) · [Cross-review](examples/skills/cross-review/SKILL.md) · [State handover](examples/skills/state-handover/SKILL.md) |

## Tested with

| Component | Version |
| --- | --- |
| OS | Windows 11 |
| Python | 3.12 (3.11+ required for `tomllib`; standard library only) |
| PowerShell | 7.x; the reaper and its tests also pass on Windows PowerShell 5.1 |
| Antigravity CLI `agy` | 1.5.x |
| Claude Code `claude` | 2.1.x |
| Codex CLI `codex` | 0.174.x |

The CLIs change quickly. Flags used by the bridge and the hook protocols were checked against these versions only.

## What this is not

- It is not a security sandbox. The PreToolUse guards see a tool call as the client describes it and match it against patterns. They catch mistakes such as a force push or a write into a protected folder; a shell command can still write files in ways no pattern recognises. Headless `agy` runs with `--dangerously-skip-permissions` in every mode so non-interactive calls do not hang on prompts, and in `--review` mode it is restricted only by an instruction prepended to the prompt (the bridge reports `"confinement": "prompt-only"` for `--review` and `"permissions-skipped"` otherwise). If you need isolation, use a separate account, a VM or a container.
- It is not an orchestration framework. There is no scheduler, queue, server or UI. Each tool is a single script you can read in one sitting and call from your own automation.
- It is provided as is. This is a snapshot of one working setup, published in case parts of it are useful. There is no promise that it works in other environments, no support, and no maintenance schedule. Read the code before you point it at anything you care about.

## Layout

```text
README.md / README_ZH.md            English and Chinese entry pages
TERMS.md / TERMS_ZH.md              archive terms and usage boundaries
bridge/agent_cli_bridge.py          headless runner for agy / claude / codex
guards/policy_engine.py             platform-neutral policy evaluation
guards/antigravity_guard.py         Antigravity PreToolUse adapter
guards/pre_tool_adapter.py          Claude Code and Codex PreToolUse adapter
sync/platform_sync.py               base + overlay rule sync, MCP drift check
lint/privacy_lint.py                privacy / artifact scanner and pre-push hook
reaper/agent_orphan_reaper.ps1      orphaned agent and MCP process-tree reaper
reaper/register_scheduled_task.ps1  Task Scheduler install / uninstall / status
config/*.example.json               example manifest, policies and rules
docs/                               Windows pitfalls and privacy boundaries
examples/                           overlays, policies, hooks, CI and skills
tests/                              offline tests (unittest + PowerShell)
```

## Getting started

Clone the repository anywhere and run the tests. They need no accounts, no network and none of the three agent CLIs installed (only Python 3.11+, PowerShell and `git`):

```powershell
python -m unittest discover -s tests -v
```

That also runs `tests/test_reaper.ps1` through `tests/test_reaper_runner.py`, using `pwsh` and falling back to `powershell`.

Then copy the example manifest and edit the paths and model names for your machine:

```powershell
New-Item -ItemType Directory -Force "$HOME\.agents" | Out-Null
Copy-Item config\host-manifest.example.json "$HOME\.agents\host-manifest.json"
```

Tools find the manifest through `--manifest`, then the `AGENT_HOST_MANIFEST` environment variable, then `~/.agents/host-manifest.json`. Every path in the manifest may use `~` and environment variables. State and logs go under `%LOCALAPPDATA%\agent-host-tools\` (or `~/.agent-host-tools/` when `LOCALAPPDATA` is not set).

## Bridge

```powershell
# Show the resolved command and the confinement level; writes nothing.
python bridge/agent_cli_bridge.py --manifest config/host-manifest.example.json --cli agy --review --dry-run

# Read-only review by Claude Code, prompt from a file, answer to a file.
python bridge/agent_cli_bridge.py --cli claude --review --cwd . --prompt-file brief.md --out-file review.md --timeout 1200

# Use whichever CLI the manifest maps to the "reviewer" role.
python bridge/agent_cli_bridge.py --role reviewer --review --prompt-file brief.md
```

How each CLI is called:

| CLI | Command shape | Prompt on stdin | `--review` confinement |
| --- | --- | --- | --- |
| `claude` | `claude -p --model <m> ...` | plain text | `engine`: `--tools Read,Grep,Glob --strict-mcp-config --no-chrome` |
| `codex` | `codex exec -m <m> ... -` | plain text | `engine`: `sandbox_mode="read-only"`, `approval_policy="never"` |
| `agy` | `agy --model <m> --input-format stream-json --output-format stream-json --dangerously-skip-permissions ...` | NDJSON | `prompt-only` (`permissions-skipped` outside `--review`) |

Other behaviour worth knowing:

- Exit code 124 means `--timeout` expired and the CLI's process tree was killed. `agy` also gets `--print-timeout` set 15 seconds above the outer timeout, so the bridge's timeout fires first.
- `--fallback-cli <cli>` is honoured in `--review` mode. Outside it, a fallback could repeat side effects, so it is ignored with a warning unless you add `--allow-write-fallback`.
- An exit code of 0 with empty output counts as a failure unless `--allow-empty-output` is given.
- `--lock-file` keeps one instance per task. A stale lock is recovered when its PID is gone or now belongs to a process with a different start time.
- `--on-fail-cmd` runs your own command after all attempts fail, with `AGENT_BRIDGE_TASK`, `AGENT_BRIDGE_PLATFORM`, `AGENT_BRIDGE_EXIT_CODE` and `AGENT_BRIDGE_ERROR` in its environment.
- Options a CLI does not support (for example `--session-id` with Codex) produce a `WARN` line on stderr.
- `--dry-run` writes nothing, including the manifest cache in `--state-dir`.

## Guards

Policy lookup order: `--policy`, then `AGENT_GUARD_POLICY`, then a small built-in policy: block force pushes, block writes into `.ssh` and `.agents/secrets`, block reads of `.agents/secrets` and of SSH private keys (`.pub` files stay readable). `config/guard-policy.example.json` shows the full format.

```powershell
# Claude Code or Codex payload on stdin; prints nothing for allow, a JSON decision otherwise.
'{"tool_name":"Read","tool_input":{"file_path":"~/.ssh/id_test"},"cwd":"."}' |
    python guards/pre_tool_adapter.py --platform claude --policy config/guard-policy.example.json

# Antigravity payload; always prints a decision.
'{"toolCall":{"name":"run_command","args":{"CommandLine":"winget uninstall foo"}},"cwd":"."}' |
    python guards/antigravity_guard.py --policy config/guard-policy.example.json
```

Register the adapter as a command hook for the client's PreToolUse event. For Claude Code that is the `hooks.PreToolUse` section of `settings.json`; for Antigravity and Codex, see their hook documentation for the current file and key names. The adapters read the payload on stdin and write their reply on stdout as ASCII-only JSON.

Notes:

- A rule with `override_flag` (for example `--confirm-override`) turns a `deny` into "ask a human" when the flag is present in the command. It never turns into `allow`.
- Codex 0.174 does not accept `ask` from a PreToolUse hook, so on Codex every "ask" becomes `deny` (fail closed). `--platform codex` forces this; without `--platform`, a `turn_id` in the payload selects Codex.
- `apply_patch` calls are checked file by file: every `Update File`, `Add File`, `Delete File` and `Move to` header, resolved against the payload's `cwd`.
- Hits are logged as metadata only (`ts`, guard, decision, rule, tool) to `%LOCALAPPDATA%\agent-host-tools\guards\guard-hits.jsonl`. `AGENT_GUARD_HIT_LOG` and `AGENT_GUARD_ERROR_LOG` move the logs. `AGENT_GUARD_AUDIT_UNKNOWN=1` also logs unknown file-like and `mcp__*` tools.

## Rule sync

```powershell
python sync/platform_sync.py --manifest <path> --check          # read-only report
python sync/platform_sync.py --manifest <path> --check-mcp      # read-only MCP drift report
python sync/platform_sync.py --manifest <path> --apply-rules    # preview
python sync/platform_sync.py --manifest <path> --apply-rules --yes
```

`--apply-rules` without `--yes` only shows what it would write. The sync records the SHA-256 of what it last wrote to each target in `rules.state_file`; when a target has been edited by hand since then, it stops and asks for `--force`. `--apply-mcp` is accepted as an older name for `--check-mcp`; both are read-only. Codex's `config.toml` is parsed with `tomllib`, so commented-out servers do not count.

## Privacy lint

```powershell
python lint/privacy_lint.py --scan . --rules config/privacy-rules.example.json
python lint/privacy_lint.py --scan-git-tracked . --rules <your rules>
python lint/privacy_lint.py --scan-git-commits origin/main..HEAD --repo . --rules <your rules>
python lint/privacy_lint.py --install-hook .
```

The tool has no personal rules built in. Your literals and patterns go in a rules file (`--rules`, `AGENT_PRIVACY_RULES`, or a `.privacy-rules.json` at the scan root, which `.gitignore` excludes). Built-in checks cover artifacts that leak by themselves: `.pyc` files and `__pycache__` folders (compiled files embed the absolute source path of the machine that built them), `.pdb` debug symbols, SSH private key file names, local secrets files and database files. Text in UTF-8 and UTF-16, members of ZIP containers (`.zip`, plus `.docx`, `.whl`, `.jar` and any other file that starts with the ZIP signature), and Windows, JSON-escaped, MSYS (`/c/...`) and WSL (`/mnt/c/...`) path spellings are all checked. Other binary files are searched for your literals and paths as UTF-8 and UTF-16LE bytes. Files that cannot be read count as findings.

`--scan .` walks the working tree, ignored files included, so it reports the `__pycache__` folders a local test run leaves behind. Use `--scan-git-tracked .` for a local check, or set `PYTHONDONTWRITEBYTECODE=1` as `examples/ci/github-actions-windows.yml` does. The installed `pre-push` hook scans tracked files and the blobs and author e-mails of every commit about to be pushed, so a file deleted in a later commit is still caught.

## Orphan reaper

When a client crashes or is closed while it has stdio MCP servers or headless CLI runs open, those processes can stay alive with no parent. The reaper finds them and closes them when they have been idle for a while.

```powershell
# Show what it would do; reads the live system, writes nothing.
pwsh -NoProfile -File reaper/agent_orphan_reaper.ps1 -DryRun

# Several dry runs that keep their sampling state, to watch the full cycle.
pwsh -NoProfile -File reaper/agent_orphan_reaper.ps1 -DryRun -StateDir "$env:TEMP\reaper-trial"

# Run every 30 minutes as the current user (no elevation needed).
pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Install
pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Status
pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Uninstall
```

How it decides:

- A candidate must match a signature from `config/reaper-config.example.json` on its real image name plus a specific argument slot (entry script, module, package or CLI flag). `notepad.exe C:\work\mcp-server\README.md` is not a candidate; `cmd /c npx -y @modelcontextprotocol/server-filesystem` is.
- Its parent must be gone (or the parent PID must now belong to a newer process), and it must belong to the current user.
- The whole tree is spared if any process in it has a visible window (unless `-IncludeWindowed`), listens on a TCP port, or matches a keep pattern such as `--transport sse` or `--port`.
- Otherwise the tree is sampled, and closed only after a full window in which it used less than the CPU and I/O thresholds and held no TCP connection except loopback pairs inside the tree. CPU and I/O are counted per process (`pid@creation-time`), so work done by a child that exits in between is not lost.
- stdio MCP servers have shorter thresholds (10 minutes old, 10-minute idle window) than CLI trees (2 hours old, 20-minute window). The reaper cannot see who holds the other end of a stdio pipe, so a server whose launcher (`cmd /c`, `npx`, `uv run`) exited while the client still uses it looks orphaned. If your clients start servers that way, use `-ConservativeLauncherMode` or `"conservative_launcher_mode": true` to give MCP servers the CLI thresholds.
- Closing is `taskkill /T`, then `taskkill /T /F` and `Stop-Process` for leftovers. Prompts and credentials are removed from command lines before they are logged.

Configuration lookup: `-ConfigPath`, then `AGENT_REAPER_CONFIG`, then `reaper-config.json` in the state directory, then built-in defaults identical to the example file. State and monthly logs go to `-StateDir`, default `%LOCALAPPDATA%\agent-host-tools\orphan-reaper`. Threshold parameters such as `-MinAgeHours` override the config for one run.

## Environment variables

| Variable | Used by | Meaning |
| --- | --- | --- |
| `AGENT_HOST_MANIFEST` | bridge, sync | manifest path |
| `AGENT_HOST_STATE_DIR` | bridge | state directory (manifest cache) |
| `AGENT_GUARD_POLICY` | guards | policy file |
| `AGENT_GUARD_FAIL_MODE` | guards | `closed` to deny when the policy file cannot be loaded |
| `AGENT_GUARD_HIT_LOG`, `AGENT_GUARD_ERROR_LOG` | guards | log file locations |
| `AGENT_GUARD_AUDIT_UNKNOWN` | guards | `1` to log unknown file-like and MCP tools |
| `AGENT_PRIVACY_RULES` | lint | rules file |
| `AGENT_REAPER_CONFIG` | reaper | config file |
| `AGENT_CONTEXT_DIET_TOKENS` | `examples/antigravity/context_diet_guard.py` | token threshold |

## Examples

See [examples/README.md](examples/README.md) for the full list:

- `examples/rules/` has a [base rules file](examples/rules/BASE_AGENTS.example.md) and one overlay per client ([Antigravity](examples/rules/overlays/antigravity-overlay.example.md), [Claude Code](examples/rules/overlays/claude-overlay.example.md), [Codex](examples/rules/overlays/codex-overlay.example.md)), in the shape `sync/platform_sync.py` expects.
- `examples/policies/` has a policy that blocks outbound HTTP and webhook commands inside chosen workspaces, and a hook that refuses writes into the folder of a program that is currently running.
- `examples/antigravity/context_diet_guard.py` injects a one-time reminder to checkpoint when the tokens since the last checkpoint pass a threshold. It is experimental, reads Antigravity's transcript format, and does nothing when that format does not match.
- [examples/skills/cross-review/SKILL.md](examples/skills/cross-review/SKILL.md) describes a Builder / Verifier / Arbiter review across vendors using the bridge's `--review` mode.
- [examples/skills/state-handover/SKILL.md](examples/skills/state-handover/SKILL.md) describes keeping project state in a few Markdown files (`State.md` under 8 KB, `Notes.md`, `Decisions/`, `Archive/`) that any client can read.

## License and boundaries

MIT. See [LICENSE](LICENSE).

[Archive terms](TERMS.md) · [Privacy boundaries](docs/PRIVACY.md) · [Windows pitfalls](docs/WINDOWS_PITFALLS.md)
