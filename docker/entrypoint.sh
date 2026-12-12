#!/bin/sh
set -e

if [ ! -f /data/.env ]; then
    echo "No .env found. Copy .env.example to data/.env, fill it in, and start again." >&2
    exit 1
fi

# The scripts keep their files next to themselves, so link them into the data folder.
ln -sf /app/*.py /data/

# With a command (for example "python3 health.py"), run it once; otherwise run the schedule.
if [ "$#" -gt 0 ]; then
    exec "$@"
fi
echo "solis-control: schedule started"
exec cron -f
