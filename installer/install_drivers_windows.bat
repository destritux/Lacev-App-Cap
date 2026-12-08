@echo off
setlocal
cd /d "%~dp0"

:: Verifica privilegios de administrador e solicita elevacao UAC se necessario
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Solicitando permissao de Administrador para instalar os drivers USB do ESP32...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 0
)

echo ============================================================
echo   Lacev-App-Cap - Instalador de Drivers USB-Serial (ESP32)
echo ============================================================
echo.

if exist "%~dp0cp210x\silabser.inf" (
    echo [1/2] Instalando driver Silicon Labs CP210x ^(CP2102/CP2104^)...
    pnputil.exe /add-driver "%~dp0cp210x\silabser.inf" /install
    echo.
) else (
    echo [1/2] Driver CP210x nao encontrado em "%~dp0cp210x\silabser.inf".
)

if exist "%~dp0ch341\CH341SER\CH341SER.INF" (
    echo [2/2] Instalando driver WCH CH340/CH341...
    pnputil.exe /add-driver "%~dp0ch341\CH341SER\CH341SER.INF" /install
    echo.
) else (
    echo [2/2] Driver CH340/CH341 nao encontrado em "%~dp0ch341\CH341SER\CH341SER.INF".
)

echo ============================================================
echo   Concluido! Desconecte e reconecte o ESP32 na porta USB.
echo ============================================================
pause
