[English](WINDOWS_PITFALLS.md) | 简体中文

# 运行智能体 CLI 的 Windows 常见陷阱

这份记录整理自 Windows 11 上并行运行 Antigravity（`agy`）、Claude Code（`claude`）和 Codex CLI（`codex`），并以 Python 和 PowerShell 脚本胶合调用的实战观察。每一节列出症状、底层机制以及本仓库的处理方式。涉及的版本号见 [README_ZH.md](../README_ZH.md)；CLI 的行为会随版本变化，依赖任何细节前请先在当前版本复测。

## 1. 后台进程导致智能体的工具调用无法返回

症状：智能体执行了一条 shell 命令，用 `Start-Process ... -RedirectStandardOutput log.txt` 在“后台”启动开发服务器或监听进程。命令本身一秒就跑完了，但智能体的工具调用一直卡住，直到超时，甚至永远不返回。

机制：智能体通过匿名管道读取 shell 的 stdout 和 stderr，并等待管道到达文件尾（EOF）。只有当指向管道写端的每一个句柄都关闭后，管道才会出现 EOF。执行命令的 PowerShell 进程把这两个写端当作自己的标准句柄持有，且它们默认可继承。一旦给 `Start-Process` 传了任何 `-Redirect*` 参数，它就会从 `ShellExecuteEx` 改走 `CreateProcess` 并设置 `bInheritHandles = TRUE`，导致新进程继承了 shell 的所有可继承句柄，包括智能体的管道写端。shell 退出后后台进程仍在运行，管道写端迟迟不关闭，智能体也就永远等不到 EOF。如果不加重定向，`Start-Process` 走 `ShellExecuteEx`，不会把句柄传给子进程，因此去掉 `-RedirectStandardOutput` 的同一条命令可以正常返回。

这个问题很容易复现。用 Python 带着 `capture_output=True` 执行 `pwsh -Command "Start-Process ping.exe -ArgumentList '-n','6','127.0.0.1' -WindowStyle Hidden -RedirectStandardOutput out.txt"`，父进程会一直等大约五秒，直到 `ping` 退出；去掉 `-RedirectStandardOutput` 后，不到一秒就会返回。

可行的做法：

- 通过 WMI 启动常驻进程。`Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = '...'; CurrentDirectory = '...' }` 由 WMI 提供程序宿主创建进程，不与调用方共享句柄，也不在调用方的进程树或作业对象（Job Object）里。伴随两个副作用：它看不到你在当前会话中临时设置的环境变量；智能体超时杀掉自身进程树时，这个进程会活下来。第二点正是需要 `reaper/` 的原因之一。
- 在 Python 中启动子进程时，把子进程的标准句柄重定向到文件或 `subprocess.DEVNULL`，并保持 `close_fds=True`（Python 3.7 起为默认）。在 Windows 上，Python 会借此传入显式句柄列表（`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`），只允许继承三个标准句柄。加上 `CREATE_NEW_PROCESS_GROUP` 可以避免智能体控制台的 Ctrl+C 传到子进程，但这个标志本身不解决句柄继承问题。
- 如果等待方是你自己，等待进程退出而不是等待管道关闭。`bridge/agent_cli_bridge.py` 把 CLI 的 stdout 和 stderr 定向到临时文件，再调用 `Popen.wait(timeout=...)`。即使孙进程复制并攥着文件句柄，也不会卡住等待。

## 2. 通过命令行参数传递提示词

症状：长提示词触发“文件名或扩展名太长”（错误 206），带引号的提示词到达对端后残缺错乱，以 `-` 开头的提示词被当成未知选项拒绝。

机制：`CreateProcess` 对整条命令行的长度上限是 32,767 个字符。如果 CLI 以 `.cmd` 包装脚本安装（npm 全局安装的工具很常见），调用还会经过 `cmd.exe`，上限降到 8,191 个字符，而且 `cmd.exe` 对 `"`、`^`、`%`、`&`、`|`、`<`、`>` 都有自己的解释规则。Python 的 `subprocess.list2cmdline` 按 C 运行时解析器的规则加引号，与 `cmd.exe` 的预期不符，提示词在传递途中可能被截断或被部分当成 shell 语法执行。另外，这几家 CLI 都会在位置参数之前先解析选项，像 `-x is faster than y` 这样的提示词会被当成命令行标志。

不同 CLI 对 `-p` 的定义也不一致。Claude Code 里 `-p`（`--print`）是一个开关，提示词是单独的位置参数；`agy` 里 `-p` 是 `--print` 的别名，提示词必须紧跟在后面作为它的值。

可行的做法：把提示词放进 UTF-8 文件，通过标准输入（stdin）传给 CLI。三家 CLI 都支持这种方式：

