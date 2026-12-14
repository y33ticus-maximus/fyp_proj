# PPE Dashboard — Neon + Render deployment patch

This is a **merge patch**, not a replacement for your entire project. It is based on the backend ZIP uploaded on 14 December 2026 and the App.jsx supplied on the same date. The archive contains **no `.env` file, passwords, SQLite databases, or saved evidence photographs**.

## 1. Copy the files

Extract this ZIP into the **root of your existing `fyp_proj` repository**, merging the `backend/` and `my-app/` paths. It replaces the corresponding current files and adds:

- `backend/pg_compat.py` — PostgreSQL query and result-row compatibility layer.
- `backend/postgres_schema.sql` — creates seven PostgreSQL tables and indexes.
- `backend/evidence_store.py` — private S3-compatible Neon evidence-photo storage.
- `backend/demo_auth.py` — password-protected demo API with secure cookie.
- `backend/tests/test_neon_pg_compat.py` — PostgreSQL adapter tests.

It also updates `main.py`, `storage.py`, `live_frames.py`, `reporting.py`, `session_reporting.py`, `telegram_notifier.py`, `requirements.txt`, `.gitignore`, and `my-app/src/App.jsx`.

**Keep your other source files**, including `live_schema.py`, `live_sessions.py`, `AnalysisUpload.jsx`, `LiveCamera.jsx`, `ReportPreview.jsx`, `MonitoringSessions.jsx`, and your CSS. The original local SQLite pathway is preserved when `DATABASE_URL` is absent.

## 2. Current Neon setup — already prepared

- Project: `dark-grass-59174364` (`ppe-dashboard`).
- Branch: `br-wandering-resonance-biumjra9` (`production`).
- Database: `neondb`.
- Object Storage: private `uploads` bucket in Singapore.
- **Seven empty application tables have already been created in Neon.** The app can also create them on startup (idempotently).

No prior SQLite records/evidence were imported. Use new demonstration data or import sanitized data separately if needed.

## 3. Render Web Service (FastAPI)

Service settings:

| Setting | Value |
| --- | --- |
| Branch | `dashboard` |
| Root directory | `backend` |
| Language | `Python 3` |
| Build command | `pip install -r requirements.txt` |
| Start command | `uvicorn main:app --host 0.0.0.0 --port $PORT` |
| Instance | Free, for a demonstration |

Configure these **secret** environment variables under the Render Web Service (never put them in `my-app/.env`, frontend Vite variables, GitHub, or messages):

| Name | Value/source |
| --- | --- |
| `DATABASE_URL` | Neon **pooled** Postgres connection string for the production branch, from Neon **Connect** |
| `AWS_ENDPOINT_URL_S3` | Neon Object Storage's endpoint for your branch |
| `AWS_ACCESS_KEY_ID` | Neon Object Storage branch credentials |
| `AWS_SECRET_ACCESS_KEY` | Neon Object Storage branch credentials |
| `AWS_REGION` | `ap-southeast-1` |
| `PPE_EVIDENCE_BUCKET` | `uploads` |
| `PPE_DEMO_USER` | Choose a demo username (default `demo`) |
| `PPE_DEMO_PASSWORD` | Generate a strong demo password (required on Render) |
| `PPE_SESSION_SECRET` | Generate a separate random long secret (use Render's Generate option) |
| `OLLAMA_BASE_URL` | **Later**: public, securely protected Ollama endpoint; private LAN IPs won't work |
| `OLLAMA_MODELS` | Optional: comma-separated model names available on your Ollama host |

You can leave `OLLAMA_BASE_URL` unset for the first health check. With no Ollama endpoint, the web service can show saved records, but cannot run AI predictions. If you forget Object Storage credentials, the app will use local temporary evidence; verify `/api/health` reports `evidence_storage: "neon"` before a real demo.

**Important:** Do not deploy a public backend without `PPE_DEMO_PASSWORD`. The new code blocks startup on Render when it is missing.

## 4. Render Static Site (React)

Your existing Static Site settings stay the same: branch `dashboard`, root `my-app`, build command `npm ci && npm run build`, publish directory `dist`.

Once you have the Web Service's actual `https://...onrender.com` URL, open your **Static Site → Redirects/Rewrites**, and create a rule **before** any `/* -> /index.html` SPA fallback:

- Action: **Rewrite** (not Redirect)
- Source: `/api/*`
- Destination: `https://YOUR-WEB-SERVICE.onrender.com/api/*`

Replace `YOUR-WEB-SERVICE` with the **actual** Render Web Service host. This sends React's existing relative `/api/...` calls to FastAPI without hardcoding URLs in your React components. Keep login and evidence images on the same frontend origin. Rendering a different origin directly would need CORS and cookie changes.

Deploy the updated Static Site `my-app/src/App.jsx` so the browser can sign in using `PPE_DEMO_USER`/`PPE_DEMO_PASSWORD`. The login page stores no password in source code or browser localStorage. The server sets an HttpOnly Secure session cookie.

## 5. Test in this order

1. Render Web Service status becomes **Live**.
2. Visit `https://YOUR-WEB-SERVICE.onrender.com/api/health`; expect `database_engine: "postgres"`, `evidence_storage: "neon"`, `ollama_configured: false` (until configured).
3. Visit `https://YOUR-STATIC-SITE.onrender.com/api/auth/me`; expect JSON, not `index.html` (this proves the rewrite works).
4. Open your normal React dashboard address on your phone and sign in with the demo credentials.
5. With Ollama disconnected, use Overview/Incident pages; AI calls will return a clear 503 until configured.
6. After configuring Ollama, analyse a consented test photo; verify the new incident/analysis appears and that the JPEG opens through `/api/evidence/...`.
7. Let Render's free service restart; confirm records/images remain in Neon (and the browser can still view them after waking the service).

## 6. Limitations and safety notes

- The database is persistent on Neon but the Render Free Web Service may spin down after inactivity; the first request can take longer.
- Do not use real worker faces or workplace footage without permission; the demo is not a certified PPE/safety assessment.
- The original files in your uploaded ZIP included a local `.env`, SQLite databases and saved evidence media. **Do not commit that ZIP or those private files to GitHub**. This deployment patch intentionally excludes them.
- Existing evidence files and SQLite rows are **not** automatically imported into Neon.
- In the container used for preparation, the `psycopg` package couldn't be installed due to unavailable network access, so a live deployed Python→Neon integration could not be exercised there. The database schema was created and verified directly in Neon; the local-mode unit suite passed 72 tests with one pre-existing expectation mismatch about unclear boots, and the new PostgreSQL adapter unit tests passed. Run the end-to-end checks above before presenting.
