[English](README.md) | 简体中文

# agent-host-tools

这是一套以 Windows 为主的工具和参考配置布局，用于在同一台机器上运行多个编程智能体 CLI：Antigravity（`agy`）、Claude Code（`claude`）和 OpenAI Codex CLI（`codex`）。目标是随时可以使用或切换其中任何一个，而规则、钩子策略和项目状态都放在各客户端之外的普通文件里。

本仓库按 MIT 许可证按现状提供。桥接参数与钩子协议仅在下方列出的版本中核对过。运行会修改本地文件或结束进程的脚本前，请先阅读源码；适用范围和脱敏边界见[归档与使用边界](TERMS_ZH.md)及[隐私与来源边界](docs/PRIVACY_ZH.md)。

## 核心模块与文档导览

| 模块 | 用途 | 入口 |
| --- | --- | --- |
| 桥接器 | 以无头方式调用 `agy`、`claude` 与 `codex`，提示词走 UTF-8 标准输入，超时杀整棵进程树，支持 `--review` | [脚本](bridge/agent_cli_bridge.py) · [清单样例](config/host-manifest.example.json) |
| 钩子守卫 | 跨端统一策略引擎，外加 Antigravity、Claude Code、Codex 的 PreToolUse 适配层 | [策略引擎](guards/policy_engine.py) · [Antigravity](guards/antigravity_guard.py) · [Claude / Codex](guards/pre_tool_adapter.py) · [策略样例](config/guard-policy.example.json) |
| 规则同步 | 将基础规则与各客户端覆盖层渲染到目标位置，并检查 MCP 配置漂移 | [脚本](sync/platform_sync.py) · [基础规则](examples/rules/BASE_AGENTS.example_ZH.md) |
| 隐私扫描 | 发布前扫描工作区、Git 历史或 ZIP 归档中的私人字面量与构建产物，可装为 `pre-push` 钩子 | [脚本](lint/privacy_lint.py) · [规则样例](config/privacy-rules.example.json) |
| 孤儿回收器 | 在 Windows 上发现并关闭长期空闲的孤儿智能体 CLI 与 stdio MCP 进程树 | [回收脚本](reaper/agent_orphan_reaper.ps1) · [计划任务](reaper/register_scheduled_task.ps1) · [配置样例](config/reaper-config.example.json) |
| 说明文档 | 设计背后的 Windows 机制细节、隐私与来源边界、归档使用边界 | [Windows 常见陷阱](docs/WINDOWS_PITFALLS_ZH.md) · [隐私边界](docs/PRIVACY_ZH.md) · [使用边界](TERMS_ZH.md) |
| 参考样例 | 规则覆盖层、扩展策略、实验性上下文提醒钩子、CI 配置与跨端技能 | [样例导览](examples/README_ZH.md) · [跨厂商审查](examples/skills/cross-review/SKILL_ZH.md) · [状态交接](examples/skills/state-handover/SKILL_ZH.md) |

## 测试环境

| 组件 | 版本 |
| --- | --- |
| 操作系统 | Windows 11 |
| Python | 3.12（`tomllib` 需要 3.11 及以上；只用标准库） |
| PowerShell | 7.x；回收器及其测试在 Windows PowerShell 5.1 下也能通过 |
| Antigravity CLI `agy` | 1.5.x |
| Claude Code `claude` | 2.1.x |
| Codex CLI `codex` | 0.174.x |

这几个 CLI 更新很快。桥接器用到的参数和钩子协议只在上述版本上核对过。

## 它不是什么

