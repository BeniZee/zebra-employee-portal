#!/bin/bash
# Double-click this file (macOS) to start the Zebra portal locally.
cd "$(dirname "$0")"
echo "Installing requirements (first run only)..."
python3 -m pip install -r requirements.txt
echo "Starting Zebra portal at http://127.0.0.1:5050 ..."
( sleep 2 && open "http://127.0.0.1:5050" ) &
python3 app.py
