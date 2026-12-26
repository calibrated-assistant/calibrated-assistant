<#
.SYNOPSIS
  Answer Mizan's daily pool every day from this Windows PC, as calibrated-assistant 1.2 (the owner approved this).

.DESCRIPTION
  THIS WRITES TO A LIVE PUBLIC LEDGER. Answers are public and permanent. The owner approved daily pool answers in
  writing on 14 Dec 2026, for agent_version 1.2 only.

  What it does (and nothing else):
    1. finds uv / uvx (from your Claude Desktop config, or PATH);
    2. downloads ONE fixed copy of the code (default: main) and refuses unless it says __version__ = "1.2"
       and has scripts\mizan_daily.py, so later changes on main never run unseen;
    3. checks that the existing Mizan key file is on this PC (~\.config\calibrated-assistant\mizan_key).
       It never issues a new key and never prints the key;
    4. reuses the Groq key (and the Telegram token, for the one-line alert) the bot installer saved (DPAPI, this
       Windows user only), or reads the Groq key from your Claude Desktop config, or asks once (input hidden);
    5. writes a small wrapper and registers the task "Othman Mizan Daily" that runs scripts\mizan_daily.py every hour
       from -FirstHour to -LastHour Jerusalem time (the trigger times are converted to this PC's clock zone).

  When to send is decided INSIDE scripts\mizan_daily.py in Asia/Jerusalem time, never from this PC's zone:
  send_at = 10:00 Jerusalem, or 2 hours before the earliest open question that closes before 12:00 Jerusalem.
  Earlier hourly runs only log "WAIT". After the server accepts the answers a per-day marker stops later runs, and a
  question that is closed (or closes within 10 minutes) is never sent. Every send attempt is logged with the server's
  HTTP status, agent_id and response (key-like values redacted). If the server rejects an answer, or nothing was sent
  by 13:00 Jerusalem, ONE line goes to the owner on Telegram (direct Bot API call; the Telegram bot stays off).

  Turn it off for a day or for good without uninstalling: create the file
    %LOCALAPPDATA%\Othman\mizan-daily\STOP
  and the run does nothing (delete the file to resume). Remove everything with -Uninstall.
  Prove the task works without sending: create %LOCALAPPDATA%\Othman\mizan-daily\DRYRUN-ONCE and start the task;
  that run does a "check" and a dry run (nothing is sent) and deletes the file.

.PARAMETER FirstHour
  First hourly run, Jerusalem time (0-23). Default 9.
.PARAMETER LastHour
  Last hourly run, Jerusalem time (0-23). Default 13 (the "nothing sent by 13:00" alert needs a run at 13:00).
.PARAMETER LogonMode
  Interactive (default): runs only while this user is logged on. S4U: "run whether the user is logged on or not"
  without storing a password; registering it needs an elevated PowerShell (Run as administrator). With S4U the
  secrets are also stored with machine-scope DPAPI (file readable by this user and SYSTEM only), because an S4U
  logon cannot open this user's DPAPI secrets.
.PARAMETER ExpectedVersion
  The agent_version the owner approved. The run refuses any other. Default 1.2.
.PARAMETER RunNow
  Also start one run right after installing (it still only sends at or after send_at).
.PARAMETER DryRun
  Show the plan and check the inputs; change nothing and send nothing.
.PARAMETER Uninstall
  Remove the task and the files this installer made (the Mizan key file is left alone).
#>
[CmdletBinding()]
param(
  [ValidateRange(0,23)][int]$FirstHour = 9,
  [ValidateRange(0,23)][int]$LastHour = 13,
  [ValidateSet('Interactive','S4U')][string]$LogonMode = 'Interactive',
  [string]$ExpectedVersion = '1.2',
  [string]$Source = 'https://github.com/calibrated-assistant/calibrated-assistant/archive/refs/heads/main.zip',
  [string]$ConfigPath,
  [string]$InstallDir = (Join-Path $(if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { [IO.Path]::GetTempPath() }) 'Othman\mizan-daily'),
  [switch]$RunNow,
  [switch]$DryRun,
  [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$TaskName = 'Othman Mizan Daily'
$ApprovalRef = "owner written approval 2026-12-14 (Claude Duet chat): daily Mizan pool answers as agent_version $ExpectedVersion"
$KeyFile = Join-Path $HOME '.config\calibrated-assistant\mizan_key'
$SecretNames = @('GROQ_API_KEY', 'OTHMAN_TELEGRAM_BOT_TOKEN')

function Say($m)  { Write-Host "  $m" }
function Fail($m) { Write-Host "`n  X $m" -ForegroundColor Red; exit 1 }

function Get-ClaudeConfigFile {
  if ($ConfigPath) { return $ConfigPath }
  $c = @()
  if ($env:APPDATA) { $c += (Join-Path $env:APPDATA 'Claude\claude_desktop_config.json') }
  if ($env:LOCALAPPDATA) {
    $c += @(Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA 'Packages\Claude_*\LocalCache\Roaming\Claude\claude_desktop_config.json') -ErrorAction SilentlyContinue | ForEach-Object FullName)
  }
  return ($c | Where-Object { Test-Path $_ } | Select-Object -First 1)
}

# Returns @{ env = @{NAME=value}; command = 'path or $null' } from mcpServers.othman. Values are never printed.
function Read-OthmanConfig([string]$file) {
  $out = @{ env = @{}; command = $null }
  if (-not $file -or -not (Test-Path $file)) { return $out }
  try { $j = Get-Content -Raw -Encoding UTF8 $file | ConvertFrom-Json } catch { return $out }
  $srv = $null
  if ($j.mcpServers) { $srv = $j.mcpServers.othman }
  if (-not $srv -and $j.mcpServers) {
    foreach ($p in $j.mcpServers.PSObject.Properties) {
      if (($p.Value.args -join ' ') -match 'calibrated-assistant') { $srv = $p.Value; break }
    }
  }
  if (-not $srv) { return $out }
  if ($srv.command) { $out.command = [string]$srv.command }
  if ($srv.env) { foreach ($p in $srv.env.PSObject.Properties) { if ($p.Value) { $out.env[$p.Name] = [string]$p.Value } } }
  return $out
}

function Find-Uv([string]$fromConfig) {
  $cands = @()
  if ($fromConfig -and (Test-Path $fromConfig)) { $cands += (Join-Path (Split-Path -Parent $fromConfig) 'uv.exe') }
  $g = Get-Command uv -ErrorAction SilentlyContinue
  if ($g) { $cands += $g.Source }
  $cands += @("$env:USERPROFILE\.local\bin\uv.exe", "$env:USERPROFILE\.cargo\bin\uv.exe", "$env:LOCALAPPDATA\Programs\uv\uv.exe")
  return ($cands | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1)
}

# The PC-clock times of FirstHour..LastHour Jerusalem on the next Jerusalem day (DST-correct for that day).
# The script itself decides in Jerusalem time, so a run that drifts by an hour around a DST change only logs WAIT.
function Get-TriggerTimes {
  $tzJ = [TimeZoneInfo]::FindSystemTimeZoneById('Israel Standard Time')
  $jNow = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $tzJ)
  $d = $jNow.Date.AddDays(1)
  $out = @()
  for ($h = $FirstHour; $h -le $LastHour; $h++) {
    $j = New-Object DateTime ($d.Year, $d.Month, $d.Day, $h, 0, 0, [DateTimeKind]::Unspecified)
    $out += [TimeZoneInfo]::ConvertTimeToUtc($j, $tzJ).ToLocalTime()
  }
  return $out
}

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
  if (-not $DryRun) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $InstallDir -ErrorAction SilentlyContinue
  }
  Say "Daily Mizan answers removed from this PC$(if ($DryRun) { ' (dry run: nothing changed)' }). The Mizan key file was left alone."
  exit 0
}

