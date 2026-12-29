#!/usr/bin/env python3
"""Development server launcher; replaces run.sh."""
import os
from pathlib import Path
from launcher import runtime_python

ROOT = Path(__file__).resolve().parent
HOST = os.environ.get('HOST', '0.0.0.0')
PORT = os.environ.get('PORT', '8080')
os.environ.setdefault('PYTHONUTF8', '1')
python = runtime_python()
os.execvp(python, [
    python, '-B', '-u', str(ROOT / 'backend/server.py'),
    '--config', os.environ.get('CONFIG', str(ROOT / 'config/xmc-cp/config.json')),
    '--host', HOST, '--port', str(PORT),
])
