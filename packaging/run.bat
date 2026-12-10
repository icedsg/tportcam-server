@echo off
rem tport stream cam server for Windows: double-click to start, or "run.bat <command> [options]" (run.bat --help).
rem First run makes a Python environment in .venv and downloads go2rtc (MIT) into bin\. Needs Python 3.11+ (python.org).
setlocal
cd /d "%~dp0"
set "GO2RTC_VERSION=1.9.15"
set "GO2RTC_BIN=%~dp0bin\go2rtc.exe"

set "PY=python"
where py >nul 2>nul && set "PY=py -3"
if exist .venv\Scripts\python.exe goto venv_ok
%PY% -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul || goto nopython
echo ==^> first run: making a Python environment in .venv
%PY% -m venv .venv || goto fail
.venv\Scripts\python -m pip install --disable-pip-version-check -q . || goto fail_venv
:venv_ok

if exist "%GO2RTC_BIN%" goto go2rtc_ok
echo ==^> first run: downloading go2rtc %GO2RTC_VERSION%
if not exist bin mkdir bin
"%SystemRoot%\System32\curl.exe" -fsSL -o bin\go2rtc.zip "https://github.com/AlexxIT/go2rtc/releases/download/v%GO2RTC_VERSION%/go2rtc_win64.zip" || goto fail
"%SystemRoot%\System32\tar.exe" -xf bin\go2rtc.zip -C bin || goto fail
del bin\go2rtc.zip
if not exist "%GO2RTC_BIN%" goto fail
:go2rtc_ok

where ffmpeg >nul 2>nul || echo note: ffmpeg is not on PATH; it is needed only for Send to tport.stream (winget install ffmpeg)
if "%~1"=="" (
  echo ==^> tport stream cam server: open http://localhost:8780 in a browser; Ctrl+C stops it
  .venv\Scripts\tportcam-server serve
) else (
  .venv\Scripts\tportcam-server %*
)
set "RC=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %RC%

:nopython
echo Python 3.11 or newer is needed: install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.
pause
exit /b 1
:fail_venv
rmdir /s /q .venv
:fail
echo Setup did not finish; check the lines above and run this again.
pause
exit /b 1
