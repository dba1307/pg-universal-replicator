FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# pg_dump/psql from PGDG: the client must be >= the newest server version it talks to.
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-common ca-certificates \
 && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
 && apt-get install -y --no-install-recommends postgresql-client-17 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY src ./src

RUN useradd --system --uid 10001 orchestrator
USER orchestrator

# Credentials are supplied at runtime: SOURCE_DB_URI, TARGET_DB_URI, SUBSCRIPTION_SOURCE_URI
ENTRYPOINT ["python", "src/main.py"]
