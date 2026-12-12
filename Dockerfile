FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends cron \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY docker/crontab /etc/cron.d/solis-control
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 0644 /etc/cron.d/solis-control && chmod 0755 /entrypoint.sh

# .env, the database, logs and state all live here, so they survive a rebuild.
VOLUME /data
WORKDIR /data
ENTRYPOINT ["/entrypoint.sh"]
