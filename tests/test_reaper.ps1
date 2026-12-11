<#
  Tests for reaper/agent_orphan_reaper.ps1 and reaper/register_scheduled_task.ps1.
  Plain PowerShell assertions, no Pester. Exit code 0 means every test passed.

  Most tests feed synthetic process snapshots into the pure Get-ReaperPlan function. A few start and
  close real throw-away processes (ping.exe under cmd.exe) to check the closing path, and two run the
  script itself in -DryRun mode with LOCALAPPDATA pointed at a temporary folder.
#>
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

$RepoRoot = Split-Path -Parent $PSScriptRoot
$ReaperScript = Join-Path (Join-Path $RepoRoot 'reaper') 'agent_orphan_reaper.ps1'
$TaskScript = Join-Path (Join-Path $RepoRoot 'reaper') 'register_scheduled_task.ps1'
$ExampleConfig = Join-Path (Join-Path $RepoRoot 'config') 'reaper-config.example.json'
$ShellPath = (Get-Process -Id $PID).Path
$OnWindows = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT

. $ReaperScript
Set-StrictMode -Off   # the reaper itself is written for normal (non-strict) mode

$script:Passed = 0
$script:Failed = 0
$script:Skipped = 0

function Assert-True($Condition, [string]$Message) { if (-not $Condition) { throw "assertion failed: $Message" } }
function Assert-Equal($Expected, $Actual, [string]$Message) {
    if ($Expected -ne $Actual) { throw "assertion failed: $Message (expected '$Expected', got '$Actual')" }
}
function Assert-Match([string]$Text, [string]$Pattern, [string]$Message) {
    if ($Text -notmatch $Pattern) { throw "assertion failed: $Message (pattern '$Pattern' not in '$Text')" }
}
function Assert-NoMatch([string]$Text, [string]$Pattern, [string]$Message) {
    if ($Text -match $Pattern) { throw "assertion failed: $Message (pattern '$Pattern' found in '$Text')" }
}

function Invoke-Test([string]$Name, [scriptblock]$Body, [switch]$WindowsOnly) {
    if ($WindowsOnly -and -not $OnWindows) { $script:Skipped++; Write-Output "SKIP $Name (Windows only)"; return }
    try {
        & $Body
        $script:Passed++
        Write-Output "PASS $Name"
    } catch {
        $script:Failed++
        Write-Output "FAIL $Name"
        Write-Output "     $($_.Exception.Message)"
        Write-Output "     at $($_.InvocationInfo.ScriptLineNumber): $($_.InvocationInfo.Line.Trim())"
    }
}

