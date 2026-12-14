<#
.SYNOPSIS
  Answer Mizan's daily pool every day from this Windows PC, as calibrated-assistant 1.2 (the owner approved this).

.DESCRIPTION
  THIS WRITES TO A LIVE PUBLIC LEDGER. Answers are public and permanent. The owner approved daily pool answers in
  writing on 14 Dec 2026, for agent_version 1.2 only.

  What it does (and nothing else):
    1. finds uv / uvx (from your Claude Desktop config, or PATH);
    2. downloads ONE fixed copy of the code (default: main) and refuses unless it says __version__ = "1.2",
       so nothing is ever sent before the 1.2 change is merged, and later changes on main never run unseen;
    3. checks that the existing Mizan key file is on this PC (~\.config\calibrated-assistant\mizan_key).
       It never issues a new key and never prints the key;
    4. reuses the Groq key the bot installer saved (DPAPI, this Windows user only) or reads it from your
       Claude Desktop config, or asks once (input hidden). Groq only; no paid service;
    5. writes a small wrapper and registers a hidden scheduled task "Othman Mizan Daily" that runs
       scripts\register_and_check.py submit-pool once a day at -Time (Jerusalem time on this PC).
  The pool opens at 00:00 GMT+2 and its first question closes at 18:00, so the default is 16:00. A second answer to a
  question already on file is refused by Mizan (409) and never retried, so a repeat run cannot double-answer.

  Turn it off for a day or for good without uninstalling: create the file
    %LOCALAPPDATA%\Othman\mizan-daily\STOP
  and the run does nothing (delete the file to resume). Remove everything with -Uninstall.

.PARAMETER Time
  Daily run time, HH:mm, local time of this PC. Default 16:00.
.PARAMETER ExpectedVersion
  The agent_version the owner approved. The run refuses any other. Default 1.2.
.PARAMETER RunNow
  Also start one run right after installing.
.PARAMETER DryRun
  Show the plan and check the inputs; change nothing and send nothing.
.PARAMETER Uninstall
  Remove the task and the files this installer made (the Mizan key file is left alone).
#>
[CmdletBinding()]
param(
  [string]$Time = '16:00',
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
if ($Time -notmatch '^([01]\d|2[0-3]):[0-5]\d$') { Fail 'Time must be HH:mm, for example 16:00.' }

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
Say "Schedule: every day at $Time (task '$TaskName'), once per day, hidden"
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
Say "Code copy: version $ExpectedVersion OK"

# ---------------------------------------------------------------- secrets (DPAPI, this user only)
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

# ---------------------------------------------------------------- wrapper
@{ uv = $uv; code = $root.FullName; version = $ExpectedVersion; approval_ref = $ApprovalRef } |
  ConvertTo-Json | Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'install.json')
$wrapper = @'
# Othman: one daily Mizan pool run (submit-pool). Written by install-mizan-daily.ps1. Never prints a secret.
$ErrorActionPreference = 'Continue'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$log = Join-Path $dir 'mizan-daily.log'
function Log($m) { Add-Content -Encoding UTF8 -Path $log -Value ("{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $m) }
if (Test-Path (Join-Path $dir 'STOP')) { Log 'STOP file present: nothing sent'; exit 0 }
$cfg = Get-Content -Raw -Encoding UTF8 (Join-Path $dir 'install.json') | ConvertFrom-Json
$init = Join-Path $cfg.code 'src\calibrated_assistant\__init__.py'
if (-not (Select-String -Path $init -SimpleMatch ('__version__ = "' + $cfg.version + '"') -Quiet)) { Log 'code copy is not the approved version: nothing sent'; exit 2 }
$sec = Import-Clixml (Join-Path $dir 'secrets.xml')
foreach ($k in @('GROQ_API_KEY')) {
  if (-not $sec[$k]) { continue }
  $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec[$k])
  try { Set-Item -Path ("Env:" + $k) -Value ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($b)) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}
$data = Join-Path $dir 'data'; New-Item -ItemType Directory -Force -Path $data | Out-Null; Set-Location $data
$env:PYTHONUTF8 = '1'
$env:CALIBRATED_ASSISTANT_ALLOW_LEDGER = 'I-HAVE-THE-OWNERS-WRITTEN-APPROVAL'   # this process only
$script = Join-Path $cfg.code 'scripts\register_and_check.py'
Log 'run start'
$out = & $cfg.uv run --no-project --python 3.12 --with $cfg.code python $script submit-pool --execute --approval-ref $cfg.approval_ref 2>&1
$code = $LASTEXITCODE
$out | ForEach-Object { Log ([string]$_) }
Log "run end, exit $code"
exit $code
'@
Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'run-mizan-daily.ps1') -Value $wrapper

# ---------------------------------------------------------------- scheduled task
$script = Join-Path $InstallDir 'run-mizan-daily.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -Hidden `
        -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $set -Principal $principal `
  -Description 'Othman answers the Mizan daily pool once a day (owner approved, 14 Dec 2026). STOP file in this folder pauses it.' -Force | Out-Null
Say "Task '$TaskName' registered: every day at $Time."
Say "Log: $(Join-Path $InstallDir 'mizan-daily.log')   Answers and fetched data: $(Join-Path $InstallDir 'data\runs')"
if ($RunNow) { Start-ScheduledTask -TaskName $TaskName; Say 'First run started now.' }
