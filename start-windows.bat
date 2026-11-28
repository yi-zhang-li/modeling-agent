@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m modeling_agent.server --open
) else (
    where py >nul 2>nul
    if errorlevel 1 (
        python -m modeling_agent.server --open
    ) else (
        py -3 -m modeling_agent.server --open
    )
)
if errorlevel 1 pause
