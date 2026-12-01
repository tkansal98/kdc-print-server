@echo off
REM KDC DICOM Print Server - install (exe version, no Python needed)
REM Right-click > "Run as administrator".
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
  echo Please right-click install.bat and choose "Run as administrator".
  pause
  exit /b 1
)

if not exist "%~dp0KDCPrintServer.exe" (
  echo KDCPrintServer.exe not found in this folder.
  pause
  exit /b 1
)

set PORT=
REM the first "port =" line is the DICOM port ([dicom] comes first)
for /f "tokens=2 delims==" %%p in ('findstr /b /c:"port" config.ini') do if not defined PORT set PORT=%%p
if not defined PORT set PORT=104
set PORT=%PORT: =%

echo Opening Windows Firewall for TCP port %PORT%...
netsh advfirewall firewall delete rule name="KDC DICOM Print Server" >nul 2>&1
netsh advfirewall firewall add rule name="KDC DICOM Print Server" dir=in action=allow protocol=TCP localport=%PORT%
netsh advfirewall firewall add rule name="KDC DICOM Print Server" dir=in action=allow protocol=TCP localport=8765 >nul 2>&1
netsh advfirewall firewall add rule name="KDC DICOM Print Server" dir=in action=allow program="%~dp0KDCPrintServer.exe" >nul 2>&1

echo Setting the server to start automatically when %USERNAME% logs in...
schtasks /delete /tn "KDC DICOM Print Server" /f >nul 2>&1
schtasks /create /tn "KDC DICOM Print Server" /tr "\"%~dp0KDCPrintServer.exe\"" /sc onlogon /rl highest /f
if errorlevel 1 ( echo Could not create the startup task. & pause & exit /b 1 )

echo Adding "KDC Print 13x17", "KDC Print A3" and "KDC Print A4" to the right-click Send To menu...
if exist "%~dp0KDCPrintImage.exe" (
  powershell -NoProfile -Command "$s=New-Object -ComObject WScript.Shell; $t=[Environment]::GetFolderPath('SendTo'); foreach($p in @('13x17','A3','A4')){ $l=$s.CreateShortcut(\"$t\KDC Print $p.lnk\"); $l.TargetPath='%~dp0KDCPrintImage.exe'; $l.Arguments=\"--paper $p\"; $l.WorkingDirectory='%~dp0'; $l.Save() }"
)

echo Starting the server now...
taskkill /im KDCPrintServer.exe /f >nul 2>&1
schtasks /run /tn "KDC DICOM Print Server" >nul

echo.
echo Installed. The server runs in the background (no window).
echo Activity is logged in print_server.log in this folder.
echo Run TestPrint.exe to print a test film.
echo To print any image: right-click it ^> Send to ^> KDC Print 13x17 (or A3 / A4).
pause
