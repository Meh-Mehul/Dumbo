@echo off
setlocal
rem Run Dumbo. The project folder is the folder you are in, not the one this file
rem is in, so `dumbo` works from anywhere once this folder is on your PATH.

if not exist "%~dp0dumbo.py" (
    echo dumbo.py is missing from %~dp0
    exit /b 1
)

rem 1. A virtual environment next to this file wins, so a local install is used.
set "DUMBO_PY="
set "DUMBO_ARGS="
if exist "%~dp0.venv\Scripts\python.exe" set "DUMBO_PY=%~dp0.venv\Scripts\python.exe"

rem 2. Otherwise python on PATH, but only if it really runs: the Microsoft Store
rem    ships a python.exe stub that opens the Store instead of running Python.
if not defined DUMBO_PY (
    python -c "import sys" >nul 2>nul && set "DUMBO_PY=python"
)

rem 3. Otherwise the py launcher, which the official installer always adds.
if not defined DUMBO_PY (
    py -3 -c "import sys" >nul 2>nul && (set "DUMBO_PY=py" & set "DUMBO_ARGS=-3")
)

if not defined DUMBO_PY (
    echo Dumbo needs Python 3.10 or newer, and no Python was found.
    echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
    exit /b 1
)

rem Keep Python in UTF-8 mode so the banner and box drawing survive any code page.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem Quoted, so a path with spaces (C:\Users\First Last\...) still works.
"%DUMBO_PY%" %DUMBO_ARGS% "%~dp0dumbo.py" %*
exit /b %ERRORLEVEL%
