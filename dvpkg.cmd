@echo off
rem Startet dvpkg.ps1 ohne Aerger mit der Ausfuehrungsrichtlinie.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0dvpkg.ps1" %*
exit /b %ERRORLEVEL%
