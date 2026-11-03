@echo off
cd /d "%~dp0"
if not exist data mkdir data
echo ===== %date% %time% start >> data\run_log.txt
".venv\Scripts\python.exe" -u main.py refresh >> data\run_log.txt 2>&1
echo ===== %date% %time% finished, exit code %errorlevel% >> data\run_log.txt