#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python -m modeling_agent.server "$@"
fi
exec python3 -m modeling_agent.server "$@"