- 它不是安全沙箱。PreToolUse 钩子只能看到客户端描述的工具调用，再用规则去匹配。它能拦下强制推送、写入受保护目录这类误操作，但 shell 命令仍然可以用规则认不出的方式写文件。无头 `agy` 在所有模式下都会传入 `--dangerously-skip-permissions` 以防非交互调用卡在权限提示上；它的 `--review` 模式只靠在提示词开头加一段约束（桥接器在 `--review` 下如实报告 `"confinement": "prompt-only"`，非审查模式下报告 `"permissions-skipped"`）。需要隔离时，请使用独立账户、虚拟机或容器。
- 它不是编排框架。这里没有调度器、队列、服务端或界面。每个工具都是一个可以一次读完的脚本，由你自己的自动化来调用。
- 按现状提供（as is）。这是一份实际工作环境的脱敏快照，公开出来是希望其中某些部分对别人有用。不保证在其他环境下可用，不提供技术支持，也没有维护计划。在把它用到重要的东西上之前，请先读代码。

## 目录结构

```text
README.md / README_ZH.md            英文与中文入口
TERMS.md / TERMS_ZH.md              归档与使用边界
bridge/agent_cli_bridge.py          agy / claude / codex 无头调用
guards/policy_engine.py             与平台无关的策略判定
guards/antigravity_guard.py         Antigravity PreToolUse 适配层
guards/pre_tool_adapter.py          Claude Code 与 Codex PreToolUse 适配层
sync/platform_sync.py               基础规则 + 覆盖层同步，MCP 漂移检查
lint/privacy_lint.py                隐私 / 构建产物扫描器与 pre-push 钩子
reaper/agent_orphan_reaper.ps1      孤儿智能体与 MCP 进程树回收器
reaper/register_scheduled_task.ps1  计划任务的安装 / 卸载 / 状态查询
config/*.example.json               清单、策略与规则样例
docs/                               Windows 常见陷阱与隐私边界文档
examples/                           覆盖层、策略、钩子、CI 与技能样例
tests/                              离线测试（unittest + PowerShell）
```

## 上手

把仓库克隆到任意位置后运行测试。测试不需要账号、不需要联网，也不需要安装上述三家智能体 CLI（只需 Python 3.11+、PowerShell 与 `git`）：

```powershell
python -m unittest discover -s tests -v
```

这条命令也会通过 `tests/test_reaper_runner.py` 运行 `tests/test_reaper.ps1`，优先使用 `pwsh`，找不到时改用 `powershell`。

然后复制清单样例，按本机情况修改路径和模型名：

```powershell
New-Item -ItemType Directory -Force "$HOME\.agents" | Out-Null
Copy-Item config\host-manifest.example.json "$HOME\.agents\host-manifest.json"
```

各工具按 `--manifest`、环境变量 `AGENT_HOST_MANIFEST`、`~/.agents/host-manifest.json` 的顺序查找清单。清单里的路径都可以使用 `~` 和环境变量。状态与日志写在 `%LOCALAPPDATA%\agent-host-tools\` 下（没有 `LOCALAPPDATA` 时写在 `~/.agent-host-tools/`）。

## 桥接器

```powershell
# 显示解析出的命令和约束级别，不写任何文件。
python bridge/agent_cli_bridge.py --manifest config/host-manifest.example.json --cli agy --review --dry-run

# 让 Claude Code 做只读审查，提示词来自文件，结果写入文件。
python bridge/agent_cli_bridge.py --cli claude --review --cwd . --prompt-file brief.md --out-file review.md --timeout 1200

