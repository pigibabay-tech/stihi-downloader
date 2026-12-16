@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Python не найден. Установите Python 3 с https://www.python.org/ и запустите снова.
    echo.
    pause
    exit /b 1
)

python "%~dp0stihi.py"
echo.
pause
