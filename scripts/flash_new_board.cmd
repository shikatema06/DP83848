@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0.."
echo ============================================================
echo  AD7767 new board flashing
echo ============================================================
echo.
python scripts\flash_new_board.py %*
set RC=%ERRORLEVEL%
echo.
if not "%RC%"=="0" (
  echo [FAILED] exit code = %RC%
) else (
  echo [DONE]
)
echo.
pause
exit /b %RC%
