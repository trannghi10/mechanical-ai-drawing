@echo off
chcp 65001 >nul
cd /d "%~dp0"

:: Giai phong port 8765 neu co tien trinh cu dang chay
for /f "tokens=5" %%a in ('netstat -aon 2^>nul ^| findstr :8765 ^| findstr LISTENING') do (
    taskkill /F /PID %%a >nul 2>&1
)

set CAD_ALLOW_REMOTE=1

set "PYCMD=python"
"%PYCMD%" -c "import fastapi, uvicorn, ezdxf, pypdf, fitz" >nul 2>&1
if errorlevel 1 (
    if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
        set "PYCMD=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    ) else if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
        set "PYCMD=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    )
)

echo ===================================================
echo   Mechanical AI Drawing dang khoi dong tai:
echo   http://127.0.0.1:8765/
echo   (Trinh duyet se tu mo ngay khi server san sang)
echo   (Nhan Ctrl+C de dung server)
echo ===================================================
"%PYCMD%" -m backend.main
pause

