#!/bin/bash
set -e

echo "=== PatientPlex AI Backend Starting ==="

# Run database migrations before starting (build.sh migrations for Docker deploys)
echo "Running database migrations..."
cd /app
bash /app/build.sh || echo "WARNING: build.sh migration failed — continuing with existing schema"

echo "Starting Uvicorn server..."
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers "${WEB_CONCURRENCY:-4}"
