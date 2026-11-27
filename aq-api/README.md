# aq-api - AQ Learning application backend

Node.js (Express 5 + the built-in `node:sqlite`) service that owns the application data: users, playlists, videos, watch
progress and notes records. The Python service (`D:\AQspace\lecture-notes-ai`) stays the **AI/media worker only**; this API
proxies to it and caches its results by video id. It also serves the UI (`D:\AQspace\lecture-notes-ui`) so one origin
(`http://127.0.0.1:5180/`) serves UI and API.

```
browser (UI, localStorage = offline cache)
   |  same origin
aq-api  :5180   users / playlists / videos / progress / notes records     data/aq.db (SQLite)
   |  server-to-server, loopback only
notes service (Python / Flask) :5055   transcribe + generate notes (jobs live in its memory)
```

Not related to `D:\AQspace\backend` / `frontend` (the separate OAuth app) - see "Plugging in OAuth" below.

## How the code is organized

Every file starts with a short header saying **what** it does, **how it fits**, and **what to read next**.

```
src/
  server.js              entry point (npm start): load config, listen, shut down cleanly
  app.js                 builds the Express app: wires services + middleware + routers in order
  config/
    load-config.js       every setting / environment variable in one place
  middleware/
    security-headers.js  CSP and other security headers
    request-logger.js    one console line per request
    local-only.js        host guard (DNS rebinding) + CORS for local pages
    rate-limit.js        per-IP fixed-window limiter ("general" and "heavy")
    auth.js              sets req.user (single local user today; OAuth hook)
    error-handler.js     404 fallback + JSON error replies
  routes/
    index.js             builds /api/v1 and shows the middleware order
    health.js me.js sync.js playlists.js progress.js notes.js smart.js ai.js youtube-import.js
    fonts.js             /static/fonts/* proxied from the worker
    ui-static.js         serves lecture-notes-ui (web assets only, no "." / "_" path parts)
  services/
    worker-client.js     HTTP client for the Python worker (127.0.0.1:5055)
    notes-service.js     notes jobs: start, poll, cache, expire, stream files
    smart-service.js     smart playlist runs: fingerprint, poll, store result
    ai-keys-service.js   "bring your own AI key": users' provider keys, task -> provider, key resolution
    key-box.js           AES-256-GCM encryption of stored keys (master secret AQ_KEY_SECRET / data/.key-secret)
    job-helpers.js       shared per-key lock, progress mapping, error mapping
  db/
    database.js          open SQLite, run sql/*.sql migrations, tx()
    repository.js        combines the repo files into one `repo` object
    users-repo.js playlists-repo.js progress-repo.js sync-import-repo.js
    playlist-helpers.js  shared row lookups / JSON shaping / appendVideos
  dev/                   developer tools under /dev (index.js lists the files)
    tracker.js ring-buffer.js dev-log-store.js mask-path.js history-tools.js service-logs.js dev-router.js
  utils/
    http-errors.js       HttpError + bad / notFound / conflict
    validate.js          input checks (ids, names, durations, videos)
    pipe-file.js         stream a worker response to the browser
dev-ui/                  static pages for /dev
sql/                     database migrations
test/                    node:test suites (npm test)
```

### Request lifecycle

```
request
  -> middleware   security-headers -> request-logger -> local-only (host guard, CORS) -> dev tracker
  -> router       /api/v1 (routes/index.js): rate limit -> health | auth -> JSON parser -> area router
  -> service      notes-service / smart-service (or the repository directly for playlists/progress)
  -> worker / db  worker-client.js (Python on :5055) and db/*-repo.js (SQLite)
  <- reply        JSON; any thrown HttpError is turned into {error, code?} by error-handler.js
```

Anything outside `/api` goes to `/dev` (developer tools), `/static/fonts` (from the worker) or the UI files.

### Where to start reading