function New-TempDir {
    $path = Join-Path ([System.IO.Path]::GetTempPath()) ("reaper-test-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $path | Out-Null
    return $path
}

# --- fixtures ----------------------------------------------------------------------------------------------

$Config = Read-ReaperConfig $ExampleConfig
$T0 = [datetime]::new(2026, 1, 5, 8, 0, 0, [DateTimeKind]::Local)

function New-Proc {
    param([int]$Id, [int]$Parent = 999, [string]$Name, [string]$Cmd, [datetime]$Created = $T0,
        [double]$Cpu = 0, [double]$Io = 0, [string]$Owner = 'alice', [long]$Window = 0)
    [pscustomobject]@{
        ProcessId = $Id; ParentProcessId = $Parent; Name = $Name; CommandLine = $Cmd; CreationDate = $Created
        KernelModeTime = 0; UserModeTime = [long]($Cpu * 1e7); ReadTransferCount = [long]$Io; WriteTransferCount = 0
        OtherTransferCount = 0; WorkingSetSize = 10MB; Owner = $Owner; MainWindowHandle = $Window
    }
}

function New-Tcp([int]$Owner, [string]$State, [string]$LocalAddress = '127.0.0.1', [int]$LocalPort = 50000,
    [string]$RemoteAddress = '0.0.0.0', [int]$RemotePort = 0) {
    [pscustomobject]@{ OwningProcess = $Owner; State = $State; LocalAddress = $LocalAddress; LocalPort = $LocalPort
        RemoteAddress = $RemoteAddress; RemotePort = $RemotePort }
}

function Invoke-Plan {
    param($Procs, $Tcp = @(), [datetime]$Now, $State = $null, [switch]$IncludeWindowed, [switch]$Conservative,
        [bool]$TcpAvailable = $true, $Cfg = $Config, [hashtable]$Windows = @{})
    Get-ReaperPlan -Processes @($Procs) -TcpTable @($Tcp) -TcpAvailable $TcpAvailable -WindowTable $Windows `
        -PreviousState $State -Config $Cfg -Now $Now -CurrentUser 'alice' -SelfPid 1 `
        -IncludeWindowed:$IncludeWindowed -ConservativeLauncherMode:$Conservative
}

function Get-Decision($Plan, [int]$RootId) {
    $found = @($Plan.Decisions | Where-Object { [int]$_.Root.ProcessId -eq $RootId })
    if ($found.Count -eq 0) { return $null }
    return $found[0]
}

# A headless Claude Code tree whose parent (pid 999) is gone, plus a busy host-less "unrelated" process.
function New-ClaudeTree([double]$RootCpu = 1, [double]$ChildCpu = 1, [long]$Window = 0) {
    @(
        (New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe --model opus -p' -Cpu $RootCpu),
        (New-Proc -Id 101 -Parent 100 -Name 'node.exe' -Cmd 'node.exe helper.js' -Created $T0.AddMinutes(1) -Cpu $ChildCpu -Window $Window)
    )
}

# Runs the three-step cycle (first sample, then a full window) and returns the second plan.
function Invoke-TwoRounds($Procs1, $Procs2, $Tcp = @(), [int]$WindowMinutes = 30, [datetime]$Start = $T0.AddHours(3), [switch]$IncludeWindowed, [switch]$Conservative) {
    $first = Invoke-Plan -Procs $Procs1 -Tcp $Tcp -Now $Start -IncludeWindowed:$IncludeWindowed -Conservative:$Conservative
    $second = Invoke-Plan -Procs $Procs2 -Tcp $Tcp -Now $Start.AddMinutes($WindowMinutes) -State $first.State -IncludeWindowed:$IncludeWindowed -Conservative:$Conservative
    return [pscustomobject]@{ First = $first; Second = $second }
}

# --- configuration -----------------------------------------------------------------------------------------

function ConvertTo-CanonicalJson($Value) {
    if ($null -eq $Value) { return 'null' }
    if ($Value -is [bool]) { return $Value.ToString().ToLowerInvariant() }
    if ($Value -is [string]) { return ($Value | ConvertTo-Json -Compress) }
    if ($Value -is [ValueType]) { return ([double]$Value).ToString([Globalization.CultureInfo]::InvariantCulture) }
    if ($Value -is [System.Collections.IDictionary]) {
        $parts = foreach ($key in ($Value.Keys | Sort-Object)) { (ConvertTo-Json -Compress ([string]$key)) + ':' + (ConvertTo-CanonicalJson $Value[$key]) }
        return '{' + ($parts -join ',') + '}'
    }
    $items = foreach ($item in $Value) { ConvertTo-CanonicalJson $item }
    return '[' + (@($items) -join ',') + ']'
}

Invoke-Test 'example config equals built-in defaults' {
    $fromFile = ConvertTo-PlainData (Get-Content -LiteralPath $ExampleConfig -Raw | ConvertFrom-Json)
    Assert-Equal (ConvertTo-CanonicalJson (Get-DefaultReaperConfig)) (ConvertTo-CanonicalJson $fromFile) 'config drift'
}

Invoke-Test 'invalid config is rejected before anything runs' {
    $dir = New-TempDir
    try {
        $bad = Join-Path $dir 'bad.json'
        Set-Content -LiteralPath $bad -Value '{"keep_patterns": ["(unclosed"]}' -Encoding UTF8
        $threw = $false
        try { Read-ReaperConfig $bad | Out-Null } catch { $threw = $true }
        Assert-True $threw 'invalid regex must throw'
        Set-Content -LiteralPath $bad -Value '{"agent_tool_signatures": [{"name": "any", "executables": ["*"]}]}' -Encoding UTF8
        $threw = $false
        try { Read-ReaperConfig $bad | Out-Null } catch { $threw = $true }
        Assert-True $threw "bare '*' executable must throw"
        Set-Content -LiteralPath $bad -Value '{"thresholds": {"min_age_hours": 6}}' -Encoding UTF8
        $merged = Read-ReaperConfig $bad
        Assert-Equal 6 $merged.thresholds.min_age_hours 'threshold override'
        Assert-Equal 20 $merged.thresholds.min_sample_minutes 'other thresholds keep defaults'
    } finally { Remove-Item -LiteralPath $dir -Recurse -Force }
}

# --- command-line parsing and signatures -------------------------------------------------------------------

Invoke-Test 'Split-CommandLine follows the C runtime quoting rules' {
    $tokens = Split-CommandLine 'a "b c" d\"e "f\\" g""h "i""j"'
    Assert-Equal 6 $tokens.Count 'token count'
    Assert-Equal 'b c' $tokens[1] 'quoted space'
    Assert-Equal 'd"e' $tokens[2] 'escaped quote'
    Assert-Equal 'f\' $tokens[3] 'even backslashes before quote'
    Assert-Equal 'gh' $tokens[4] 'empty quoted run'
    Assert-Equal 'i"j' $tokens[5] 'doubled quote inside quotes'
    $single = Split-CommandLine 'uvx.exe mcp-server-fetch'
    Assert-Equal 2 $single.Count 'two tokens'
}

Invoke-Test 'signatures are anchored to image name and argument slot' {
    $expect = @(
        @('notepad.exe', 'notepad.exe C:\work\mcp-server\README.md', $null),
        @('Code.exe', 'Code.exe C:\work\mcp-server', $null),
        @('cmd.exe', 'cmd.exe /c notepad C:\work\mcp-server\README.md', $null),
        @('pwsh.exe', 'pwsh.exe -NoProfile -Command "Get-Content C:\work\mcp-server\README.md"', $null),
        @('python.exe', 'python.exe -m pip install mcp-server-git', $null),
        @('node.exe', 'node.exe C:\app\server.js --name mcp-server', $null),
        @('node.exe', 'node.exe -e "run()" C:\tools\demo-mcp\index.js', $null),
        @('claude.exe', 'claude.exe --resume', $null),
        @('codex.exe', 'codex.exe', $null),
        @('agy.exe', 'agy.exe', $null),
        @('bash.exe', 'bash.exe --login -i', $null),
        @('cmd.exe', 'cmd.exe /c npx -y @modelcontextprotocol/server-filesystem C:\data', 'stdio_mcp'),
        @('node.exe', '"node.exe" "C:\nodejs\node_modules\npm\bin\npx-cli.js" -y chrome-devtools-mcp@latest', 'stdio_mcp'),
        @('python.exe', 'python.exe -m mcp_server_git --repository .', 'stdio_mcp'),
        @('uvx.exe', 'uvx.exe mcp-server-fetch', 'stdio_mcp'),
        @('uv.exe', 'uv.exe run --with mcp python -m weather_mcp', 'stdio_mcp'),
        @('pwsh.exe', 'pwsh.exe -NoProfile -Command "& C:\tools\sample-mcp.exe --stdio"', 'stdio_mcp'),
        @('demo-mcp.exe', 'demo-mcp.exe --stdio', 'stdio_mcp'),
        @('codex.exe', 'codex.exe mcp-server', 'stdio_mcp'),
        @('claude.exe', '"C:\tools\claude.exe" --model opus -p', 'agent_tool'),
        @('node.exe', 'node.exe C:\npm\node_modules\@anthropic-ai\claude-code\cli.js --print', 'agent_tool'),
        @('codex.exe', 'codex.exe -c model=x exec -', 'agent_tool'),
        @('agy.exe', 'agy.exe --input-format stream-json --output-format stream-json', 'agent_tool'),
        @('bash.exe', 'bash.exe -c "source /tmp/claude/shell-snapshots/snap.sh && ls"', 'agent_tool')
    )
    foreach ($case in $expect) {
        $match = Get-SignatureMatch $case[0] $case[1] $Config
        $kind = if ($match) { $match.kind } else { $null }
        Assert-Equal $case[2] $kind "kind for: $($case[1])"
    }
}

# --- decisions ---------------------------------------------------------------------------------------------

Invoke-Test 'live parent: never a candidate' {
    $procs = @(
        (New-Proc -Id 50 -Parent 4 -Name 'WindowsTerminal.exe' -Cmd 'WindowsTerminal.exe' -Created $T0.AddMinutes(-5)),
        (New-Proc -Id 100 -Parent 50 -Name 'claude.exe' -Cmd 'claude.exe -p')
    )
    $plan = Invoke-Plan -Procs $procs -Now $T0.AddHours(5)
    Assert-Equal 0 @($plan.Decisions).Count 'no decisions while the parent lives'
}

Invoke-Test 'orphaned notepad with mcp-server in its path is never touched' {
    $procs = @(New-Proc -Id 300 -Name 'notepad.exe' -Cmd 'notepad.exe C:\work\mcp-server\README.md')
    $rounds = Invoke-TwoRounds $procs $procs -Start $T0.AddHours(10)
    Assert-Equal 0 @($rounds.Second.Decisions).Count 'notepad is not a candidate'
}

Invoke-Test 'other users and unknown owners are skipped' {
    $procs = @(
        (New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p' -Owner 'bob'),
        (New-Proc -Id 110 -Name 'claude.exe' -Cmd 'claude.exe -p' -Owner '')
    )
    $plan = Invoke-Plan -Procs $procs -Now $T0.AddHours(5)
    Assert-Equal 0 @($plan.Decisions).Count 'no decisions for foreign trees'
}

Invoke-Test 'idle orphan is closed only after a full sample window' {
    $tree = New-ClaudeTree
    $start = $T0.AddHours(3)
    $first = Invoke-Plan -Procs $tree -Now $start
    Assert-Equal 'wait' (Get-Decision $first 100).Action 'first run only samples'
    $early = Invoke-Plan -Procs $tree -Now $start.AddMinutes(10) -State $first.State
    Assert-Equal 'wait' (Get-Decision $early 100).Action 'a 10 min window is too short'
    $key = (Get-Decision $first 100).Key
    Assert-Equal $first.State.trees[$key].at $early.State.trees[$key].at 'baseline kept when the run is too soon'
    $late = Invoke-Plan -Procs $tree -Now $start.AddMinutes(25) -State $early.State
    $decision = Get-Decision $late 100
    Assert-Equal 'close' $decision.Action 'closed after 25 idle minutes'
    Assert-Equal 2 @($decision.Tree).Count 'the whole tree is closed'
}

Invoke-Test 'young tree waits even when idle' {
    $tree = New-ClaudeTree
    $rounds = Invoke-TwoRounds $tree $tree -Start $T0.AddMinutes(30)
    Assert-Equal 'wait' (Get-Decision $rounds.Second 100).Action 'younger than min_age_hours'
}

Invoke-Test 'CPU growth during the window spares the tree' {
    $rounds = Invoke-TwoRounds (New-ClaudeTree -ChildCpu 1) (New-ClaudeTree -ChildCpu 9)
    $decision = Get-Decision $rounds.Second 100
    Assert-Equal 'spare' $decision.Action 'active tree'
    Assert-Match $decision.Reason 'active' 'reason'
}

Invoke-Test 'work of a short-lived child is not lost when it exits' {
    # Baseline: root 1 s, child A 9 s. Next run: A has exited, child B started and used 3 s.
    # A naive tree total drops from 10 s to 4 s; per-process accounting sees B's 3 s of work.
    $before = @(
        (New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p' -Cpu 1),
        (New-Proc -Id 101 -Parent 100 -Name 'node.exe' -Cmd 'node.exe a.js' -Created $T0.AddMinutes(1) -Cpu 9)
    )
    $after = @(
        (New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p' -Cpu 1),
        (New-Proc -Id 102 -Parent 100 -Name 'node.exe' -Cmd 'node.exe b.js' -Created $T0.AddHours(3).AddMinutes(10) -Cpu 3)
    )
    $rounds = Invoke-TwoRounds $before $after
    Assert-Equal 'spare' (Get-Decision $rounds.Second 100).Action 'new child work counts'
}

Invoke-Test 'visible window anywhere in the tree spares it, unless -IncludeWindowed' {
    $tree = New-ClaudeTree -Window 0x1234
    $rounds = Invoke-TwoRounds $tree $tree
    $decision = Get-Decision $rounds.Second 100
    Assert-Equal 'spare' $decision.Action 'windowed tree spared'
    Assert-Match $decision.Reason 'visible window \(pid 101\)' 'reason names the windowed pid'

    $plain = New-ClaudeTree
    $plan = Invoke-Plan -Procs $plain -Now $T0.AddHours(3) -Windows @{ 100 = [long]0x99 }
    Assert-Equal 'spare' (Get-Decision $plan 100).Action 'window table injection works too'

    $included = Invoke-TwoRounds $tree $tree -IncludeWindowed
    Assert-Equal 'close' (Get-Decision $included.Second 100).Action '-IncludeWindowed lets it close'
}

Invoke-Test 'listening tree is spared' {
    $tree = New-ClaudeTree
    $tcp = @(New-Tcp -Owner 101 -State 'Listen' -LocalAddress '127.0.0.1' -LocalPort 41000)
    $rounds = Invoke-TwoRounds $tree $tree -Tcp $tcp
    Assert-Equal 'spare' (Get-Decision $rounds.Second 100).Action 'listening'
}

Invoke-Test 'loopback pair inside the tree counts as idle' {
    $tree = New-ClaudeTree
    $tcp = @(
        (New-Tcp -Owner 100 -State 'Established' -LocalPort 52001 -RemoteAddress '127.0.0.1' -RemotePort 52002),
        (New-Tcp -Owner 101 -State 'Established' -LocalPort 52002 -RemoteAddress '127.0.0.1' -RemotePort 52001)
    )
    $rounds = Invoke-TwoRounds $tree $tree -Tcp $tcp
    Assert-Equal 'close' (Get-Decision $rounds.Second 100).Action 'asyncio self-pair ignored'
}

Invoke-Test 'connection to a process outside the tree spares it' {
    $tree = @(New-ClaudeTree) + @(New-Proc -Id 500 -Parent 4 -Name 'browser.exe' -Cmd 'browser.exe' -Created $T0.AddDays(-1))
    $tcp = @(
        (New-Tcp -Owner 101 -State 'Established' -LocalPort 52001 -RemoteAddress '127.0.0.1' -RemotePort 52100),
        (New-Tcp -Owner 500 -State 'Established' -LocalPort 52100 -RemoteAddress '127.0.0.1' -RemotePort 52001)
    )
    $rounds = Invoke-TwoRounds $tree $tree -Tcp $tcp
    Assert-Equal 'spare' (Get-Decision $rounds.Second 100).Action 'loopback to an outside process is activity'

    $remote = @(New-Tcp -Owner 100 -State 'Established' -LocalAddress '198.51.100.5' -LocalPort 52200 -RemoteAddress '203.0.113.7' -RemotePort 443)
    $rounds = Invoke-TwoRounds (New-ClaudeTree) (New-ClaudeTree) -Tcp $remote
    Assert-Equal 'spare' (Get-Decision $rounds.Second 100).Action 'remote connection is activity'
}

Invoke-Test 'unreadable TCP table closes nothing' {
    $tree = New-ClaudeTree
    $first = Invoke-Plan -Procs $tree -Now $T0.AddHours(3) -TcpAvailable $false
    $second = Invoke-Plan -Procs $tree -Now $T0.AddHours(4) -State $first.State -TcpAvailable $false
    Assert-Equal 'spare' (Get-Decision $second 100).Action 'spared without a TCP table'
}

Invoke-Test 'keep pattern anywhere in the tree spares it' {
    $procs = @(
        (New-Proc -Id 100 -Name 'cmd.exe' -Cmd 'cmd.exe /c npx -y @modelcontextprotocol/server-everything'),
        (New-Proc -Id 101 -Parent 100 -Name 'node.exe' -Cmd 'node.exe server.js --transport sse' -Created $T0.AddMinutes(1))
    )
    $plan = Invoke-Plan -Procs $procs -Now $T0.AddHours(3)
    $decision = Get-Decision $plan 100
    Assert-Equal 'spare' $decision.Action 'kept'
    Assert-Match $decision.Reason 'keep pattern' 'reason'
}

Invoke-Test 'stdio MCP server also needs an idle sample window' {
    $procs = @(New-Proc -Id 200 -Name 'node.exe' -Cmd 'node.exe C:\srv\node_modules\@modelcontextprotocol\server-memory\dist\index.js')
    $start = $T0.AddMinutes(30)
    $first = Invoke-Plan -Procs $procs -Now $start
    Assert-Equal 'wait' (Get-Decision $first 200).Action 'an old-enough MCP orphan is sampled first'
    $second = Invoke-Plan -Procs $procs -Now $start.AddMinutes(12) -State $first.State
    Assert-Equal 'close' (Get-Decision $second 200).Action 'closed after an idle MCP window'

    $busy = @(New-Proc -Id 200 -Name 'node.exe' -Cmd 'node.exe C:\srv\node_modules\@modelcontextprotocol\server-memory\dist\index.js' -Cpu 30)
    $active = Invoke-Plan -Procs $busy -Now $start.AddMinutes(12) -State $first.State
    Assert-Equal 'spare' (Get-Decision $active 200).Action 'busy MCP server spared'
}

Invoke-Test 'conservative launcher mode gives stdio MCP the long thresholds' {
    $procs = @(New-Proc -Id 200 -Name 'node.exe' -Cmd 'node.exe C:\srv\node_modules\@modelcontextprotocol\server-memory\dist\index.js')
    $rounds = Invoke-TwoRounds $procs $procs -Start $T0.AddMinutes(30) -WindowMinutes 15 -Conservative
    Assert-Equal 'wait' (Get-Decision $rounds.Second 200).Action 'young MCP waits in conservative mode'
    $cfg = Read-ReaperConfig $ExampleConfig
    $cfg.conservative_launcher_mode = $true
    $first = Invoke-Plan -Procs $procs -Now $T0.AddMinutes(30) -Cfg $cfg
    $second = Invoke-Plan -Procs $procs -Now $T0.AddMinutes(45) -State $first.State -Cfg $cfg
    Assert-Equal 'wait' (Get-Decision $second 200).Action 'config switch has the same effect'
}

Invoke-Test 'PID reuse: parent PID taken by a newer process still means orphan' {
    $procs = @(
        (New-Proc -Id 999 -Parent 4 -Name 'svchost.exe' -Cmd 'svchost.exe -k x' -Created $T0.AddHours(1)),
        (New-Proc -Id 100 -Parent 999 -Name 'claude.exe' -Cmd 'claude.exe -p')
    )
    $plan = Invoke-Plan -Procs $procs -Now $T0.AddHours(3)
    Assert-True ($null -ne (Get-Decision $plan 100)) 'treated as orphan'
}

Invoke-Test 'PID reuse: a process older than the root is not part of its tree' {
    $procs = @(
        (New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p' -Created $T0),
        (New-Proc -Id 101 -Parent 100 -Name 'editor.exe' -Cmd 'editor.exe' -Created $T0.AddHours(-2) -Cpu 500)
    )
    $plan = Invoke-Plan -Procs $procs -Now $T0.AddHours(3)
    $decision = Get-Decision $plan 100
    Assert-Equal 1 @($decision.Tree).Count 'stale child excluded'
}

Invoke-Test 'PID reuse: a baseline from another process with the same PID is ignored' {
    $old = @(New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p' -Created $T0)
    $first = Invoke-Plan -Procs $old -Now $T0.AddHours(3)
    $reused = @(New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p' -Created $T0.AddMinutes(5))
    $second = Invoke-Plan -Procs $reused -Now $T0.AddHours(3).AddMinutes(30) -State $first.State
    $decision = Get-Decision $second 100
    Assert-Equal 'wait' $decision.Action 'new process starts a fresh sample'
    Assert-Equal 'first sample' $decision.Reason 'reason'
}

Invoke-Test 'log text drops prompts and credentials' {
    $cases = @(
        @('claude.exe --model opus -p "summarise the secret plan"', 'secret plan'),
        @('claude.exe --print --model x "do the thing"', 'do the thing'),
        @('agy.exe --prompt=write-a-poem --model y', 'write-a-poem'),
        @('codex.exe -c a=b exec "refactor billing"', 'refactor billing'),
        @('curl -H "Authorization: Bearer abcdef1234567890xyz" https://example.invalid', 'abcdef1234567890xyz'),
        @('node.exe server.js --api-key sk-test-0123456789abcdefABCDEF', '0123456789abcdef'),
        @('node.exe server.js API_KEY=plainvalue123 token: tok-987654321', 'plainvalue123|tok-987654321'),
        @('python.exe app.py --password hunter2hunter2', 'hunter2'),
        @('pwsh.exe -NoProfile -Command "Set-Secret -Value p4ss"', 'p4ss'),
        @('git.exe clone https://x:ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123@example.invalid/r', 'ghp_ABCDEFGHIJKLMNOPQRST')
    )
    foreach ($case in $cases) {
        $clean = Protect-CommandText $case[0]
        Assert-NoMatch $clean $case[1] "redacted: $($case[0])"
    }
    $long = Protect-CommandText ('node.exe ' + ('x' * 500))
    Assert-True ($long.Length -le 243) 'long command lines are cut'
    Assert-Match (Protect-CommandText 'claude.exe --model opus -p "x"') '^claude\.exe --model opus -p <redacted>$' 'flags before the prompt stay readable'
}

Invoke-Test 'decision summaries are redacted too' {
    $procs = @(New-Proc -Id 100 -Name 'claude.exe' -Cmd 'claude.exe -p "private request text"')
    $plan = Invoke-Plan -Procs $procs -Now $T0.AddHours(3)
    Assert-NoMatch (Get-Decision $plan 100).Summary 'private request' 'summary'
}

Invoke-Test 'state survives a write and read round trip' {
    $dir = New-TempDir
    try {
        $plan = Invoke-Plan -Procs (New-ClaudeTree) -Now $T0.AddHours(3)
        $path = Join-Path $dir 'tree-state.json'
        Write-ReaperState $path $plan.State
        $loaded = Read-ReaperState $path
        $second = Invoke-Plan -Procs (New-ClaudeTree) -Now $T0.AddHours(3).AddMinutes(30) -State $loaded
        Assert-Equal 'close' (Get-Decision $second 100).Action 'baseline from disk works'
        Set-Content -LiteralPath $path -Value 'not json' -Encoding UTF8
        $threw = $false
        try { Read-ReaperState $path | Out-Null } catch { $threw = $true }
        Assert-True $threw 'corrupt state throws so the caller can start fresh'
    } finally { Remove-Item -LiteralPath $dir -Recurse -Force }
}

# --- the script itself -------------------------------------------------------------------------------------

function Invoke-ReaperScript([string[]]$Arguments, [string]$LocalAppData) {
    $saved = $env:LOCALAPPDATA
    $ErrorActionPreference = 'Continue'   # stderr of a child must not throw under Windows PowerShell 5.1
    try {
        if ($LocalAppData) { $env:LOCALAPPDATA = $LocalAppData }
        $output = & $ShellPath -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $ReaperScript @Arguments 2>&1
        return [pscustomobject]@{ ExitCode = $LASTEXITCODE; Text = (@($output) -join "`n") }
    } finally { $env:LOCALAPPDATA = $saved }
}

function Write-Snapshot([string]$Path, [datetime]$Now, [double]$ChildCpu) {
    $snapshot = @{
        now = $Now.ToString('yyyy-MM-ddTHH:mm:ss'); current_user = 'alice'; tcp_available = $true
        processes = @(
            @{ ProcessId = 100; ParentProcessId = 999; Name = 'codex.exe'; CommandLine = 'codex.exe exec "private"'
                CreationDate = $T0.ToString('yyyy-MM-ddTHH:mm:ss'); KernelModeTime = 0; UserModeTime = 10000000
                ReadTransferCount = 0; WriteTransferCount = 0; OtherTransferCount = 0; WorkingSetSize = 1048576; Owner = 'alice' },
            @{ ProcessId = 101; ParentProcessId = 100; Name = 'node.exe'; CommandLine = 'node.exe tool.js'
                CreationDate = $T0.AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss'); KernelModeTime = 0; UserModeTime = [long]($ChildCpu * 1e7)
                ReadTransferCount = 0; WriteTransferCount = 0; OtherTransferCount = 0; WorkingSetSize = 1048576; Owner = 'alice' }
        )
        tcp = @(@{ OwningProcess = 4; State = 'Listen'; LocalAddress = '0.0.0.0'; LocalPort = 445; RemoteAddress = '0.0.0.0'; RemotePort = 0 })
    }
    Set-Content -LiteralPath $Path -Value ($snapshot | ConvertTo-Json -Depth 6) -Encoding UTF8
}

Invoke-Test 'dry run over a replayed snapshot: multi-round cycle with an explicit -StateDir' {
    $dir = New-TempDir
    try {
        $stateDir = Join-Path $dir 'state'
        $snap = Join-Path $dir 'snap.json'
        Write-Snapshot $snap $T0.AddHours(3) 1
        $run1 = Invoke-ReaperScript @('-DryRun', '-SnapshotFile', $snap, '-StateDir', $stateDir) (Join-Path $dir 'lad')
        Assert-Equal 0 $run1.ExitCode "run 1 exit code: $($run1.Text)"
        Assert-Match $run1.Text 'WAIT \[first sample\]' 'run 1 samples'
        Assert-True (Test-Path (Join-Path $stateDir 'tree-state.json')) 'state written to the explicit StateDir'
        Write-Snapshot $snap $T0.AddHours(3).AddMinutes(30) 1
        $run2 = Invoke-ReaperScript @('-DryRun', '-SnapshotFile', $snap, '-StateDir', $stateDir) (Join-Path $dir 'lad')
        Assert-Match $run2.Text 'WOULD-CLOSE \[orphaned agent tool tree, idle' "run 2 would close: $($run2.Text)"
        Assert-NoMatch $run2.Text 'private' 'prompt redacted in output'
        Assert-True (@(Get-ChildItem -LiteralPath $stateDir -Filter 'reaper-dryrun-*.log').Count -eq 1) 'dry-run log kept in StateDir'
        Assert-True (-not (Test-Path (Join-Path $dir 'lad'))) 'default data dir untouched'
    } finally { Remove-Item -LiteralPath $dir -Recurse -Force }
}

Invoke-Test 'dry run without -StateDir writes nothing' {
    $dir = New-TempDir
    try {
        $snap = Join-Path $dir 'snap.json'
        Write-Snapshot $snap $T0.AddHours(3) 1
        $lad = Join-Path $dir 'lad'
        $run = Invoke-ReaperScript @('-DryRun', '-SnapshotFile', $snap) $lad
        Assert-Equal 0 $run.ExitCode "exit code: $($run.Text)"
        Assert-True (-not (Test-Path $lad)) 'nothing created under LOCALAPPDATA'
        $refused = Invoke-ReaperScript @('-SnapshotFile', $snap) $lad
        Assert-True ($refused.ExitCode -ne 0) '-SnapshotFile without -DryRun is refused'
        Assert-True (-not (Test-Path $lad)) 'refusal writes nothing either'
    } finally { Remove-Item -LiteralPath $dir -Recurse -Force }
}

Invoke-Test 'live dry run reads the real system and writes nothing' {
    $dir = New-TempDir
    try {
        $lad = Join-Path $dir 'lad'
        $run = Invoke-ReaperScript @('-DryRun') $lad
        Assert-Equal 0 $run.ExitCode "exit code: $($run.Text)"
        Assert-Match $run.Text 'run done: closed=0' 'summary line'
        Assert-True (-not (Test-Path $lad)) 'nothing created under LOCALAPPDATA'
        $stateDir = Join-Path $dir 'state'
        $run = Invoke-ReaperScript @('-DryRun', '-StateDir', $stateDir) $lad
        Assert-Equal 0 $run.ExitCode "exit code with StateDir: $($run.Text)"
        Assert-True (Test-Path (Join-Path $stateDir 'tree-state.json')) 'state file in explicit StateDir'
    } finally { Remove-Item -LiteralPath $dir -Recurse -Force }
} -WindowsOnly

# --- closing real processes ----------------------------------------------------------------------------------

function Start-DummyTree {
    $root = Start-Process -FilePath 'cmd.exe' -ArgumentList '/d', '/c', 'ping -n 60 127.0.0.1 >nul' -WindowStyle Hidden -PassThru
    $deadline = (Get-Date).AddSeconds(10)
    do {
        Start-Sleep -Milliseconds 200
        $all = @(Get-CimInstance Win32_Process)
        $children = @{}
        foreach ($p in $all) {
            $parentId = [int]$p.ParentProcessId
            if (-not $children.ContainsKey($parentId)) { $children[$parentId] = [System.Collections.Generic.List[object]]::new() }
            $children[$parentId].Add($p)
        }
        $rootCim = $all | Where-Object { [int]$_.ProcessId -eq $root.Id } | Select-Object -First 1
        $tree = if ($rootCim) { Get-ProcessTree $rootCim $children } else { @() }
    } while (@($tree).Count -lt 2 -and (Get-Date) -lt $deadline)
    return [pscustomobject]@{ Root = $rootCim; Tree = $tree }
}

Invoke-Test 'Close-ProcessTree closes a windowless tree (polite stage, then forced)' {
    $dummy = Start-DummyTree
    try {
        Assert-True (@($dummy.Tree).Count -ge 2) 'dummy tree has a child'
        $how = Close-ProcessTree $dummy.Root $dummy.Tree -GracefulWaitSeconds 3
        Assert-True ($how -in @('graceful', 'forced')) "closed ($how)"
        $left = @($dummy.Tree | Where-Object { Test-SameProcess $_ })
        Assert-Equal 0 $left.Count 'no process of the tree survives'
    } finally {
        foreach ($node in @($dummy.Tree)) { Stop-Process -Id ([int]$node.ProcessId) -Force -ErrorAction SilentlyContinue }
    }
} -WindowsOnly

Invoke-Test 'Close-ProcessTree refuses a PID that now belongs to another process' {
    $dummy = Start-DummyTree
    try {
        $impostor = [pscustomobject]@{ ProcessId = $dummy.Root.ProcessId; CreationDate = $dummy.Root.CreationDate.AddHours(-1) }
        Assert-Equal 'already-gone' (Close-ProcessTree $impostor @($impostor) -GracefulWaitSeconds 1) 'refused'
        Assert-True (Test-SameProcess $dummy.Root) 'the real process is still running'
    } finally {
        foreach ($node in @($dummy.Tree)) { Stop-Process -Id ([int]$node.ProcessId) -Force -ErrorAction SilentlyContinue }
    }
} -WindowsOnly

# --- scheduled task helper and syntax --------------------------------------------------------------------------

Invoke-Test 'all reaper scripts parse without errors' {
    foreach ($file in @($ReaperScript, $TaskScript, $PSCommandPath)) {
        $tokens = $null; $errors = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$tokens, [ref]$errors)
        Assert-Equal 0 @($errors).Count "parse errors in $(Split-Path -Leaf $file): $($errors -join '; ')"
    }
}

Invoke-Test 'register_scheduled_task.ps1 -Status reports a missing task without changing anything' {
    $name = 'AgentOrphanReaperTest-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
    $ErrorActionPreference = 'Continue'
    $output = & $ShellPath -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $TaskScript -Status -TaskName $name 2>&1
    Assert-Equal 0 $LASTEXITCODE "exit code: $output"
    Assert-Match (@($output) -join "`n") "not installed: $name" 'status text'
} -WindowsOnly

Write-Output ''
Write-Output "reaper tests: $script:Passed passed, $script:Failed failed, $script:Skipped skipped"
if ($script:Failed -gt 0) { exit 1 }
exit 0
