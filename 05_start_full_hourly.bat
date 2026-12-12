@echo off
setlocal
cd /d "%~dp0"

:scan_loop
echo.
echo [%date% %time%] Starting full scan...
python "%~dp0accumulation_radar.py" full
echo [%date% %time%] Full scan finished.
echo Waiting 3600 seconds before the next scan...
timeout /t 3600 /nobreak >nul
goto scan_loop