# 使用清单中映射到 reviewer 角色的 CLI。
python bridge/agent_cli_bridge.py --role reviewer --review --prompt-file brief.md
```

三家的调用方式：

| CLI | 命令形式 | 标准输入内容 | `--review` 约束 |
| --- | --- | --- | --- |
| `claude` | `claude -p --model <m> ...` | 纯文本 | `engine`：`--tools Read,Grep,Glob --strict-mcp-config --no-chrome` |
| `codex` | `codex exec -m <m> ... -` | 纯文本 | `engine`：`sandbox_mode="read-only"`、`approval_policy="never"` |
| `agy` | `agy --model <m> --input-format stream-json --output-format stream-json --dangerously-skip-permissions ...` | NDJSON | `prompt-only`（非审查模式下为 `permissions-skipped`） |

其他需要知道的行为：

- 退出码 124 表示 `--timeout` 到期，CLI 的整棵进程树已被结束。`agy` 的 `--print-timeout` 会比外层超时多 15 秒，保证桥接器的超时先触发。
- `--fallback-cli <cli>` 只在 `--review` 模式下生效。非审查模式下回退可能重复产生副作用，所以会被忽略并给出警告，除非同时加上 `--allow-write-fallback`。
- 退出码为 0 但输出为空时按失败处理，除非加上 `--allow-empty-output`。
- `--lock-file` 保证同一任务只运行一个实例。锁的 PID 已不存在，或该 PID 已属于启动时间不同的另一个进程时，陈旧锁会被回收。
- 所有尝试都失败后，`--on-fail-cmd` 会运行你指定的命令，环境变量中带有 `AGENT_BRIDGE_TASK`、`AGENT_BRIDGE_PLATFORM`、`AGENT_BRIDGE_EXIT_CODE` 和 `AGENT_BRIDGE_ERROR`。
- CLI 不支持的参数（例如 Codex 下的 `--session-id`）会在 stderr 输出一行 `WARN`。
- `--dry-run` 不写任何文件，包括 `--state-dir` 中的清单缓存。

## 钩子

策略查找顺序：`--policy`、`AGENT_GUARD_POLICY`，最后是一份很小的内置策略：拦截强制推送，拦截写入 `.ssh` 和 `.agents/secrets`，拦截读取 `.agents/secrets` 和 SSH 私钥（`.pub` 文件仍可读取）。完整格式见 `config/guard-policy.example.json`。

```powershell
# Claude Code 或 Codex 的载荷经标准输入传入；放行时不输出，其余情况输出 JSON 决定。
'{"tool_name":"Read","tool_input":{"file_path":"~/.ssh/id_test"},"cwd":"."}' |
    python guards/pre_tool_adapter.py --platform claude --policy config/guard-policy.example.json

# Antigravity 载荷；总是输出一个决定。
'{"toolCall":{"name":"run_command","args":{"CommandLine":"winget uninstall foo"}},"cwd":"."}' |
    python guards/antigravity_guard.py --policy config/guard-policy.example.json
