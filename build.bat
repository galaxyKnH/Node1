@echo off
setlocal
cd /d "%~dp0"
set "VENV_PY=%~dp0MIDI-Control-Studio\.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [ERROR] Virtual environment python not found:
    echo         %VENV_PY%
    exit /b 1
)

"%VENV_PY%" -m PyInstaller --noconfirm --clean ^
    --onefile ^
    --windowed ^
    --name "Node 1" ^
    --distpath "%~dp0dist" ^
    --workpath "%~dp0build" ^
    --specpath "%~dp0build" ^
    "%~dp0Node1.py"

if errorlevel 1 (
    echo [ERROR] Build failed.
    exit /b 1
)

echo.
copy /Y "%~dp0dist\Node 1.exe" "%~dp0Node 1.exe" >nul
if errorlevel 1 (
    echo [ERROR] Could not copy the exe next to Node1.py
    exit /b 1
)
echo Built: %~dp0Node 1.exe
endlocal