1. `src/server.js` -> `src/app.js` (the whole wiring on one screen)
2. `src/routes/index.js` (every API area and the middleware order)
3. One area end to end, e.g. `routes/notes.js` -> `services/notes-service.js` -> `services/worker-client.js`
4. `src/db/repository.js` and the repo files for the data side

## Run

Needs Node 24+ (uses `node:sqlite`, `fetch`). Only dependency: `express`.

```
cd D:\AQspace\aq-api
npm install
npm start            # http://127.0.0.1:5180/   (UI + API)
npm test             # node:test, no network needed (a mock Python service is started by the tests)
```

For "Get notes" start the Python service too (`D:\AQspace\lecture-notes-ai\start.ps1`, port 5055). Without it everything else works
and notes calls answer `503 {"code":"py_offline"}`.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `5180` | listen port (the host is always `127.0.0.1`) |
| `DB_FILE` | `aq-api/data/aq.db` | SQLite file (created, migrated on start; `:memory:` works for experiments) |
| `UI_DIR` | `../lecture-notes-ui` | folder served statically |
| `PY_NOTES_URL` | `http://127.0.0.1:5055` | the Python notes service. Must be loopback unless `ALLOW_REMOTE_PY=1` |
| `PY_NOTES_PROVIDER` | `groq` | provider name sent to Python when starting a notes job |
| `PY_SMART_PROVIDER` | `gemini` | provider name sent to Python when starting a smart playlist run (`gemini` or `groq`) |
| `PY_SMART_MODEL` | (empty) | optional model name for smart runs; empty = the worker's default for that provider |
| `NOTES_REQUIRE_MEMBERSHIP` | `1` | `0` lets any user start notes for any video id (default: only videos in their own playlists) |
| `RATE_LIMIT_PER_MIN` | `600` | requests per IP per minute for `/api/v1` |
| `RATE_LIMIT_HEAVY_PER_MIN` | `20` | starting notes / smart runs, YouTube imports and AI key saves/tests per IP per minute |
| `AQ_KEY_SECRET` | (empty) | master secret that encrypts users' AI keys: base64 of exactly 32 bytes (e.g. `node -e "console.log(require('crypto').randomBytes(32).toString('base64'))"`). Empty = a random secret is created once in `AQ_KEY_SECRET_FILE`. Changing/losing it makes stored keys unreadable (users reconnect them) |
| `AQ_KEY_SECRET_FILE` | `aq-api/data/.key-secret` | where the auto-generated secret lives (created on the first saved key, owner-only permissions; `data/` is gitignored) |
| `BODY_LIMIT` | `256kb` | JSON body limit (`/sync/import` allows 2mb) |
| `LOG` | `1` | `0` silences the request log (method, path, status, time - never query strings, headers or bodies) |

## Endpoints (`/api/v1`)

All JSON. Errors: `{"error": "message"}` with 400 (validation), 403 (origin / permission), 404, 409 (conflict, e.g. duplicate name or video),
413, 422 (Python refused the job), 409 `{error, code: "ai_key_required", provider, task}` (an AI start needs a key, see below), 429 (rate limit or Python busy, with `Retry-After`), 502/503 (Python problems).
Everything except `health` runs through `authenticate` and is scoped to `req.user`.

