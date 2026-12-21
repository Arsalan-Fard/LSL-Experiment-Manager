@echo off
rem Starts the LSL Experiment Manager. The first run installs what it needs into .venv (internet needed once).
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (py -3 -m venv .venv || python -m venv .venv)
.venv\Scripts\python -c "import numpy, pylsl, pyxdf, serial, pyshimmer" 2>nul || .venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python app.py %*
