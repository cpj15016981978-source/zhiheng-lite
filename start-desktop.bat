@echo off
cd /d "%~dp0"
if exist "%~dp0python\\pythonw.exe" (
  start "" "%~dp0python\\pythonw.exe" "%~dp0desktop_shell.py" --theme dark
  exit /b %errorlevel%
)
if exist "%~dp0python\\python.exe" (
  start "" "%~dp0python\\python.exe" "%~dp0desktop_shell.py" --theme dark
  exit /b %errorlevel%
)
where pythonw >nul 2>nul
if not errorlevel 1 (
  start "" pythonw desktop_shell.py --theme dark
  exit /b %errorlevel%
)
where python >nul 2>nul
if not errorlevel 1 (
  start "" python desktop_shell.py --theme dark
  exit /b %errorlevel%
)
echo Python not found. Add it to PATH.
pause
exit /b 1
