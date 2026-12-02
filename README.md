# Heretto Publishing Scheduler

A web application for scheduling and automating Heretto CCMS publishing jobs. Create cron-based schedules that publish DITA maps — individually or by folder — across multiple scenarios, locales, and output formats. Includes authentication (password + optional Google and Microsoft SSO), multi-tenancy, automatic retry with exponential backoff, circuit breaking, job history, and optional bundle delivery to SFTP or S3.

---

## Prerequisites

- Python 3.11+
- Node.js 20+
- A Heretto CCMS account with API access and publishing permissions
- Network access to GitHub (the backend installs `hop-core` and the frontend installs `@heretto/hop-ui` from GitHub releases)

Optional: Docker & Docker Compose for the containerized path.

---

## Install

### Local development (recommended for getting started)

```bash
git clone https://github.com/Heretto/publishing-scheduler.git
cd publishing-scheduler
bash backend/scripts/setup.sh
```

`setup.sh` creates the Python virtualenv, installs dependencies, generates required secrets, runs database migrations, and seeds a first admin account. After it finishes, add your Heretto connection under **Credentials**.

### Docker

```bash
git clone https://github.com/Heretto/publishing-scheduler.git
cd publishing-scheduler
cp .env.example .env
```

Open `.env` and fill in at minimum:

```bash
# Generate with: openssl rand -hex 32
APP_SECRET_KEY=<generated>
JWT_SECRET_KEY=<generated>
ENCRYPTION_KEY=<generated>

# First admin account — created automatically on first startup
ADMIN_EMAIL=you@yourcompany.com
ADMIN_PASSWORD=YourStr0ng!Password
```

Then start the stack:

```bash
bash scripts/docker-up.sh
```

> **⚠️ Do not lose `ENCRYPTION_KEY`.** Stored credentials are encrypted with a key derived from it. Change it and existing encrypted rows can no longer be decrypted.

Services once running:

| | URL |
|---|---|
| Frontend | http://localhost:4200 |
| Backend API | http://localhost:3000 |
| Interactive API docs | http://localhost:3000/docs |
| Health check | http://localhost:3000/api/health |

---

## Usage

```bash
bash scripts/dev.sh
```

Starts backend and frontend, picks free ports (backend from 8000, frontend from 4200), and opens the browser. Press Ctrl+C to stop both. Interactive API docs are at `/docs`.

To run only the backend: `bash backend/scripts/start.sh`.

---

## Features

- **Flexible scheduling** — cron-based schedules with a visual builder or raw cron expressions
- **Locale-aware publishing** — select source and translated locales per schedule; each locale triggers a separate Heretto publish job
- **DITA map filtering** — browse your CCMS content repository and pick individual DITA maps or entire folders
- **Folder-based scheduling** — folder references resolve at run time, so maps added to a folder after the schedule was created are automatically included
- **Release publishing** — pin a specific named release (snapshot) of a map instead of always using the latest version
- **Multiple scenarios** — assign multiple publishing scenarios to a single schedule; each runs as an independent job
- **Multiple output formats** — choose multiple output types (PDF, HTML5, XHTML, etc.) per scenario
- **Bundle delivery** — deliver published bundles to an SFTP server or S3 bucket automatically after each successful publish, with an optional filename template so each map gets its own name, and an option to put each bundle's files in a folder named after it (see [BUNDLE_DELIVERY.md](BUNDLE_DELIVERY.md))
- **Authentication & SSO** — username/password plus optional Google and Microsoft (Entra ID) sign-in
- **Multi-tenancy** — organizations, members, invitations, and per-org data isolation
- **Automatic retry** — exponential backoff for transient failures (network, timeouts, 5xx errors)
- **Circuit breaker** — auto-disables a schedule after consecutive failures (including publishes that fail in Heretto) to prevent resource waste
- **Real publish status** — a job stays **Running** until Heretto has actually finished every publish, then shows **Completed** or **Failed** with Heretto's own message; the job views refresh on their own while a job runs
- **Job history** — full audit trail with per-publish-result detail including scenario, locale, document ID, Heretto job ID, and each publish's state in Heretto
- **Manual triggers** — run a schedule immediately for testing without waiting for the next cron fire
- **Status exclusions** — block maps with specific Heretto statuses from being chosen or published

---

## Configuration

