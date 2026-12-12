@echo off
if exist "D:\python\python.exe" (
    "D:\python\python.exe" -B "%~dp0manual_deepseek.py"
) else (
    python -B "%~dp0manual_deepseek.py"
)
if errorlevel 1 pause
