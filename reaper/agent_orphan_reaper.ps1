<#
.SYNOPSIS
  Closes process trees that coding-agent CLIs (Claude Code, Codex CLI, Antigravity) and their stdio MCP
  servers left behind after the process that started them went away.

.DESCRIPTION
  A process is a candidate root only when all of these hold:
    1. Its image name and argument structure match a signature from the config. The image name comes from
       the process itself (Win32_Process.Name), and patterns are tested against specific argument slots
       (the entry script, module or package, or the CLI's own flags). A plain substring hit somewhere in the
       command line is never enough, so "notepad.exe C:\work\mcp-server\README.md" is not a candidate.
    2. Its parent is gone: the parent PID no longer exists, or it now belongs to a process created later
       than the candidate (PID reuse).
    3. It belongs to the current user.

  The decision then looks at the whole tree (the root and every descendant created after its own parent).
  A tree is left alone when any of these holds:
    - a process in it matches a keep pattern (HTTP/SSE transports, explicit ports);
    - a process in it owns a visible main window (unless -IncludeWindowed is given);
    - a process in it listens on a TCP port;
    - the TCP table could not be read this run.

  Otherwise the tree is sampled. It is closed only after a sample window of at least the minimum length
  during which the tree used less than the CPU and I/O thresholds and held no established TCP connection
  except loopback pairs whose both ends are inside the tree (Windows asyncio event loops keep such a pair
  for their whole life). CPU and I/O are counted per process, keyed by pid@creation-time, so a child that
  exits between two runs never makes the total go down, and a new child's whole history counts as work.

  stdio MCP servers use shorter thresholds than agent CLI trees, but they still need one idle sample
  window. The reaper cannot see who holds the other end of a stdio pipe. When a launcher wrapper (cmd /c,
  npx, uv run) exits while the host still talks to the server through an inherited pipe, the server looks
  orphaned even though it is in use. If your hosts start servers that way, use -ConservativeLauncherMode
  (or "conservative_launcher_mode": true in the config). It makes stdio MCP trees wait for the same age
  and sample window as agent CLI trees, which are much longer.

  Closing is two-stage: taskkill /PID <root> /T (polite), a short wait, then taskkill /PID <root> /T /F and
  Stop-Process for any process that was re-parented away from the root. A process with no window at all
  refuses the polite stage at once, so the wait is cut to one second in that case.

  -DryRun closes nothing. It also writes nothing, unless -StateDir is passed explicitly: then it reads and
  updates tree-state.json in that directory and appends to reaper-dryrun-<yyyyMM>.log there, so several
  dry runs show the whole sampling cycle.

  Dot-sourcing this file defines the functions without running anything, which is how the tests use it.

.EXAMPLE
  pwsh -NoProfile -File reaper/agent_orphan_reaper.ps1 -DryRun

.EXAMPLE
  pwsh -NoProfile -File reaper/agent_orphan_reaper.ps1 -DryRun -StateDir "$env:TEMP\reaper-trial"
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$IncludeWindowed,
    [switch]$ConservativeLauncherMode,
    [string]$ConfigPath,
    [string]$StateDir,
    [double]$MinAgeHours,
    [int]$MinSampleMinutes,
    [int]$MinMcpOrphanMinutes,
    [int]$MinMcpSampleMinutes,
    [double]$IdleCpuSeconds,
    [long]$IdleIoBytes,
    [int]$GracefulWaitSeconds,
    [int]$LogRetentionMonths,
    # Replay a recorded snapshot instead of reading the live system. Only allowed together with -DryRun.
    [string]$SnapshotFile
)

# ---------------------------------------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------------------------------------

function Get-DefaultReaperConfig {
    # Must stay identical to config/reaper-config.example.json (a test compares them).
    $mcpEntry = '(?:^|[/\\])@modelcontextprotocol[/\\]|(?:^|[/\\@.])(?:mcp[-_]server[\w.-]*|[\w.-]+[-_]mcp(?:[-_]server)?)(?=$|[/\\@.:])'
    $headlessFlag = '(?:^|\s)(?:-p|--print)(?:\s|=|$)'
    return @{
        schema_version             = 1
        thresholds                 = @{
            min_age_hours          = 2
            min_sample_minutes     = 20
            min_mcp_orphan_minutes = 10
            min_mcp_sample_minutes = 10
            idle_cpu_seconds       = 2
            idle_io_bytes          = 1048576
            graceful_wait_seconds  = 8
            log_retention_months   = 6
        }
        conservative_launcher_mode = $false
        stdio_mcp_signatures       = @(
            @{
                name          = 'mcp-script-or-package'
                description   = 'Interpreters and package runners whose entry script, module or package name looks like an MCP server.'
                executables   = @('node', 'nodejs', 'tsx', 'ts-node', 'npx', 'pnpx', 'bunx', 'bun', 'deno', 'npm', 'pnpm', 'yarn',
                    'python', 'python3*', 'pythonw', 'py', 'pyw', 'uv', 'uvx', 'pwsh', 'powershell', 'bash', 'sh')
                entry_pattern = $mcpEntry
            },
            @{
                name        = 'mcp-native-binary'
                description = 'Stand-alone MCP server executables, matched on the image name alone.'
                executables = @('*-mcp', '*_mcp', '*-mcp-server', 'mcp-server-*')
            },
            @{
                name         = 'codex-mcp-server'
                description  = 'Codex CLI started as an MCP server.'
                executables  = @('codex')
                args_pattern = '(?:^|\s)mcp-server(?:\s|$)'
            },
            @{
                name         = 'claude-mcp-serve'
                description  = 'Claude Code started as an MCP server.'
                executables  = @('claude')
                args_pattern = '(?:^|\s)mcp\s+serve(?:\s|$)'
            }
        )
        agent_tool_signatures      = @(
            @{ name = 'claude-headless'; executables = @('claude'); args_pattern = $headlessFlag },
            @{ name = 'claude-headless-node'; executables = @('node', 'nodejs'); entry_pattern = '@anthropic-ai[/\\]claude-code[/\\]'; args_pattern = $headlessFlag },
            @{ name = 'codex-exec'; executables = @('codex'); args_pattern = '(?:^|\s)exec(?:\s|$)' },
            @{ name = 'codex-exec-node'; executables = @('node', 'nodejs'); entry_pattern = '@openai[/\\]codex[/\\]'; args_pattern = '(?:^|\s)exec(?:\s|$)' },
            @{ name = 'agy-headless'; executables = @('agy'); args_pattern = '(?:^|\s)(?:-p|--print|--prompt)(?:\s|=|$)|--input-format(?:\s+|=)stream-json' },
            @{
                name         = 'agent-shell'
                description  = 'Git Bash shells that an agent started for its own tool calls.'
                executables  = @('bash', 'sh')
                args_pattern = 'shell-snapshots|[/\\]\.claude[/\\]|[/\\]Temp[/\\]claude[/\\]'
            }
        )
        keep_patterns              = @(
            '--transport[ =]?(?:streamable-http|sse|http)\b',
            '--mcp-port\b',
            '(?<![-\w])--port\b'
        )
    }
}

