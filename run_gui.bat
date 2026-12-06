@echo off
cd /d "%~dp0"
py lanchat_gui.py
if errorlevel 1 pause
