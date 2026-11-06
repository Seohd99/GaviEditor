@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0desktop\src"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
  echo Python environment not found. See README.md.
  pause
  exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" -m gavi_desktop.app %*
