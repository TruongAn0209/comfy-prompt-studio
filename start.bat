@echo off
setlocal enabledelayedexpansion
title ComfyPromptStudio
cd /d "%~dp0"

REM Optional: set COMFYUI_DIR to your ComfyUI folder (default: ..\ComfyUI)
if "%COMFYUI_DIR%"=="" set "COMFYUI_DIR=%~dp0..\ComfyUI"

REM 1. Ollama (prompt translation / vision)
curl -s -o nul --connect-timeout 2 http://127.0.0.1:11434/api/tags
if %ERRORLEVEL% NEQ 0 (
  echo [1/3] Starting Ollama...
  where ollama >nul 2>nul && start "Ollama" /MIN ollama serve
) else ( echo [1/3] Ollama OK )

REM 2. ComfyUI
curl -s -o nul --connect-timeout 2 http://127.0.0.1:8188/system_stats
if %ERRORLEVEL% NEQ 0 (
  echo [2/3] ComfyUI is not running on port 8188 - start it first ^(e.g. "%COMFYUI_DIR%\run_nvidia_gpu.bat"^).
) else ( echo [2/3] ComfyUI OK )

REM 3. Studio
set "PY=python"
if exist "%COMFYUI_DIR%\venv\Scripts\python.exe" set "PY=%COMFYUI_DIR%\venv\Scripts\python.exe"
curl -s -o nul --connect-timeout 2 http://127.0.0.1:8765/api/status
if %ERRORLEVEL% NEQ 0 (
  echo [3/3] Starting ComfyPromptStudio on port 8765...
  start "ComfyPromptStudio" /MIN "%PY%" app.py
  timeout /t 3 /nobreak >nul
) else ( echo [3/3] Studio OK )

start "" "http://127.0.0.1:8765/"
exit /b 0
