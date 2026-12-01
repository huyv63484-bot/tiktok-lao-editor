@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title TikTok Lao Auto Editor
set "TLE_LAUNCHER=bat"

echo ========================================================
echo    TIKTOK LAO AUTO EDITOR (WINDOWS)
echo ========================================================
echo.

:: Tim Python (uu tien py -3 roi den python)
set "PY_CMD="
py -3 --version >nul 2>&1
if not errorlevel 1 set "PY_CMD=py -3"
if not defined PY_CMD (
    python --version >nul 2>&1
    if not errorlevel 1 set "PY_CMD=python"
)

if not defined PY_CMD goto :no_python
%PY_CMD% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 goto :old_python

:: Tao moi truong ao o lan chay dau tien
if not exist ".venv\Scripts\python.exe" (
    echo [*] Lan dau chay: Dang tu dong cai dat thu vien can thiet...
    echo     Vui long cho khoang 1-3 phut...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [!] Khong tao duoc moi truong ao .venv. Vui long thu lai.
        pause
        exit /b 1
    )
)

:: Cai / cap nhat thu vien khi requirements.txt thay doi
fc /b "requirements.txt" ".venv\req_installed.txt" >nul 2>&1
if errorlevel 1 (
    echo [*] Dang cai thu vien can thiet...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check -q
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check
    if errorlevel 1 (
        echo [!] Cai thu vien that bai. Kiem tra ket noi mang roi chay lai.
        pause
        exit /b 1
    )
    copy /y "requirements.txt" ".venv\req_installed.txt" >nul
    echo [OK] Cai dat hoan tat!
    echo.
)

:: Tat phien ban cu dang chiem cong 5055 (neu co)
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :5055 ^| findstr LISTENING') do (
    taskkill /F /PID %%a >nul 2>&1
)

echo [*] Dang khoi dong tool tai http://127.0.0.1:5055 ...
echo     (Giu cua so den nay mo trong luc su dung tool)
echo.

:: Tu dong mo trinh duyet sau 2 giay (khong mo them tab khi tool vua tu cap nhat)
if /i not "%~1"=="restart" start "" /b cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:5055"

:: Dong duoi day phai nam tren 1 dong: sau khi cap nhat (ma thoat 3) tool tu mo lai bang file .bat moi
".venv\Scripts\python.exe" app.py & if errorlevel 3 (start "TikTok Lao Auto Editor" "%~f0" restart & exit) else (pause & exit /b)

:no_python
echo [!] May tinh chua cai Python 3.
echo     Dang mo trang tai Python...
echo     LUU Y: Khi cai nho tich chon o "Add python.exe to PATH" o duoi cung!
echo     Cai xong hay dong cua so nay va mo lai file CHAY_TOOL_WINDOWS.bat
start "" "https://www.python.org/downloads/"
pause
exit /b 1

:old_python
echo [!] Python tren may qua cu. Tool can Python 3.10 tro len.
echo     Dang mo trang tai Python moi...
echo     LUU Y: Khi cai nho tich chon o "Add python.exe to PATH" o duoi cung!
start "" "https://www.python.org/downloads/"
pause
exit /b 1
