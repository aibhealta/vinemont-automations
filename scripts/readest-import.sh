#!/usr/bin/env bash
set -euo pipefail
exec python3 /opt/automations/current/scripts/readest-import.py sync \
  --session /opt/readest-secrets/session.json \
  --state /opt/automations/readest-import/state/imported.json \
  --destination /opt/readest-library \
  --result /opt/automations/readest-import/results/latest.json
