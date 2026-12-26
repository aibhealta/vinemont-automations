# Readest Cloud book import

Goal: Kindle KOReader → Readest Cloud → Vinemont's Stump library, with no
phone or Kindle-to-tailnet connection. Readest continues owning device progress
and annotations. This is an additive file importer, not bidirectional sync.

## Verified implementation contract

Reviewed upstream Readest commit `e9490ee4a9eb9c1eda262be279c19cbacb6ba6f2`:

- `apps/readest.koplugin/readest-sync-api.json`: authenticated
  `GET /api/sync?type=books&since=0` returns book records, and
  `GET /api/storage/download?fileKey=...` returns a signed `downloadUrl`.
- `apps/readest.koplugin/library/syncbooks.lua`: cloud keys are
  `{user_id}/Readest/Books/{book_hash}/{book_hash}.{extension}`; the download
  endpoint resolves alternate stored filenames by book hash and extension.
- `apps/readest-app/src/app/api/crosspoint/device/{code,token}/route.ts`:
  device approval with `grant: session` returns an independent user session.
- Session refresh uses the public Supabase URL and anonymous API key from the
  upstream KOReader plugin, bundled in `config/readest-import-auth.json`.
  Update these settings if Readest changes its authentication service. The web
  client's `/runtime-config.js` contains executable JavaScript and can omit both
  values. The importer saves rotated tokens before requesting library metadata.

These are Readest's internal client endpoints, not a guaranteed stable public
integration API. Device approval and two real EPUB downloads were validated on 2026-11-03.
The session has normal account privileges; only the importer's behavior is
read-only toward cloud books. Do not reuse the Kindle's rotating session tokens.

## Manual use

Python 3.9+ on Linux/macOS, standard library only. The account owner approves a
browser link; no password is passed to this script. Session files contain secrets
and must stay in persistent appdata/secrets, outside Git and public libraries.

```sh
python3 scripts/readest-import.py login --session /private/path/readest-session.json
python3 scripts/readest-import.py sync \
  --session /private/path/readest-session.json \
  --state /private/path/readest-state.json \
  --destination /path/to/dedicated/readest-library --dry-run
```

Remove `--dry-run` only after inspecting the account and destination. Dry run may
refresh/persist authentication but never writes library files or import state.
The destination must already exist. Imported EPUB, PDF and CBZ files use title +
full Readest hash to prevent collisions; all other formats are skipped because
the currently deployed Stump supports only those among Readest's book formats.
Downloads publish atomically without replacing existing files, with mode 0644 so
Stump's UID 99 can read them. Partial downloads are removed. A successful import
is recorded immediately; failed downloads retry on later runs. Nothing is
removed from cloud or local storage. Re-running with a different destination
requires separate import state. Keep the dedicated destination and state intact;
the prototype does not repair manually removed imports or reconcile other library
folders. A crash between file publication and state persistence leaves an
existing file requiring manual verification; the next run refuses to overwrite it.

Full metadata pulls avoid a cursor permanently skipping files whose upload was
not ready at first sight. For very large libraries, implement paginated pulls
with a persistent pending queue before scheduling this prototype.

## Scheduled deployment

Rundeck job `aerie/personal/readest-import` runs every 15 minutes. It invokes
`scripts/readest-import.sh`, writes Aerie result artifacts, and appears in the
dashboard automation catalog. `myserver/rundeck/docker-compose.yml` provides
only the dedicated book destination and narrow secret directory:

| Host | Container |
| --- | --- |
| `/mnt/user/media/books/readest` | `/opt/readest-library` |
| `/mnt/user/appdata/docker-secrets/readest-import` | `/opt/readest-secrets` |
| `/mnt/user/appdata/automations/readest-import` | `/opt/automations/readest-import` |

Book destination is owned by uid 1000 and readable by Stump; session directory
is mode 0700, session JSON mode 0600, owned by uid 1000. Stump already mounts
`/mnt/user/media/books` at `/library/books` and watches for folder changes.
No Stump credentials or scan triggers are required.

To reauthorize, pause the job, run `login` against the persistent server-side
session path as uid 1000 with the deployed script, approve the browser code,
and resume the job. Never copy the Kindle's own rotating session tokens.
For a local authorization, transfer the session through SSH into the narrow
secret directory and restore uid 1000 ownership and mode 0600 before running.

## Kindle uploads, progress and privacy

Upload each newly started book with **Upload current book to Readest** in
KOReader. Upstream auto-sync sends progress, notes, stats and book metadata,
but does not automatically upload book files. No built-in batch upload action
was found in the inspected KOReader plugin; for an initial batch, copy files
via USB and import them together in desktop Readest or its web Send page.

Readest remains responsible for Kindle ↔ iPhone progress/annotations. This
job imports only original book bytes. It does not update Stump reading state;
Stump's KOReader x-pointer data is not automatically translated to its web
reader position. Do not enable a second progress writer without defining
conflict handling and verifying compatibility with the deployed Stump version.

Readest Cloud is authenticated and uses HTTPS; it is not established to be
end-to-end encrypted/zero-knowledge. The approved session can obtain readable
EPUBs with no separate content decryption key. The user explicitly chose to
retain Readest Cloud and automate the Stump import after this limitation was
explained. Readest's Docker self-hosted stack is a separate possible migration,
not part of this automation.

Local automated tests cover duplicate prevention, retries, partial-download
cleanup, safe paths, file readability and dry-run behavior. They run in CI
before runtime deployment. Very large libraries should use paginated metadata
pulls with a persistent pending queue instead of this full metadata fetch.
