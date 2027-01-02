@echo off
setlocal
title CAD Skill - Windows package
echo Running the Windows package builder...
python -I -B -u -X utf8 "%~dp0build.py" %*
set "_result=%errorlevel%"
if not "%_result%"=="0" (
    echo Build failed. See the error above. Use Windows x64 CPython 3.12 with headers and import libraries.
) else (
    echo Finished. A full build prints the installer path and SHA-256 above.
    echo The --stage-only option prepares files without creating an installer.
)
if "%~1"=="" pause
exit /b %_result%