| CLI | 桥接器使用的命令形式 | 标准输入内容 |
| --- | --- | --- |
| `claude` | `claude -p --model <m> ...` | UTF-8 纯文本提示词 |
| `codex` | `codex exec -m <m> ... -` | UTF-8 纯文本提示词（`-` 表示从标准输入读取） |
| `agy` | `agy --model <m> --input-format stream-json --output-format stream-json ...` | 每行一个 JSON 对象（NDJSON）；具体结构见桥接器中的 `format_stdin_payload` |

`agy --input-format stream-json` 要求同时指定 `--output-format stream-json`，因此回复也会以 NDJSON 事件流返回，桥接器再从中提取最终文本。打开提示词文件并直接将文件对象作为 `stdin` 传入，可以同时绕开长度限制和所有引号转义问题，提示词也不会出现在系统的进程列表里。

## 3. 非 UTF-8 代码页破坏钩子回复

症状：一个 Python 钩子在终端里手工测试完全正常，但只要路径或拦截原因里出现非 ASCII 字符，智能体就会报钩子输出无效，或直接静默忽略它的决定。

机制：在 ANSI 代码页不是 UTF-8 的系统上（例如简体中文 936、日文 932、西欧 1252），只要 stdout 连的是管道且未开启 UTF-8 模式，Python 3.12 就会用系统代码页编码 `sys.stdout`。此时钩子若用 `json.dumps(obj, ensure_ascii=False)` 打印结果，写出去的就是本地代码页字节。Antigravity 的钩子运行器用 Go 编写，按 protobuf JSON 解码回复，要求合法 UTF-8，于是整条回复被拒收。输入端有镜像问题：钩子载荷以 UTF-8 送入，而 `sys.stdin.read()` 默认按系统代码页解码。

可行的做法：输出回复时统一使用 `json.dumps(obj, ensure_ascii=True)`。所有非 ASCII 字符都会转成 `\uXXXX` 转义序列，输出变成纯 ASCII，而 ASCII 字节在所有代码页里完全一致，不管 Python 选了什么编码都能完好送达。读取输入时，调用 `sys.stdin.reconfigure(encoding="utf-8")`，或直接读取 `sys.stdin.buffer` 后自行按 UTF-8 解码。给钩子进程设置 `PYTHONUTF8=1` 同样有效，但依赖各个客户端如何拉起钩子，而 `ensure_ascii=True` 不依赖调用环境。`guards/` 下的所有适配层都遵守这条约定。

## 4. 三套 PreToolUse 钩子协议

三家客户端都有在工具调用前运行、可阻止调用的钩子，但三套协议的差异直接影响共享策略的实现。本仓库把策略判定集中在 `guards/policy_engine.py`，由 `guards/antigravity_guard.py` 和 `guards/pre_tool_adapter.py` 负责协议转换。

载荷格式。Antigravity 发送 `toolCall.name` 和 `toolCall.args`，参数名包括 `Path`、`TargetFile`、`AbsolutePath`、`CommandLine` 等。Claude Code 和 Codex 发送 `tool_name`、`tool_input` 和 `cwd`。Codex 的载荷还带有 `turn_id`，未显式传入 `--platform` 时，适配层靠它区分 Claude Code 与 Codex。

回复格式。Antigravity 要求 `{"decision": "allow" | "deny" | "force_ask", "reason": ...}`。Claude Code 和 Codex 要求 `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": ..., "permissionDecisionReason": ...}}`。

“询问人工”并不可移植。Antigravity 叫 `force_ask`，Claude Code 叫 `ask`。Codex CLI 0.174 在 PreToolUse 回复中不接受 `ask`，因此策略结果是“交给人确认”时，在 Codex 上必须落成 `deny`。如果映射成 `allow`，所有需确认的规则在 Codex 上都会变成静默放行。适配层选择失败即拒绝（fail closed），并在原因文本里写明这一点。

Codex 通过 `apply_patch` 修改文件。一次调用可以改动多个文件，每个文件路径只以头行的形式藏在补丁正文中：`*** Update File: <path>`、`*** Add File: <path>`、`*** Delete File: <path>`，以及重命名时的 `*** Move to: <path>`。只检查单个 `file_path` 字段的守卫什么都看不到。适配层会提取全部头行（包含重命名目标）并逐一校验，而且全部在同一个进程内完成——早先为每个路径单起一个 Python 进程的做法，在遇到大补丁时会触发钩子超时。

路径经常是相对路径。Claude Code 的工具大多传绝对路径，但补丁头和 shell 命令里的路径常相对会话当前工作目录。必须先相对载荷里的 `cwd` 解析后再去比对受保护根目录，否则 `../secrets/key` 就能绕过绝对路径规则。

