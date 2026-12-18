@echo off
setlocal
cd /d "%~dp0"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -m chat_remover %*
) else (
    python -m chat_remover %*
)
exit /b %errorlevel%
