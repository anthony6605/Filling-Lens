#!/bin/bash
# Shellcheck every script the server runs: the two in infra/server/, user_data as Terraform
# renders it, and the filinglens-deploy script user_data writes. Needs Docker only.
set -euo pipefail
cd "$(dirname "$0")"
TF_IMAGE=${TF_IMAGE:-hashicorp/terraform:1.17.3}
SHELLCHECK_IMAGE=${SHELLCHECK_IMAGE:-koalaman/shellcheck:v0.11.0}
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# `terraform console` prints the rendered string as a <<EOT heredoc: drop its first/last line.
echo 'templatefile("user_data.sh.tftpl", {region = "us-east-1", bucket = "filinglens-123456789012-us-east-1", filinglens_env = "full"})' \
  | docker run --rm -i -v "$PWD:/infra" -w /infra --entrypoint terraform "$TF_IMAGE" console \
  | sed '1d;$d' > "$out/user_data.sh"
sed -n "/<<'DEPLOY'/,/^DEPLOY$/p" "$out/user_data.sh" | sed '1d;$d' > "$out/filinglens-deploy.sh"
[ -s "$out/user_data.sh" ] && [ -s "$out/filinglens-deploy.sh" ] || { echo "rendering failed" >&2; exit 1; }

docker run --rm -v "$PWD/server:/mnt/server:ro" -v "$out:/mnt/rendered:ro" "$SHELLCHECK_IMAGE" \
  /mnt/server/deploy.sh /mnt/server/backup.sh /mnt/rendered/user_data.sh /mnt/rendered/filinglens-deploy.sh
echo "shellcheck: ok (deploy.sh, backup.sh, user_data, filinglens-deploy)"
