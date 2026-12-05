@echo off
setlocal
cd /d "%~dp0"

rem Tao moi truong Python rieng (.venv) neu chua co, roi mo ung dung dich SRT.
if not exist ".venv\Scripts\pythonw.exe" (
    echo Dang tao moi truong Python rieng...
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if not exist ".venv\Scripts\pythonw.exe" (
        echo Khong tao duoc moi truong. Hay cai Python 3.10+ va chon Add Python to PATH.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -c "import requests, dotenv, tkinter" >nul 2>nul
if errorlevel 1 (
    echo Dang cai thu vien can thiet...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Cai thu vien that bai. Kiem tra ket noi Internet roi chay lai.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Chua co API key. Hay dien BLAZE_API_KEY vao file .env roi chay lai.
    notepad ".env"
    exit /b 1
)

start "" ".venv\Scripts\pythonw.exe" "srt_translator_app.py"
exit /b 0
