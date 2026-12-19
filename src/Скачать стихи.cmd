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

where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0stihi.py"
    exit /b 0
)
python "%~dp0stihi.py"
