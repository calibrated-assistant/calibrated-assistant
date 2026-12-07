<#
.SYNOPSIS
  Install Othman's Telegram bot on this Windows PC as the PRIMARY host (no account, no cost, Groq only).

.DESCRIPTION
  With this installed this PC is Othman's preferred leader (OTHMAN_LEASE_PREFER=1): while it is on, it answers, runs the
  scheduled tasks and the token-free Mizan exam (/فحص). The box stays as an automatic standby: if this PC is off or asleep,
  the box takes the lease after about a minute, and hands it back when this PC returns. Nothing is answered twice.
  Only Groq is used (GROQ_API_KEY); no Grok Bot or other provider key is read or stored. Use -Standby to make this PC
  a plain standby again instead of the primary.

  What it does (and nothing else):
    1. finds uvx (from your Claude Desktop config, or PATH);
    2. reads GROQ_API_KEY and OTHMAN_SYNC_TOKEN from your Claude Desktop config (mcpServers.othman.env),
       asks only for what is missing, and asks once for the Telegram bot token (input hidden);
    3. stores those secrets encrypted for THIS Windows user only (DPAPI) in %LOCALAPPDATA%\Othman\secrets.xml;
    4. writes a small wrapper that runs the bot and restarts it if it stops;
    5. registers a hidden scheduled task "Othman Bot" that starts at logon and restarts on failure.
  It never prints a secret. Remove everything with:  -Uninstall

.PARAMETER OwnerId
  Your Telegram numeric user id (not a secret). It tells this host who the owner is, so nobody can pair it by /start.
.PARAMETER Standby
  Do not prefer this PC: it only answers when the other host is away (the old behaviour).
.PARAMETER Semantic
  Also install the local embeddings extra (calibrated-assistant[semantic]: fastembed + sqlite-vec, CPU only, about
  190 MB of packages plus a 0.22 GB model on first use) and turn on hybrid search (OTHMAN_SEMANTIC=1).
.PARAMETER Sandbox
  Turn on the isolated Python sandbox (/run, /skill_test). Off unless you pass this (OTHMAN_SANDBOX=1).
.PARAMETER DryRun
  Show the plan and check the inputs; change nothing.
.PARAMETER Uninstall
  Stop and remove the task and the files this installer made.
