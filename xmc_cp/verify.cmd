@echo off
setlocal
chcp 65001 >nul
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0tools\check_runtime.py"
exit /b %errorlevel%
