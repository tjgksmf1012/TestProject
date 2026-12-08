@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"
title TeamFlow AI - 무인 전시장 체험관 (RTX 4090 로컬 AI)

set AI_HUB_PREWARM=1
set AI_HUB_EXHIBITION_TTL_SEC=3600
set SHOWCASE_KIOSK_DEFAULT=1
set SHOWCASE_ALLOW_GPU_UNLOAD=0

echo ===================================================================
echo   TeamFlow AI 무인 전시장 체험관 시작 (RTX 4090 로컬 GPU 예열 포함)
echo   - 체험관 주소 : http://127.0.0.1:8820/
echo   - 스태프 점검 : http://127.0.0.1:8820/?admin=1#ai-09 (자동 초기화 비활성)
echo   - 종료 방법   : 이 창에서 Ctrl+C
echo ===================================================================
echo.

REM Showcase 서버가 준비되면 자동으로 전체 화면 브라우저(Edge/Chrome 앱 모드) 실행
start "" /b powershell -NoProfile -WindowStyle Hidden -Command ^
  "$url='http://127.0.0.1:8820/'; " ^
  "for($i=0;$i -lt 45;$i++){ try{ $r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 ($url+'health'); if($r.StatusCode -eq 200){ break } }catch{}; Start-Sleep -Milliseconds 700 }; " ^
  "$edge='C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'; " ^
  "$chrome='C:\Program Files\Google\Chrome\Application\chrome.exe'; " ^
  "if(Test-Path $edge){ Start-Process $edge -ArgumentList '--start-fullscreen',('--app='+$url) } " ^
  "elseif(Test-Path $chrome){ Start-Process $chrome -ArgumentList '--start-fullscreen',('--app='+$url) } " ^
  "else{ Start-Process $url }"

.\.venv\Scripts\python.exe -X utf8 scripts\watchdog.py --force --exhibition
pause
