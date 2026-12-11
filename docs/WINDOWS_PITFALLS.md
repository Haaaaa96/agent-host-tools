English | [简体中文](WINDOWS_PITFALLS_ZH.md)

# Windows pitfalls when running agent CLIs

Notes from running Antigravity (`agy`), Claude Code (`claude`) and Codex CLI (`codex`) side by side on Windows 11, with Python and PowerShell glue around them. Each entry gives the symptom, the mechanism behind it, and what this repository does about it. Version numbers are the ones listed in [README.md](../README.md); CLI behaviour changes between releases, so re-check anything that matters before you rely on it.

## 1. A background process keeps the agent's tool call from returning

Symptom: an agent runs a shell command that starts a dev server or watcher "in the background" with `Start-Process ... -RedirectStandardOutput log.txt`. The command itself finishes in a second, but the agent's tool call hangs until its own timeout, or forever.

Mechanism: the agent reads the shell's stdout and stderr through anonymous pipes and waits for end-of-file. A pipe reaches end-of-file only when every handle to its write end is closed. The PowerShell process that runs the command holds those write ends as its standard handles, and they are inheritable. When `Start-Process` is given any `-Redirect*` parameter it switches from `ShellExecuteEx` to `CreateProcess` with `bInheritHandles = TRUE`, so the new process inherits every inheritable handle of the shell, including the agent's pipe. The shell exits, the background process lives on, and the pipe never reaches end-of-file. Without redirection, `Start-Process` uses `ShellExecuteEx`, which does not pass handles on, so the same command without `-RedirectStandardOutput` returns normally.

It is easy to reproduce. A Python parent that runs `pwsh -Command "Start-Process ping.exe -ArgumentList '-n','6','127.0.0.1' -WindowStyle Hidden -RedirectStandardOutput out.txt"` with `capture_output=True` waits about five seconds, until `ping` exits. The same call without `-RedirectStandardOutput` returns in a fraction of a second.

What works:

- Start the long-lived process through WMI. `Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = '...'; CurrentDirectory = '...' }` creates the process from the WMI provider host. It shares no handles with the caller and is not part of the caller's process tree or job object. Two side effects follow: it does not see environment variables you set in the current session, and when the agent kills its own tree on timeout this process survives. That second point is one reason `reaper/` exists.
- From Python, redirect the child's standard handles to files or `subprocess.DEVNULL` and keep `close_fds=True` (the default since 3.7). On Windows, Python then passes an explicit handle list (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`) so only the three standard handles are inherited. `CREATE_NEW_PROCESS_GROUP` is worth adding so a Ctrl+C in the agent's console does not reach the child, but it does nothing about handle inheritance by itself.
- When you are the one waiting, wait for the process, not for the pipe. `bridge/agent_cli_bridge.py` sends the CLI's stdout and stderr to temporary files and calls `Popen.wait(timeout=...)`. A grandchild that keeps a copy of the file handle cannot block it.

## 2. Passing prompts on the command line

Symptom: long prompts fail with "The filename or extension is too long" (error 206), prompts with quotes arrive mangled, and a prompt that starts with `-` is rejected as an unknown option.

Mechanism: `CreateProcess` accepts at most 32,767 characters for the whole command line. If the CLI is installed as a `.cmd` shim (common for npm-installed tools), the call goes through `cmd.exe`, which has a limit of 8,191 characters and its own treatment of `"`, `^`, `%`, `&`, `|`, `<` and `>`. Python's `subprocess.list2cmdline` quotes arguments for the C runtime's parser, which is not what `cmd.exe` expects, so a prompt can be split or partly interpreted on the way through. Separately, every one of these CLIs parses options before positional arguments, so a prompt like `-x is faster than y` is read as a flag.

The CLIs also disagree on what `-p` means. In Claude Code, `-p` (`--print`) is a switch and the prompt is a separate positional argument. In `agy`, `-p` is an alias of `--print` and the prompt has to follow it immediately as its value.

