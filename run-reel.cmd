@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1

set "REEL_LAUNCH_PYTHON=python"
if exist ".tooling\python\python.exe" set "REEL_LAUNCH_PYTHON=.tooling\python\python.exe"
if exist ".venv\Scripts\python.exe" set "REEL_LAUNCH_PYTHON=.venv\Scripts\python.exe"
for /d %%D in (".tooling\ffmpeg\*") do if exist "%%~fD\bin\ffmpeg.exe" set "PATH=%%~fD\bin;%PATH%"

"%REEL_LAUNCH_PYTHON%" -m reelresearch ingest --prompt
exit /b %errorlevel%