#>
[CmdletBinding()]
param(
  [string]$OwnerId,
  [string]$Device = 'pc',
  [string]$SyncRepo = 'calibrated-assistant/othman-knowledge',
  [string]$Source = 'https://github.com/calibrated-assistant/calibrated-assistant/archive/refs/heads/main.zip',
  [string]$ConfigPath,
  [string]$InstallDir = (Join-Path $(if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { [IO.Path]::GetTempPath() }) 'Othman'),
  [switch]$Standby,
  [switch]$Semantic,
  [switch]$Sandbox,
  [switch]$DryRun,
  [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$TaskName = 'Othman Bot'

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

# Returns @{ env = @{NAME=value}; command = 'path to uvx or $null' } read from mcpServers.othman. Values are never printed.
function Read-OthmanConfig([string]$file) {
  $out = @{ env = @{}; command = $null }
  if (-not $file -or -not (Test-Path $file)) { return $out }
  try { $j = Get-Content -Raw -Encoding UTF8 $file | ConvertFrom-Json } catch { return $out }
  $srv = $null
  if ($j.mcpServers) { $srv = $j.mcpServers.othman }
  if (-not $srv -and $j.mcpServers) {                       # a differently named entry that runs calibrated-assistant-mcp
    foreach ($p in $j.mcpServers.PSObject.Properties) {
      if (($p.Value.args -join ' ') -match 'calibrated-assistant') { $srv = $p.Value; break }
    }
  }
  if (-not $srv) { return $out }
  if ($srv.command) { $out.command = [string]$srv.command }
  if ($srv.env) { foreach ($p in $srv.env.PSObject.Properties) { if ($p.Value) { $out.env[$p.Name] = [string]$p.Value } } }
  return $out
}

function Find-Uvx([string]$fromConfig) {
  if ($fromConfig -and (Test-Path $fromConfig) -and ((Split-Path -Leaf $fromConfig) -match '^uvx')) { return $fromConfig }
  $g = Get-Command uvx -ErrorAction SilentlyContinue
  if ($g) { return $g.Source }
  foreach ($p in @("$env:USERPROFILE\.local\bin\uvx.exe", "$env:USERPROFILE\.cargo\bin\uvx.exe", "$env:LOCALAPPDATA\Programs\uv\uvx.exe")) { if (Test-Path $p) { return $p } }
  return $null
}

function ConvertTo-Secure([string]$s) { ConvertTo-SecureString -String $s -AsPlainText -Force }
function Ask-Secret([string]$prompt) { Read-Host -Prompt $prompt -AsSecureString }

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
  if (-not $DryRun) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
      Where-Object { $_.CommandLine -like '*Othman*run-bot.ps1*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Remove-Item -Recurse -Force $InstallDir -ErrorAction SilentlyContinue
  }
  Say "Othman bot removed from this PC$(if ($DryRun) { ' (dry run: nothing changed)' })."
  exit 0
}

$Role = $(if ($Standby) { 'standby' } else { 'PRIMARY (preferred leader)' })
Write-Host "`n  Othman: $Role bot on this PC$(if ($DryRun) { '  [DRY RUN, nothing is changed]' })`n"

# ---------------------------------------------------------------- inputs
if (-not $OwnerId) { $OwnerId = Read-Host 'Your Telegram numeric user id' }
if ($OwnerId -notmatch '^\d{5,15}$') { Fail 'OwnerId must be your numeric Telegram user id (digits only).' }

$cfgFile = Get-ClaudeConfigFile
$cfg = Read-OthmanConfig $cfgFile
if ($cfgFile) { Say "Claude config: $cfgFile" } else { Say 'Claude config: not found (I will ask for what I need)' }

$uvx = Find-Uvx $cfg.command
if (-not $uvx) { Fail "uvx was not found. Install uv first (https://docs.astral.sh/uv/getting-started/installation/), then run this again." }
Say "uvx: $uvx"

$secrets = @{}
$groq = $cfg.env['GROQ_API_KEY']
if (-not $groq) { $groq = $env:GROQ_API_KEY }
$sync = $cfg.env['OTHMAN_SYNC_TOKEN']
if (-not $sync) { $sync = $env:OTHMAN_SYNC_TOKEN }
$tg = $env:OTHMAN_TELEGRAM_BOT_TOKEN
if ($DryRun) {
  Say ("GROQ_API_KEY: " + $(if ($groq) { 'found' } else { 'missing (will ask)' }))
  Say ("OTHMAN_SYNC_TOKEN: " + $(if ($sync) { 'found' } else { 'missing (will ask)' }))
  Say ("Telegram bot token: " + $(if ($tg) { 'found in environment' } else { 'will ask once (hidden)' }))
  Say "Would install to $InstallDir, device '$Device', role $Role, owner $OwnerId, sync repo $SyncRepo"
  Say "LLM provider: Groq only (GROQ_API_KEY); nothing else is read"
  Say "Would register scheduled task '$TaskName' (hidden, at logon, restart on failure)"
  exit 0
}
if ($groq) { $secrets.GROQ_API_KEY = ConvertTo-Secure $groq } else { $secrets.GROQ_API_KEY = Ask-Secret 'GROQ_API_KEY (hidden)' }
if ($sync) { $secrets.OTHMAN_SYNC_TOKEN = ConvertTo-Secure $sync } else { $secrets.OTHMAN_SYNC_TOKEN = Ask-Secret 'OTHMAN_SYNC_TOKEN (hidden)' }
if ($tg)   { $secrets.OTHMAN_TELEGRAM_BOT_TOKEN = ConvertTo-Secure $tg } else {
  Say 'The Telegram bot token: BotFather > /mybots > your bot > API Token. Paste it (hidden).'
  $secrets.OTHMAN_TELEGRAM_BOT_TOKEN = Ask-Secret 'Telegram bot token (hidden)'
}
$groq = $null; $sync = $null; $tg = $null

# ---------------------------------------------------------------- files
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$secrets | Export-Clixml -Path (Join-Path $InstallDir 'secrets.xml')          # DPAPI: only this Windows user can read it
$dataDir = Join-Path $InstallDir 'bot-data'
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null

$settings = [ordered]@{
  OTHMAN_OWNER_ID = $OwnerId; OTHMAN_SYNC = 'github'; OTHMAN_SYNC_REPO = $SyncRepo; OTHMAN_SYNC_DEVICE = $Device
  OTHMAN_DATA_DIR = $dataDir; OTHMAN_BOOKS = (Join-Path $dataDir 'books')
  OTHMAN_LEASE_PREFER = $(if ($Standby) { '0' } else { '1' })
}
# keep settings the owner added by hand (OTHMAN_SANDBOX, OTHMAN_SEMANTIC, OTHMAN_EXTRA_SITES, OTHMAN_STRONG_MODEL...)
$oldSettings = Join-Path $InstallDir 'settings.json'
if (Test-Path $oldSettings) {
  try {
    $old = Get-Content -Raw -Encoding UTF8 $oldSettings | ConvertFrom-Json
    foreach ($p in $old.PSObject.Properties) { if (-not $settings.Contains($p.Name)) { $settings[$p.Name] = [string]$p.Value } }
  } catch { }
}
if ($Semantic) { $settings['OTHMAN_SEMANTIC'] = '1' }
if ($Sandbox) { $settings['OTHMAN_SANDBOX'] = '1' }
if ($Semantic -and $Source -notmatch '\[semantic\]') { $Source = "calibrated-assistant[semantic] @ $Source" }
$settings | ConvertTo-Json | Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'settings.json')

