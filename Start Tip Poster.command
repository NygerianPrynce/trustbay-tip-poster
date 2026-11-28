#!/bin/bash
# Double-click this file to start the tip poster. Leave the window open.
cd "$(dirname "$0")"
if [ ! -d .venv ]; then ./setup.sh || { read -p "Setup failed. Press Enter to close."; exit 1; }; fi
(sleep 2; open "http://localhost:5055") &
.venv/bin/python app.py
