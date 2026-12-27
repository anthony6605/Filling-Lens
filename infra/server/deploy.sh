#!/bin/bash
# Deploys the release in /opt/filinglens/app on the AWS server (D-053). Run as root by
# /usr/local/bin/filinglens-deploy, at first boot or through `make cloud-deploy`. Idempotent.
#
# 1. Passwords for Postgres and Airflow are generated once, on the server, and kept in
#    /opt/filinglens/data/generated.env (they never leave it).
# 2. .env is written from those, the bucket settings, and the SecureString parameters under
#    /filinglens/ in SSM (the Claude key, the SEC User-Agent, SMTP).
# 3. Postgres starts; if its database is empty and a seed dump was uploaded
#    (`make cloud-seed`), the dump is restored, so nothing is downloaded or paid for twice.
# 4. The images are built and the stack starts, with S3 instead of RustFS
#    (docker-compose.aws.yml); the script waits for the API to be healthy.
set -euo pipefail
# shellcheck source=/dev/null  # written by user_data
. /etc/filinglens.conf
export PATH=/snap/bin:$PATH AWS_REGION AWS_DEFAULT_REGION

APP=/opt/filinglens/app
DATA=/opt/filinglens/data
GEN=$DATA/generated.env
cd "$APP"
trap 'rm -f "$APP/.env.tmp"' EXIT
compose() { docker compose -f docker-compose.yml -f docker-compose.aws.yml "$@"; }

# nightly eval reports, written by Airflow's user (uid 50000 in the Airflow image)
install -d -o 50000 -g 0 -m 0775 "$DATA/eval-reports"
umask 077
if [ ! -f "$GEN" ]; then
  {
    echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)"
    echo "AIRFLOW_DB_PASSWORD=$(openssl rand -hex 16)"
    echo "AIRFLOW_FERNET_KEY=$(openssl rand -base64 32 | tr '+/' '-_')"
    echo "AIRFLOW_JWT_SECRET=$(openssl rand -hex 32)"
  } > "$GEN"
  echo "generated passwords in $GEN"
fi
# the OpenLineage key (D-054); servers deployed before it get one on their next deploy
if ! grep -q '^LINEAGE_API_KEY=' "$GEN"; then
  echo "LINEAGE_API_KEY=$(openssl rand -hex 32)" >> "$GEN"
fi

# One line per parameter: NAME<TAB>VALUE. Values are written single-quoted, so they may hold
# spaces (a Gmail app password) but not a single quote, a tab or a newline.
params=$(aws ssm get-parameters-by-path --path /filinglens/ --with-decryption \
  --query 'Parameters[].[Name,Value]' --output text)
{
  cat "$GEN"
  echo "FILINGLENS_ENV=$FILINGLENS_ENV"
  echo "S3_BUCKET=$FILINGLENS_BUCKET"
  echo "S3_REGION=$AWS_REGION"
  while IFS=$'\t' read -r name value; do
    [ -n "$name" ] || continue
    case "$value" in *"'"*) echo "parameter $name contains a single quote" >&2; exit 1 ;; esac
    echo "${name##*/}='$value'"
  done <<< "$params"
} > .env.tmp
mv .env.tmp .env
for required in ANTHROPIC_API_KEY SEC_USER_AGENT_NAME SEC_USER_AGENT_EMAIL; do
  grep -q "^$required=" .env || echo "WARNING: no SSM parameter /filinglens/$required (run 'make cloud-secrets')"
done
umask 022

# --- Postgres first, then the seed if the database is empty
compose up -d postgres
for _ in $(seq 1 60); do
  compose exec -T postgres pg_isready -U filinglens -d filinglens >/dev/null 2>&1 && break
  sleep 3
done
loaded=$(compose exec -T postgres psql -U filinglens -d filinglens -tAc \
  "select count(*) from information_schema.tables where table_schema = 'silver' and table_name = 'companies'" || echo 0)
if [ "$loaded" = "0" ] && aws s3api head-object --bucket "$FILINGLENS_BUCKET" --key seed/filinglens.dump >/dev/null 2>&1; then
  echo "empty database: restoring seed/filinglens.dump"
  aws s3 cp "s3://$FILINGLENS_BUCKET/seed/filinglens.dump" "$DATA/seed.dump"
  compose exec -T postgres pg_restore -U filinglens -d filinglens --no-owner --exit-on-error \
    < "$DATA/seed.dump"
  rm -f "$DATA/seed.dump"
fi

# --- build and start everything (init applies migrations and checks the bucket)
compose build
compose up -d --remove-orphans
for _ in $(seq 1 90); do
  if curl -fsS http://127.0.0.1:8020/health >/dev/null 2>&1; then
    compose ps --format '{{.Service}}: {{.Status}}'
    # keep the three newest releases (never the live one, even after a rollback)
    current=$(readlink -f "$APP")
    touch "$current"
    find /opt/filinglens/releases -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' \
      | sort -rn | tail -n +4 | cut -d' ' -f2- | while read -r old; do
        if [ "$old" != "$current" ]; then rm -rf "$old"; fi
      done
    docker image prune -f >/dev/null
    echo "deployed $(basename "$(readlink -f "$APP")")"
    exit 0
  fi
  sleep 10
done
compose ps
compose logs --tail 50 init api
echo "the API did not become healthy within 15 minutes" >&2
exit 1