$wrapper = @'
# Othman bot (primary on this PC): runs the bot and restarts it if it stops. Written by install-othman-bot.ps1.
$ErrorActionPreference = 'Continue'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
# The scheduled task starts in System32; run from bot-data so relative paths (memory, notes) are writable.
$data = Join-Path $dir 'bot-data'; New-Item -ItemType Directory -Force -Path $data | Out-Null; Set-Location $data
$s = Get-Content -Raw -Encoding UTF8 (Join-Path $dir 'settings.json') | ConvertFrom-Json
$cfg = Get-Content -Raw -Encoding UTF8 (Join-Path $dir 'install.json') | ConvertFrom-Json
foreach ($p in $s.PSObject.Properties) { Set-Item -Path ("Env:" + $p.Name) -Value ([string]$p.Value) }
$sec = Import-Clixml (Join-Path $dir 'secrets.xml')
foreach ($k in $sec.Keys) {
  $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec[$k])
  try { Set-Item -Path ("Env:" + $k) -Value ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($b)) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}
$env:PYTHONUTF8 = '1'
$refresh = $true
while ($true) {
  $uargs = @('--python', '3.12')
  if ($refresh) { $uargs += '--refresh' }
  $uargs += @('--from', $cfg.source, 'calibrated-assistant', 'telegram')
  $out = Join-Path $dir 'bot.out.log'; $err = Join-Path $dir 'bot.err.log'
  foreach ($f in @($out, $err)) { if (Test-Path $f) { Move-Item -Force $f ($f + '.old') } }
  $t0 = Get-Date
  $p = Start-Process -FilePath $cfg.uvx -ArgumentList $uargs -WindowStyle Hidden -PassThru -Wait `
        -RedirectStandardOutput $out -RedirectStandardError $err
  $ranFor = ((Get-Date) - $t0).TotalSeconds
  $refresh = ($ranFor -gt 60)          # it was healthy for a while: next start picks up updates; a quick failure reuses the cache
  Start-Sleep -Seconds $(if ($ranFor -gt 60) { 5 } else { 30 })
}
'@
Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'run-bot.ps1') -Value $wrapper
@{ uvx = $uvx; source = $Source } | ConvertTo-Json | Set-Content -Encoding UTF8 -Path (Join-Path $InstallDir 'install.json')

# ---------------------------------------------------------------- scheduled task
$script = Join-Path $InstallDir 'run-bot.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -Hidden `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $set -Principal $principal `
  -Description "Othman Telegram bot: this PC (preferred leader unless installed with -Standby; no duplicate replies)" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Say "Done. 'Othman Bot' starts at every logon, hidden, and restarts itself."
Say "Logs: $InstallDir\bot.err.log   |   Remove: re-run with -Uninstall"
Say "Check (about a minute after it starts): in Telegram send  /status  to Othman."
Say $(if ($Standby) { "It should say 'device: $Device' and role standby or leader." } else { "It should say 'device: $Device', 'role: leader' and 'preferred host: yes'. The box then stays as standby." })
Say "Logs: $InstallDir\bot.err.log (look for 'now the leader')"
