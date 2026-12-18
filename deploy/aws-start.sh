#!/bin/sh
# ECS start command. Secrets arrive as env vars injected by ECS from AWS Secrets Manager (never from files).
# Builds the admin DB URL (TLS required by RDS) from DB_HOST + DB_PASSWORD, migrates, then runs the combined app.
set -e
: "${DB_HOST:?DB_HOST is required}" "${DB_PASSWORD:?DB_PASSWORD is required}"
export DATABASE_URL_ADMIN="postgresql://postgres:${DB_PASSWORD}@${DB_HOST}:5432/meetops?sslmode=require"
python -m backend.migrate
exec python -m backend.main
