#!/usr/bin/env bash
# Fetch secrets from Infisical and export them for docker-compose.
# Source this before `docker compose up`: . deploy/env.sh
set -euo pipefail

. ~/remote/.secrets

T=$(curl -s -X POST "$INFISICAL_ADDR/api/v1/auth/universal-auth/login" \
     -H "Content-Type: application/json" \
     -d "{\"clientId\":\"$INFISICAL_CLIENT_ID\",\"clientSecret\":\"$INFISICAL_CLIENT_SECRET\"}" \
   | jq -r .accessToken)

_fetch() {
  curl -s "$INFISICAL_ADDR/api/v3/secrets/raw/$1?workspaceId=7b7359b8-4664-428c-b08e-7c77133cda2b&environment=prod&secretPath=/flight-data/" \
       -H "Authorization: Bearer $T" | jq -r .secret.secretValue
}

export INFLUXDB_TOKEN=$(_fetch INFLUX_MAVGUARD_WRITE_TOKEN)

if [ -z "$INFLUXDB_TOKEN" ] || [ "$INFLUXDB_TOKEN" = "null" ]; then
  echo "ERROR: failed to fetch INFLUX_MAVGUARD_WRITE_TOKEN from Infisical" >&2
  return 1 2>/dev/null || exit 1
fi

echo "InfluxDB token loaded from Infisical"
