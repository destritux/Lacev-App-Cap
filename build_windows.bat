@echo off
cd /d "%~dp0"
echo === Lacev-App-Cap - Build Windows (64-bit) ===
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
python build_exe.py
if errorlevel 1 (
    pause
    exit /b 1
)
echo Build concluido em: %cd%\dist\LacevAppCap\LacevAppCap.exe
pause
