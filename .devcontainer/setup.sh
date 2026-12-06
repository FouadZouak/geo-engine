#!/usr/bin/env bash
# Runs once when the Codespace is created: dependencies, database schema, one API key.
set -euo pipefail

pip install --quiet --upgrade pip
pip install --quiet -e ".[dev]"
python -m geo_engine.cli migrate

KEY_FILE="$HOME/geo-engine-api-key.txt"   # outside the repository, so a key is never committed
if [ ! -s "$KEY_FILE" ]; then
  python -m geo_engine.cli create-org "Codespace" > "$KEY_FILE"
fi

cat <<MSG

geo-engine is ready.

  1. uvicorn geo_engine.api:app --port 8000
  2. open the forwarded port 8000 when the Codespace offers it
  3. paste the api_key below into the map, then draw a rectangle anywhere

$(cat "$KEY_FILE")

(kept in $KEY_FILE)
MSG
