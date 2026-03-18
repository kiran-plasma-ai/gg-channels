#!/bin/bash
set -e
exec "$HOME/gg-core/.venv/bin/python" -c "
import os, sys
sys.argv = [''] + sys.argv[1:]
from gg_core.cli.run import run
sys.exit(run())
" "$@"
