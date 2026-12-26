@echo off
setlocal
title CAD Skill - Windows package
echo Building and testing the offline Windows installer...
python -I -B -u -X utf8 "%~dp0build.py" %*
set "_result=%errorlevel%"
if not "%_result%"=="0" (
    echo Build failed. See the error above. This build needs Python 3.11 or newer on Windows x64.
) else (
    echo The installer is ready. See the output path and SHA-256 above.
)
if "%~1"=="" pause
exit /b %_result%
