@echo off
setlocal
"%~dp0runtime\windows-x64\python.exe" -I -B "%~dp0app\start.py"
if errorlevel 1 pause