### Two `.env` files, by design

| File | Used by | Created by |
|---|---|---|
| `backend/.env` | local development (`dev.sh`, `start.sh`, `uvicorn`) | `backend/scripts/setup.sh` |
| `.env` (repo root) | `docker compose` | you, from `.env.example` |

Each has a matching template documenting every supported variable.

### Required settings

| Variable | Notes |
|---|---|
| `APP_SECRET_KEY` | Generate with `openssl rand -hex 32` |
| `JWT_SECRET_KEY` | Separate value from the above |
| `ENCRYPTION_KEY` | Minimum 16 characters. Encrypts stored credentials |
| `DATABASE_URL` | SQLAlchemy URL. Compose sets this automatically; locally `sqlite:///./data/scheduler.db` |

### Heretto

The Heretto account is each organization's **Heretto connection**, configured in the app under **Credentials** (not an environment variable). Add a Heretto credential (server URL, username, API token) and use **Test** to verify it.

```bash
HERETTO_ORG=acme          # CCMS content-path org; defaults to the first label of the connection's host
HERETTO_BRANCH=master
HERETTO_REPOSITORY=content
```

### Server & security

```bash
APP_ENV=production
APP_DEBUG=false
CORS_ORIGINS=https://scheduler.yourcompany.com
FRONTEND_BASE_URL=https://scheduler.yourcompany.com
COOKIE_SECURE=true
```

### Scheduler, jobs, and retry

```bash
SCHEDULER_MAX_CONSECUTIVE_FAILURES=5
JOB_RETENTION_DAYS=90
JOB_TIMEOUT_SECONDS=1800                  # longest a schedule run may spend submitting its publishes to Heretto
PUBLISH_STATUS_POLL_INTERVAL_SECONDS=15   # how often publishes that are running in Heretto are checked
PUBLISH_QUEUED_POLL_INTERVAL_SECONDS=60   # how often publishes still waiting in Heretto's queue are checked
PUBLISH_QUEUE_TIMEOUT_SECONDS=86400       # a publish queued longer than this fails the job (24h backstop)
PUBLISH_RUN_TIMEOUT_SECONDS=7200          # a publish still processing this long after it started fails the job (2h)

RETRY_MAX_ATTEMPTS=3
RETRY_INITIAL_DELAY_MS=1000
RETRY_MAX_DELAY_MS=30000
RETRY_BACKOFF_MULTIPLIER=2
```

Handling many schedules at once:

```bash
MAX_CONCURRENT_RUNS=8                     # schedule runs preparing/submitting at the same time; the rest wait their turn
SCHEDULER_MISFIRE_GRACE_SECONDS=3600      # a run missed because the app was down is still made if it is back within this long
STATUS_CHECK_MAX_AGE_SECONDS=300          # status gates trust a cached status only if it is this recent
```

`MAX_CONCURRENT_RUNS` matters when many schedules share a cron time: each active run makes a stream of Heretto calls, so
the rest are queued instead of all starting together. Heretto itself publishes only a few jobs at a time, so spreading
schedules out (a few minutes apart) also keeps its queue short for the people who publish by hand.

### Database

SQLite is the default. The app switches every connection to WAL mode with a longer busy timeout, so readers and the
writer no longer block each other under load:

```bash
SQLITE_WAL=true
SQLITE_BUSY_TIMEOUT_MS=30000
```

Foreign keys are deliberately not enforced by SQLite, because `schedules.org_id` is stored in a different UUID format
from hop-core's `organizations.id`; dependent rows are deleted explicitly instead.

### Access control

Anyone in the organization can *view* schedules, jobs and the dashboard. Changing a schedule, its delivery target or the
status exclusions, and running a schedule, needs an **organization admin**, because those act with the organization's
shared Heretto account and can send publish bundles to a server of the editor's choosing:

```bash
MEMBERS_CAN_EDIT=false                    # true lets every member do these things
```

The first account in a single-organization setup is the admin; everyone who signs up afterwards is a member. In
`SINGLE_ORG_MODE`, **anyone who can reach the app can register and join the organization** unless you restrict sign-up
with `ALLOWED_EMAIL_DOMAINS` or `SSO_ONLY=true`. The app logs a warning at startup when it is left open.

### Where the app will send requests