```

把适配层注册为客户端 PreToolUse 事件的命令钩子。Claude Code 写在 `settings.json` 的 `hooks.PreToolUse` 部分；Antigravity 和 Codex 的文件位置与键名请查阅各自当前的钩子文档。适配层从标准输入读取载荷，向标准输出写出纯 ASCII 的 JSON 回复。

说明：

- 配置了 `override_flag`（例如 `--confirm-override`）的规则，命令中出现该标志时会从 `deny` 改为“交给人确认”，永远不会变成 `allow`。
- Codex 0.174 的 PreToolUse 钩子不接受 `ask`，所以在 Codex 下所有“交给人确认”都变成 `deny`（失败即拒绝）。`--platform codex` 会强制这样处理；不传 `--platform` 时，载荷里有 `turn_id` 就按 Codex 处理。
- `apply_patch` 调用逐个文件检查：每一个 `Update File`、`Add File`、`Delete File` 和 `Move to` 头都会提取出来，并相对载荷中的 `cwd` 解析。
- 命中日志只记录元数据（`ts`、钩子名、决定、规则、工具名），写入 `%LOCALAPPDATA%\agent-host-tools\guards\guard-hits.jsonl`。`AGENT_GUARD_HIT_LOG` 和 `AGENT_GUARD_ERROR_LOG` 可以改变日志位置。`AGENT_GUARD_AUDIT_UNKNOWN=1` 会额外记录未知的文件类工具和 `mcp__*` 工具。

## 规则同步

```powershell
python sync/platform_sync.py --manifest <path> --check          # 只读报告
python sync/platform_sync.py --manifest <path> --check-mcp      # 只读 MCP 漂移报告
python sync/platform_sync.py --manifest <path> --apply-rules    # 预览
python sync/platform_sync.py --manifest <path> --apply-rules --yes
```

不带 `--yes` 的 `--apply-rules` 只显示将要写入的内容。同步会在 `rules.state_file` 中记录上次写入每个目标的 SHA-256；如果目标在那之后被手工改过，同步会停下来，需要加 `--force` 才会覆盖。`--apply-mcp` 作为 `--check-mcp` 的旧名称保留，两者都是只读的。Codex 的 `config.toml` 用 `tomllib` 解析，被注释掉的服务器不会被计入。

## 隐私扫描

```powershell
python lint/privacy_lint.py --scan . --rules config/privacy-rules.example.json
python lint/privacy_lint.py --scan-git-tracked . --rules <your rules>
python lint/privacy_lint.py --scan-git-commits origin/main..HEAD --repo . --rules <your rules>
python lint/privacy_lint.py --install-hook .
```

工具本身不内置任何个人规则。你的字面量和正则写在规则文件里（`--rules`、`AGENT_PRIVACY_RULES`，或扫描根目录下的 `.privacy-rules.json`，该文件已被 `.gitignore` 排除）。内置检查针对本身就会泄露信息的产物：`.pyc` 文件和 `__pycache__` 目录（编译文件里嵌有编译机器上源文件的绝对路径）、`.pdb` 调试符号、SSH 私钥文件名、本地密钥文件和数据库文件。UTF-8 与 UTF-16 文本、ZIP 容器内的文件（`.zip`，以及 `.docx`、`.whl`、`.jar` 和其他以 ZIP 签名开头的文件），以及 Windows、JSON 转义、MSYS（`/c/...`）和 WSL（`/mnt/c/...`）几种路径写法都会检查。其他二进制文件会按 UTF-8 和 UTF-16LE 字节搜索你配置的字面量和路径。读不了的文件按发现问题处理。

`--scan .` 会遍历整个工作区，包括被忽略的文件，所以本地跑过测试后留下的 `__pycache__` 也会被报告。本地检查可以用 `--scan-git-tracked .`，或者像 `examples/ci/github-actions-windows.yml` 那样设置 `PYTHONDONTWRITEBYTECODE=1`。安装的 `pre-push` 钩子会扫描已跟踪文件，以及每个待推送提交中的 blob 和作者邮箱，所以在后续提交里删掉的文件仍会被查出来。

## 孤儿进程回收器

客户端崩溃或在 stdio MCP 服务器、无头 CLI 运行时被关闭，这些进程可能失去父进程后继续存活。回收器会找出它们，并在空闲一段时间后关闭。

```powershell
# 显示将会执行的操作；读取实时系统，不写任何文件。
pwsh -NoProfile -File reaper/agent_orphan_reaper.ps1 -DryRun

# 多次演练并保留采样状态，可以观察完整的采样周期。
pwsh -NoProfile -File reaper/agent_orphan_reaper.ps1 -DryRun -StateDir "$env:TEMP\reaper-trial"

