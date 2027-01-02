#!/usr/bin/env bash
# authelia-cert-renewal.sh
#
# Renew through the restricted host command and verify what OIDC clients see.

set -euo pipefail

AUTH_FQDN="${RD_OPTION_AUTH_FQDN:-auth.example.ts.net}"
RENEW_BEFORE_DAYS="${RD_OPTION_RENEW_BEFORE_DAYS:-21}"
AUTH_PORT="${AUTH_PORT:-9091}"
OIDC_DISCOVERY_URL="${OIDC_DISCOVERY_URL:-https://${AUTH_FQDN}:${AUTH_PORT}/.well-known/openid-configuration}"
AUTOMATIONS_ROOT="${AUTOMATIONS_ROOT:-/opt/automations}"
RESULTS_DIR="$AUTOMATIONS_ROOT/authelia-cert-renewal/results"
RESULTS_FILE="$RESULTS_DIR/latest.json"
EXECUTION_ID="${RD_JOB_EXECID:-unknown}"
RESULT_WRITTEN=0
FAILURE_DETAIL="automation exited before completing"

DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1
[[ "${RD_OPTION_DRY_RUN:-}" == "true" ]] && DRY_RUN=1

log() { echo "[$(date -u +%H:%M:%SZ)] $*"; }
die() { FAILURE_DETAIL="$*"; log "ERROR: $*"; exit 1; }

json_string() {
  local s="$1"
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  printf '"%s"' "$s"
}

write_result() {
  local status="$1" summary_value="$2" detail="${3:-}"
  mkdir -p "$RESULTS_DIR"
  local completed_at tmp_file blocks_json detail_json
  completed_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  tmp_file=$(mktemp "${RESULTS_FILE}.tmp.XXXXXX")
  blocks_json="[]"
  if [[ -n "$detail" ]]; then
    detail_json=$(json_string "$detail")
    blocks_json="[{\"type\":\"message\",\"text\":$detail_json}]"
  fi
  printf '{\n' > "$tmp_file"
  printf '  "schema": "aerie.automation.result.v1",\n' >> "$tmp_file"
  printf '  "automation_id": "authelia-cert-renewal",\n' >> "$tmp_file"
  printf '  "execution_id": %s,\n' "$(json_string "$EXECUTION_ID")" >> "$tmp_file"
  printf '  "status": %s,\n' "$(json_string "$status")" >> "$tmp_file"
  printf '  "completed_at": %s,\n' "$(json_string "$completed_at")" >> "$tmp_file"
  printf '  "summary": {"label": "Certificate", "value": %s},\n' "$(json_string "$summary_value")" >> "$tmp_file"
  printf '  "blocks": %s\n' "$blocks_json" >> "$tmp_file"
  printf '}\n' >> "$tmp_file"
  mv "$tmp_file" "$RESULTS_FILE"
  RESULT_WRITTEN=1
  log "Result artifact written: status=$status summary=$summary_value"
}

write_failure_artifact_on_exit() {
  local code=$?
  if [[ "$code" -ne 0 && "$RESULT_WRITTEN" -eq 0 ]]; then
    set +e
    write_result failure Failed "$FAILURE_DETAIL"
  fi
  exit "$code"
}

trap write_failure_artifact_on_exit EXIT

[[ "$AUTH_FQDN" == "auth.example.ts.net" ]] || die "AUTH_FQDN must remain auth.example.ts.net"
[[ "$AUTH_PORT" =~ ^[0-9]+$ ]] || die "AUTH_PORT must be numeric"
[[ "$RENEW_BEFORE_DAYS" == 21 ]] || die "renew_before_days must match the host policy (21)"

inspect_cert() {
python3 - "$AUTH_FQDN" "$AUTH_PORT" <<'PY'
import datetime
import socket
import ssl
import sys

host = sys.argv[1]
port = int(sys.argv[2])
context = ssl.create_default_context()
with socket.create_connection((host, port), timeout=10) as sock:
    with context.wrap_socket(sock, server_hostname=host) as tls:
        cert = tls.getpeercert()

raw = cert["notAfter"]
expiry = datetime.datetime.strptime(raw, "%b %d %H:%M:%S %Y %Z").replace(
    tzinfo=datetime.timezone.utc
)
now = datetime.datetime.now(datetime.timezone.utc)
seconds_left = int((expiry - now).total_seconds())
days_left = seconds_left // 86400
print(f"{seconds_left} {days_left} {expiry.strftime('%Y-%m-%dT%H:%M:%SZ')}")
PY
}

host_command() {
  /usr/bin/ssh -T -i /home/rundeck/.ssh/authelia_cert_renewal \
    -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
    -o UpdateHostKeys=no -o ConnectTimeout=10 -o ServerAliveInterval=15 \
    -o ServerAliveCountMax=3 root@10.0.0.1 "$1"
}

log "authelia-cert-renewal starting (dry_run=$DRY_RUN)"
outcome=Healthy
if cert_info=$(inspect_cert); then
  read -r seconds_left days_left expiry_iso <<< "$cert_info"
  log "Served certificate expires at $expiry_iso (${days_left}d left)"
else
  log "The served certificate could not be verified"
  seconds_left=0
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  host_command preview || die "Restricted host preview failed. See Rundeck output."
fi

if (( seconds_left <= RENEW_BEFORE_DAYS * 86400 )); then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    write_result success "Would renew" "Dry run verified host access. Current served expiry: ${expiry_iso:-unverified}."
    exit 0
  fi
  host_command renew || die "Host renewal or Nginx reload failed. See Rundeck output."
  for attempt in 1 2 3 4 5; do
    if cert_info=$(inspect_cert); then
      read -r seconds_left days_left expiry_iso <<< "$cert_info"
      if (( seconds_left > RENEW_BEFORE_DAYS * 86400 )); then
        break
      fi
    fi
    sleep 2
  done
  (( seconds_left > RENEW_BEFORE_DAYS * 86400 )) ||
    die "After renewal, the endpoint still does not serve a trusted certificate outside the renewal window (last observed expiry: ${expiry_iso:-unverified})."
  outcome=Renewed
fi

log "Verifying OIDC discovery with strict TLS validation..."
python3 - "$OIDC_DISCOVERY_URL" <<'PY' || die "OIDC discovery failed with strict TLS validation"
import sys
import urllib.request

with urllib.request.urlopen(sys.argv[1], timeout=10) as response:
    if response.status != 200:
        raise SystemExit(f"unexpected HTTP status {response.status}")
PY

write_result success "$outcome" "OIDC discovery verified. Served certificate expires at $expiry_iso (${days_left}d left)."
