# Planr (working name)

Alternative frontend for the MFI faculty schedule. This repository currently contains the **minimal backend**: source fetcher / parser, database and REST API. The `frontend/` directory is intentionally empty.

## Structure

- `backend/` – Python / FastAPI / PostgreSQL (SQLAlchemy 2, Alembic)
- `frontend/` – Angular

### Backend layout

- `app/fetcher/` – HTTP access (`SourceClient`), HTML page parsers (`pages.py`), programme / elective crawl (`electives.py`)
- `app/parsing/` – CSV reader, `grupa` column parser, hierarchical remark analysis (`remarks/`)
- `app/services/` – refresh orchestration, ingestion (snapshots, upsert), elective linking, effective-value computation, catalog and schedule queries
- `app/api/v1/` – REST endpoints
- `alembic/` – database migrations
- `tests/` – pytest suite (uses a real PostgreSQL database; fixture: `tests/fixtures/main_plan.csv`)

## Running

Prerequisites: Python 3.11+, PostgreSQL 14+ [FONTEND DEPS TBA].

### Native start

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # adjust PLANR_DATABASE_URL

alembic upgrade head            # create db schema
python -m app.cli fetch         # download schedule and ingest it (first run / update)
uvicorn app.main:app --reload   # API on http://localhost:8000

cd ../frontend
ng serve
```

### Docker start

```bash
docker compose up -d
docker compose --profile tools up -d # download schedule and ingest it (first run / update)
```

### Login (Microsoft Entra ID)

Login uses OpenID Connect (authorization code flow + PKCE) against the university tenant. It stays disabled
(`/api/v1/auth/login` returns 503) until `PLANR_ENTRA_TENANT_ID`, `PLANR_ENTRA_CLIENT_ID`,
`PLANR_ENTRA_CLIENT_SECRET`, `PLANR_AUTH_REDIRECT_URI` and `PLANR_SECRET_KEY` are set (see `.env.backend.example`).

- Register a *Web* application in Entra ID with redirect URI `https://<host>/api/v1/auth/callback` and create a
  client secret. Add the optional `email` ID token claim (otherwise `preferred_username` is used).
- Only e-mail domains from `PLANR_AUTH_ALLOWED_EMAIL_DOMAINS` (default `ug.edu.pl`, subdomains included) may log in.
- Sessions are server-side (`user_sessions`, token hash only) in an `HttpOnly`, `Secure`, `SameSite=Lax` cookie.
- Endpoints: `GET /api/v1/auth/login?return_to=/path`, `GET /api/v1/auth/callback`, `POST /api/v1/auth/logout`,
  `GET /api/v1/me`. After the callback the browser lands on `return_to` with `auth=first_login` (new account) or
  `auth_error=domain|blocked|cancelled|failed`.
- The API container has no internet access. Its Entra ID traffic goes through `idp-proxy` (Squid, internal `idp`
  network, `HTTPS_PROXY`), which only tunnels HTTPS to `login.microsoftonline.com` (`proxy/squid.conf`).
- Bootstrap the first administrator after they have logged in once:
  `docker compose run --rm api python -m app.cli set-role someone@ug.edu.pl admin`

TODO:

- Current time marker
- Facultatives support
- Timeline
- Mobile view
