@echo off
setlocal
cd /d "%~dp0"

set "PYW_EXE="
where pythonw >nul 2>&1 && set "PYW_EXE=pythonw"

if not defined PYW_EXE if exist "D:\miniconda3\pythonw.exe" set "PYW_EXE=D:\miniconda3\pythonw.exe"
if not defined PYW_EXE if exist "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" set "PYW_EXE=%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
if not defined PYW_EXE if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PYW_EXE=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not defined PYW_EXE if exist "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" set "PYW_EXE=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if not defined PYW_EXE if exist "%USERPROFILE%\miniconda3\pythonw.exe" set "PYW_EXE=%USERPROFILE%\miniconda3\pythonw.exe"
if not defined PYW_EXE if exist "%USERPROFILE%\anaconda3\pythonw.exe" set "PYW_EXE=%USERPROFILE%\anaconda3\pythonw.exe"

if not defined PYW_EXE (
  where python >nul 2>&1 && set "PYW_EXE=python"
)

if not defined PYW_EXE (
  echo [ERROR] Python 3.10+ was not found on PATH or common install locations.
  pause
  exit /b 1
)

start "" "%PYW_EXE%" -m agy_monitor %*
