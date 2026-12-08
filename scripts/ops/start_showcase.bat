@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0..\.."
title TeamFlow AI Showcase Studio (:8820)
set PYTHONPATH=.;packages;backend
set PYTHONUTF8=1
set AI_HUB_URL=http://127.0.0.1:8830
echo ===================================================================
echo   TeamFlow AI Showcase Studio - Standalone RTX 4090 AI Playground
echo   URL: http://127.0.0.1:8820
echo ===================================================================
.\.venv\Scripts\python.exe -X utf8 -m uvicorn showcase.backend.app:app --host 127.0.0.1 --port 8820
pause
endlocal