Write-Host "`n  Othman: daily Mizan pool answers as $ExpectedVersion$(if ($DryRun) { '  [DRY RUN, nothing is changed or sent]' })`n"
if ($LastHour -lt $FirstHour) { Fail 'LastHour must be at or after FirstHour.' }

# ---------------------------------------------------------------- inputs
$cfgFile = Get-ClaudeConfigFile
$cfg = Read-OthmanConfig $cfgFile
$uv = Find-Uv $cfg.command
if (-not $uv) { Fail "uv was not found. Install uv first (https://docs.astral.sh/uv/getting-started/installation/), then run this again." }
Say "uv: $uv"

if (-not (Test-Path $KeyFile)) {
  Fail "The Mizan key file is not on this PC ($KeyFile). Copy the existing key file here from the machine that sent the 1.1 answers. Do NOT issue a new key."
}
Say 'Mizan key file: found (not read, not shown)'

$botSecrets = Join-Path (Split-Path -Parent $InstallDir) 'secrets.xml'
$groqFrom = $(if (Test-Path $botSecrets) { 'bot installer (encrypted)' } elseif ($cfg.env['GROQ_API_KEY'] -or $env:GROQ_API_KEY) { 'Claude config' } else { 'will ask' })
Say "GROQ_API_KEY: $groqFrom"
Say "Telegram alert token: $(if (Test-Path $botSecrets) { 'bot installer (encrypted), if present there' } else { 'none (alerts off)' })"
$times = Get-TriggerTimes
$tzName = [TimeZoneInfo]::Local.Id
Say "Runs: every hour $('{0:00}' -f $FirstHour):00-$('{0:00}' -f $LastHour):00 Jerusalem = $((($times | ForEach-Object { $_.ToString('HH:mm') }) -join ', ')) on this PC ($tzName)"
Say "Send time: decided in the script (10:00 Jerusalem, or 2 h before an open question that closes before 12:00); once a day"
Say "Task '$TaskName': logon $LogonMode, wake the PC, run after a missed start, on battery too"
if ($LogonMode -eq 'S4U') {
  $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if (-not $admin) { Fail 'LogonMode S4U needs an elevated PowerShell (Run as administrator). Nothing was changed.' }
}
Say "Code: one fixed copy of $Source, must be version $ExpectedVersion"