钩子是防误操作的护栏。它只能看到客户端描述的工具调用内容；一条 shell 命令可以用规则认不出的方式写文件，模型也可能被要求绕开规则。应把钩子当作防呆手段，真正需要安全边界时请使用操作系统级隔离（独立账户、虚拟机或容器）。

## 5. 进程树与网络连接表

以下细节来自编写 `reaper/agent_orphan_reaper.ps1` 的过程。

`Get-NetTCPConnection -State Listen` 在没有匹配项时会报错。找不到任何匹配连接时，这个 cmdlet 会抛出 "No matching MSFT_NetTCPConnection objects found"。在 `$ErrorActionPreference = 'Stop'` 或 `-ErrorAction Stop` 下，该错误会直接中止脚本，导致机器安静无监听端口时整次运行失败。应先不带 `-State` 读取整张表，再在内存中过滤。如果连无过滤读取也失败或返回空表，回收器会把每棵进程树都视作仍有连接，该次运行不关闭任何进程。

不带 `/F` 的 `taskkill` 对无窗口进程会立刻失败。不加 `/F` 时，`taskkill` 通过向窗口发消息请求进程关闭。完全没有窗口的进程（例如带 `CREATE_NO_WINDOW` 启动的进程）无法接收该消息，`taskkill` 会直接以退出码 1 返回 "This process can only be terminated forcefully (with /F option)"。带隐藏控制台窗口的控制台程序则能接受温和关闭请求。如果“先温和后强杀”的流程每次都死等完整个宽限期，就会把时间浪费在那些根本不会响应的进程上。回收器会检查温和尝试的退出码，失败时将等待缩短为一秒。

Python 的 asyncio 会保持一条指向自身的回环 TCP 连接。在 Windows 上，`socket.socketpair()` 是通过 `127.0.0.1` 上的 TCP 连接模拟的，asyncio 事件循环靠这样一对套接字唤醒自己。因此，每一个运行着事件循环的 Python 进程（包括绝大多数 Python MCP 服务器），在整个生命周期内都会显示一条已建立的 TCP 连接。只要判定逻辑把“有已建立连接”等同于“正在使用”，就永远找不到空闲的 Python 服务器。回收器会忽略对端同属一棵进程树的连接，但仍统计指向进程树外部的回环连接。

PID 复用很快。仍然存在的父 PID 可能已经属于一个更晚创建的进程，仅以 PID 为键保存的基线也可能张冠李戴。必须比对创建时间：只有子进程创建时间晚于父进程时才算父子关系，回收器中每个单进程计数器都以 `pid@创建时间` 为键。

子进程退出会导致整棵树的累计值下降。如果把整棵树的 CPU 时间直接相加再比较两次快照，中间有一个干完活退出的子进程会让总和变小，整棵树看起来像一直在空闲。应按单个进程维护计数：对两次快照里都存在的进程只累加增量，再加上新出现进程的全部计数。

MSIX 打包应用会制造出 CLI 的影子副本。经过 MSIX 打包的桌面应用写入 `%APPDATA%` 和 `%LOCALAPPDATA%` 时，会被重定向到该应用私有的 `%LOCALAPPDATA%\Packages\<package family>\LocalCache\` 目录。如果在打包应用拉起的终端里安装或自动更新 CLI（例如在其中运行 `npm install -g`），新版本就会落进那个私有目录。之后，应用内部终端看到的是一个版本，普通终端看到的是另一个版本，`claude --version` 的结果取决于你在哪里敲命令。可以在两类终端里分别运行 `Get-Command <cli> -All`（或 `where.exe <cli>`）排查。建议在未打包的普通终端里安装和更新 CLI，必要时在主机清单的 `cli_profiles.<cli>.executable` 中写死可执行文件路径。

## 6. Windows PowerShell 5.1 的差异

本仓库的 PowerShell 脚本面向 PowerShell 7 编写，同时在 Windows PowerShell 5.1 下通过测试。5.1 有两处差异曾踩坑。

在 `$ErrorActionPreference = 'Stop'` 下，只要用 `2>&1` 重定向了 stderr，PowerShell 5.1 会把外部原生程序写到 stderr 的任何内容都转成终止性错误。`taskkill` 拒绝关闭时正好写 stderr，结果一次温和 `taskkill` 就把整个关闭流程中止了。调用原生工具的函数在局部把 `$ErrorActionPreference` 设为 `'Continue'`，改靠退出码判断结果。

使用 `powershell.exe -File` 运行脚本时，如果脚本带有 `[CmdletBinding()]`，`$PSScriptRoot` 在 `param()` 的默认值表达式里为空；不带 `[CmdletBinding()]` 的普通脚本则能拿到正确的值。把依赖脚本路径的默认值放到脚本主体中计算即可避开。
