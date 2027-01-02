# Authelia Cert Renewal

`authelia-cert-renewal` renews the TLS certificate for
`auth.example.ts.net:9091` on Vinemont. It runs daily at 03:30 UTC
and on demand through Aerie. Stump and Dockhand depend on this endpoint for OIDC
discovery with strict TLS validation.

## Operation

The job checks the live certificate and requests renewal when it expires within
21 days or cannot be verified. The host obtains a certificate through the
`ts-authelia` identity, checks the staged certificate and key, and reloads
`nginx-authelia`. A rerun can reload a fresh pair left on disk by an earlier
attempt. The job verifies the served expiry and OIDC discovery before reporting
success.

Aerie displays **Healthy**, **Renewed**, or **Failed**. Results are written to
`/opt/automations/authelia-cert-renewal/results/latest.json`, and Rundeck logs
include the details of any failed host command. With `dry_run=true`, the job
checks access to the restricted host command and reports **Would renew** when
the live certificate needs attention.

## Host setup

Install Vinemont's `rundeck/authelia-cert-renewal-command.sh` root-owned at
`/boot/config/aerie-automations/authelia-cert-renewal-command.sh`. The sshd
forced command is:

```
restrict,command="/bin/bash /boot/config/aerie-automations/authelia-cert-renewal-command.sh" ssh-ed25519 <public-key>
```

Add the entry to both live and persistent root authorized keys. Create a
dedicated key at `/mnt/user/appdata/rundeck/ssh/authelia_cert_renewal` with
owner UID 1000 and mode 0600. Rundeck uses the existing read-only SSH mount and
pinned known_hosts entry for `10.0.0.1`. The key permits only the fixed
`preview` and `renew` actions.

After a successful Rundeck renewal and dashboard verification, disable the
legacy Unraid `renew-authelia-cert` schedule if active.

## Manual Fallback

The certificate belongs to the `auth` Tailscale node owned by the
`ts-authelia` sidecar. Renew it from that node identity, not from the host
Tailscale daemon.

Preferred path when host SSH is available:

```sh
ssh root@myserver
docker exec ts-authelia tailscale cert \
  --cert-file /var/lib/tailscale/auth.crt \
  --key-file /var/lib/tailscale/auth.key \
  auth.example.ts.net
docker restart nginx-authelia
curl -fsS https://auth.example.ts.net:9091/.well-known/openid-configuration
```

If host SSH is unavailable but Dockhand is reachable, open a terminal for the
`ts-authelia` container in Dockhand and run only the `tailscale cert` command
above from inside that container. Then restart only `nginx-authelia` from
Dockhand and run the same strict `curl` verification from an agent machine.

Do not use `curl -k` for the final check. The failure this automation prevents
is specifically a certificate validation failure in OIDC clients.

Live-tested on 2026-08-23:

1. `ssh root@myserver` did not work because port 22 on the Tailscale address was
   refused. This was not a password failure.
2. Dockhand terminal access to `ts-authelia` worked.
3. The first `tailscale cert` attempt returned
   `500 Internal Server Error: acme: order ... status: invalid`.
4. One controlled retry succeeded and wrote `/var/lib/tailscale/auth.crt` and
   `/var/lib/tailscale/auth.key`.
5. Restarting `nginx-authelia` made strict OIDC discovery succeed.
6. The served certificate then expired on `2026-11-21 14:44:32 UTC`.

Avoid repeated cert retries in a tight loop. Tailscale uses Let's Encrypt for
these certificates, and repeated requests can encounter external ACME or rate
limit failures.

When host SSH access is restored, inspect the Unraid SSH/Tailscale boundary
separately. On 2026-08-23, Tailscale itself showed `myserver` online, but
connections to port 22 on `10.0.0.1` were refused while service ports such
as Dockhand, Rundeck, and Authelia remained reachable. That points to the host
SSH listener or Tailscale SSH configuration, not to OIDC or Authelia.

## Tailscale Sidecar Re-Auth

If `auth.example.ts.net` no longer resolves or `ts-authelia` is
restarting with `invalid key: API key does not exist`, the sidecar has lost its
usable Tailscale login and the bootstrap auth key in
`/mnt/user/appdata/docker-secrets/tailscale-ephemeral.env` has expired or been
deleted.

Recovery:

1. Generate a new tagged Tailscale auth key for `tag:containers`.
2. Update `/mnt/user/appdata/docker-secrets/tailscale-ephemeral.env`:

   ```sh
   TS_AUTHKEY=<new key>
   TS_ACCEPT_DNS=false
   TS_AUTH_ONCE=true
   ```

3. If startup fails with a saved-prefs error that recommends `--reset`, add
   `TS_EXTRA_ARGS=--reset` temporarily.
4. Recreate the Authelia containers so Docker reloads the env file:

   ```sh
   cd /mnt/user/appdata/dockhand/stacks/myserver/authelia
   docker compose --env-file /mnt/user/appdata/docker-secrets/infra.env \
     -f docker-compose.yml up -d --force-recreate ts-authelia nginx-authelia authelia
   ```

5. Once `tailscale status --self` inside `ts-authelia` shows `auth`, remove
   `TS_EXTRA_ARGS=--reset` and recreate the same containers one more time.
6. Verify strict OIDC discovery:

   ```sh
   curl -fsS https://auth.example.ts.net:9091/.well-known/openid-configuration
   ```

Live-tested on 2026-08-28: after adding a fresh auth key, startup still failed
until a one-time `TS_EXTRA_ARGS=--reset` cleared stale saved prefs. With
`TS_AUTH_ONCE=true` and `TS_ACCEPT_DNS=false` retained, a subsequent forced
recreate succeeded without the reset flag.

## Dry Run

From the Rundeck execution environment:

```sh
RD_OPTION_DRY_RUN=true /bin/bash /opt/automations/current/scripts/authelia-cert-renewal.sh
```

Dry run records whether renewal is due and checks the restricted host path.
When renewal is due, **Would renew** describes the preview outcome. Run the
job with dry run disabled to renew and verify strict OIDC discovery.
