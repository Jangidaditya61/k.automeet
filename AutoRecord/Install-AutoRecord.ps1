# Installs (or with -Remove, uninstalls) OBS Auto Record for the portable OBS next to this folder.
# Uses the Python bundled in the 'python' folder and no third-party packages: nothing is downloaded or installed.
param([switch]$Remove)
$ErrorActionPreference = 'Stop'

$here    = Split-Path -Parent $MyInvocation.MyCommand.Path
$venvPy  = Join-Path $here 'python\python.exe'
$venvPyw = Join-Path $here 'python\pythonw.exe'
$script  = Join-Path $here 'obs_autorecord.py'
$runKey  = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runName = 'OBSAutoRecord'

function Stop-AutoRecord {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*obs_autorecord.py*' -and $_.CommandLine -notlike '*--check*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

if ($Remove) {
    Stop-AutoRecord
    Remove-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue
    Write-Host 'OBS Auto Record stopped and removed from start-up. Recordings were not deleted.'
    return
}

# 1. The bundled Python must be there and run
$ok = $false
if (Test-Path $venvPy) { try { & $venvPy -c 'import ssl, ctypes, winreg' 2>$null; $ok = ($LASTEXITCODE -eq 0) } catch { } }
if (-not $ok) { throw "The bundled Python is missing or does not run ($venvPy). Extract the whole kit zip again." }

# 2. One-time OBS setup (WebSocket on, Recordings folder). OBS must be closed.
Stop-AutoRecord
Get-Process obs64 -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$(Split-Path -Parent $here)*" } | ForEach-Object {
    Write-Host 'Closing the kit''s OBS so it can be set up...'
    $_.CloseMainWindow() | Out-Null
    if (-not $_.WaitForExit(15000)) { Stop-Process -Id $_.Id -Force }
}
& $venvPy $script --setup
if ($LASTEXITCODE -ne 0) { throw 'OBS setup failed (see the message above).' }

# 3. Start at every sign-in, and start now
Set-ItemProperty -Path $runKey -Name $runName -Value ('"{0}" "{1}"' -f $venvPyw, $script)
Start-Process -FilePath $venvPyw -ArgumentList ('"{0}"' -f $script) -WorkingDirectory $here -WindowStyle Hidden
Write-Host 'OBS Auto Record started. Checking the connections...'
Start-Sleep -Seconds 12

# 4. Show the state of OBS and the server
& $venvPy $script --check
Write-Host ''
Write-Host 'Done. It now starts by itself at every sign-in.'