```bash
HERETTO_ALLOWED_HOSTS=heretto.com         # the Heretto connection's host must be one of these domains ("" = any public host)
DELIVERY_ALLOW_PRIVATE_HOSTS=false        # true allows an SFTP target on a private address (a server inside your network)
TRUSTED_PROXIES=127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128
```

The Heretto connection sends its API token to its host, so a connection pointing anywhere else is refused, as is any host
that resolves to a private or loopback address. `TRUSTED_PROXIES` lists the proxies whose `X-Forwarded-For` header is
believed when counting rate limits; from anyone else the header is ignored.

### Tokens and email

```bash
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15
JWT_REFRESH_TOKEN_EXPIRE_DAYS=7
PASSWORD_RESET_TOKEN_EXPIRE_MINUTES=30

SMTP_HOST=
SMTP_PORT=587
SMTP_USERNAME=
SMTP_PASSWORD=
SMTP_FROM_EMAIL=
SMTP_FROM_NAME=Publishing Scheduler
SMTP_USE_TLS=true

SINGLE_ORG_MODE=false
```

### SSO / Single Sign-On

**Google** and **Microsoft (Azure AD / Entra ID)** are supported alongside password login. The login page shows only configured providers.

#### Google

```bash
GOOGLE_OAUTH_CLIENT_ID=123456789-xxxxxxxxxxxx.apps.googleusercontent.com
```