function ConvertTo-PlainData($Value) {
    # ConvertFrom-Json gives PSCustomObjects; turn them into hashtables and arrays (works on PowerShell 5.1 too).
    if ($null -eq $Value) { return $null }
    if ($Value -is [string] -or $Value -is [ValueType]) { return $Value }
    if ($Value -is [System.Collections.IDictionary]) {
        $table = @{}
        foreach ($key in $Value.Keys) { $table[[string]$key] = ConvertTo-PlainData $Value[$key] }
        return $table
    }
    if ($Value -is [System.Collections.IEnumerable]) {
        $items = @(foreach ($item in $Value) { , (ConvertTo-PlainData $item) })
        return , $items
    }
    if ($Value -is [System.Management.Automation.PSCustomObject]) {
        $table = @{}
        foreach ($property in $Value.PSObject.Properties) { $table[$property.Name] = ConvertTo-PlainData $property.Value }
        return $table
    }
    return $Value
}

function Test-ReaperConfig($Config) {
    # Throws on anything that would make matching unpredictable. An invalid config closes nothing.
    $thresholdNames = @('min_age_hours', 'min_sample_minutes', 'min_mcp_orphan_minutes', 'min_mcp_sample_minutes',
        'idle_cpu_seconds', 'idle_io_bytes', 'graceful_wait_seconds', 'log_retention_months')
    foreach ($name in $thresholdNames) {
        $value = $Config.thresholds[$name]
        if ($null -eq $value -or -not ($value -is [ValueType]) -or [double]$value -lt 0) {
            throw "config: thresholds.$name must be a non-negative number"
        }
    }
    foreach ($listName in @('stdio_mcp_signatures', 'agent_tool_signatures')) {
        foreach ($signature in @($Config[$listName])) {
            if (-not ($signature -is [System.Collections.IDictionary]) -or -not $signature.name) {
                throw "config: every entry in $listName needs a name"
            }
            $executables = @($signature.executables | Where-Object { $_ })
            if ($executables.Count -eq 0) { throw "config: signature '$($signature.name)' needs at least one executable" }
            foreach ($executable in $executables) {
                if ($executable -eq '*') { throw "config: signature '$($signature.name)' may not use the bare '*' executable" }
            }
            foreach ($field in @('entry_pattern', 'args_pattern')) {
                if ($signature[$field]) {
                    try { [void][regex]::new([string]$signature[$field]) }
                    catch { throw "config: signature '$($signature.name)' has an invalid $field" }
                }
            }
        }
    }
    foreach ($pattern in @($Config.keep_patterns)) {
        try { [void][regex]::new([string]$pattern) } catch { throw "config: invalid keep pattern: $pattern" }
    }
}

