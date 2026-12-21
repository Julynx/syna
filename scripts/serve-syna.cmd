@echo off
setlocal
title Serve Syna to my private network
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0serve-syna.ps1" %*
exit /b %ERRORLEVEL%