Create a Web application OAuth 2.0 Client ID in [Google Cloud Console](https://console.cloud.google.com/apis/credentials) and add your app's URL to **Authorized JavaScript origins**. No client secret is needed.

#### Microsoft

```bash
MICROSOFT_OAUTH_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
MICROSOFT_OAUTH_CLIENT_SECRET=your-client-secret-value
MICROSOFT_OAUTH_TENANT_ID=common
```

Set the redirect URI to `https://your-domain/api/v1/auth/sso/microsoft/callback` in [Azure Portal → App registrations](https://portal.azure.com/#blade/Microsoft_AAD_IAM/ActiveDirectoryMenuBlade/RegisteredApps).

#### Additional SSO options

| Variable | Default | Description |
|---|---|---|
| `SSO_ONLY` | `false` | Disables username/password login |
| `ALLOWED_EMAIL_DOMAINS` | _(none)_ | Comma-separated domains for SSO auto-registration |
| `OAUTH_REDIRECT_BASE_URL` | _(none)_ | Override for proxied deployments |

---

## Usage Guide

### Creating a schedule

1. Navigate to **Schedules** and click **New Schedule**
2. Fill in name, description, and cron expression (use the visual builder or type directly)
3. Select a deployment, one or more scenarios, output formats, and locales
4. Under **Documents**, browse and select DITA maps, folders, or a mix of both
   - Folder references are dynamic — maps added after the schedule was saved are picked up on the next run
   - For any selected map, pin a specific named release instead of always using latest
5. Save — the schedule starts automatically

> **How jobs multiply:** 2 scenarios × 2 output formats × 3 locales × 1 document = 12 Heretto publish jobs per run. Each is tracked individually in Job History.

### Cron expression reference

```
┌───────────── minute (0–59)
│ ┌───────────── hour (0–23)
│ │ ┌───────────── day of month (1–31)
│ │ │ ┌───────────── month (1–12)
│ │ │ │ ┌───────────── day of week (0–6, Sunday = 0)
* * * * *
```

| Expression | Description |
|---|---|
| `0 2 * * *` | Daily at 2:00 AM |
| `0 */4 * * *` | Every 4 hours |
| `0 9 * * 1-5` | Weekdays at 9:00 AM |
| `0 0 1 * *` | First day of month at midnight |

---

## Use Cases

### Automated documentation publishing

Publish updated documentation to your website on a daily schedule. Keeps content current without manual publishing work.

### Multi-environment deployments

Publish to staging hourly and production daily using separate schedules pointed at different deployment scenarios.

### Release publishing workflow

Disable the schedule and use manual triggers only. Tag the release, verify content, then trigger. Job history provides the audit trail.

### Batch content updates

Schedule large content batches during off-hours with retry and circuit breaking to absorb transient failures cleanly.

### Compliance & audit

Job history retains request and response payloads, trigger type, and timing for `JOB_RETENTION_DAYS` (default 90). Per-organization isolation supports audit review in regulated environments.

---

## Health & Observability

### Health check

**`GET /api/health`** — no authentication required.

```json
{
  "status": "ok",
  "checks": {
    "database": "ok",
    "scheduler": { "activeJobs": 0 }
  }
}
```

`status` is `ok` when the database probe succeeds and `degraded` otherwise; the endpoint returns HTTP 200 either way.

### Logs

The backend logs structured JSON to stdout. Set `APP_DEBUG=true` for verbose output plus SQLAlchemy statement echo. Every response carries an `X-Request-ID` header for log correlation across a proxy.

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                     User Browser                        │
└────────────────────┬────────────────────────────────────┘
                     │ HTTP/HTTPS
                     ▼
┌─────────────────────────────────────────────────────────┐
│         Angular Frontend (nginx, port 4200)             │
│   Dashboard │ Schedules │ Jobs │ Settings │ Account     │
│   Shared UI and theme from @heretto/hop-ui              │
└────────────────────┬────────────────────────────────────┘
                     │ REST (/api/v1), proxied by nginx
                     ▼
┌─────────────────────────────────────────────────────────┐
│            FastAPI Backend (port 3000)                  │
│  ┌───────────────────────────────────────────────────┐  │
│  │ hop-core: auth, SSO, orgs, invitations,           │  │
│  │           credentials, rate limiting              │  │
│  └───────────────────────────────────────────────────┘  │
│  ┌───────────────────────────────────────────────────┐  │
│  │ APScheduler        │  Job Executor (retry,        │  │
│  │ (cron triggers)    │  circuit breaker)            │  │
│  └───────────────────────────────────────────────────┘  │
│  ┌───────────────────────────────────────────────────┐  │
│  │ SQLAlchemy + Alembic → SQLite                     │  │
│  │ Publish status poller │ Delivery poller (SFTP/S3) │  │
│  │ Status cache                                      │  │
│  └───────────────────────────────────────────────────┘  │
└────────────────────┬────────────────────────────────────┘
                     │ HTTPS
                     ▼
┌─────────────────────────────────────────────────────────┐
│              Heretto CCMS API                           │
│  Deployments │ Scenarios │ Releases │ Publishing Jobs   │
└─────────────────────────────────────────────────────────┘
```

**Backend:** Python 3.11+, FastAPI, Uvicorn, hop-core, SQLite via SQLAlchemy 2.x, Alembic, APScheduler, httpx, Pydantic v2, SlowAPI.

**Frontend:** Angular 22, Angular Material, `@heretto/hop-ui`.

### Database schema (application tables)

**`schedules`** — cron expression, scenario/deployment/document IDs, folder IDs, document releases, locales, enabled state, circuit breaker counter.

**`job_history`** — status (`running` until Heretto finishes, then `completed`, `failed` or `skipped`), trigger type, start/end times, Heretto job ID, request/response payloads, per-publish Heretto state (`publish_jobs`), error.

**`delivery_targets`** — SFTP or S3 delivery config per schedule.

**`status_value_exclusions`** — per-org blocked Heretto status values.

hop-core owns `users`, `organizations`, `organization_members`, `organization_invitations`, and `credentials` in the same database.

---

## Development

### Project structure

```
publishing-scheduler/
├── backend/
│   ├── main.py              # app factory, lifespan, middleware, /api/health
│   ├── settings.py
│   ├── models.py
│   ├── routes/              # schedules, jobs, heretto, dashboard, settings
│   ├── services/            # scheduler, job_executor, publish_status_poller, delivery_poller,
│   │                        # bundle_filename, bundle_repack, status_cache
│   ├── clients/             # heretto, heretto_ccms
│   ├── migrations/versions/
│   ├── scripts/             # setup.sh, start.sh, seed.py
│   └── tests/
├── frontend/
│   ├── src/app/
│   │   ├── core/            # services, guards, interceptors
│   │   ├── features/        # dashboard, schedules, jobs, settings
│   │   └── shared/
│   └── nginx.conf
├── scripts/dev.sh
├── docker-compose.yml
└── .env.example
```

### Running tests

```bash
# Backend
cd backend && pytest

# Frontend
cd frontend && npm test
```

### Database migrations

Migrations in `backend/migrations/versions/` are applied automatically at startup. To apply manually:

```bash
cd backend && .venv/bin/alembic upgrade head
```

Revision files are numbered manually (`001_`, `002_`, …). Autogenerate is intentionally restricted — `Base.metadata` includes hop-core tables, which would generate spurious operations against schema this app does not own.

---

## Deployment

### Docker Compose

For production, set:

```bash
APP_ENV=production
APP_DEBUG=false
COOKIE_SECURE=true
CORS_ORIGINS=https://scheduler.yourcompany.com
FRONTEND_BASE_URL=https://scheduler.yourcompany.com
```

Front with a TLS-terminating reverse proxy (the nginx in the frontend image speaks plain HTTP, and sends the original
`X-Forwarded-Proto` through so the app sets HSTS only for real HTTPS requests). On startup the app refuses to run in
production with placeholder or short signing secrets, and warns about insecure cookies and open sign-up. The compose file
sets container memory and CPU limits (`BACKEND_MEM_LIMIT`, `BACKEND_CPUS`), a restart policy and log rotation; raise the
limits for very large bundles. Run a **single** backend instance — APScheduler has no distributed lock and multiple replicas would each fire the same schedule.

### Without Docker

Run Uvicorn under a process supervisor (e.g. systemd). Build the frontend with `npm run build` and serve `dist/frontend/browser` from nginx, proxying `/api` to the backend. `frontend/nginx.conf` is a working reference.

### Security checklist

- [ ] `APP_ENV=production` and `APP_DEBUG=false`
- [ ] `CORS_ORIGINS` restricted to your domain
- [ ] `COOKIE_SECURE=true` behind HTTPS
- [ ] Secrets injected from a secret manager, not committed
- [ ] `ENCRYPTION_KEY` backed up somewhere recoverable
- [ ] TLS terminated in front of the app (the shipped nginx listens on plain HTTP)
- [ ] `ALLOWED_EMAIL_DOMAINS` or `SSO_ONLY=true` set if the app is reachable by people outside your organization
- [ ] Port 3000 not exposed to the network (the shipped compose file binds it to `127.0.0.1`)
- [ ] `APP_SECRET_KEY` and `JWT_SECRET_KEY` are random and at least 32 characters (production start is refused otherwise)
- [ ] Behind a load balancer: configure nginx's `ngx_http_realip_module` so rate limits see the real client address
- [ ] Database backups scheduled and restore tested

### Backup & restore

```bash
# Back up (safe while the app is running)
docker compose exec backend python -c "import sqlite3; s=sqlite3.connect('/app/data/scheduler.db'); d=sqlite3.connect('/app/data/backup.db'); s.backup(d); d.close(); s.close()"
docker compose cp backend:/app/data/backup.db ./scheduler-backup.db
docker compose exec backend rm /app/data/backup.db

# Restore
docker compose stop backend
docker compose cp ./scheduler-backup.db backend:/app/data/scheduler.db
docker compose run --rm --no-deps backend rm -f /app/data/scheduler.db-wal /app/data/scheduler.db-shm
docker compose start backend
```

The database runs in WAL mode (see [Database](#database)), so recent writes sit in `scheduler.db-wal` beside
`scheduler.db`. **Do not back up by copying `scheduler.db` alone**: the copy can be missing recent data, or be unreadable.
Use SQLite's backup call as above (or stop the app first and copy the `.db`, `-wal` and `-shm` files together). When
restoring, remove the old `-wal` and `-shm` files, as above, so they are not applied to the restored database.

Back up `ENCRYPTION_KEY` alongside the database file.

---

## API Reference

All endpoints are under `/api/v1` and require authentication. The only unauthenticated endpoint is `GET /api/health` (plus the sign-in endpoints). Interactive docs (`/docs`, `/redoc`, `/openapi.json`) are available when `APP_ENV=development`; in production they are off unless `ENABLE_API_DOCS=true`.

Writes (`POST`, `PUT`, `PATCH`, `DELETE` on schedules, delivery targets and status exclusions, and `trigger`) need an organization admin; see [Access control](#access-control). `GET /api/v1/settings/permissions` returns `{"can_edit": true|false}` for the signed-in user, which the UI uses to hide controls that would be refused.

### Schedules

| Method | Path |
|---|---|
| GET | `/api/v1/schedules/` |
| POST | `/api/v1/schedules/` |
| GET | `/api/v1/schedules/{schedule_id}` |
| PUT | `/api/v1/schedules/{schedule_id}` |
| DELETE | `/api/v1/schedules/{schedule_id}` |
| PATCH | `/api/v1/schedules/{schedule_id}/toggle` |
| POST | `/api/v1/schedules/{schedule_id}/trigger` (returns `202`; the run continues in the background, follow it in Job History) |

### Jobs

| Method | Path |
|---|---|
| GET | `/api/v1/jobs/` |
| GET | `/api/v1/jobs/{job_id}` |

### Dashboard, settings, and Heretto proxy

Run with `APP_ENV=development` and open `/docs` for the full list — it is generated from the code and always current.

---

## Troubleshooting

**Can't log in — no account exists**

```bash
docker compose exec backend python scripts/seed.py
```

**`docker compose up` fails: required variable is missing**

Add the three required secrets (`APP_SECRET_KEY`, `JWT_SECRET_KEY`, `ENCRYPTION_KEY`) to the root `.env`.

**Code changes have no effect in Docker**

```bash
bash scripts/docker-up.sh --build
```

**`pip install` fails on `hop-core`**

Requires `git` and network access to GitHub. Confirm both, then retry.

**`npm ci` fails on `@heretto/hop-ui`**

The package installs from a hop-core GitHub release asset. Confirm the URL in `frontend/package.json` matches an existing `.tgz` release asset (not the auto-generated source archive).

**Pydantic validation error at startup**

Required settings are missing. Run `bash backend/scripts/setup.sh` locally, or check the root `.env` under Docker.

**Schedule auto-disabled**

The circuit breaker tripped after `SCHEDULER_MAX_CONSECUTIVE_FAILURES` consecutive failures, counting publishes that failed in Heretto. Fix the underlying cause in the Jobs view, then re-enable the schedule.

**An edit, a delivery target or Run Now is refused with "Only an organization admin…"**

Changes need an organization admin (see [Access control](#access-control)). Ask an admin, or set `MEMBERS_CAN_EDIT=true`.

**"…is not an allowed Heretto host" under Credentials**

The Heretto connection's host must be under `HERETTO_ALLOWED_HOSTS` (default `heretto.com`) and must resolve to a public address.

**Saving an SFTP delivery target fails with "SFTP host not allowed"**

The host resolves to a private or loopback address. For an SFTP server inside your own network, set `DELIVERY_ALLOW_PRIVATE_HOSTS=true`.

**The app won't start: "Refusing to start with insecure settings"**

`APP_SECRET_KEY` or `JWT_SECRET_KEY` is a placeholder (`change-me…`) or shorter than 32 characters. Generate each with `openssl rand -hex 32`.

**A scheduled run shows Skipped: "previous run … still in progress"**

The previous run of that schedule is still in Heretto's queue. It is skipped rather than doubling the load; check the earlier job.

**A job shows Failed but Heretto accepted the request**

The publish was accepted and then failed in Heretto. Open the job: its error carries Heretto's message for each failed map. A job is only marked Completed once Heretto reports every publish `SUCCESS`.

**A job stays Running**

It is waiting on Heretto, which works through publishes a few at a time, so a busy day means a queue. A running publish is checked every `PUBLISH_STATUS_POLL_INTERVAL_SECONDS` and a queued one every `PUBLISH_QUEUED_POLL_INTERVAL_SECONDS`. Time spent queued does not count against the processing limit: the job is failed only if a publish has been queued longer than `PUBLISH_QUEUE_TIMEOUT_SECONDS` or processing longer than `PUBLISH_RUN_TIMEOUT_SECONDS`. If it never moves, confirm the Heretto connection still works under Credentials.

**CORS errors in the browser**

Set `CORS_ORIGINS` to the exact origin serving the frontend, including scheme and port.

**Password reset emails never arrive**

SMTP is not configured. Set `SMTP_HOST` and `SMTP_FROM_EMAIL` at minimum.

---

## Contributing

1. Create a feature branch: `git checkout -b feature/your-feature`
2. Make changes and write tests: `cd backend && pytest`, `cd frontend && npm test`
3. Add an Alembic migration for any schema change (written by hand — see the autogenerate caveat above)
4. Open a pull request

---

## License

Apache License 2.0 — see [LICENSE](LICENSE).
