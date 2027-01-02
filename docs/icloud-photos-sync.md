# iCloud Photos backup

`icloud-photos-sync` (Rundeck `aerie/personal/icloud-photos-sync`) backs up the
iCloud Photos libraries of several Apple accounts (the family) on Vinemont,
each into its own folder, `/mnt/user/photos/icloud/library/<name>`. It also
uploads each backup into that person's own Immich account, skipping
everything Immich already has, so the Immich iPhone app's backup can be turned
off. Accounts keep **Advanced Data Protection (ADP)** on; the one requirement
is that **Access iCloud Data on the Web** (named **Allow Data Access** on iOS
26.4+) stays on for each of them.

Rundeck runs it daily at 10:00 AM Pacific, and Run starts a backup immediately.
Each run needs one tap: Apple asks the person's iPhone to approve iCloud web
access (see "Daily approval"). Nothing is ever deleted: not in iCloud, not in the
backup, not in Immich.

## How it works

The backup is done by upstream [icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader)
in the Vinemont `icloud-photos` stack (`myserver/icloud-photos/`). Its runner,
`run-requests.sh`, serves each request with one run that backs up every
account in turn, one icloudpd process per account. It uses `--adp-web-access`
(icloudpd 1.33+), which repeats the consent step that icloud.com performs
under ADP. Upstream labels that flag experimental.

1. The job drops `state/requests/<execution>.json` into
   `/opt/automations/icloud-photos-sync` (host
   `/mnt/user/appdata/automations/icloud-photos-sync`). The container mounts the
   same folder at `/aerie`.
2. The runner adopts the request into a run within ~15 s. Each account's log
   (`state/logs/<run>-<name>.log`) streams into this job's Rundeck output.
3. Each account's pass is incremental: it stops after 200 consecutive photos
   that are already on disk (`--until-found 200`). A full pass runs instead if
   that account's last cleanly finished full pass is over 7 days old, or if
   there has never been one. A full pass lists the whole library but skips
   files it already has; it is also what finishes an interrupted first
   download.
4. The `icloud-photos-upload` sidecar uploads each account's new files to its
   Immich user (see "Uploading to Immich") and writes `state/immich.json`. The
   job waits up to 5 minutes for that pass. One account's failure never stops
   the others.
5. The job writes `results/latest.json` and `state/history.json`, then exits
   non-zero on failure.

If no request arrives for 26 hours, the container runs a backup on its own,
so a Rundeck outage does not stop backups. (26, not 24, so that it never races
the daily run, even when the clocks change.)

## Daily approval

With ADP on, Apple's web access approval lasts
[about an hour](https://support.apple.com/en-us/102630), so practically every
run asks the iPhone again. That is why the job runs once a day at a time when
the owner is awake, rather than every 6 hours. icloudpd waits 2 minutes per
request (fixed in its code) and then asks again; the runner lets it ask 5 times
(`APPROVAL_TRIES`), about 10 minutes in all. If nobody approves, the run fails
with `approval_timeout` and the next run, scheduled or not, asks again: a missed
day needs nothing. Keep the Immich app's own backup on as a safety net.

## Accounts (adding a family member)

Each account is one or two small files under
`/mnt/user/appdata/docker-secrets/icloud-photos/` (outside git), read at every
run, so adding, pausing or removing someone needs no redeploy. `<name>` is
lowercase letters, digits and dashes (e.g. `mom`); it names the person's
folders everywhere.

| File | Contents | Read by |
| --- | --- | --- |
| `apple/<name>.env` | `APPLE_ID=<their Apple ID email>` | icloudpd (backup) |
| `immich/<name>.env` | `IMMICH_API_KEY=<a key of their Immich user>` | upload sidecar (optional) |

Their folders: the backup in `/mnt/user/photos/icloud/library/<name>/`
(year/month/day), the Apple session and consent in
`/mnt/user/appdata/icloud-photos/sessions/<name>/`, and the upload ledger in
`/mnt/user/appdata/icloud-photos/immich/<name>.db`.

To add someone:

1. On their iPhone, confirm **Access iCloud Data on the Web** is on.
2. Create `apple/<name>.env` (mode 640, owner `root:1000`). The next run finds
   that they need to sign in. When they are ready, with their iPhone at hand
   for the 2FA code and the web access approval, click Run and sign in (see
   "Signing in").
3. For Immich (optional; without it they are backed up only): create their
   Immich user, sign in to Immich as them, create an API key with
   `asset.upload` and `user.read`, and save it as `immich/<name>.env`.
   `UPLOAD_MODE` applies to every account and has been `upload` since
   2026-12-22, so their first pass uploads straight away. To check their
   counts first (see "First rollout"), set it back to `report` and redeploy
   before adding the key. If they use the Immich phone app, it must be v3 or
   later: Immich 4 refuses older apps.

Safety rails:

- A file whose name breaks the rules, or that has no `APPLE_ID=` line, is
  reported on the card (`Account file ignored`) and fails the run; it is
  never skipped silently. `export APPLE_ID=…` and quotes are fine.
- Each name is pinned to the Apple ID of its first successful pass. If the
  file later holds a different Apple ID, that account is not backed up
  (`apple_id_changed`) rather than mixing two people's photos in one folder.
- Each name is likewise pinned to the Immich user its first upload went to. A
  key belonging to someone else later stops that account's uploads.
- To pause someone, rename `apple/<name>.env` to `<name>.env.off`. Their
  folders stay.

The iCloud **Shared Library** (iCloud Shared Photo Library) is not backed
up: icloudpd downloads each account's personal library by default. Photos
someone moved into a Shared Library need a follow-up (`--library`).

## Uploading to Immich

The upload sidecar (`myserver icloud-photos/upload.py`) uses Immich's normal
upload API with each person's key, so Immich keeps real checksums and treats
these exactly like the iPhone app's uploads:

- Before uploading, Immich's own duplicate check (`/assets/bulk-upload-check`,
  that user only) is asked about the file's SHA-1. A match in **any** state
  (timeline, archive, hidden, Locked Folder, trash) means "already there", so
  photos the app already backed up are not doubled, Locked Folder photos stay
  private, and photos trashed in Immich are not brought back.
