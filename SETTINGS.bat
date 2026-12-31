@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title AutoIP Batch Video Studio - SETTINGS

if not exist ".venv\Scripts\python.exe" (
  echo 尚未完成首次設定，自動執行 SETUP ...
  call "%~dp0SETUP.bat" nopause
)
if not exist ".venv\Scripts\python.exe" (
  echo [錯誤] 虛擬環境不存在，請先雙擊 SETUP.bat 完成設定。
  pause
  goto :eof
)

".venv\Scripts\python.exe" batch_video.py --settings
if errorlevel 1 pause
endlocal
