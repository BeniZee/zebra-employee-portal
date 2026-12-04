@echo off
REM Double-click this file (Windows) to start the Zebra portal locally.
cd /d %~dp0
echo Installing requirements (first run only)...
python -m pip install -r requirements.txt
echo Starting Zebra portal at http://127.0.0.1:5050 ...
start "" http://127.0.0.1:5050
python app.py
