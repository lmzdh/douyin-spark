@echo off
setlocal enabledelayedexpansion
set "DIR=%~dp0"
set "LOG="
for /f "delims=" %%i in ('dir /b /o-d "%DIR%logs\*-client.log" 2^>nul') do (
  if not defined LOG set "LOG=%DIR%logs\%%i"
)
if not defined LOG if exist "%LOCALAPPDATA%\DouyinSpark\launcher.log" set "LOG=%LOCALAPPDATA%\DouyinSpark\launcher.log"
if not defined LOG (
  echo No log yet - run the program once first.
  pause
  exit /b 1
)
if exist "%LOCALAPPDATA%\DouyinSpark\last_result.txt" (
  echo ==== Last result ====
  type "%LOCALAPPDATA%\DouyinSpark\last_result.txt"
  echo.
)
echo Opening: %LOG%
start "" notepad.exe "%LOG%"
endlocal