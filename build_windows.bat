@echo off
cd /d "%~dp0"
echo === Lacev-App-Cap - Build Windows (64-bit) + Drivers ESP32 ===

if not exist ".venv_win\Scripts\python.exe" (
    python -m venv .venv_win
    if errorlevel 1 (
        echo Erro: Python 3 nao encontrado no PATH.
        pause
        exit /b 1
    )
)

call .venv_win\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller

echo Baixando drivers oficiais ESP32 (CP210x e CH340/CH341)...
powershell -NoProfile -Command ^
  "New-Item -ItemType Directory -Force -Path drivers\cp210x, drivers\ch341 | Out-Null; ^
   Invoke-WebRequest -Uri 'https://dl.espressif.com/dl/idf-installer/CP210x_Universal_Windows_Driver.zip' -OutFile 'drivers\cp210x.zip'; ^
   Expand-Archive -Path 'drivers\cp210x.zip' -DestinationPath 'drivers\cp210x' -Force; Remove-Item 'drivers\cp210x.zip'; ^
   Invoke-WebRequest -Uri 'https://dl.espressif.com/dl/idf-installer/CH341SER.ZIP' -OutFile 'drivers\ch341.zip'; ^
   Expand-Archive -Path 'drivers\ch341.zip' -DestinationPath 'drivers\ch341' -Force; Remove-Item 'drivers\ch341.zip'"

python build_exe.py
if errorlevel 1 (
    pause
    exit /b 1
)

if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" (
    echo Compilando instalador unico com Inno Setup...
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer\LacevAppCap.iss
    echo Instalador gerado em: %cd%\dist\installer\LacevAppCap-Setup-x64.exe
) else (
    echo Inno Setup 6 nao encontrado. Executavel portatil gerado em: %cd%\dist\LacevAppCap\LacevAppCap.exe
)
pause
