#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
export RAD_DATA_ENV=production
uv run --locked --no-dev python -c 'import access; access.load_config()'
exec uv run --locked --no-dev streamlit run app.py "$@"
