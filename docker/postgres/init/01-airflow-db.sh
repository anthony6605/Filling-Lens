#!/bin/bash
# Runs once, on first start of an empty Postgres volume: creates Airflow's metadata DB.
set -euo pipefail
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v pw="${AIRFLOW_DB_PASSWORD:-airflow}" <<-'EOSQL'
  CREATE ROLE airflow LOGIN PASSWORD :'pw';
  CREATE DATABASE airflow OWNER airflow;
EOSQL
