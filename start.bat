@echo off
cd /d "%~dp0"

rem --- Stop any previously running VoiceInput instance ---
rem A leftover instance keeps the global hotkey (RegisterHotKey error 1409) and
rem keeps serving its tray menu with stale code, so a "restart" via this script
rem would silently keep running the OLD main.py. Kill it first so launching from
rem here always runs the latest code. Matches python(w) processes running main.py.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'pythonw.exe' -or $_.Name -eq 'python.exe' -or $_.Name -eq 'pyw.exe') -and $_.CommandLine -like '*main.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1

where pythonw >nul 2>&1
if not errorlevel 1 (
    start "VoiceInput" pythonw "%~dp0main.py"
    exit /b 0
)
where pyw >nul 2>&1
if not errorlevel 1 (
    start "VoiceInput" pyw "%~dp0main.py"
    exit /b 0
)
python "%~dp0main.py"
