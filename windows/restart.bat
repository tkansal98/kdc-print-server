@echo off
REM Restart the server after editing config.ini
REM The server runs as administrator, so this must too: ask for it if needed.
net session >nul 2>&1
if errorlevel 1 (
  echo Asking for administrator rights...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
cd /d "%~dp0"
echo Stopping KDC Print Server...
schtasks /end /tn "KDC DICOM Print Server" >nul 2>&1
taskkill /im KDCPrintServer.exe /f >nul 2>&1
timeout /t 2 >nul
tasklist /fi "imagename eq KDCPrintServer.exe" | find /i "KDCPrintServer.exe" >nul
if not errorlevel 1 (
  echo.
  echo ERROR: could not stop KDCPrintServer.exe. Close it in Task Manager and try again.
  pause
  exit /b 1
)
echo Starting KDC Print Server...
schtasks /run /tn "KDC DICOM Print Server" >nul 2>&1 || start "" "%~dp0KDCPrintServer.exe"
timeout /t 3 >nul
tasklist /fi "imagename eq KDCPrintServer.exe" | find /i "KDCPrintServer.exe" >nul
if errorlevel 1 (
  echo ERROR: the server did not start. See print_server.log
  pause
  exit /b 1
)
echo Server restarted. config.ini has been reloaded.
timeout /t 4 >nul