What works: send the prompt on stdin from a UTF-8 file. All three CLIs support it:

| CLI | Command shape used by the bridge | stdin content |
| --- | --- | --- |
| `claude` | `claude -p --model <m> ...` | the prompt as UTF-8 text |
| `codex` | `codex exec -m <m> ... -` | the prompt as UTF-8 text (`-` means "read stdin") |
| `agy` | `agy --model <m> --input-format stream-json --output-format stream-json ...` | one JSON object per line (NDJSON); see `format_stdin_payload` in the bridge for the exact shape |

`agy --input-format stream-json` requires `--output-format stream-json`, so the reply also comes back as NDJSON events and the bridge extracts the final text from them. Opening the prompt file and passing the file object as `stdin` avoids both the length limit and every quoting rule, and it means the prompt is never visible in the process list.

## 3. Non-UTF-8 code pages break hook replies

Symptom: a Python hook works when you test it in a terminal, but the agent reports that the hook returned invalid output, or silently ignores its decision, as soon as a path or reason contains a non-ASCII character.

Mechanism: on a system whose ANSI code page is not UTF-8 (for example 936 for Simplified Chinese, 932 for Japanese, or 1252 for Western European), Python 3.12 encodes `sys.stdout` with that code page when stdout is a pipe, unless UTF-8 mode is on. A hook that prints `json.dumps(obj, ensure_ascii=False)` therefore writes code-page bytes. Antigravity's hook runner is written in Go and decodes the reply as protobuf JSON, which requires valid UTF-8, so the whole reply is rejected. Input has the mirror problem: the hook payload arrives as UTF-8, and `sys.stdin.read()` decodes it with the code page.

What works: write replies with `json.dumps(obj, ensure_ascii=True)`. Every non-ASCII character becomes a `\uXXXX` escape, the output is plain ASCII, and ASCII bytes are the same in every code page, so the reply survives whatever encoding Python picked. For input, call `sys.stdin.reconfigure(encoding="utf-8")` or read `sys.stdin.buffer` and decode it yourself. Setting `PYTHONUTF8=1` for the hook process also works, but it depends on how each client launches hooks, and `ensure_ascii=True` does not. All guard adapters in `guards/` follow this rule.

## 4. Three PreToolUse protocols

The three clients all have a hook that runs before a tool call and can block it, and the three protocols differ in ways that matter for a shared policy. `guards/policy_engine.py` holds the policy; `guards/antigravity_guard.py` and `guards/pre_tool_adapter.py` translate.

Payload. Antigravity sends `toolCall.name` and `toolCall.args`, with argument names such as `Path`, `TargetFile`, `AbsolutePath` and `CommandLine`. Claude Code and Codex send `tool_name`, `tool_input` and `cwd`. Codex payloads also carry a `turn_id`, which the adapter uses to tell the two apart when `--platform` is not given.

Reply. Antigravity expects `{"decision": "allow" | "deny" | "force_ask", "reason": ...}`. Claude Code and Codex expect `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": ..., "permissionDecisionReason": ...}}`.

"Ask" is not portable. Antigravity calls it `force_ask` and Claude Code calls it `ask`. Codex CLI 0.174 rejects `ask` in a PreToolUse reply, so a policy result of "ask a human" has to become `deny` there. Mapping it to `allow` would turn every confirmation rule into a silent pass on Codex. The adapter fails closed and says so in the reason text.

Codex edits files through `apply_patch`. One call can touch several files, and each file appears only as a header line inside the patch text: `*** Update File: <path>`, `*** Add File: <path>`, `*** Delete File: <path>`, and `*** Move to: <path>` for renames. A guard that checks a single `file_path` field sees nothing. The adapter extracts every header, including the rename target, and evaluates each path. It does this in-process: starting one Python process per path made large patches run into the hook timeout.

Paths are often relative. Claude Code's tools mostly pass absolute paths, but patch headers and shell commands are relative to the session's working directory. Resolve them against the payload's `cwd` before comparing with protected roots, otherwise `../secrets/key` walks around an absolute-path rule.

