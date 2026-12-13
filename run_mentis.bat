@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%CD%\src"
echo Mentis AI lead outreach
echo 1. Preview (sends nothing)
echo 2. Test (sends one email to the configured owner test address)
echo 3. Live (requires SEND confirmation)
set /p "MODE=Choose 1, 2, or 3: "
if "%MODE%"=="1" (python -u src\run_pipeline.py --fake --dry-run --skip-scrape & goto :done)
if "%MODE%"=="2" (python -u src\run_pipeline.py --fake --test & goto :done)
if "%MODE%"=="3" (python -u src\run_pipeline.py --live & goto :done)
echo Invalid choice.
:done
endlocal
