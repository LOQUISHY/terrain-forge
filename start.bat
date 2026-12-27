@echo off
rem Terrain Forge starten: lokale server + browser
cd /d "%~dp0"
start "" cmd /c "timeout /t 2 >nul & start http://127.0.0.1:8765/"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bridge\server.ps1"