function Read-ReaperConfig([string]$Path) {
    # Missing sections fall back to the defaults; present sections replace them as a whole
    # (thresholds are merged key by key).
    $config = Get-DefaultReaperConfig
    if ($Path) {
        if (-not (Test-Path -LiteralPath $Path)) { throw "config file not found: $Path" }
        $loaded = ConvertTo-PlainData (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
        if (-not ($loaded -is [System.Collections.IDictionary])) { throw "config: top level must be a JSON object" }
        foreach ($key in $loaded.Keys) {
            if ($key -eq 'thresholds' -and $loaded.thresholds -is [System.Collections.IDictionary]) {
                foreach ($name in $loaded.thresholds.Keys) { $config.thresholds[$name] = $loaded.thresholds[$name] }
            } else {
                $config[$key] = $loaded[$key]
            }
        }
    }
    Test-ReaperConfig $config
    return $config
}

# ---------------------------------------------------------------------------------------------------------
# Command-line parsing and signature matching (pure)
# ---------------------------------------------------------------------------------------------------------

function Split-CommandLine([string]$CommandLine) {
    # Splits a Windows command line the way the Microsoft C runtime does: whitespace separates arguments,
    # double quotes group, 2n backslashes before a quote become n, 2n+1 become n plus a literal quote,
    # and "" inside a quoted run is a literal quote.
    $result = [System.Collections.Generic.List[string]]::new()
    if ([string]::IsNullOrEmpty($CommandLine)) { return , $result.ToArray() }
    $current = [System.Text.StringBuilder]::new()
    $inQuotes = $false
    $hasToken = $false
    $i = 0
    $n = $CommandLine.Length
    while ($i -lt $n) {
        $c = $CommandLine[$i]
        if ($c -eq [char]'\') {
            $slashes = 0
            while ($i -lt $n -and $CommandLine[$i] -eq [char]'\') { $slashes++; $i++ }
            if ($i -lt $n -and $CommandLine[$i] -eq [char]'"') {
                [void]$current.Append([char]'\', [int][math]::Floor($slashes / 2))
                if ($slashes % 2 -eq 1) { [void]$current.Append([char]'"'); $i++ }
            } else {
                [void]$current.Append([char]'\', $slashes)
            }
            $hasToken = $true
            continue
        }
        if ($c -eq [char]'"') {
            if ($inQuotes -and ($i + 1) -lt $n -and $CommandLine[$i + 1] -eq [char]'"') {
                [void]$current.Append([char]'"'); $i += 2; $hasToken = $true; continue
            }
            $inQuotes = -not $inQuotes; $hasToken = $true; $i++; continue
        }
        if (-not $inQuotes -and ($c -eq [char]' ' -or $c -eq [char]"`t")) {
            if ($hasToken) { $result.Add($current.ToString()); [void]$current.Clear(); $hasToken = $false }
            $i++; continue
        }
        [void]$current.Append($c); $hasToken = $true; $i++
    }
    if ($hasToken) { $result.Add($current.ToString()) }
    return , $result.ToArray()
}

function Get-ExecutableBaseName([string]$Token) {
    # "C:\tools\Node.EXE" -> "node", "chrome-devtools-mcp@latest" -> "chrome-devtools-mcp".
    if (-not $Token) { return '' }
    $name = $Token.Trim('"', "'", ' ')
    $cut = $name.LastIndexOfAny([char[]]@('\', '/'))
    if ($cut -ge 0) { $name = $name.Substring($cut + 1) }
    $name = $name.ToLowerInvariant()
    $at = $name.IndexOf('@')
    if ($at -gt 0) { $name = $name.Substring(0, $at) }
    $name = $name -replace '\.(exe|cmd|bat|com|ps1)$', ''
    return $name
}

function Get-FirstOperand([string[]]$Tokens, [int]$Start, [string[]]$ValueOptions) {
    # Index of the first token that is not an option (or an option's value). -1 when there is none.
    $i = $Start
    while ($i -lt $Tokens.Count) {
        $token = $Tokens[$i]
        if ($token -eq '--') { if (($i + 1) -lt $Tokens.Count) { return $i + 1 } else { return -1 } }
        if ($token.StartsWith('-') -and $token.Length -gt 1) {
            $name = $token.Split('=')[0]
            if ($ValueOptions -contains $name -and -not $token.Contains('=')) { $i += 2 } else { $i++ }
            continue
        }
        return $i
    }
    return -1
}

function Get-CommandLayers([string]$ImageName, [string]$CommandLine) {
    # Returns the command as one or more layers: the process itself, then whatever a launcher (cmd /c,
    # pwsh -Command, npx, uv run, npm's npx-cli.js) runs on its behalf. Layer 0 always uses the real image
    # name, so only launchers named in this function can introduce a nested layer.
    $layers = [System.Collections.Generic.List[object]]::new()
    $tokens = Split-CommandLine $CommandLine
    $exe = Get-ExecutableBaseName $ImageName
    if (-not $exe -and $tokens.Count -gt 0) { $exe = Get-ExecutableBaseName $tokens[0] }
    $arguments = @(if ($tokens.Count -gt 1) { $tokens[1..($tokens.Count - 1)] })

    for ($depth = 0; $depth -lt 4 -and $exe; $depth++) {
        $entryIndex = -1
        $nested = $null
        switch -Regex ($exe) {
            '^(node|nodejs|tsx|ts-node)$' {
                $entryIndex = Get-FirstOperand $arguments 0 @('-r', '--require', '--import', '--loader', '--experimental-loader',
                    '--inspect-port', '--title', '--input-type', '--conditions', '-C', '--env-file')
                $inline = @($arguments | Select-Object -First ([math]::Max(0, $entryIndex)) | Where-Object { $_ -match '^(-e|--eval|-p|--print)$' })
                if ($entryIndex -ge 0 -and $inline.Count -gt 0) { $entryIndex = -1 }
                if ($entryIndex -ge 0) {
                    $script = Get-ExecutableBaseName $arguments[$entryIndex]
                    if ($script -match '^(npx|npm|pnpm|pnpx|yarn)(-cli)?\.(c|m)?js$') {
                        $nested = @{ exe = ($Matches[1]); start = $entryIndex + 1 }
                    }
                }
                break
            }
            '^(python(\d+(\.\d+)*)?|pythonw(\d+(\.\d+)*)?|py|pyw)$' {
                $i = 0
                while ($i -lt $arguments.Count) {
                    $token = $arguments[$i]
                    if ($token -eq '-m') { if (($i + 1) -lt $arguments.Count) { $entryIndex = $i + 1 }; break }
                    if ($token -eq '-c') { break }
                    if ($token -match '^-m.+') { $arguments[$i] = $token.Substring(2); $entryIndex = $i; break }
                    if ($token -in @('-W', '-X', '-Q')) { $i += 2; continue }
                    if ($token.StartsWith('-')) { $i++; continue }
                    $entryIndex = $i; break
                }
                break
            }
            '^(npx|pnpx|bunx|uvx)$' {
                $entryIndex = Get-FirstOperand $arguments 0 @('-p', '--package', '--cache', '--registry', '--userconfig', '-c', '--call',
                    '--from', '--with', '--python', '--index-url', '--extra-index-url')
                if ($entryIndex -ge 0) { $nested = @{ exe = (Get-ExecutableBaseName $arguments[$entryIndex]); start = $entryIndex + 1 } }
                break
            }
            '^(npm|pnpm|yarn|bun|deno)$' {
                $sub = Get-FirstOperand $arguments 0 @()
                if ($sub -ge 0 -and $arguments[$sub] -in @('exec', 'dlx', 'x', 'run')) {
                    $entryIndex = Get-FirstOperand $arguments ($sub + 1) @('-p', '--package')
                } else {
                    $entryIndex = $sub
                }
                break
            }
            '^uv$' {
                $sub = Get-FirstOperand $arguments 0 @()
                if ($sub -ge 0 -and $arguments[$sub] -eq 'tool') { $sub = Get-FirstOperand $arguments ($sub + 1) @() }
                if ($sub -ge 0 -and $arguments[$sub] -eq 'run') {
                    $entryIndex = Get-FirstOperand $arguments ($sub + 1) @('--with', '--from', '--python', '-p', '--directory', '--project', '--env-file')
                    if ($entryIndex -ge 0) { $nested = @{ exe = (Get-ExecutableBaseName $arguments[$entryIndex]); start = $entryIndex + 1 } }
                }
                break
            }
            '^cmd$' {
                for ($i = 0; $i -lt $arguments.Count; $i++) {
                    if ($arguments[$i] -match '^/[ck]$') {
                        if (($i + 1) -lt $arguments.Count) { $nested = @{ exe = (Get-ExecutableBaseName $arguments[$i + 1]); start = $i + 2 } }
                        break
                    }
                    if ($arguments[$i] -match '^/[ck](.+)$') {
                        $nested = @{ exe = (Get-ExecutableBaseName $Matches[1]); start = $i + 1 }
                        break
                    }
                }
                break
            }
            '^(pwsh|powershell)$' {
                $valueOptions = @('executionpolicy', 'windowstyle', 'workingdirectory', 'configurationname', 'outputformat',
                    'inputformat', 'version', 'settingsfile', 'custompipename', 'psconsolefile')
                $i = 0
                while ($i -lt $arguments.Count) {
                    $token = $arguments[$i]
                    if ($token -match '^[-/]([A-Za-z]+)$') {
                        $name = $Matches[1].ToLowerInvariant()
                        if ('file'.StartsWith($name)) {
                            if (($i + 1) -lt $arguments.Count) { $entryIndex = $i + 1 }
                            break
                        }
                        if ('command'.StartsWith($name)) {
                            $start = $i + 1
                            if ($start -lt $arguments.Count -and $arguments[$start] -eq '&') { $start++ }
                            if ($start -lt $arguments.Count) {
                                $inner = Split-CommandLine ($arguments[$start..($arguments.Count - 1)] -join ' ')
                                if ($inner.Count -gt 0 -and $inner[0] -eq '&') { $inner = @($inner | Select-Object -Skip 1) }
                                if ($inner.Count -gt 0) {
                                    $arguments = @($arguments[0..($start - 1)]) + $inner
                                    $nested = @{ exe = (Get-ExecutableBaseName $inner[0]); start = $start + 1 }
                                }
                            }
                            break
                        }
                        if ($name -eq 'e' -or $name -eq 'ec' -or ($name.Length -ge 2 -and 'encodedcommand'.StartsWith($name))) { break }
                        $isValueOption = $false
                        foreach ($option in $valueOptions) { if ($name.Length -ge 2 -and $option.StartsWith($name)) { $isValueOption = $true } }
                        if ($isValueOption) { $i += 2 } else { $i++ }
                        continue
                    }
                    if ($exe -eq 'pwsh') { $entryIndex = $i }   # pwsh treats a bare first argument as -File
                    break
                }
                break
            }
            default {
                $entryIndex = Get-FirstOperand $arguments 0 @()
            }
        }

        $entry = if ($entryIndex -ge 0 -and $entryIndex -lt $arguments.Count) { $arguments[$entryIndex] } else { '' }
        $layers.Add([pscustomobject]@{ Exe = $exe; Entry = $entry; Args = @($arguments); ArgsText = ($arguments -join ' ') })

        if (-not $nested -or -not $nested.exe) { break }
        $nextArgs = @(if ($nested.start -lt $arguments.Count) { $arguments[$nested.start..($arguments.Count - 1)] })
        $exe = $nested.exe
        $arguments = $nextArgs
    }
    return , $layers.ToArray()
}

function Test-SignatureMatch($Signature, $Layer) {
    $exeMatches = $false
    foreach ($glob in @($Signature.executables)) { if ($Layer.Exe -like [string]$glob) { $exeMatches = $true; break } }
    if (-not $exeMatches) { return $false }
    if ($Signature.entry_pattern -and -not ($Layer.Entry -and $Layer.Entry -match [string]$Signature.entry_pattern)) { return $false }
    if ($Signature.args_pattern -and -not ($Layer.ArgsText -match [string]$Signature.args_pattern)) { return $false }
    return $true
}

function Get-SignatureMatch([string]$ImageName, [string]$CommandLine, $Config) {
    # Returns @{ kind = 'stdio_mcp' | 'agent_tool'; name } for the first matching signature, or $null.
    if (-not $CommandLine) { return $null }
    $layers = Get-CommandLayers $ImageName $CommandLine
    foreach ($group in @(@{ kind = 'stdio_mcp'; list = $Config.stdio_mcp_signatures }, @{ kind = 'agent_tool'; list = $Config.agent_tool_signatures })) {
        foreach ($signature in @($group.list)) {
            foreach ($layer in $layers) {
                if (Test-SignatureMatch $signature $layer) { return @{ kind = $group.kind; name = [string]$signature.name } }
            }
        }
    }
    return $null
}

function Protect-CommandText([string]$Text, [int]$MaxLength = 240) {
    # Removes prompts and credentials before a command line reaches a log. Prompt flags often come before
    # the positional prompt (claude -p --model x "..."), so everything after the flag is dropped.
    if (-not $Text) { return '' }
    $clean = $Text
    $clean = $clean -replace '(?i)((?:^|\s)(?:-p|--print|--prompt)(?:=|\s+|$)).*$', '$1<redacted>'
    if ($clean -match '(?i)codex') { $clean = $clean -replace '(?i)(\sexec)(?:\s.*)?$', '$1 <redacted>' }
    if ($clean -match '(?i)\b(?:pwsh|powershell)(?:\.exe)?"?\s') {
        $clean = $clean -replace '(?i)((?:^|\s)-(?:command|c|encodedcommand|ec|e)(?:\s+|:)).*$', '$1<redacted>'
    }
    $clean = $clean -replace '(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}', '$1 ***'
    $clean = $clean -replace '(?i)((?:--?)(?:api[-_]?key|access[-_]?token|auth[-_]?token|token|secret|client[-_]?secret|password|passwd)\s+)("(?:\\.|[^"])*"|\S+)', '$1***'
    $clean = $clean -replace '(?i)((?:api[-_]?key|access[-_]?token|auth[-_]?token|token|secret|password|passwd|pwd|cookie)["'']?\s*[=:]\s*)("(?:\\.|[^"])*"|''[^'']*''|\S+)', '$1***'
    $clean = $clean -replace '\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b', '***'
    if ($clean.Length -gt $MaxLength) { $clean = $clean.Substring(0, $MaxLength) + '...' }
    return $clean
}

# ---------------------------------------------------------------------------------------------------------
# Tree, counters and network helpers (pure)
# ---------------------------------------------------------------------------------------------------------

function ConvertTo-LocalTime($Value) {
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetime]) {
        if ($Value.Kind -eq [DateTimeKind]::Utc) { return $Value.ToLocalTime() }
        return $Value
    }
    return [DateTimeOffset]::Parse([string]$Value, [Globalization.CultureInfo]::InvariantCulture).LocalDateTime
}

function Get-NodeKey($Node) {
    '{0}@{1:yyyyMMddHHmmss.fff}' -f [int]$Node.ProcessId, (ConvertTo-LocalTime $Node.CreationDate)
}

function Get-ProcessTree($Root, $ChildrenOf) {
    # Root plus every descendant. A child counts only if it was created after its parent, so a process
    # that inherited a reused PID's children list is never pulled in.
    $tree = [System.Collections.Generic.List[object]]::new()
    $queue = [System.Collections.Generic.Queue[object]]::new()
    $seen = @{}
    $queue.Enqueue($Root)
    while ($queue.Count -gt 0) {
        $node = $queue.Dequeue()
        if ($seen.ContainsKey([int]$node.ProcessId)) { continue }
        $seen[[int]$node.ProcessId] = $true
        $tree.Add($node)
        $kids = $ChildrenOf[[int]$node.ProcessId]
        if (-not $kids) { continue }
        $nodeCreated = ConvertTo-LocalTime $node.CreationDate
        foreach ($kid in $kids) {
            if ([int]$kid.ProcessId -ne [int]$node.ProcessId -and (ConvertTo-LocalTime $kid.CreationDate) -ge $nodeCreated) { $queue.Enqueue($kid) }
        }
    }
    return , $tree.ToArray()
}

function Get-NodeCounters($Tree) {
    # Cumulative counters per process (CPU seconds, I/O bytes), keyed by pid@creation.
    $counters = @{}
    foreach ($node in $Tree) {
        $counters[(Get-NodeKey $node)] = @{
            cpu = ([double]$node.KernelModeTime + [double]$node.UserModeTime) / 1e7
            io  = [double]$node.ReadTransferCount + [double]$node.WriteTransferCount + [double]$node.OtherTransferCount
        }
    }
    return $counters
}

function Get-WindowActivity($CurrentNodes, $PreviousNodes) {
    # Work since the baseline: growth of processes seen before, plus the whole history of new ones.
    # Processes that exited since the baseline drop out instead of pulling the total down.
    $cpu = 0.0; $io = 0.0
    foreach ($key in $CurrentNodes.Keys) {
        $current = $CurrentNodes[$key]
        if ($PreviousNodes -and $PreviousNodes.ContainsKey($key)) {
            $cpu += [math]::Max(0, $current.cpu - $PreviousNodes[$key].cpu)
            $io += [math]::Max(0, $current.io - $PreviousNodes[$key].io)
        } else {
            $cpu += $current.cpu; $io += $current.io
        }
    }
    return @{ cpu = $cpu; io = $io }
}

function New-TcpIndex($TcpTable) {
    $listening = @{}
    $endpointOwner = @{}
    $established = [System.Collections.Generic.List[object]]::new()
    foreach ($connection in @($TcpTable)) {
        if ($null -eq $connection) { continue }
        $state = [string]$connection.State
        $ownerPid = [int]$connection.OwningProcess
        if ($state -eq 'Listen') { $listening[$ownerPid] = $true }
        $endpointOwner["$($connection.LocalAddress)|$($connection.LocalPort)"] = $ownerPid
        if ($state -eq 'Established') { $established.Add($connection) }
    }
    return @{ listening = $listening; endpointOwner = $endpointOwner; established = $established.ToArray() }
}

function Test-TreeListening($TreePids, $TcpIndex) {
    foreach ($treePid in $TreePids.Keys) { if ($TcpIndex.listening.ContainsKey($treePid)) { return $true } }
    return $false
}

function Test-TreeConnected($TreePids, $TcpIndex) {
    # Established connections owned by the tree, ignoring pairs whose other end is also in the tree.
    foreach ($connection in $TcpIndex.established) {
        if (-not $TreePids.ContainsKey([int]$connection.OwningProcess)) { continue }
        $peer = $TcpIndex.endpointOwner["$($connection.RemoteAddress)|$($connection.RemotePort)"]
        if ($null -ne $peer -and $TreePids.ContainsKey([int]$peer)) { continue }
        return $true
    }
    return $false
}

function Test-NodeWindowed($Node, $WindowTable) {
    $handle = $null
    if ($WindowTable -and $WindowTable.ContainsKey([int]$Node.ProcessId)) { $handle = $WindowTable[[int]$Node.ProcessId] }
    elseif ($Node.PSObject.Properties['MainWindowHandle']) { $handle = $Node.MainWindowHandle }
    if ($null -eq $handle) { return $false }
    return ([long]$handle) -ne 0
}

function ConvertTo-UnixSeconds([datetime]$Time) {
    return ([DateTimeOffset](ConvertTo-LocalTime $Time)).ToUnixTimeMilliseconds() / 1000.0
}

# ---------------------------------------------------------------------------------------------------------
# Decision (pure): snapshot + TCP table + window table + previous state + config -> plan and new state
# ---------------------------------------------------------------------------------------------------------

function Get-ReaperPlan {
    param(
        [object[]]$Processes,
        [object[]]$TcpTable,
        [bool]$TcpAvailable = $true,
        [hashtable]$WindowTable = @{},
        $PreviousState,
        [Parameter(Mandatory)] $Config,
        [Parameter(Mandatory)] [datetime]$Now,
        [string]$CurrentUser,
        [int]$SelfPid = -1,
        [switch]$IncludeWindowed,
        [switch]$ConservativeLauncherMode,
        [scriptblock]$OwnerResolver
    )
    $t = $Config.thresholds
    $conservative = [bool]$ConservativeLauncherMode -or [bool]$Config.conservative_launcher_mode
    $nowSeconds = ConvertTo-UnixSeconds $Now
    $nowLocal = ConvertTo-LocalTime $Now

    $byPid = @{}
    $childrenOf = @{}
    foreach ($process in @($Processes)) {
        if ($null -eq $process) { continue }
        $byPid[[int]$process.ProcessId] = $process
        $parentId = [int]$process.ParentProcessId
        if (-not $childrenOf.ContainsKey($parentId)) { $childrenOf[$parentId] = [System.Collections.Generic.List[object]]::new() }
        $childrenOf[$parentId].Add($process)
    }
    $tcpIndex = New-TcpIndex $TcpTable
    $previousTrees = @{}
    if ($PreviousState -and $PreviousState.trees) { $previousTrees = $PreviousState.trees }

    $decisions = [System.Collections.Generic.List[object]]::new()
    $newTrees = @{}

    foreach ($process in @($Processes)) {
        if ($null -eq $process) { continue }
        $processId = [int]$process.ProcessId
        if ($processId -le 4 -or $processId -eq $SelfPid) { continue }
        $commandText = [string]$process.CommandLine
        if (-not $commandText) { continue }

        $match = Get-SignatureMatch ([string]$process.Name) $commandText $Config
        if (-not $match) { continue }

        $created = ConvertTo-LocalTime $process.CreationDate
        $parent = $byPid[[int]$process.ParentProcessId]
        if ($parent -and (ConvertTo-LocalTime $parent.CreationDate) -le $created) { continue }   # parent alive

        $owner = $null
        if ($process.PSObject.Properties['Owner']) { $owner = [string]$process.Owner }
        elseif ($OwnerResolver) { $owner = [string](& $OwnerResolver $process) }
        if (-not $owner -or -not $CurrentUser -or $owner -ne $CurrentUser) { continue }

        $tree = Get-ProcessTree $process $childrenOf
        $treePids = @{}
        foreach ($node in $tree) { $treePids[[int]$node.ProcessId] = $true }
        $key = Get-NodeKey $process
        $ageMinutes = ($nowLocal - $created).TotalMinutes
        $memoryMB = [math]::Round(((@($tree | ForEach-Object { [double]$_.WorkingSetSize }) | Measure-Object -Sum).Sum) / 1MB)
        $summary = "pid=$processId name=$($process.Name) kind=$($match.kind) sig=$($match.name) tree=$($tree.Count) " +
            "age=$([math]::Round($ageMinutes / 60, 1))h mem=${memoryMB}MB cmd=$(Protect-CommandText $commandText)"
        $decision = [pscustomobject]@{
            Action = 'wait'; Reason = ''; Key = $key; Kind = $match.kind; Signature = $match.name
            Root = $process; Tree = $tree; Summary = $summary
        }
        $decisions.Add($decision)

        $keptBy = $null
        foreach ($node in $tree) {
            $identity = if ($node.CommandLine) { [string]$node.CommandLine } else { [string]$node.ExecutablePath }
            if (-not $identity) { continue }
            foreach ($pattern in @($Config.keep_patterns)) { if ($identity -match [string]$pattern) { $keptBy = $pattern; break } }
            if ($keptBy) { break }
        }
        if ($keptBy) { $decision.Action = 'spare'; $decision.Reason = "keep pattern $keptBy"; continue }

        if (-not $IncludeWindowed) {
            $windowed = @($tree | Where-Object { Test-NodeWindowed $_ $WindowTable } | Select-Object -First 1)
            if ($windowed.Count -gt 0) {
                $decision.Action = 'spare'; $decision.Reason = "visible window (pid $([int]$windowed[0].ProcessId))"; continue
            }
        }
        if (-not $TcpAvailable) { $decision.Action = 'spare'; $decision.Reason = 'TCP table unavailable'; continue }
        if (Test-TreeListening $treePids $tcpIndex) { $decision.Action = 'spare'; $decision.Reason = 'listens on a TCP port'; continue }

        if ($match.kind -eq 'stdio_mcp' -and -not $conservative) {
            $minAgeMinutes = [double]$t.min_mcp_orphan_minutes
            $minSampleMinutes = [double]$t.min_mcp_sample_minutes
        } else {
            $minAgeMinutes = [double]$t.min_age_hours * 60
            $minSampleMinutes = [double]$t.min_sample_minutes
        }

        $currentNodes = Get-NodeCounters $tree
        $before = $previousTrees[$key]
        $sampleMinutes = if ($before) { ($nowSeconds - [double]$before.at) / 60 } else { 0 }

        if ($ageMinutes -lt $minAgeMinutes) {
            $decision.Reason = "too young (needs $minAgeMinutes min)"
        } elseif (-not $before) {
            $decision.Reason = 'first sample'
        } elseif ($sampleMinutes -lt $minSampleMinutes) {
            $decision.Reason = "sample window $([math]::Round($sampleMinutes, 1)) of $minSampleMinutes min"
        } else {
            $activity = Get-WindowActivity $currentNodes $before.nodes
            $connected = Test-TreeConnected $treePids $tcpIndex
            $window = "over $([math]::Round($sampleMinutes))min: cpu +$([math]::Round($activity.cpu, 2))s io +$([math]::Round($activity.io / 1KB))KB tcp=$connected"
            if ($activity.cpu -lt [double]$t.idle_cpu_seconds -and $activity.io -lt [double]$t.idle_io_bytes -and -not $connected) {
                $decision.Action = 'close'
                $label = if ($match.kind -eq 'stdio_mcp') { 'orphaned stdio MCP server, idle' } else { 'orphaned agent tool tree, idle' }
                $decision.Reason = "$label ($window)"
            } else {
                $decision.Action = 'spare'; $decision.Reason = "active ($window)"
            }
        }

        # Keep the old baseline when this run comes too soon after it, so a short gap never looks idle.
        if ($before -and $sampleMinutes -lt $minSampleMinutes) { $newTrees[$key] = $before }
        else { $newTrees[$key] = @{ at = $nowSeconds; kind = $match.kind; nodes = $currentNodes } }
    }

    return [pscustomobject]@{
        Decisions = $decisions.ToArray()
        State     = @{ version = 1; trees = $newTrees }
    }
}

# ---------------------------------------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------------------------------------

function Read-ReaperState([string]$Path) {
    $empty = @{ version = 1; trees = @{} }
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return $empty }
    $raw = ConvertTo-PlainData (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
    if (-not ($raw -is [System.Collections.IDictionary]) -or -not ($raw.trees -is [System.Collections.IDictionary])) { return $empty }
    $trees = @{}
    foreach ($key in $raw.trees.Keys) {
        $entry = $raw.trees[$key]
        if (-not ($entry -is [System.Collections.IDictionary]) -or $null -eq $entry.at) { continue }
        $nodes = @{}
        if ($entry.nodes -is [System.Collections.IDictionary]) {
            foreach ($nodeKey in $entry.nodes.Keys) {
                $nodes[$nodeKey] = @{ cpu = [double]$entry.nodes[$nodeKey].cpu; io = [double]$entry.nodes[$nodeKey].io }
            }
        }
        $trees[$key] = @{ at = [double]$entry.at; kind = [string]$entry.kind; nodes = $nodes }
    }
    return @{ version = 1; trees = $trees }
}

function Write-ReaperState([string]$Path, $State) {
    $json = $State | ConvertTo-Json -Depth 8 -Compress
    $tmp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    [System.IO.File]::WriteAllText($tmp, $json, [System.Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $tmp -Destination $Path -Force
}

# ---------------------------------------------------------------------------------------------------------
# Side effects: live snapshot and closing
# ---------------------------------------------------------------------------------------------------------

function Get-LiveSnapshot {
    $processes = @(Get-CimInstance Win32_Process)
    $windows = @{}
    foreach ($live in @(Get-Process -ErrorAction SilentlyContinue)) {
        try { if ($live.MainWindowHandle -ne [IntPtr]::Zero) { $windows[[int]$live.Id] = [long]$live.MainWindowHandle } } catch { }
    }
    # One unfiltered read: Get-NetTCPConnection -State <x> throws when nothing matches.
    $tcp = @()
    $tcpAvailable = $false
    try {
        $tcp = @(Get-NetTCPConnection -ErrorAction Stop)
        $tcpAvailable = $tcp.Count -gt 0
    } catch { $tcpAvailable = $false }
    return [pscustomobject]@{
        Processes = $processes; TcpTable = $tcp; TcpAvailable = $tcpAvailable; WindowTable = $windows
        Now = Get-Date; CurrentUser = $env:USERNAME
        OwnerResolver = { param($p) (Invoke-CimMethod -InputObject $p -MethodName GetOwner -ErrorAction SilentlyContinue).User }
    }
}

function Read-SnapshotFile([string]$Path) {
    $raw = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    $windows = @{}
    foreach ($process in @($raw.processes)) {
        $process.CreationDate = ConvertTo-LocalTime $process.CreationDate
        if ($process.PSObject.Properties['MainWindowHandle'] -and [long]$process.MainWindowHandle -ne 0) {
            $windows[[int]$process.ProcessId] = [long]$process.MainWindowHandle
        }
    }
    $tcpAvailable = $true
    if ($raw.PSObject.Properties['tcp_available']) { $tcpAvailable = [bool]$raw.tcp_available }
    return [pscustomobject]@{
        Processes = @($raw.processes); TcpTable = @($raw.tcp); TcpAvailable = $tcpAvailable; WindowTable = $windows
        Now = ConvertTo-LocalTime $raw.now; CurrentUser = [string]$raw.current_user; OwnerResolver = $null
    }
}

function Test-SameProcess($SnapshotProcess) {
    try {
        $live = Get-Process -Id ([int]$SnapshotProcess.ProcessId) -ErrorAction SilentlyContinue
        if (-not $live) { return $false }
        return [math]::Abs(($live.StartTime - (ConvertTo-LocalTime $SnapshotProcess.CreationDate)).TotalSeconds) -lt 1
    } catch {
        return $false   # exited between the lookup and reading StartTime, or access denied
    }
}

function Close-ProcessTree($Root, $Tree, [int]$GracefulWaitSeconds = 8) {
    if (-not (Test-SameProcess $Root)) { return 'already-gone' }   # never act on a reused PID
    # taskkill reports refusals on stderr; Windows PowerShell 5.1 turns that into a terminating error
    # under 'Stop', so this function relies on exit codes and liveness checks instead.
    $ErrorActionPreference = 'Continue'
    $rootId = [int]$Root.ProcessId
    & taskkill.exe /PID $rootId /T 2>&1 | Out-Null                 # stage 1: ask politely
    # A process with no window refuses a polite taskkill at once; skip the long wait for it.
    $waitSeconds = if ($LASTEXITCODE -eq 0) { $GracefulWaitSeconds } else { 1 }
    $deadline = (Get-Date).AddSeconds($waitSeconds)
    do {
        Start-Sleep -Milliseconds 250
        $alive = @($Tree | Where-Object { Test-SameProcess $_ })
    } while ($alive.Count -gt 0 -and (Get-Date) -lt $deadline)
    if ($alive.Count -eq 0) { return 'graceful' }
    if (Test-SameProcess $Root) { & taskkill.exe /PID $rootId /T /F 2>&1 | Out-Null }   # stage 2: force the tree
    foreach ($node in $alive) {                                     # anything re-parented away from the root
        if (Test-SameProcess $node) { Stop-Process -Id ([int]$node.ProcessId) -Force -ErrorAction SilentlyContinue }
    }
    Start-Sleep -Milliseconds 250
    $left = @($Tree | Where-Object { Test-SameProcess $_ })
    if ($left.Count -gt 0) { throw "still running after forced close: $(@($left | ForEach-Object { [int]$_.ProcessId }) -join ',')" }
    return 'forced'
}

# ---------------------------------------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------------------------------------

if ($MyInvocation.InvocationName -eq '.') { return }   # dot-sourced: functions only

$ErrorActionPreference = 'Stop'
$explicitStateDir = $PSBoundParameters.ContainsKey('StateDir')
if (-not $StateDir) {
    $base = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'agent-host-tools' } else { Join-Path $HOME '.agent-host-tools' }
    $StateDir = Join-Path $base 'orphan-reaper'
}
if ($SnapshotFile -and -not $DryRun) { throw '-SnapshotFile is only allowed together with -DryRun' }

if (-not $ConfigPath -and $env:AGENT_REAPER_CONFIG) { $ConfigPath = $env:AGENT_REAPER_CONFIG }
if (-not $ConfigPath) {
    $candidate = Join-Path $StateDir 'reaper-config.json'
    if (Test-Path -LiteralPath $candidate) { $ConfigPath = $candidate }
}
$config = Read-ReaperConfig $ConfigPath
$overrides = @{
    MinAgeHours = 'min_age_hours'; MinSampleMinutes = 'min_sample_minutes'; MinMcpOrphanMinutes = 'min_mcp_orphan_minutes'
    MinMcpSampleMinutes = 'min_mcp_sample_minutes'; IdleCpuSeconds = 'idle_cpu_seconds'; IdleIoBytes = 'idle_io_bytes'
    GracefulWaitSeconds = 'graceful_wait_seconds'; LogRetentionMonths = 'log_retention_months'
}
foreach ($parameterName in $overrides.Keys) {
    if ($PSBoundParameters.ContainsKey($parameterName)) { $config.thresholds[$overrides[$parameterName]] = $PSBoundParameters[$parameterName] }
}
Test-ReaperConfig $config

$writeState = (-not $DryRun) -or $explicitStateDir
$writeLog = (-not $DryRun) -or $explicitStateDir
$statePath = Join-Path $StateDir 'tree-state.json'
$logName = if ($DryRun) { 'reaper-dryrun-{0:yyyyMM}.log' } else { 'reaper-{0:yyyyMM}.log' }
$logPath = Join-Path $StateDir ($logName -f (Get-Date))
if ($writeState -or $writeLog) { New-Item -ItemType Directory -Force -Path $StateDir | Out-Null }

function Write-ReaperLog([string]$Message) {
    $line = '{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $Message
    if ($writeLog) { Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8 }
    if ($DryRun) { Write-Output "[dry-run] $line" }
}

$readStatePath = if ($SnapshotFile -and -not $explicitStateDir) { $null } else { $statePath }
$previous = $null
try { $previous = Read-ReaperState $readStatePath }
catch { Write-ReaperLog "WARN tree-state unreadable, starting fresh: $($_.Exception.Message)"; $previous = @{ version = 1; trees = @{} } }

$snapshot = if ($SnapshotFile) { Read-SnapshotFile $SnapshotFile } else { Get-LiveSnapshot }
if (-not $snapshot.TcpAvailable) { Write-ReaperLog 'WARN TCP table unavailable; nothing is closed this run' }

$plan = Get-ReaperPlan -Processes $snapshot.Processes -TcpTable $snapshot.TcpTable -TcpAvailable $snapshot.TcpAvailable `
    -WindowTable $snapshot.WindowTable -PreviousState $previous -Config $config -Now $snapshot.Now `
    -CurrentUser $snapshot.CurrentUser -SelfPid $PID -IncludeWindowed:$IncludeWindowed `
    -ConservativeLauncherMode:$ConservativeLauncherMode -OwnerResolver $snapshot.OwnerResolver

$closed = 0; $spared = 0; $failed = 0
foreach ($decision in $plan.Decisions) {
    switch ($decision.Action) {
        'close' {
            if ($DryRun) { Write-ReaperLog "WOULD-CLOSE [$($decision.Reason)] $($decision.Summary)"; break }
            try {
                $how = Close-ProcessTree $decision.Root $decision.Tree -GracefulWaitSeconds ([int]$config.thresholds.graceful_wait_seconds)
                Write-ReaperLog "CLOSED-$how [$($decision.Reason)] $($decision.Summary)"
                $closed++
                [void]$plan.State.trees.Remove($decision.Key)
            } catch {
                Write-ReaperLog "FAILED [$($decision.Reason)] $($decision.Summary) :: $($_.Exception.Message)"
                $failed++
            }
        }
        'spare' { Write-ReaperLog "SPARE [$($decision.Reason)] $($decision.Summary)"; $spared++ }
        default { if ($DryRun) { Write-ReaperLog "WAIT [$($decision.Reason)] $($decision.Summary)" } }
    }
}

if ($writeState) { Write-ReaperState $statePath $plan.State }
if (-not $DryRun) {
    $cutoff = (Get-Date).AddMonths(-[int]$config.thresholds.log_retention_months)
    Get-ChildItem -LiteralPath $StateDir -Filter 'reaper-*.log' | Where-Object LastWriteTime -lt $cutoff | Remove-Item -Force
}
if ($DryRun -or $closed -or $failed) { Write-ReaperLog "run done: closed=$closed spared=$spared failed=$failed candidates=$($plan.Decisions.Count)" }
