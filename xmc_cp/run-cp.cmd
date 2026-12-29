@echo off
setlocal DisableDelayedExpansion
if "%~1"=="" goto usage
if "%~2"=="" goto usage
if not "%~5"=="" goto usage
set "budget=%~3"
if not defined budget set "budget=180"
if not "%~4"=="" goto opts
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0tools\production_cp.py" "%~1" --search-budget "%budget%" --out "%~2"
exit /b %errorlevel%
:opts
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0tools\production_cp.py" "%~1" --search-budget "%budget%" --options "%~4" --out "%~2"
exit /b %errorlevel%
:usage
echo Usage: run-cp.cmd input.json output.json.gz [search-budget] [options.json]
exit /b 2
