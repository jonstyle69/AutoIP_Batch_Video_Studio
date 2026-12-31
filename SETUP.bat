@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title AutoIP Batch Video Studio - SETUP

echo ====================================
echo  AUTOIP BATCH VIDEO STUDIO V1.1
echo  首次設定 SETUP
echo ====================================
echo.

set "PYCMD="
py -3 --version >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"
if not defined PYCMD (
  python --version >nul 2>nul
  if not errorlevel 1 set "PYCMD=python"
)
if not defined PYCMD (
  echo [錯誤] 找不到 Python。
  echo 請先到 https://www.python.org/downloads/ 安裝 Python 3.10 以上版本，
  echo 安裝時請勾選 "Add python.exe to PATH"，完成後再雙擊 SETUP.bat。
  goto :end
)

if not exist ".venv\Scripts\python.exe" (
  echo 正在建立虛擬環境 .venv ...
  %PYCMD% -m venv .venv
  if errorlevel 1 (
    echo [錯誤] 建立虛擬環境失敗，請確認 Python 安裝完整。
    goto :end
  )
)

echo 正在安裝必要套件 requests / PyYAML ...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [錯誤] 套件安裝失敗，請檢查網路後重試。
  goto :end
)

echo.
echo 正在設定 API Key 並執行不扣點的認證測試 ...
".venv\Scripts\python.exe" batch_video.py --setup
if errorlevel 1 (
  echo.
  echo [提醒] 設定未完成，請依上方訊息處理後再執行 SETUP.bat。
  goto :end
)

echo.
echo 設定完成！之後只要把圖片放入 INPUT 資料夾，雙擊 START.bat 即可。

:end
if /i not "%~1"=="nopause" pause
endlocal
