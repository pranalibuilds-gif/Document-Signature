# Papertrail — Document Signature Platform

Papertrail is a full-stack document-signing platform built with FastAPI and
React. A sender can upload a PDF, configure parallel or sequential multi-party
routing, prepare fields for multiple recipients, or sign a document themselves.
The application stores documents privately, records a chronological audit
trail, and produces a separately stored final PDF with a completion certificate.

> **Signature scope:** Papertrail applies a visual electronic-signature stamp
> and verifies stored files with SHA-256 hashes. It does not create a
> certificate-backed PAdES/PKCS#7 digital signature and is not, by itself, a
> compliance certification or legal opinion.

## Contents

- [Architecture](#architecture)
- [Capabilities and security](#capabilities-and-security)
- [Technology](#technology)
- [Repository layout](#repository-layout)
- [Local development](#local-development)
- [API overview](#api-overview)
- [Tests](#tests)
- [Deployment](#deployment)
- [Production checklist](#production-checklist)

## Architecture

```text
 React + TypeScript SPA
       │  HTTPS, Bearer JWT or X-Signing-Token
       ▼
 FastAPI routers ── Pydantic request/response schemas
       │
       ├── PDF service       PyMuPDF inspection and visual stamping
       ├── Storage service   local disk or S3-compatible object storage
       ├── Email service     console or Resend
       └── Audit service     append events through application workflows
       │
 SQLAlchemy 2.0 models and sessions
       │
 PostgreSQL
```

The sender flow is: authenticate → upload a PDF → place normalized signature
fields → configure recipients and routing → dispatch invitations. The guest
flow loads an invitation through a token header, then completes or declines it.
Self-signing follows the draft studio flow and finalizes directly for the
sender. A completed signing stores a separate final PDF; the original upload is
retained.

V3 adds reusable templates and role-based field layouts, rich field types,
bulk CSV dispatch, database-backed expiry/reminder/webhook workers, public
SHA-256 integrity verification, and owner-scoped audit exports.

### Release highlights

- **V1:** Account authentication, private PDF upload, sender preparation, and
  guest signing.
- **V2:** Multi-recipient parallel/sequential routing, lifecycle controls,
  audit events, and completion certificates.
- **V3:** Reusable templates, rich fields, CSV bulk send, expiry/reminder and
  webhook workers, public integrity verification, audit exports, and
  configurable rate limiting.

## Capabilities and security

- **Authentication and ownership:** Sender endpoints require a bearer JWT and
  enforce document ownership. Passwords are bcrypt-hashed, with UTF-8 byte
  length considered for bcrypt's input limit.
- **Signing invitations:** Tokens are generated with cryptographic randomness.
  The raw token is delivered in a URL fragment and is returned only during
  dispatch; the database stores its SHA-256 hash. The frontend removes the
  fragment from the address bar before using the token in the
  `X-Signing-Token` header.
- **Multi-recipient routing:** Envelopes can route recipients in parallel or
  in a gap-free sequential sequence. Sequential signers receive invitations
  only when activated, and each stored intermediate PDF includes earlier
  signatures.
- **Recipient pause and recovery:** Guest decline marks the recipient
  `DECLINED` and moves the envelope to `ACTION_REQUIRED`. Other active guest
  signing is paused until the sender reissues the recipient or voids the
  envelope.
- **Sender lifecycle controls:** Pending and action-required envelopes can
  receive manual reminders and be voided. Voiding revokes active links and
  records the lifecycle action.
- **Templates and bulk send:** Senders can save PDF templates with abstract
  roles and rich fields, create independent envelopes from templates, and
  dispatch bounded CSV batches with per-row status tracking.
- **Rich fields:** SIGNATURE, INITIALS, DATE_SIGNED, FULL_NAME, EMAIL, TEXT,
  and CHECKBOX fields are supported by the shared field model.
- **Integrity verification:** The public `/verify` experience accepts a PDF or
  SHA-256 digest and reports only existence/status-level integrity matches.
- **Automation:** A CLI/cron worker expires stale envelopes, sends cooldown-
  controlled reminders, and delivers HMAC-signed webhook events.
- **Audit exports:** Senders can export chronological audit trails as JSON or
  formula-neutralized CSV; signing and secret values are scrubbed.
- **Rate limiting:** Auth, guest signing, and public verification can use
  configurable in-process fixed/sliding-window limits. In-memory limits apply
  per process and require a shared store or gateway limiter for multi-worker
  production deployments.
- **Self-signing and signature input:** Authenticated senders can finalize a
  draft without external recipients. Drawn, typed cursive, and uploaded
  PNG/JPEG signatures are converted to signature images for visual stamping.
- **Completion certificate:** Final multi-party and self-signed PDFs append a
  system-generated completion page. It records envelope metadata, the
  participants, and a two-stage SHA-256 integrity chain: the stamped
  pre-certificate PDF digest and the final downloadable PDF digest.
- **Idempotent viewing and single use:** Guest `GET` requests do not consume the
  invitation. Completion and rejection validate and revoke it; concurrent
  completion is serialized using row locking on PostgreSQL and an immediate
  transaction on SQLite.
- **PDF safety and placement:** Uploads are bounded to 10 MiB and checked
  before storage; encrypted PDFs are rejected. Signature fields use normalized
  page coordinates. Stamping accounts for page CropBoxes and rotations of
  0°, 90°, 180°, and 270°.
- **Signature image bounds:** Guest signature images are validated PNG data
  with size and dimension limits before decoding and stamping.
- **File integrity and cleanup:** Original and signed PDFs have stored
  SHA-256 digests checked on read. Storage cleanup is attempted if a database
  transaction fails after a file is written.
- **Audit and request metadata:** Workflow events are recorded and exposed as a
  chronological audit trail. Client IP forwarding is ignored unless
  `TRUST_PROXY_HEADERS=true`; enable it only behind a proxy whose forwarding
  behavior is trusted. The application API has no audit-event update/delete
  operation; this is not a tamper-proof or WORM audit store.
- **HTTP boundaries:** Production settings require explicit HTTPS frontend
  origins, and the API adds `X-Content-Type-Options`, `X-Frame-Options`, and
  `Referrer-Policy` response headers.
- **Private storage and email:** Local disk is intended for development.
  Production supports AWS S3 or Supabase's S3-compatible API. Buckets must be
  private; the API streams files after authorization and integrity checks.
  Resend is used for production email, while the development console adapter
  omits the signing URL from its log message.

SHA-256 checks detect a file that differs from its stored digest; they do not
protect against an administrator who can change both the file and database.
Use external immutable audit retention and a certificate-backed signing
solution if those guarantees are required.

## Technology

| Area | Technologies |
| --- | --- |
| Backend | Python, FastAPI, Pydantic v2, SQLAlchemy 2.0, Alembic |
| PDF and security | PyMuPDF, Pillow, PyJWT, bcrypt, SHA-256 |
| Database | PostgreSQL (local Compose uses version 16) |
| Storage and email | Local disk / S3-compatible storage; console / Resend |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS, React PDF |
| Tests | pytest, FastAPI TestClient, mocked object storage |

## Repository layout

```text
.
├── backend/
│   ├── alembic/                  # Migration environment and revisions
│   ├── app/
│   │   ├── core/                 # Configuration, DB sessions, security
│   │   ├── models/               # SQLAlchemy entities
│   │   ├── routers/              # Auth, documents, audit, guest signing
│   │   ├── schemas/              # API validation and response models
│   │   ├── services/             # Audit, email, PDF, storage
│   │   └── utils/                # Request metadata helpers
│   ├── tests/                    # Backend unit and API tests
│   ├── .env.example
│   ├── railway.toml
│   └── requirements.txt
├── frontend/
│   ├── public/                   # Static assets and Netlify SPA fallback
│   ├── src/
│   │   ├── api/                  # Typed fetch client and API types
│   │   ├── auth/                 # React authentication context/hooks
│   │   ├── components/           # Shared UI and signature pad
│   │   └── pages/                # Login, dashboard, preparation, guest signing
│   ├── vercel.json
│   └── package.json
├── docker-compose.yml            # Local PostgreSQL 16
└── render.yaml                   # Render backend service
```

## Local development

### 1. Start PostgreSQL

From the repository root:

```powershell
$env:POSTGRES_PASSWORD = [guid]::NewGuid().ToString('N')
docker compose up -d
```

Compose requires `POSTGRES_PASSWORD` and exposes PostgreSQL on port `5432`.
Use the same password in `DATABASE_URL` in `backend/.env`.
On macOS/Linux, set it with
`export POSTGRES_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"`
before running Compose.

### 2. Configure and run the backend

The local PostgreSQL service from the previous step is used by the app and
Alembic. Run `alembic upgrade head` against that database before starting the
backend. If Docker/PostgreSQL is unavailable locally, run the live migration
in the deployment environment instead; offline SQL generation is not a
substitute for applying the migration.

```powershell
cd backend
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
alembic upgrade head
python -m pytest
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

On macOS/Linux, activate the environment with
`source .venv/bin/activate` and copy the example using
`[ -f .env ] || cp .env.example .env`.
The default `DATABASE_URL` in the example matches the Compose service. Change
`JWT_SECRET_KEY` for any environment beyond local development.

### 3. Run the frontend

In a second terminal:

```powershell
cd frontend
npm ci
npm run dev
```

If PowerShell blocks the `npm` script, use `npm.cmd ci` and `npm.cmd run dev`.
Vite serves the app at `http://127.0.0.1:5173` and proxies `/api` requests to
the local backend. The API health check is
`http://127.0.0.1:8000/api/health`; interactive API documentation is at
`http://127.0.0.1:8000/docs`.

The frontend's default API base is `/api`. Set `VITE_API_BASE_URL` at build
time to a backend origin that includes the `/api` prefix when deploying it
separately.

### V3 worker

From `backend/`, run database-backed tasks manually or from cron:

```powershell
# Choose one task: all, expire, remind, or webhooks.
python -m app.workers.run_worker --task all
python -m app.workers.run_worker --task expire
python -m app.workers.run_worker --task remind
python -m app.workers.run_worker --task webhooks
```

Email and HTTP delivery are external side effects and should not run inside
application request database transactions. The worker exits after each selected
task, so cron schedules should invoke it at the desired interval.

### Public integrity verification

Open `/verify` in the frontend, or call:

- `POST /api/public/verify` with `{ "sha256": "<64-character hex>" }`
- `POST /api/public/verify/file` with a bounded PDF multipart upload

The public response reports SHA-256 integrity matching only. It does not
establish signer identity or PAdES/PKCS#7 signing validity.

## API overview

Sender endpoints require `Authorization: Bearer <access-token>`. Guest
endpoints use `X-Signing-Token: <raw-token>`; the frontend's normal guest flow
does not put the token in the API URL.

| Method | Endpoint | Access | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Public | Database connectivity check |
| `POST` | `/api/auth/register` | Public | Create a sender account |
| `POST` | `/api/auth/login` | Public | Authenticate and issue a JWT |
| `GET` | `/api/auth/me` | Sender | Read the current sender profile |
| `POST` | `/api/docs/upload` | Sender | Upload and inspect a PDF |
| `GET` | `/api/docs` | Sender | List owned documents; optional `?status=` filter |
| `GET` | `/api/docs/{document_id}` | Sender | Read owned document metadata |
| `GET` | `/api/docs/{document_id}/file` | Sender | Stream a verified PDF; choose `?version=original` or `signed` |
| `POST` | `/api/docs/{document_id}/self-sign` | Sender | Sign a draft in the studio and finalize it with a completion certificate |
| `GET` | `/api/docs/{document_id}/recipients` | Sender | List recipients ordered by signing order |
| `PUT` | `/api/docs/{document_id}/recipients` | Sender | Replace draft recipients and choose parallel or sequential routing |
| `GET` | `/api/docs/{document_id}/fields` | Sender | List signature fields |
| `PUT` | `/api/docs/{document_id}/fields` | Sender | Replace draft fields and optionally assign each field to a recipient |
| `POST` | `/api/docs/{document_id}/send` | Sender | Dispatch or re-dispatch saved recipients; legacy single-recipient payloads remain supported |
| `POST` | `/api/docs/{document_id}/remind` | Sender | Rotate active pending-recipient links and send reminders |
| `POST` | `/api/docs/{document_id}/void` | Sender | Void a pending or action-required envelope and revoke active links |
| `POST` | `/api/docs/{document_id}/recipients/{recipient_id}/reissue` | Sender | Reissue an invitation after a recipient decline |
| `GET` | `/api/audit/{document_id}` | Sender | Read the chronological audit history |
| `GET` | `/api/public/sign` | Guest | Read invitation details and fields |
| `GET` | `/api/public/sign/file` | Guest | Stream the verified current PDF, including earlier sequential signatures |
| `POST` | `/api/public/sign/complete` | Guest | Submit assigned signature images; advance routing and finalize with a certificate |
| `POST` | `/api/public/sign/reject` | Guest | Decline with a reason and pause the envelope for sender action |

The guest endpoints above require the signing-token header; signing credentials
are not accepted in guest URL paths. Uploads are limited to 10 MiB; signature
PNGs are limited to 500 KiB each.

For multi-recipient dispatch, save recipients first, assign at least one
signature field to each recipient, and then send. Sequential routing requires
signing orders to be the unique, contiguous sequence `1..N`; parallel routing
normalizes every recipient's order to `1`.
Finalized multi-party and self-signed PDFs append a certificate containing the
original and stamped pre-certificate SHA-256 integrity checks and the signer
event ledger. The final bundle SHA-256 integrity check is stored with the
document metadata. These SHA-256 integrity checks are not certificate-backed
PAdES/PKCS#7 signing and do not themselves provide PAdES signing guarantees.

## Tests

The backend tests create isolated SQLite databases and do not require Docker or
a PostgreSQL service. From `backend/`, run the suite and dependency check:

```powershell
python -m pytest -q
python -m pip check
```

Run frontend production checks from `frontend/`:

```powershell
npm run build
npm run lint
```

To generate (but not execute) PostgreSQL migration SQL from `backend/`, provide
PostgreSQL URLs and run:

```powershell
$env:DATABASE_URL = "postgresql+psycopg://user:password@host:5432/signature_db"
$env:MIGRATION_DATABASE_URL = $env:DATABASE_URL
alembic upgrade head --sql
```

Apply the live migration with `alembic upgrade head` in the deployment
environment that has database connectivity and migration credentials.

The backend tests cover authentication, ownership, file handling, dispatch and
token rotation, guest signing, audit events, coordinate stamping, and
concurrent completion. S3 behavior is tested with a mocked client; live cloud
providers are not contacted by the test suite.

## Deployment

### Backend: Render or Railway

The repository includes [`render.yaml`](./render.yaml) and
[`backend/railway.toml`](./backend/railway.toml). Both configure PostgreSQL
backends, migration-before-start commands, Uvicorn, and `/api/health` health
checks. Set the backend root directory to `backend/` on Railway.

Set production environment variables in the hosting provider, not in source
control. At minimum configure:

- `ENVIRONMENT=production`
- `DATABASE_URL` for the runtime application database role
- `MIGRATION_DATABASE_URL` for a separate schema-migration role when available
- `JWT_SECRET_KEY` with a unique random value of at least 32 characters
- `CORS_ALLOWED_ORIGINS` as a JSON array containing only the HTTPS frontend
  origin
- `FRONTEND_BASE_URL` as that same HTTPS origin
- `STORAGE_BACKEND=s3` or `supabase`, bucket and provider settings
- `EMAIL_BACKEND=resend`, `RESEND_API_KEY`, and a verified
  `EMAIL_FROM_ADDRESS`

The app role should have only the permissions needed at runtime; the migration
role needs DDL privileges. The application does not inspect live database
grants, so verify role permissions directly with your database provider.
Configure an encrypted, private bucket with public access blocked. The Render
Blueprint defaults to AWS S3; for Supabase Storage, select
`STORAGE_BACKEND=supabase` and set `S3_ENDPOINT_URL` and Supabase S3
credentials.

The deployment templates run migrations at startup. Keep one backend instance
while using that strategy; before scaling horizontally, run Alembic from a
single release/deploy job so replicas cannot race on schema changes. Enable
`TRUST_PROXY_HEADERS=true` only after verifying that the hosting proxy safely
sets the forwarded client address.

### Frontend: Vercel or Netlify

- **Vercel:** Set the project root to `frontend/`, build with `npm ci` and
  `npm run build`, and publish `dist/`. [`frontend/vercel.json`](./frontend/vercel.json)
  rewrites client-side routes to the SPA entry point.
- **Netlify:** Set the base directory to `frontend/`, build with `npm ci` and
  `npm run build`, and publish `dist/`. `frontend/public/_redirects` supplies
  SPA route fallback.

Set `VITE_API_BASE_URL` to the deployed backend origin ending in `/api`, then
allow the frontend's exact HTTPS origin in the backend CORS configuration.

Review [`backend/.env.example`](./backend/.env.example) for the complete
configuration list. Production settings reject SQLite, local storage, console
email, sample JWT secrets, and wildcard or non-HTTPS frontend origins. Live
PostgreSQL, object-storage, email-provider, and deployment checks require
provisioned services and credentials.
