@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0tools\production_excel_run.py" --production %*
set "cpReturn=%errorlevel%"
if "%~2"=="" pause
exit /b %cpReturn%