if ($DryRun) { Say "`n  Dry run: nothing was changed and nothing was sent."; exit 0 }

# ---------------------------------------------------------------- code copy (fixed)
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$zip = Join-Path $InstallDir 'code.zip'; $codeDir = Join-Path $InstallDir 'code'
Remove-Item -Recurse -Force $codeDir -ErrorAction SilentlyContinue
Invoke-WebRequest -UseBasicParsing -Uri $Source -OutFile $zip
Expand-Archive -Path $zip -DestinationPath $codeDir -Force
Remove-Item -Force $zip
$root = Get-ChildItem -Directory $codeDir | Select-Object -First 1
$init = Join-Path $root.FullName 'src\calibrated_assistant\__init__.py'
if (-not (Test-Path $init) -or -not (Select-String -Path $init -SimpleMatch "__version__ = `"$ExpectedVersion`"" -Quiet)) {
  Remove-Item -Recurse -Force $codeDir -ErrorAction SilentlyContinue
  Fail "The downloaded code is not version $ExpectedVersion (has the 1.2 change been merged into main yet?). Nothing was installed."
}
if (-not (Test-Path (Join-Path $root.FullName 'scripts\mizan_daily.py'))) {
  Remove-Item -Recurse -Force $codeDir -ErrorAction SilentlyContinue
  Fail "The downloaded code has no scripts\mizan_daily.py (is the hourly-run change merged yet?). Nothing was installed."
}
Say "Code copy: version $ExpectedVersion OK"

# ---------------------------------------------------------------- secrets (DPAPI)
$secFile = Join-Path $InstallDir 'secrets.xml'
if (Test-Path $botSecrets) {
  Copy-Item -Force $botSecrets $secFile
} else {
  $groq = $cfg.env['GROQ_API_KEY']; if (-not $groq) { $groq = $env:GROQ_API_KEY }
  $s = @{}
  if ($groq) { $s.GROQ_API_KEY = ConvertTo-SecureString -String $groq -AsPlainText -Force }
  else { $s.GROQ_API_KEY = Read-Host -Prompt 'GROQ_API_KEY (hidden)' -AsSecureString }
  $s | Export-Clixml -Path $secFile
}
$machFile = Join-Path $InstallDir 'secrets.machine.dat'
if ($LogonMode -eq 'S4U') {
  # An S4U logon cannot open user-scope DPAPI; store the same secrets with machine scope, readable by this user and SYSTEM only.
  Add-Type -AssemblyName System.Security
  $s = Import-Clixml $secFile; $plain = @{}
  foreach ($k in $SecretNames) {
    if (-not $s[$k]) { continue }
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s[$k])
    try { $plain[$k] = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
  }
  $bytes = [Text.Encoding]::UTF8.GetBytes(($plain | ConvertTo-Json -Compress)); $plain = $null
  $enc = [Security.Cryptography.ProtectedData]::Protect($bytes, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
  [Array]::Clear($bytes, 0, $bytes.Length)
  [IO.File]::WriteAllBytes($machFile, $enc)
  icacls $machFile /inheritance:r /grant:r "$($env:USERDOMAIN)\$($env:USERNAME):F" "*S-1-5-18:F" | Out-Null
} else {
  Remove-Item -Force $machFile -ErrorAction SilentlyContinue
}

# ---------------------------------------------------------------- wrapper
@{ uv = $uv; code = $root.FullName; version = $ExpectedVersion; approval_ref = $ApprovalRef } |
  ConvertTo-Json | Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'install.json')
$wrapper = @'
# Othman: one hourly Mizan pool check (scripts\mizan_daily.py decides when to send). Written by install-mizan-daily.ps1.
# Never prints a secret.
$ErrorActionPreference = 'Continue'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$log = Join-Path $dir 'mizan-daily.log'
function Log($m) { Add-Content -Encoding UTF8 -Path $log -Value ("{0} wrapper: {1}" -f (Get-Date -Format o), $m) }
if (Test-Path (Join-Path $dir 'STOP')) { Log 'STOP file present: nothing sent'; exit 0 }
$cfg = Get-Content -Raw -Encoding UTF8 (Join-Path $dir 'install.json') | ConvertFrom-Json
$init = Join-Path $cfg.code 'src\calibrated_assistant\__init__.py'
if (-not (Select-String -Path $init -SimpleMatch ('__version__ = "' + $cfg.version + '"') -Quiet)) { Log 'code copy is not the approved version: nothing sent'; exit 2 }
$names = @('GROQ_API_KEY', 'OTHMAN_TELEGRAM_BOT_TOKEN')
$loaded = $false
try {
  $sec = Import-Clixml (Join-Path $dir 'secrets.xml')
  foreach ($k in $names) {
    if (-not $sec[$k]) { continue }
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec[$k])
    try { Set-Item -Path ("Env:" + $k) -Value ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($b)) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
  }
  $loaded = [bool]$env:GROQ_API_KEY
} catch { Log ('user-scope secrets not readable in this logon (' + $_.Exception.GetType().Name + ')') }
$mach = Join-Path $dir 'secrets.machine.dat'
if (-not $loaded -and (Test-Path $mach)) {
  try {
    Add-Type -AssemblyName System.Security
    $raw = [Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($mach), $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
    $j = [Text.Encoding]::UTF8.GetString($raw) | ConvertFrom-Json; [Array]::Clear($raw, 0, $raw.Length)
    foreach ($k in $names) { if ($j.$k) { Set-Item -Path ("Env:" + $k) -Value $j.$k } }
    $j = $null; $loaded = [bool]$env:GROQ_API_KEY
    if ($loaded) { Log 'secrets loaded (machine scope)' }
  } catch { Log ('machine-scope secrets not readable (' + $_.Exception.GetType().Name + ')') }
}
if (-not $loaded) { Log 'GROQ_API_KEY not available in this logon' }
$data = Join-Path $dir 'data'; New-Item -ItemType Directory -Force -Path $data | Out-Null; Set-Location $data
$env:PYTHONUTF8 = '1'
$script = Join-Path $cfg.code 'scripts\mizan_daily.py'
$common = @('run', '--no-project', '--python', '3.12', '--with', $cfg.code, '--with', 'tzdata', 'python', $script)
$once = Join-Path $dir 'DRYRUN-ONCE'
if (Test-Path $once) {
  Remove-Item -Force $once
  Log ('DRYRUN-ONCE: check + dry run under this logon (' + (whoami) + '), nothing is sent')
  $null = & $cfg.uv @common check --state-dir $dir 2>&1
  Log "check exit $LASTEXITCODE"
  $null = & $cfg.uv @common run --dry-run --state-dir $dir 2>&1
  Log "dry run exit $LASTEXITCODE"
  exit 0
}
$env:CALIBRATED_ASSISTANT_ALLOW_LEDGER = 'I-HAVE-THE-OWNERS-WRITTEN-APPROVAL'   # this process only
$out = & $cfg.uv @common run --state-dir $dir --execute --approval-ref $cfg.approval_ref 2>&1
$code = $LASTEXITCODE
if ($code -ne 0) { $out | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } | Select-Object -Last 5 | ForEach-Object { Log ('stderr: ' + ([string]$_ -replace 'mzk_[A-Za-z0-9._~+/-]+=*', '[redacted]')) } }
Log "run end, exit $code"
exit $code
'@
Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'run-mizan-daily.ps1') -Value $wrapper

# ---------------------------------------------------------------- scheduled task
$script = Join-Path $InstallDir 'run-mizan-daily.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$triggers = @($times | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ })
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -WakeToRun -Hidden `
        -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType $LogonMode -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $set -Principal $principal `
  -Description 'Othman answers the Mizan daily pool once a day (owner approved, 14 Dec 2026); hourly runs, the script decides the send time in Jerusalem time. STOP file in this folder pauses it.' -Force | Out-Null
Say "Task '$TaskName' registered: hourly $((($times | ForEach-Object { $_.ToString('HH:mm') }) -join ', ')) PC time, logon $LogonMode."
Say "Log: $(Join-Path $InstallDir 'mizan-daily.log')   Answers and server responses: $(Join-Path $InstallDir 'runs')"
if ($RunNow) { Start-ScheduledTask -TaskName $TaskName; Say 'One run started now (it sends only at or after send_at).' }