- Every file's outcome and SHA-1 are kept in the account's ledger. Content
  uploaded or found once is never uploaded again, even after it is deleted
  from Immich, and even if it shows up under a new path (a photo re-dated in
  iCloud lands in another day folder).
- A Live Photo's video follows its still: `IMG_1_HEVC.MOV` with `IMG_1.HEIC`,
  `IMG_1.MOV` with `IMG_1.JPG`, both stamped with the same time (icloudpd's
  naming). If the still was already in Immich, its video is not uploaded
  either. Immich links an uploaded still and video itself. Any other video,
  such as an iPad clip that happens to share a photo's name, is checked on
  its own.
- A file Immich refuses as invalid (HTTP 400, 415, 422) is recorded as
  `refused` and not retried. Any other upload failure is retried next pass,
  and the pass moves on to the next file; three failures in a row mean Immich
  is down, and the pass stops (`immich_failed`).
- Immich is never changed or deleted from. A file with different bytes
  (edited, converted) is uploaded as its own photo; Immich's Duplicates page
  is where to review look-alikes.
- Because Immich holds its own copy, each photo is stored twice on the array:
  once in the backup, once in Immich's library.

**Switch** (`myserver/icloud-photos/docker-compose.yml`, upload service):
`UPLOAD_MODE=report` (the script's default) uploads nothing. It counts what
would be uploaded and lists those files in `state/immich-report-<name>.txt`.
`upload` uploads. It is one setting for all accounts, and the compose file has
set it to `upload` since 2026-12-22.

**First rollout:**
1. Run the first backup with `UPLOAD_MODE=report`.
2. Check the card's `would be uploaded` and `already in Immich` counts for your
   account. Photos taken while the app was backing up should be "already in
   Immich". Spot-check a few files from the report list. If photos the app
   clearly backed up show as "would be uploaded", their bytes differ and
   uploading would double them: stop and investigate before switching.
3. Switch to `upload`.
4. Keep the app's backup on: scheduled runs depend on someone approving them
   (see "Daily approval").

Done for the owner's account on 2026-12-22: the first full pass (22,099
files) found 15,634 files already in Immich byte-for-byte and 1,025 missing,
nearly all photos the app had never backed up (325 of 332 on 2026-11-29). The
switch to `upload` then sent 1,767 files, Live Photo videos included, with no
failures.

## Signing in (first run and when Apple expires a session)

When an account's saved session is not accepted, icloudpd waits in its web UI
for that Apple ID's password and 2FA code, and Apple may prompt the person's
devices. So that sign-in happens when the person expects it, and one person's
expired session never holds up the others:

1. **Backup phase** (every run): every account in name order. One that needs
   a password or 2FA code is stopped at once and marked; the card names it.
   Marked accounts skip this phase until they sign in. A missing web access
   approval does not mark the account.
2. **Sign-in phase** (only in a run started with **Run**; scheduled and
   fallback runs skip it): marked accounts, one at a time, least recently
   offered first (Rundeck's execution type, printed at the top of the job
   output, tells the two apart). icloudpd runs with `--auth-only`, so the page is just the
   sign-in, never a long download. It stays up for up to an hour, and is
   never closed within 5 minutes of it changing state (someone entering a
   code). A page nobody uses ends the phase; others wait for the next Run.
   After each page, nothing listens for 30 seconds, so a stale page can't
   send one person's code to another's Apple ID.
3. Accounts that signed in are backed up straight away, in the same run.

If the job already returned a sign-in link and the backup finished afterwards,
Rundeck's **mode = verify** checks the failed request's saved answer against
the latest backup and its Immich pass. Use it once they have finished, within
26 hours. It publishes the original completion time without prompting Apple.
Scheduled runs and Aerie's Run button still default to **backup**.

