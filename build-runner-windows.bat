@echo off
setlocal
cd /d "%~dp0"
docker build -t modeling-agent-runner:0.2 runner
if errorlevel 1 (
  echo Build failed. Start Docker Desktop and check internet access.
  pause
  exit /b 1
)
echo Runner image is ready.
pause