# 以当前用户身份每 30 分钟运行一次（不需要管理员权限）。
pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Install
pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Status
pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Uninstall
```

判断方式：

- 候选进程必须在真实映像名和特定参数位置（入口脚本、模块、包名或 CLI 参数）上同时匹配 `config/reaper-config.example.json` 中的特征。`notepad.exe C:\work\mcp-server\README.md` 不是候选，`cmd /c npx -y @modelcontextprotocol/server-filesystem` 是。
- 它的父进程必须已经退出（或父 PID 已被更晚创建的进程占用），并且属于当前用户。
- 树中任何进程有可见窗口（除非传入 `-IncludeWindowed`）、在监听 TCP 端口，或匹配 `--transport sse`、`--port` 这类保留规则时，整棵树都会被跳过。
- 其余的树先采样。只有在一个完整的采样窗口内，CPU 和 I/O 都低于阈值，并且除树内部的回环连接外没有任何 TCP 连接，才会被关闭。CPU 和 I/O 按进程（`pid@创建时间`）分别累计，中途退出的子进程做过的工作不会丢失。
- stdio MCP 服务器的阈值比 CLI 进程树短（存活 10 分钟、空闲窗口 10 分钟；CLI 树为存活 2 小时、窗口 20 分钟）。回收器看不到 stdio 管道另一端由谁持有，如果启动器（`cmd /c`、`npx`、`uv run`）先退出而客户端仍在使用服务器，这个服务器看起来就像孤儿。如果你的客户端是这样启动服务器的，请使用 `-ConservativeLauncherMode` 或在配置中设置 `"conservative_launcher_mode": true`，让 MCP 服务器使用 CLI 树的阈值。
- 关闭时先执行 `taskkill /T`，再执行 `taskkill /T /F`，残留进程用 `Stop-Process` 清理。命令行写入日志前会去掉提示词和凭据。

配置查找顺序：`-ConfigPath`、`AGENT_REAPER_CONFIG`、状态目录下的 `reaper-config.json`，最后是与样例文件一致的内置默认值。状态和按月日志写入 `-StateDir`，默认是 `%LOCALAPPDATA%\agent-host-tools\orphan-reaper`。`-MinAgeHours` 等阈值参数只对当次运行覆盖配置。

## 环境变量

| 变量 | 使用者 | 含义 |
| --- | --- | --- |
| `AGENT_HOST_MANIFEST` | bridge、sync | 清单路径 |
| `AGENT_HOST_STATE_DIR` | bridge | 状态目录（清单缓存） |
| `AGENT_GUARD_POLICY` | guards | 策略文件 |
| `AGENT_GUARD_FAIL_MODE` | guards | 设为 `closed` 时，策略文件加载失败就拒绝 |
| `AGENT_GUARD_HIT_LOG`、`AGENT_GUARD_ERROR_LOG` | guards | 日志文件位置 |
| `AGENT_GUARD_AUDIT_UNKNOWN` | guards | 设为 `1` 时记录未知的文件类工具和 MCP 工具 |
| `AGENT_PRIVACY_RULES` | lint | 规则文件 |
| `AGENT_REAPER_CONFIG` | reaper | 配置文件 |
| `AGENT_CONTEXT_DIET_TOKENS` | `examples/antigravity/context_diet_guard.py` | token 阈值 |

## 样例

完整列表见 [examples/README_ZH.md](examples/README_ZH.md)：

- `examples/rules/`：一份[基础规则](examples/rules/BASE_AGENTS.example_ZH.md)和每个客户端一份覆盖层（[Antigravity](examples/rules/overlays/antigravity-overlay.example_ZH.md)、[Claude Code](examples/rules/overlays/claude-overlay.example_ZH.md)、[Codex](examples/rules/overlays/codex-overlay.example_ZH.md)），格式与 `sync/platform_sync.py` 的要求一致。
- `examples/policies/`：一份在指定工作区内拦截外发 HTTP 与 webhook 命令的策略，以及一个拒绝向正在运行的程序目录写入的钩子。
- `examples/antigravity/context_diet_guard.py`：自上次检查点以来的 token 数超过阈值时，插入一次提醒检查点的提示。它是实验性的，读取 Antigravity 的会话记录格式，格式对不上时不做任何事。
- [examples/skills/cross-review/SKILL_ZH.md](examples/skills/cross-review/SKILL_ZH.md)：利用桥接器的 `--review` 模式，在不同厂商的模型之间做 Builder / Verifier / Arbiter 交叉审查。
- [examples/skills/state-handover/SKILL_ZH.md](examples/skills/state-handover/SKILL_ZH.md)：把项目状态放在几个任何客户端都能读的 Markdown 文件里（`State.md` 小于 8 KB、`Notes.md`、`Decisions/`、`Archive/`）。

## 许可证与边界

MIT，见 [LICENSE](LICENSE)。

[归档与使用边界](TERMS_ZH.md) · [隐私与来源边界](docs/PRIVACY_ZH.md) · [Windows 常见陷阱](docs/WINDOWS_PITFALLS_ZH.md)
