@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "TOOL_DIR=%~dp0"
set "TARGET=%~1"

if defined TARGET goto have_target
set /p "TARGET=Drag in a PNG file or paste its path, then press Enter: "

:have_target
set "TARGET=%TARGET:"=%"
if not defined TARGET goto no_target

if exist "%TARGET%" goto target_ok
echo File not found:
echo %TARGET%
pause
exit /b 2

:target_ok
where py >nul 2>nul
if errorlevel 1 goto use_python

py -3 "%TOOL_DIR%PNG-Dimension-Restorer.py" restore "%TARGET%"
goto finished

:use_python
python "%TOOL_DIR%PNG-Dimension-Restorer.py" restore "%TARGET%"

:finished
set "RESULT=%ERRORLEVEL%"
echo.
if "%RESULT%"=="0" echo Restore completed. The output PNG is next to the source file.
if not "%RESULT%"=="0" echo Restore failed. Read the diagnostic output above.
pause
exit /b %RESULT%

:no_target
echo No input file was provided.
pause
exit /b 2
