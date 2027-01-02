# TikTok likes sync (retired from Rundeck)

Marlow runs the six-hour sync and the 30-minute Redownload queue via launchd.
Vinemont still hosts the viewer, catalog, media and search. Keep the existing
exchange, results and history for rollback.

## Rollback

1. Disable both Marlow schedules and confirm the worker has exited.
2. Revert the TikTok retirement commit on main and wait for the Git controller to
   verify the revision. Confirm the restored job still has execution and scheduling
   disabled. Check the exchange for stale requests or claims before proceeding.
3. Inside tiktok-archiver, remove `/data/state/.external-worker` while holding
   `/data/state/.pipeline.lock`. Leave the viewer and cron running.
4. Revert the TikTok pause commit and verify the Git controller deployed the
   revision with both flags enabled. Confirm the next run in Rundeck.

## Original job (local mode)

`tiktok-likes-sync` (Rundeck `aerie/personal/tiktok-likes-sync`) archives your
most recent TikTok likes. It is the archive's only scheduler: Rundeck runs it
every 6 hours (00, 06, 12, 18 server time), and Run syncs immediately, e.g.
right after you log back in to TikTok in Arc. tiktok-archiver no longer runs its
own enumerator or cookie-pull cron jobs (since 2026-12-11), so
every run and every failure shows up here.

## What a run does

1. Drops `state/requests/<execution>.json` into
   `/opt/automations/tiktok-likes-sync` (host
   `/mnt/user/appdata/automations/tiktok-likes-sync`). The tiktok-archiver
   container mounts the same folder at `/data/aerie`.
2. The archiver's per-minute cron tick (`run-sync-requests`) claims the
   request, pulls the latest cookies from `root/tiktok-cookies`, checks the
   login, lists recent likes (`run-enumerator --strict`) and downloads new
   ones (`run-dispatcher`). Progress streams into this job's Rundeck log.
3. The job updates `state/history.json` (last success, when the current failing
   streak began, how many runs in a row failed), writes `results/latest.json`
   for Aerie and exits non-zero on failure.

## Reading the Aerie card

- Success headline: `New: <downloaded this run> · Archive: <total> total`.
  "Downloaded this run" is new items only; "Archive total" is everything in
  the catalog.
- Failure headline: `<reason> · failing since <time>`. The message and metrics
  add how many runs in a row have failed and the last successful sync, so a
  card left alone for days still shows when it broke. The first success after
  a streak notes "Recovered after N failed run(s)".
- Failed downloads stay queued; tiktok-archiver's 30-minute dispatcher cron job
  retries them (it also serves the viewer's Redownload button).

No containers, ports, SSH keys or secrets are involved. The request body is
ignored, so the shared folder can only trigger this fixed pipeline. A run
waits for any hand-started `docker exec run-*` in progress (shared lock).

## Failures

| Reason | Meaning | Fix |
| --- | --- | --- |
| `logged_out` | Exported Arc cookies have no valid TikTok login session | Log in to tiktok.com in Arc, wait about a minute, run again |
| `token_expired` | msToken expired (about 10 days without visiting TikTok in Arc) | Open tiktok.com in Arc, wait about a minute, run again |
| `empty_response` / `empty_liked_feed` | Cookies looked valid but TikTok rejected the session | Same as above. If it persists with fresh cookies, see tiktok-archiver BUGS.md (bot detection) |
| `cookies_missing` / `cookies_pull_failed` | No cookies on the server, or the git pull failed | Check the Mac exporter and the archiver's SSH key |
| `not_picked_up` | No response within 3 minutes | Is `tiktok-archiver` running on an image with `run-sync-requests`? |
| `not_set_up` | Shared folder missing or not writable by uid 1000 | Redeploy the tiktok-archiver stack; its entrypoint creates and chowns it |
| `busy` | Another archiver run held the lock for 30 minutes | Retry later |

The Mac cookie exporter skips its 30-minute debounce while the last export is
logged out or expired, so fresh cookies usually reach the server about a
minute after you log back in.

## Deployment pieces

- Job and script: this repository.
- Archiver side: `root/tiktok-archiver` (`src/sync_requests.py`,
  `docker/run-sync-requests`, crontab, entrypoint).
- Shared mount: `myserver/tiktok-archiver/docker-compose.yml`. Rundeck already
  mounts `/mnt/user/appdata/automations`, so its compose needs no change.
- Dashboard catalog entry: `root/dashboard` `automations.json`.
