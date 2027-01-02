# aerie-automations

Git source of truth for Rundeck-managed Aerie automations.

Aerie (the homelab dashboard) displays and lightly controls automations through Rundeck's
API. This repo holds the automation definitions and scripts. Deployment wiring (the Rundeck
container and compose) lives in `myserver/rundeck/`.

## Layout

```
runbooks/rundeck/jobs/   — Rundeck job YAML reconciled by the host controller
scripts/                 — Shell scripts executed by Rundeck job steps
config/                  — Non-secret runtime configuration
docs/                    — Operations runbooks
  architecture.md        — Deployment architecture, boundaries, and invariants
  operations.md          — Initial setup and how to add new automations
  token-rotation.md      — How the token rotation automation works
.forgejo/workflows/
  validate.yml           — pull-request validation
  deploy.yml             — validation and coherent push-to-main deployment
```

## Automations

| Job | Group | Schedule | What it does |
|-----|-------|----------|--------------|
| `docker-cleanup` | `aerie/ops` | Manual | Cleans unused images, builder cache and bridge networks; preserves volumes |
| `aerie-token-rotation` | `aerie/ops` | 1st & 22nd of month, 03:00 UTC | Rotates Aerie's Rundeck API token before the 30-day expiry |
| `authelia-cert-renewal` | `aerie/ops` | Daily, 03:30 UTC | Renews Authelia's Tailscale certificate and verifies OIDC discovery |
| `readest-import` | `aerie/personal` | Every 15 minutes | Copies new Readest Cloud books into Stump’s watched folder |
| `icloud-photos-sync` | `aerie/personal` | Daily 10 AM Pacific + manual | Backs up new iCloud Photos (ADP on) for each family Apple account to its own Vinemont folder and uploads what each person's Immich account lacks; names who must sign in when Apple's session expires (Run then opens a sign-in page). See [docs/icloud-photos-sync.md](docs/icloud-photos-sync.md) |

## Quick reference

- See `AGENTS.md` for conventions, secret locations, and what NOT to do here.
- See `docs/architecture.md` for the deployment architecture and security model.
- See `docs/operations.md` for deployment, rollback, and key storage.
- See `docs/token-rotation.md` for how the token rotation automation works and failure recovery.
- See `docs/authelia-cert-renewal.md` for Authelia cert renewal and OIDC discovery checks.
- Manual fallback for token rotation: `myserver/rundeck/TOKEN-ROTATION.md`.

- Docker cleanup setup and limits: [docs/docker-cleanup.md](docs/docker-cleanup.md).
