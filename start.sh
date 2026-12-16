#!/bin/sh
# Render start command: apply migrations (idempotent, advisory-locked), then run the combined app.
set -e
python -m backend.migrate
exec python -m backend.main
