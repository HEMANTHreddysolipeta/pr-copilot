@echo off
REM Terminal chat with PR Copilot. Usage: try-chat.bat [path\to\repo] [base] [head]
cd /d "%~dp0"
set PYTHONUTF8=1
set REPO=%~1
if "%REPO%"=="" (
  if not exist "%USERPROFILE%\pr-copilot-playground" .venv\Scripts\python scripts\make_playground.py
  set REPO=%USERPROFILE%\pr-copilot-playground
)
set BASE=%~2
if "%BASE%"=="" set BASE=main
set HEAD=%~3
if "%HEAD%"=="" set HEAD=pr/sql-lookup
.venv\Scripts\prcopilot.exe chat --repo "%REPO%" --base %BASE% --head %HEAD%
