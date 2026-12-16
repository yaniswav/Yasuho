# Yasuho bot image. Built on a workstation, never on the server:
#   docker build -t yasuho-bot:<date> .
# Config, secrets, logs and backups are mounted at run time by the server's compose.yaml;
# nothing secret is copied into the image (see .dockerignore).
FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# pg_dump must match the server major (Postgres 18) for ?backup; gnupg encrypts
# the dumps. postgresql-client-18 comes from the PGDG apt repository.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSo /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
      https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && . /etc/os-release \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends postgresql-client-18 \
 && apt-get purge -y curl && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.lock requirements.txt ./
RUN pip install -r requirements.lock && pip install -r requirements.txt

COPY . .

# asyncio.run() only cleans up (bot.close, pool close) on KeyboardInterrupt,
# not on SIGTERM, so docker stop sends SIGINT.
STOPSIGNAL SIGINT
CMD ["python", "core.py"]