| Method + path | Purpose |
|---|---|
| `GET /health` (`?deep=1` also pings Python) | liveness: `{ok, service, version, db, notesService?}` (no auth) |
| `GET /me` | `{user, bootstrapped}` (`bootstrapped` = localStorage data was imported once) |
| `GET /playlists` (`?include=videos`) | the user's playlists with `videoCount`, `durationSec` |
| `POST /playlists` | `{name, description?, id?, videos?, source?}` -> 201 `{playlist, added, skipped}`; 409 on a duplicate name (case-insensitive) |
| `GET /playlists/:id` | playlist with ordered `videos` |
| `PATCH /playlists/:id` | `{name?, description?}` |
| `DELETE /playlists/:id` | 204 |
| `POST /playlists/:id/videos` | one video `{id, title?, channel?, duration?, position?}` -> 201 `{video}` (409 if present), or a batch `{videos:[...]}` -> `{added, skipped, playlist}` (max 500; invalid/duplicate entries are skipped and counted) |
| `PUT /playlists/:id/videos/order` | `{order:[videoId,...]}` - every video of the playlist exactly once, in the new order |
| `PATCH /playlists/:id/videos/:videoId` | `{title?, channel?, duration?, position?}` (edit and/or move) |
| `DELETE /playlists/:id/videos/:videoId` | 204, positions are compacted |
| `GET /progress` | `{progress: {videoId: {pos, dur, done, updated}}}` (same shape as the UI's `aq.watch.v1`) |
| `GET /progress/:videoId` / `PUT /progress/:videoId` | `PUT {pos, dur, done, updated?}`; an `updated` older than the stored one is ignored (`stale: true`) |
| `GET /notes` | every record that is queued / running / ready (database only) |
| `GET /notes/:videoId` | `{state: none\|queued\|running\|ready\|error, pct, stage, message, error, jobId, pages}` (refreshes from Python; `pages` = notebook pages already readable while running) |
| `POST /notes/:videoId` | start notes. **Cache:** ready -> 200 immediately (`cached:true`); already running -> 200 with its progress; otherwise starts one Python job -> 202. One live job per video across all users |
| `GET /notes/:videoId/html`, `/pdf` | streams the finished file from Python (404 when not ready or expired) |
| `GET /notes/:videoId/draft` | live preview while running: the pages finished so far (404 until the first pages exist) |
| `POST /playlists/:id/smart` | smart arrangement + topics to cover (the playlist name is the learning goal). 404 unknown playlist, 422 when it has < 2 or > 20 videos. **Cache:** a queued / running / ready run with the same fingerprint (sha256 of the goal + the sorted video ids) is returned -> 200 with `cached:true`; otherwise one Python job is started -> 202. A failed run never blocks a new one. Heavy rate limiter |
| `GET /playlists/:id/smart` | the latest run of that playlist: `{state: none\|queued\|running\|ready\|error, pct, stage, message, error, fingerprint, current, generatedAt, provider, model, result?, usage?}`. `current:false` = the playlist changed since the run (the result is still returned). `result`/`usage` only when `ready`; they are stored in SQLite, so they survive restarts. Refreshes from Python while running; a Python 404 (restart) -> `error` "The analysis was interrupted - run it again" |
| `GET /ai` | "bring your own AI key" overview: `{providers: [{id, label, prefix, keyUrl, connected, last4, status: ok\|failing\|missing, checkedAt, serverKey}], tasks: {notes\|smart\|assistant\|doubts: {provider, ready, default}}}`. `ready` = the user has a key for that provider or the worker has a server key. Never returns key material except `last4` |
| `PUT /ai/keys/:provider` | `{key}` (`^[A-Za-z0-9_\-.]{20,200}$`). Tested via the worker (`POST /api/keys/test`), then encrypted and saved -> 200 `{provider, connected: true, last4, status: "ok"}`. 400 on bad format / unknown provider, or `{error, kind: invalid\|quota\|network\|other}` when the key does not work (not saved); 502 `py_offline` when the worker is down. Heavy rate limiter |
| `POST /ai/keys/:provider/test` | re-tests the saved key and updates `status`/`checkedAt`: 200 same shape as PUT; a key that stopped working -> `status: "failing"` plus `error`, `kind`. 404 when no key is saved. Heavy rate limiter |
| `DELETE /ai/keys/:provider` | 204 |
| `PUT /ai/tasks/:task` | `{provider}` (or `null` = back to the default) -> `{task, provider, ready, default}`; 400 for an unknown task / provider |
| `GET /import/youtube?url=` | proxies Python `/api/playlist` (only the validated `list=` id is forwarded, as a canonical URL) |
| `POST /sync/import` | `{mode: "merge"\|"replace", playlists, progress}`: one-time import of the browser's localStorage, also used to push offline edits. Lenient (bad entries dropped); returns the full resulting state |

Also: `GET /static/fonts/:file` (not under `/api`) streams the fonts the generated notes page references from Python.

**Bring your own AI key.** Providers: `gemini`, `groq`, `nvidia`, `xai`, `huggingface` (`colab` is not BYOK). Tasks and their defaults:
`notes` = `PY_NOTES_PROVIDER`, `smart` = `PY_SMART_PROVIDER`, `assistant` = `groq`, `doubts` = `nvidia`; a user's `PUT /ai/tasks/:task` wins.
When `POST /notes/:videoId` or `POST /playlists/:id/smart` has to start a new worker job, the provider for the task is resolved:
the user's saved key -> decrypted at that moment and sent to the worker as `api_key`; else the worker's own key
(`GET {PY_NOTES_URL}/api/providers` -> `server_key`, cached 60 s) -> no key is sent; else `409 {error: "Connect <Label> to use this feature.",
code: "ai_key_required", provider, task}`. Cached / running notes and runs never need a key. A smart run with a non-default provider
ignores `PY_SMART_MODEL` (that model belongs to `PY_SMART_PROVIDER`).

Smart runs (`sql/002_smart_runs.sql`, table `smart_runs`) are kept per playlist (deleted with it). The stored result must be a JSON object of at most 512 KB, otherwise the run becomes an `error`.

Notes records expire when Python forgets a job (restart): a definitive 404 from Python marks the record `expired`
(status becomes `none`) and a new `POST` starts a fresh job. Network errors never expire anything.

### Validation limits

Video id `[A-Za-z0-9_-]{11}`; playlist id (slug) `[a-z0-9][a-z0-9-]{0,47}` (generated from the name, kept stable on rename); name 1-60,
description 0-160, title 150, channel 80 (long titles are truncated, long names are rejected); durations `m:ss` / `h:mm:ss` or seconds, < 100 h.

## Schema (`sql/001_init.sql`, applied by `src/db/database.js`, tracked in `schema_migrations`)

| Table | Columns / notes |
|---|---|
| `users` | `id`, `external_id` (UNIQUE, the OAuth subject), `name`, `email`, `bootstrapped_at`, `created_at`. Row 1 = `local` |
| `videos` | `id` (11 chars), `title`, `channel`, `duration_sec` - registry that playlists, progress and notes point to |
| `playlists` | `pk`, `user_id`, `slug` (public id, UNIQUE per user), `name` (UNIQUE per user, NOCASE), `description`, `source_list_id`, `source_imported_at`, `created_at`, `updated_at` |
| `playlist_videos` | PK `(playlist_pk, video_id)`, `position` (0..n-1), per-entry `title`, `channel`, `duration_sec`, `added_at` (cascade on playlist delete) |
| `watch_progress` | PK `(user_id, video_id)`, `pos_sec`, `dur_sec`, `done`, `updated_ms` |
| `smart_runs` (`002`) | `playlist_pk` (cascade), `fingerprint`, `job_id`, `status` queued/running/done/error, `pct`, `stage`, `message`, `error`, `provider`, `model`, `result_json`, `usage_json`, `checked_at`. Partial UNIQUE index on `(playlist_pk, fingerprint)` where status in (queued, running, done) |
| `notes_jobs` | `video_id`, `job_id` (Python), `status` queued/running/done/error/expired, `pct`, `stage`, `message`, `error`, `requested_by`, `checked_at`, `pages` (`003`). Partial UNIQUE index on `video_id` where status in (queued, running, done) = one live job per video |
| `ai_keys` (`004`) | PK `(user_id, provider)` (cascade on user delete), `ciphertext`, `iv` (12 random bytes), `tag` (GCM) - AES-256-GCM with AAD `userId:provider`; `last4`, `status` ok/failing, `checked_at`, `created_at`, `updated_at`. The plain key is never stored |
| `ai_task_providers` (`004`) | PK `(user_id, task)` (cascade), `provider`, `updated_at` - the user's choice of provider per task |

All SQL is parameterized (`?`); there is no string-built SQL with user input. New migrations: add `sql/005_*.sql` (next number).

## Security notes

- Binds `127.0.0.1` only; `Host` must be `localhost` / `127.0.0.1` / `[::1]` (DNS-rebinding guard).
- CORS: only `http://localhost|127.0.0.1[:port]` origins; a non-local `Origin` on POST/PUT/PATCH/DELETE is rejected (403). Bodies must be `application/json` (forms are not parsed).
- Headers written by hand (`src/middleware/security-headers.js`, `local-only.js`, `rate-limit.js`): nosniff, frame options, referrer policy, CORP/COOP, permissions policy, CSP (strict for the API; the UI gets a CSP that allows only itself, Google Fonts, YouTube embeds/thumbnails/oEmbed), `Cache-Control: no-store` on `/api`.
- In-memory per-IP rate limit (general + a stricter one for notes start / imports); JSON body limits; errors never include stack traces.
- Static serving only for web asset extensions, never dot-files, `_landing-backup`, `*.ps1` or docs.
- Python is called only on fixed paths with validated ids; `PY_NOTES_URL` must be loopback; redirects from Python are refused.
- Logs contain method, path, status, time only.
- AI keys: only ever in request bodies (never URLs), encrypted at rest (AES-256-GCM, see `AQ_KEY_SECRET`), decrypted only when a job is sent to the worker,
  never echoed back (only `last4`; worker messages are scrubbed of the key), never logged (the request logger and the `/dev` tracker record no bodies).
  `/ai` responses are `Cache-Control: no-store`.

## Plugging in OAuth later

Every `/api/v1` route (except `health`) runs one middleware, `authenticate(req, res, next)` (`src/middleware/auth.js`), and then only uses
`req.user.id`. Today it is `localAuth` (always user 1, `local`). To use the OAuth app (`D:\AQspace\backend`):

1. Write an authenticator, e.g. verify the session cookie / `Authorization: Bearer` token the OAuth app issued (shared secret or JWKS), read `sub`, `name`, `email`.
2. Map it to a row: `const id = repo.upsertExternalUser(sub, name, email)` (uses `users.external_id`; `app.locals.repo` exposes the repo).
3. `req.user = { id, name }; next()` - or `next(new HttpError(401, "Sign in required."))`.
4. Pass it in: `createApp(config, { authenticate: myAuth })` in `src/server.js`.

Nothing else changes: every query is already filtered by `user_id`, and notes records are shared on purpose (one job per video).
Because the session will be cookie-based, keep the `Origin` check in `cors` (it is the CSRF defence) and add `SameSite=Lax; HttpOnly` on the cookie.
The built-in local user can be migrated by setting `external_id` on row 1 to the owner's OAuth subject.

## UI integration (`lecture-notes-ui`)

- `api.js` (new) detects the API (same origin, else `http://127.0.0.1:5180`), loads playlists and progress on start, imports the old localStorage data once (`/sync/import`, decided by `bootstrapped`), and writes every change through in order. If a write cannot be sent it sets `aq.dirty.v1` and the whole local state is pushed on the next successful connection.
- `store.js` calls `AQ.api.record(...)` after each mutation; localStorage stays the offline cache / fallback, and every store function is still synchronous.
- `notes.js` uses `/api/v1/notes/*` when the API is available (server-side cache, one job per video), else talks to `:5055` directly. `importpl.js` uses `/api/v1/import/youtube` in the same way.

Conflict policy: the server wins on start when nothing is pending; local wins when there are unsent (offline) edits.

## Developer tracker (`/dev`)

Local-only debugging pages and JSON, on by default (the service is loopback-only); `AQ_DEV_TOOLS=0` turns it off and `/dev/*` returns 404.
Same host guard as everything else; `/dev` pages get their own stricter CSP (`script-src 'self'`, no inline, no external origins).

- `/dev/tracker.html` - live requests (filter by layer/status/text), pipeline events, jobs, service health + counts, recent errors (polls every 2 s).
- `GET /dev/api/overview` - api/worker health (`/api/health` on the worker), counts of playlists, videos, notes and smart states, last 10 errors.
- `GET /dev/api/requests?since=<seq>&limit=<n<=500>[&include_dev=1]` - in-memory ring buffer (last 2000) of `{seq, ts, method, path, status, ms, layer}`;
  `layer` is `ui`, `api`, `worker` (calls this service makes to Python, status 0 = unreachable) or `dev` (hidden unless `include_dev=1`).
- `GET /dev/api/events?since=<seq>` - notes job / smart run changes `{seq, ts, kind, jobId, videoId, playlistId, from, to, stage, pct}` (public states: queued/running/ready/error/none).
- `GET /dev/api/jobs` - the latest 50 notes jobs and smart runs from SQLite.

Only method, masked path (no query string, ids as `:id`), status and timing are kept - never headers, cookies, bodies or query strings.
Buffers live in memory and reset when the service restarts (`last` drops; clients should start again from 0).

**Persistent logs.** Every request entry (except `layer: dev`, i.e. the tracker's own polling) and every pipeline event is also appended to
`data/devlogs/requests-YYYY-MM-DD.jsonl` / `events-YYYY-MM-DD.jsonl` (UTC day, same redacted fields as above). Writes are buffered and
flushed asynchronously once per second (and synchronously on exit); files older than `AQ_DEVLOG_DAYS` (default 14) are deleted at startup.
`AQ_DEVLOG_DIR` moves the folder, `AQ_DEVLOG_DIR=` (empty) turns persistence off (history endpoints then return 404). `data/devlogs/` is git-ignored.
`seq` restarts with the process, so it is unique only within one run.

- `GET /dev/api/history/days` - `{keepDays, items:[{date, requests, events, bytes}]}` newest first.
- `GET /dev/api/history?type=requests|events&date=YYYY-MM-DD&q=&layer=&status=&limit=<=1000&offset=` - search one day, newest first,
  `{type, date, total, offset, limit, items}`. Requests: `layer` ui/api/worker, `status` first digit (`2`..`5`) or `0`; events: `layer` = kind (notes/smart), `status` = new state.
- `GET /dev/api/export?type=..&date=..&format=csv|jsonl` (+ same filters) - download (`Content-Disposition: attachment`); CSV is RFC 4180, cells starting with `= + - @` get a leading `'`.
- `GET /dev/api/stats?date=&layer=` - `{total, errors, errorRate, p50, p95, max, paths:[{layer, method, path, count, errors, errorRate, p50, p95, max}], hours:[{hour, count, errors} x24]}`;
  nearest-rank percentiles; an error is status 0, 5xx or 4xx (except UI 404s); hours are UTC.
- `GET /dev/api/logs/api|worker?tail=<n<=2000>[&run=prev]` - last N lines of the service console output captured by `start-all.ps1`
  (`../.run/api.out.log`, `api.err.log`, `ai.out.log`, `ai.err.log`; `AQ_RUN_DIR` overrides the folder) as `{service, run, tail, streams:{out, err}}`
  (each `{size, mtime, lines}` or `null` if not captured). Lines are redacted: `gsk_`, `AIza`, `nvapi-`, `hf_`, `xai-`, `sk-` keys, `Bearer`/`Basic` tokens and
  `key=` / `token=` / `api_key:` style values become `***`. `run=prev` reads `*.prev.log`, the previous run kept by start-all.ps1.

The tracker page has matching **History**, **Stats** (hourly SVG chart + per-path table) and **Service logs** (auto-refresh every 3 s, pause, level colouring) tabs.