To sign someone in:

1. When they are ready (iPhone at hand), click **Run**. Once the other
   accounts are backed up, the job fails with `Sign-in needed` and a
   **Sign in: <name>** link naming whose page is up. (If Apple turns out to
   want only the iPhone approval, there is no page to use: the job waits and
   reports how the backup ended.)
2. Open `https://icloud.example.com` (Authelia-gated, admin only). The page names
   the Apple ID it is asking for. If it shows Bad Gateway, the other accounts
   are still being backed up: wait for the card's link. While a page is up,
   don't click Run again; that request waits until the page closes.
3. Enter that Apple ID's password, then the 2FA code from that person's
   iPhone. If no code arrives, they can get one on the iPhone under
   Settings > [their name] > Sign-In & Security > Get Verification Code.
4. Approve the **iCloud web access** request on that person's iPhone. It is
   asked up to 5 times, 2 minutes each.

A scheduled run can also cause one 2FA prompt when that trust expires. The
account is then marked and waits for Run, so this happens once per lapse.

Passwords are never stored, only Apple's session cookies and consent. Apple
decides how long these stay valid; expect to sign in again every few months
per person, and whenever an Apple ID password changes.

Two failures that happen after sign-in never make icloudpd exit on its own
(it retries forever): web access switched off, and the web access approval
timing out. The runner watches icloudpd's log for both and stops the pass
(`web_access_off`, `approval_timeout`). A pass whose log has not grown for 3
hours, outside a sign-in page, is stopped as `stalled`. So one person's
problem never holds up the rest.

## Reading the Aerie card

- Success: `New: N file(s)` downloaded across all accounts this run.
- One line per account, from its latest pass even when this run ended early:
  `OK` or the failure, new files and when, and its last full pass. Then
  `<name> in Immich`: in report mode, how many would be uploaded and how many
  are already there; in upload mode, uploads this pass and all-time totals;
  or `not uploaded (no Immich key)`. The arrow shows which Immich user the
  account uploads to.
- `Ignored account file` lines for files the runner could not use.
- `Last Immich pass`: when the upload sidecar last finished a pass. Failed and
  unreadable files show on the account's Immich line; they are retried.
- `Still downloading` (green, but neither a success nor a failure in the
  history): the run outlasted the job's 60-minute window, normal during a
  first backup; the runner stops a pass that stops making progress. It turns
  red instead if an account is waiting for sign-in.
- Failure: `<reason>: <accounts> · failing since <time>`, with the streak
  length and the last success; the message says what to do for each account.

## Failures

| Reason | Meaning | Fix |
| --- | --- | --- |
| `sign_in_needed` | Apple wants that account's password or a 2FA code | Click Run when they are ready, then sign in as above |
| `approval_timeout` | The iCloud web access request was not approved in time | Nothing: the next daily run asks again. Or click Run when they can approve it on their iPhone |
| `web_access_off` | "Access iCloud Data on the Web" is off for that account | Turn it on in their iPhone Settings > [name] > iCloud, then Run |
| `stalled` | icloudpd made no progress for 3 hours and was stopped | Nothing if it is a one-off; if it repeats, read the run log |
| `missing_result` | The runner skipped an account without a result (corrupt state file) | Check `state/accounts/<name>/`; the container log says more |
| `apple_id_changed` | The account file holds a different Apple ID than before | Fix the file; for a deliberately new Apple ID use a new name, or delete `state/accounts/<name>/apple-id` |
| `bad_account_file` | An account file was ignored (bad name, no `APPLE_ID=`) | Rename or fix it as the card says |
| `not_configured` | No usable `apple/<name>.env` | Add one (see "Accounts"); no redeploy needed |
| `not_picked_up` | No runner adopted the request within 2 minutes | Is the `icloud-photos` container running? |
| `not_set_up` | Shared folder missing or not writable by uid 1000 | Deploy the icloud-photos stack; its runner creates and chowns it |
| `interrupted` | The container stopped mid-run | Nothing; the next run continues |
| `exit_N` | icloudpd exited non-zero | See the run log in the execution |
| `immich_failed` | Backup fine, but an account's upload failed (Immich down, key missing a permission, key now belongs to another user) | Fix it; the next pass uploads everything still pending |
| `immich_stale` | The upload sidecar has not finished a pass in 26 hours and is not working on one | Check the `icloud-photos-upload` container and its log |

## Deployment pieces

- Job and script: this repository.
- Container, runner and uploader: `myserver/icloud-photos/`. The admin-only
  Authelia rule for `icloud.<domain>` is in `myserver/authelia/configuration.yml`.
- Accounts and keys: `/mnt/user/appdata/docker-secrets/icloud-photos/`
  (`apple/` mounted read-only into icloudpd, `immich/` into the uploader).
- Immich needs no change: uploads go through its API, per person, with keys
  that have `asset.upload` and `user.read`.
