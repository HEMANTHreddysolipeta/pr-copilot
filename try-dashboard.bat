@echo off
REM Opens the PR Copilot dashboard on a repo. Usage: try-dashboard.bat [path\to\repo]
REM With no argument it builds and uses %USERPROFILE%\pr-copilot-playground.
cd /d "%~dp0"
set PYTHONUTF8=1
set REPO=%~1
if "%REPO%"=="" (
  if not exist "%USERPROFILE%\pr-copilot-playground" .venv\Scripts\python scripts\make_playground.py
  set REPO=%USERPROFILE%\pr-copilot-playground
)
echo Dashboard for %REPO%  ->  http://127.0.0.1:8765
start "" http://127.0.0.1:8765
.venv\Scripts\prcopilot.exe serve --repo "%REPO%" --port 8765
