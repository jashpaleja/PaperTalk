@echo off
title Paper Talk Dashboard
cd /d "%~dp0..\.."

where python >nul 2>nul
if %ERRORLEVEL%==0 (
    python launchers\launch_server.py
    goto :done
)

where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 launchers\launch_server.py
    goto :done
)

echo Error: Python 3 was not found on PATH. Please install Python 3.
pause

:done
