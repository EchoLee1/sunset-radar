@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=C:\Users\admin\.workbuddy\binaries\python\versions\3.13.12\python.exe
if not exist "%PY%" set PY=python
"%PY%" sunset_radar.py --slot preview >> run.log 2>&1