A hook is a guard rail for mistakes. It sees the tool call as the client describes it. A shell command can write a file in ways no pattern will catch, and the model can be asked to work around a rule. Treat these hooks as a way to stop accidents, and use OS-level isolation (a separate account, a VM, a container) when you need a boundary.

## 5. Process trees and the network table

These came up while writing `reaper/agent_orphan_reaper.ps1`.

`Get-NetTCPConnection -State Listen` throws when nothing matches. With no matching connection the cmdlet writes a "No matching MSFT_NetTCPConnection objects found" error. Under `$ErrorActionPreference = 'Stop'` or `-ErrorAction Stop` that error terminates the script, so a filter that is empty on a quiet machine takes the whole run down. Read the table once without `-State` and filter in memory. If even the unfiltered read fails or returns nothing, the reaper treats every tree as connected and closes nothing that run.

`taskkill` without `/F` fails at once for windowless processes. Without `/F`, `taskkill` asks a process to close through its windows. A process with no window at all, such as one started with `CREATE_NO_WINDOW`, cannot be asked, so `taskkill` exits with code 1 and "This process can only be terminated forcefully (with /F option)" right away. A console program with a hidden console window does accept the polite request. A polite-then-forced sequence that always waits the full grace period wastes that time on exactly the processes that will never respond. The reaper checks the exit code of the polite attempt and cuts the wait to one second when it failed.

Python's asyncio holds a loopback TCP connection to itself. On Windows, `socket.socketpair()` is emulated with a TCP connection over `127.0.0.1`, and the asyncio event loop uses such a pair to wake itself up. Every Python process with a running event loop, which includes most Python MCP servers, therefore shows an established TCP connection for its whole life. A check that treats "has an established connection" as "is in use" never finds an idle Python server. The reaper ignores connections whose other endpoint belongs to a process in the same tree, and still counts loopback connections to anything outside the tree.

PIDs are reused quickly. A parent PID that exists may belong to a newer process, and a stored baseline keyed by PID alone may describe a different process. Compare creation times: a child counts as a child only when it was created after its parent, and the reaper keys every per-process counter by `pid@creation-time`.

Per-tree totals go down when a child exits. If you sum CPU time over a tree and compare two snapshots, a busy child that exits between them makes the total drop and the tree looks idle. Keep counters per process and add up only the growth of processes seen in both snapshots, plus the full history of new ones.

MSIX packaging creates shadow copies of CLIs. A packaged (MSIX) desktop app's writes under `%APPDATA%` and `%LOCALAPPDATA%` are redirected into the package's private `%LOCALAPPDATA%\Packages\<package family>\LocalCache\` folder. If a CLI is installed or self-updates from a shell that a packaged app started, for example `npm install -g` from a terminal inside such an app, the new version lands in that folder. Shells inside the app then see one version and ordinary terminals see another, and `claude --version` depends on where you typed it. Check with `Get-Command <cli> -All` (or `where.exe <cli>`) from both kinds of shell. Install and update CLIs from an unpackaged terminal, and pin the executable path in `cli_profiles.<cli>.executable` in the host manifest when it matters.

## 6. Windows PowerShell 5.1 differences

Scripts here target PowerShell 7 and are also tested under Windows PowerShell 5.1, which differs in two ways that caught the reaper.

Under `$ErrorActionPreference = 'Stop'`, PowerShell 5.1 turns anything a native program writes to stderr, when stderr is redirected with `2>&1`, into a terminating error. `taskkill` reports refusals on stderr, so a polite `taskkill` aborted the whole close. Functions that call native tools set `$ErrorActionPreference = 'Continue'` locally and rely on exit codes.

With `powershell.exe -File`, `$PSScriptRoot` is empty inside a `param()` default value when the script has `[CmdletBinding()]`; a plain script without it gets the right value. Compute script-relative defaults in the script body instead.
