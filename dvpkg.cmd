@echo off
rem Startet dvpkg.py mit dem installierten Python (py-Launcher, sonst python.exe).
where py >nul 2>nul
if %ERRORLEVEL%==0 (
  py -3 "%~dp0dvpkg.py" %*
) else (
  python "%~dp0dvpkg.py" %*
)
exit /b %ERRORLEVEL%
