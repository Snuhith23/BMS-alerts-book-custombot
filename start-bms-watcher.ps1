<#
.SYNOPSIS
  Launches, tests, checks, or stops the BookMyShow show watcher (watch-bms.py).
  Also provides shortcuts to trigger the seat-booking bot (book-seats.py).

.USAGE — Watcher
  .\start-bms-watcher.ps1                 # start watcher in background
  .\start-bms-watcher.ps1 -DryRun         # one poll, no alerts, no state save
  .\start-bms-watcher.ps1 -TestNotify     # test all notification channels
  .\start-bms-watcher.ps1 -TestDiscord    # test Discord only
  .\start-bms-watcher.ps1 -TestNtfy       # test ntfy only
  .\start-bms-watcher.ps1 -Status         # check if watcher is running
  .\start-bms-watcher.ps1 -Stop           # stop the running watcher
  .\start-bms-watcher.ps1 -Config "other.config.json"

.USAGE — Seat Booking Bot
  .\start-bms-watcher.ps1 -Book -Date 20261217 -Theatre ALUC
      # auto-select 4 GOLD seats for Dec 17 at ALUC (session auto-detected)
  .\start-bms-watcher.ps1 -Book -Date 20261217 -Theatre ALUC -SeatIds "M17,M18,M19,M20"
      # book specific seats M17-M20
  .\start-bms-watcher.ps1 -Book -Date 20261217 -Theatre PRHN -SessionId ET00523252
      # book specific session at Prasads
  .\start-bms-watcher.ps1 -Book -Date 20261217 -Theatre ALUC -Seats 6 -Zone GOLD
      # book 6 Gold seats
  .\start-bms-watcher.ps1 -Book -Date 20261217 -Theatre ALUC -DryRun
      # navigate to seat layout but DON'T click (safe preview)
  .\start-bms-watcher.ps1 -ListSessions -Date 20261217 -Theatre ALUC
      # list available sessions without booking
  .\start-bms-watcher.ps1 -Book -Date 20261217 -Theatre ALUC -Visible
      # book with browser window visible on screen
#>
param(
    [string]$Requirements = "requirements.json",
    [string]$Preferences = "preferences.json",
    [string]$Config = "",
    [switch]$DryRun,
    [switch]$NoBook,
    [switch]$ResetBookings,
    [switch]$Setup,
    [switch]$SetupWeb,
    [switch]$Dashboard,
    [int]$Port = 8765,
    [switch]$TestNotify,
    [switch]$TestDiscord,
    [switch]$TestNtfy,
    [switch]$Status,
    [switch]$Stop,

    # ── Seat booking bot params ────────────────────────────────────────────────
    [switch]$Book,            # Launch the seat booking bot
    [switch]$ListSessions,    # List available sessions for a date (read-only)
    [string]$Date,            # YYYYMMDD (required for -Book and -ListSessions)
    [string]$Theatre,         # ALUC or PRHN
    [string]$WatchId,         # watch-id from config (alternative to -Theatre)
    [string]$SessionId,       # BMS session/event code (e.g. ET00523252)
    [int]$Seats = 0,          # Number of seats to auto-select (0 = use config default)
    [string]$SeatIds,         # Specific seats, e.g. "M17,M18,M19,M20"
    [string]$Zone,            # Zone override, e.g. GOLD or PLATINUM
    [switch]$Visible,         # Show browser window on screen
    [switch]$NoNotify         # Skip Discord/ntfy notification
)

$ScriptDir = $PSScriptRoot
$Python = "python"

# -- Setup Wizard / Web UI mode (works even before configs exist) --------------
if ($Setup) {
    Push-Location $ScriptDir
    & $Python (Join-Path $ScriptDir "setup.py")
    Pop-Location
    return
}
if ($SetupWeb) {
    Push-Location $ScriptDir
    & $Python (Join-Path $ScriptDir "setup.py") --web
    Pop-Location
    return
}
if ($Dashboard) {
    Push-Location $ScriptDir
    & $Python (Join-Path $ScriptDir "dashboard.py") --port $Port
    Pop-Location
    return
}

$UseLegacy = [bool]$Config
$ReqFile = if ($UseLegacy) { $Config } else { $Requirements }
$ConfigPath = if ([System.IO.Path]::IsPathRooted($ReqFile)) { $ReqFile } else { Join-Path $ScriptDir $ReqFile }
if (-not (Test-Path $ConfigPath)) {
    Write-Error "Requirements/Config file not found: $ConfigPath"
    exit 1
}
$PrefPath = if ([System.IO.Path]::IsPathRooted($Preferences)) { $Preferences } else { Join-Path $ScriptDir $Preferences }

$Cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$PrefCfg = if (Test-Path $PrefPath) { Get-Content $PrefPath -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
$LogRel = if ($Cfg.watcher -and $Cfg.watcher.logFile) { $Cfg.watcher.logFile } elseif ($Cfg.logFile) { $Cfg.logFile } else { ".\logs\bms.log" }
$LogFile = if ([System.IO.Path]::IsPathRooted($LogRel)) { $LogRel } else { Join-Path $ScriptDir $LogRel }
$PidFile = Join-Path $ScriptDir ".state\watcher.pid"
$WatcherPy = Join-Path $ScriptDir "watch-bms.py"
$Python = "python"

$BaseCfgArgs = if ($UseLegacy) {
    @("--config", $Config)
} else {
    @("--requirements", $Requirements, "--preferences", $Preferences)
}

# -- Stop mode -----------------------------------------------------------------
if ($Stop) {
    if (Test-Path $PidFile) {
        $pidVal = (Get-Content $PidFile -Raw).Trim()
        if ($pidVal -match '^\d+$') {
            $proc = Get-Process -Id ([int]$pidVal) -ErrorAction SilentlyContinue
            if ($proc) {
                # /T kills the entire process tree (python + child chromium)
                & taskkill /PID $pidVal /T /F | Out-Null
                Write-Host "Stopped watcher process tree (PID $pidVal)" -ForegroundColor Yellow
            } else {
                Write-Host "Process $pidVal was not running (cleaned up stale PID file)." -ForegroundColor Gray
            }
        }
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    } else {
        Write-Host "No PID file found - watcher is not running." -ForegroundColor Gray
    }
    return
}

# -- Status mode ---------------------------------------------------------------
if ($Status) {
    if (Test-Path $PidFile) {
        $pidVal = (Get-Content $PidFile -Raw).Trim()
        $proc = if ($pidVal -match '^\d+$') { Get-Process -Id ([int]$pidVal) -ErrorAction SilentlyContinue } else { $null }
        if ($proc) {
            Write-Host "Watcher is RUNNING (PID $pidVal)" -ForegroundColor Green
        } else {
            Write-Host "Watcher is NOT running (stale PID $pidVal)" -ForegroundColor Yellow
        }
    } else {
        Write-Host "Watcher is NOT running." -ForegroundColor Gray
    }
    if (Test-Path $LogFile) {
        Write-Host "`nLast 10 log lines ($LogFile):" -ForegroundColor Cyan
        Get-Content $LogFile -Tail 10
    }
    return
}

# -- TestNotify / TestDiscord / TestNtfy mode ----------------------------------
if ($TestNotify) {
    Push-Location $ScriptDir
    & $Python $WatcherPy @BaseCfgArgs --test-notify
    Pop-Location
    return
}

if ($TestDiscord) {
    Push-Location $ScriptDir
    & $Python $WatcherPy @BaseCfgArgs --test-discord
    Pop-Location
    return
}

if ($TestNtfy) {
    Push-Location $ScriptDir
    & $Python $WatcherPy @BaseCfgArgs --test-ntfy
    Pop-Location
    return
}

# -- DryRun mode ---------------------------------------------------------------
if ($DryRun -and -not $Book -and -not $ListSessions) {
    Push-Location $ScriptDir
    & $Python $WatcherPy @BaseCfgArgs --dry-run
    Pop-Location
    return
}

# -- ListSessions mode (book-seats.py --list) ----------------------------------
if ($ListSessions) {
    if (-not $Date) { Write-Error "Provide -Date YYYYMMDD with -ListSessions."; exit 1 }
    $BookPy = Join-Path $ScriptDir "book-seats.py"
    $bookArgs = @($BookPy) + $BaseCfgArgs + @("--list", "--date", $Date)
    if ($Theatre)   { $bookArgs += @("--theatre", $Theatre) }
    if ($WatchId)   { $bookArgs += @("--watch-id", $WatchId) }
    Push-Location $ScriptDir
    & $Python @bookArgs
    Pop-Location
    return
}

# -- Book mode (book-seats.py) -------------------------------------------------
if ($Book) {
    if (-not $Date) { Write-Error "Provide -Date YYYYMMDD with -Book."; exit 1 }
    if (-not $Theatre -and -not $WatchId) {
        Write-Error "Provide -Theatre (ALUC or PRHN) or -WatchId with -Book."
        exit 1
    }
    $BookPy = Join-Path $ScriptDir "book-seats.py"
    $bookArgs = @($BookPy) + $BaseCfgArgs + @("--date", $Date)
    if ($Theatre)   { $bookArgs += @("--theatre", $Theatre) }
    if ($WatchId)   { $bookArgs += @("--watch-id", $WatchId) }
    if ($SessionId) { $bookArgs += @("--session-id", $SessionId) }
    if ($SeatIds)   { $bookArgs += @("--seat-ids", $SeatIds) }
    if ($Seats -gt 0) { $bookArgs += @("--seats", "$Seats") }
    if ($Zone)      { $bookArgs += @("--zone", $Zone) }
    if ($DryRun)    { $bookArgs += "--dry-run" }
    if ($Visible)   { $bookArgs += "--visible" }
    if ($NoNotify)  { $bookArgs += "--no-notify" }

    $DisplayTheatre = if ($Theatre) { $Theatre } else { $WatchId }
    $DisplayZone = if ($Zone) { $Zone } else { "GOLD" }
    Write-Host "Launching seat booking bot..." -ForegroundColor Cyan
    Write-Host "Date    : $Date" -ForegroundColor Cyan
    Write-Host "Theatre : $DisplayTheatre" -ForegroundColor Cyan
    if ($SeatIds) { Write-Host "Seats   : $SeatIds" -ForegroundColor Cyan }
    elseif ($Seats -gt 0) { Write-Host "Seats   : $Seats in zone $DisplayZone" -ForegroundColor Cyan }
    Write-Host ""
    Write-Host "NOTE: Bot will navigate BMS, select seats, fill your contact details," -ForegroundColor Yellow
    Write-Host "      then send the Order Summary link to Discord. YOU complete payment!" -ForegroundColor Yellow
    Write-Host ""

    Push-Location $ScriptDir
    & $Python @bookArgs
    Pop-Location
    return
}

# -- Start watcher in background -----------------------------------------------
if (Test-Path $PidFile) {
    $oldPid = (Get-Content $PidFile -Raw).Trim()
    $existing = if ($oldPid -match '^\d+$') { Get-Process -Id ([int]$oldPid) -ErrorAction SilentlyContinue } else { $null }
    if ($existing) {
        Write-Host "Watcher already running (PID $oldPid). Use -Stop first." -ForegroundColor Yellow
        return
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

New-Item -ItemType Directory -Path (Split-Path $PidFile) -Force | Out-Null
New-Item -ItemType Directory -Path (Split-Path $LogFile) -Force | Out-Null

$cmdArgs = @($WatcherPy) + $BaseCfgArgs
if ($NoBook) { $cmdArgs += "--no-book" }
if ($ResetBookings) { $cmdArgs += "--reset-bookings" }
$proc = Start-Process -FilePath $Python `
    -ArgumentList $cmdArgs `
    -WorkingDirectory $ScriptDir `
    -WindowStyle Hidden `
    -PassThru

$proc.Id | Out-File $PidFile -Encoding UTF8
$notifSource = if ($PrefCfg -and $PrefCfg.notifications) { $PrefCfg.notifications } else { $Cfg }
$discordState = if ($notifSource.discord -and $notifSource.discord.enabled) {
    if ($notifSource.discord.webhookUrl) { "enabled" } else { "enabled (paste webhookUrl)" }
} else { "disabled" }
$ntfyState = if ($notifSource.ntfy -and $notifSource.ntfy.enabled) { "$($notifSource.ntfy.server)/$($notifSource.ntfy.topic)" } else { "disabled" }

Write-Host "BMS Watcher started (PID $($proc.Id))" -ForegroundColor Green
Write-Host "Reqs   : $ReqFile" -ForegroundColor Cyan
Write-Host "Prefs  : $Preferences" -ForegroundColor Cyan
Write-Host "Log    : $LogFile" -ForegroundColor Cyan
Write-Host "Discord: $discordState" -ForegroundColor Cyan
Write-Host "ntfy   : $ntfyState" -ForegroundColor Cyan
Write-Host ""
Write-Host "Commands:" -ForegroundColor Gray
Write-Host "  .\start-bms-watcher.ps1 -Status" -ForegroundColor Gray
Write-Host "  .\start-bms-watcher.ps1 -Stop" -ForegroundColor Gray
Write-Host "  .\start-bms-watcher.ps1 -DryRun" -ForegroundColor Gray
Write-Host "  .\start-bms-watcher.ps1 -ResetBookings" -ForegroundColor Gray
Write-Host "  .\start-bms-watcher.ps1 -NoBook" -ForegroundColor Gray
