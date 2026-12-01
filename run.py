#!/usr/bin/env python3
"""Start the scheduling server in the foreground."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    backend = ROOT / 'backend'
    sys.path.insert(0, str(backend))
    from server import main as serve

    production = (ROOT / 'config/production-defaults.json').is_file()
    host = os.environ.get('HOST', '127.0.0.1' if production else '0.0.0.0')
    port = os.environ.get('PORT', '8080')
    config = os.environ.get('CONFIG', str(ROOT / 'config/config.json'))
    sys.argv = [str(backend / 'server.py'), '--host', host, '--port', port, '--config', config]
    serve()


if __name__ == '__main__':
    main()
