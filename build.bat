@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pyinstaller.exe" (
    echo Virtual environment not found. Creating .venv and installing requirements...
    python -m venv .venv
    .venv\Scripts\pip.exe install -r requirements.txt
)

.venv\Scripts\pyinstaller.exe --noconfirm --onefile --windowed --name DuoCine --collect-data certifi main.py

if %ERRORLEVEL% NEQ 0 (
    echo Build failed!
    exit /b %ERRORLEVEL%
)

echo.
echo Build complete! Share this file with your partner:
echo   %~dp0dist\DuoCine.exe
endlocal
