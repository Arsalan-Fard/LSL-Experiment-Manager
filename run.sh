#!/bin/sh
# Starts the LSL Experiment Manager on a Mac:   sh run.sh
# The first run installs what it needs into .venv-mac (internet needed once).
cd "$(dirname "$0")"
[ -x .venv-mac/bin/python ] || python3 -m venv .venv-mac
.venv-mac/bin/python -c "import numpy, pylsl, pyxdf, serial, pyshimmer" 2>/dev/null || .venv-mac/bin/python -m pip install -r requirements.txt
exec .venv-mac/bin/python app.py "$@"
