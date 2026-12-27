#!/bin/bash
# Nightly database backup on the AWS server (cron, 05:15 UTC): pg_dump in custom format to
# s3://<bucket>/backups/filinglens-<date>.dump. The bucket's lifecycle rule deletes backups
# after backup_retention_days (14 by default). Restore: README, "Phase 6".
set -euo pipefail
# shellcheck source=/dev/null  # written by user_data
. /etc/filinglens.conf
export PATH=/snap/bin:$PATH AWS_REGION AWS_DEFAULT_REGION
cd /opt/filinglens/app
key="backups/filinglens-$(date -u +%Y-%m-%d).dump"
docker compose -f docker-compose.yml -f docker-compose.aws.yml exec -T postgres \
  pg_dump -U filinglens -d filinglens -Fc \
  | aws s3 cp - "s3://$FILINGLENS_BUCKET/$key"
echo "$(date -u +%FT%TZ) backed up to s3://$FILINGLENS_BUCKET/$key"
