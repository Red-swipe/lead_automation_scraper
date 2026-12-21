@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%CD%\src"
set "PYTHONUNBUFFERED=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONWARNINGS=ignore::FutureWarning,ignore::DeprecationWarning"
set "MENTIS_BAT=1"

echo ==============================================================
echo Mentis AI Lead Outreach
echo ==============================================================
echo 1. Preview (sends nothing)
echo 2. Test (sends one email to the configured owner test address)
echo 3. Live (requires SEND confirmation)
set /p "MODE=Choose 1, 2, or 3: "

set "MODE_LABEL="
set "PIPELINE_ARGS="
if "%MODE%"=="1" (
    set "MODE_LABEL=PREVIEW"
    set "PIPELINE_ARGS=--fake --dry-run --skip-scrape"
)
if "%MODE%"=="2" (
    set "MODE_LABEL=TEST"
    set "PIPELINE_ARGS=--fake --test"
)
if "%MODE%"=="3" (
    set "MODE_LABEL=LIVE"
    set "PIPELINE_ARGS=--live"
)
if not defined MODE_LABEL (
    echo Invalid choice.
    goto :done
)

echo.
echo Mode   : %MODE_LABEL%
echo Started: %DATE% %TIME%
for /f "delims=" %%P in ('python -c "import sys; print(sys.executable + ' (Python ' + sys.version.split()[0] + ')')"') do echo Python : %%P
echo ==============================================================

python -u src\run_pipeline.py %PIPELINE_ARGS%
if errorlevel 1 (
    echo.
    echo ==============================================================
    echo FAILED - %MODE_LABEL% run exited with an error.
    echo Open logs in data\logs\ (personalize_log.txt, send_log.txt, whatsapp_digest.log).
    echo ==============================================================
)

:done
echo.
pause
endlocal
