@echo off
:: Daily Gold Monitor — runs gold_monitor.py and saves output to a log file
:: Schedule this with Windows Task Scheduler to run at 08:30 AM daily.
::
:: SETUP:
:: 1. Set your API key: setx ANTHROPIC_API_KEY "sk-ant-..."
:: 2. In Task Scheduler: Actions > Start a program
::      Program: C:\Temp\Market Research\run_gold_monitor.bat
::      Start in: C:\Temp\Market Research
:: 3. Set trigger: Daily at 08:30 AM

SET SCRIPT_DIR=C:\Temp\Market Research
SET LOG_DIR=%SCRIPT_DIR%\logs

:: Create logs directory if it doesn't exist
IF NOT EXIST "%LOG_DIR%" MKDIR "%LOG_DIR%"

:: Build date-stamped log filename (YYYYMMDD)
FOR /F "tokens=2 delims==" %%I IN ('wmic os get localdatetime /value') DO SET DATETIME=%%I
SET LOG_FILE=%LOG_DIR%\gold_%DATETIME:~0,8%.txt

:: Run the monitor, output to both console and log file
python "%SCRIPT_DIR%\gold_monitor.py" > "%LOG_FILE%" 2>&1
type "%LOG_FILE%"

echo.
echo Log saved to: %LOG_FILE%
pause
