@echo off
chcp 65001 >nul
title CAD Studio - Mechanical AI Drawing
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-tunnel.ps1"

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo ==============================================================================
    echo   [THONG BAO] Tunnel da ket thuc hoac bi ngat. Nhan phim bat ky de thoat...
    echo ==============================================================================
    pause >nul
)
